"""Sign-in layer. Claude signs in to this server; this server sends the teacher to Google.

Everything is sealed (see crypto.py), so nothing is stored on disk and a restart
does not sign anyone out. Google's refresh token travels inside our own sealed tokens.
"""
from __future__ import annotations

import logging
import secrets
import time
from urllib.parse import urlencode

import httpx
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .config import GOOGLE_SCOPES, MCP_SCOPE, Settings
from .crypto import Sealer

log = logging.getLogger("classroom_mcp.auth")

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

STATE_TTL = 600            # 10 min to finish Google's screen
CODE_TTL = 300             # 5 min to swap our code for tokens
ACCESS_TTL = 3600          # 1 hour
REFRESH_TTL = 60 * 86400   # 60 days


class ClassroomProvider:
    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None):
        self.s = settings
        self.sealer = Sealer(settings.encryption_key)
        self.http = http or httpx.AsyncClient(timeout=20)

    # ---- client registration (stateless: the client id *is* the sealed client record)
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        data = self.sealer.unseal(client_id, "client")
        if not data:
            return None
        info = OAuthClientInformationFull.model_validate(data["info"])
        info.client_id = client_id
        return info

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        record = client_info.model_dump(mode="json", exclude_none=True)
        record.pop("client_id", None)
        client_info.client_id = self.sealer.seal({"kind": "client", "info": {**record, "client_id": "x"}}, None)

    # ---- step 1: send the teacher to Google
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        state = self.sealer.seal(
            {
                "kind": "state",
                "client_id": client.client_id,
                "redirect_uri": str(params.redirect_uri),
                "explicit": params.redirect_uri_provided_explicitly,
                "challenge": params.code_challenge,
                "client_state": params.state,
                "resource": params.resource,
                "nonce": secrets.token_hex(8),
            },
            STATE_TTL,
        )
        query = urlencode(
            {
                "client_id": self.s.google_client_id,
                "redirect_uri": self.s.google_redirect_uri,
                "response_type": "code",
                "scope": " ".join(GOOGLE_SCOPES),
                "access_type": "offline",
                "prompt": "consent",
                "state": state,
            }
        )
        return f"{GOOGLE_AUTH_URL}?{query}"

    # ---- step 2: Google sends the teacher back here
    async def google_callback(self, request: Request) -> Response:
        code = request.query_params.get("code")
        st = self.sealer.unseal(request.query_params.get("state", ""), "state")
        if not st:
            return HTMLResponse("This sign-in link expired. Go back to Claude and press Connect again.", status_code=400)
        if request.query_params.get("error") or not code:
            return self._back(st, error="access_denied", description="Google sign-in was cancelled")

        resp = await self.http.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": self.s.google_client_id,
                "client_secret": self.s.google_client_secret,
                "redirect_uri": self.s.google_redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        if resp.status_code != 200:
            log.warning("Google code exchange failed: %s", resp.status_code)
            return self._back(st, error="server_error", description="Google rejected the sign-in")
        tok = resp.json()
        refresh = tok.get("refresh_token")
        if not refresh:
            return self._back(st, error="server_error", description="Google gave no offline access; try again")

        ui = await self.http.get(GOOGLE_USERINFO_URL, headers={"Authorization": f"Bearer {tok['access_token']}"})
        email = (ui.json().get("email") or "").lower() if ui.status_code == 200 else ""
        if email not in self.s.allowed_emails:
            log.warning("Sign-in refused for an account that is not on the allow-list")
            return HTMLResponse("This Google account is not allowed to use this connector.", status_code=403)

        our_code = self.sealer.seal(
            {
                "kind": "code",
                "client_id": st["client_id"],
                "redirect_uri": st["redirect_uri"],
                "explicit": st["explicit"],
                "challenge": st["challenge"],
                "resource": st["resource"],
                "email": email,
                "grt": refresh,
            },
            CODE_TTL,
        )
        return RedirectResponse(
            construct_redirect_uri(st["redirect_uri"], code=our_code, state=st["client_state"]), status_code=302
        )

    @staticmethod
    def _back(st: dict, error: str, description: str) -> Response:
        return RedirectResponse(
            construct_redirect_uri(st["redirect_uri"], error=error, error_description=description, state=st["client_state"]),
            status_code=302,
        )

    # ---- step 3: Claude swaps our code for tokens
    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        d = self.sealer.unseal(authorization_code, "code")
        if not d or d["client_id"] != client.client_id:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=[MCP_SCOPE],
            expires_at=time.time() + 60,
            client_id=client.client_id,
            code_challenge=d["challenge"],
            redirect_uri=d["redirect_uri"],
            redirect_uri_provided_explicitly=d["explicit"],
            resource=d.get("resource"),
            subject=d["email"],
        )

    def _issue(self, client_id: str, email: str, grt: str, resource: str | None) -> OAuthToken:
        base = {"client_id": client_id, "email": email, "grt": grt, "resource": resource}
        return OAuthToken(
            access_token=self.sealer.seal({"kind": "access", **base}, ACCESS_TTL),
            token_type="Bearer",
            expires_in=ACCESS_TTL,
            scope=MCP_SCOPE,
            refresh_token=self.sealer.seal({"kind": "refresh", **base}, REFRESH_TTL),
        )

    async def exchange_authorization_code(self, client, authorization_code) -> OAuthToken:
        d = self.sealer.unseal(authorization_code.code, "code")
        if not d:
            raise TokenError(error="invalid_grant", error_description="code expired")
        return self._issue(client.client_id, d["email"], d["grt"], d.get("resource"))

    async def load_refresh_token(self, client, refresh_token: str):
        d = self.sealer.unseal(refresh_token, "refresh")
        if not d or d["client_id"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token, client_id=client.client_id, scopes=[MCP_SCOPE],
            expires_at=d["_exp"], resource=d.get("resource"), subject=d["email"],
        )

    async def exchange_refresh_token(self, client, refresh_token, scopes) -> OAuthToken:
        d = self.sealer.unseal(refresh_token.token, "refresh")
        if not d:
            raise TokenError(error="invalid_grant", error_description="refresh token expired")
        return self._issue(client.client_id, d["email"], d["grt"], d.get("resource"))

    # ---- every tool call
    async def load_access_token(self, token: str) -> AccessToken | None:
        d = self.sealer.unseal(token, "access")
        if not d or d["email"] not in self.s.allowed_emails:
            return None
        return AccessToken(
            token=token, client_id=d["client_id"], scopes=[MCP_SCOPE], expires_at=d["_exp"],
            resource=d.get("resource"), subject=d["email"], claims={"grt": d["grt"]},
        )

    async def revoke_token(self, token) -> None:
        # Tokens are stateless, so they cannot be cancelled early; they expire on their own.
        # To cut access immediately, change TOKEN_ENCRYPTION_KEY on the host (signs everyone out).
        return None
