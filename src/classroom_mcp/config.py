"""Settings read from environment variables. Secrets live only in the host's dashboard."""
from __future__ import annotations

import os
from dataclasses import dataclass

# Classroom access, plus the signed-in email (to check who is allowed in).
# classroom.coursework.students lets the teacher's app read AND write assignments, grades and
# returned work. The last three let it manage announcements, class materials and topics.
# Reading courses and rosters stays read-only.
GOOGLE_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/classroom.courses.readonly",
    "https://www.googleapis.com/auth/classroom.rosters.readonly",
    "https://www.googleapis.com/auth/classroom.profile.emails",
    "https://www.googleapis.com/auth/classroom.coursework.students",
    "https://www.googleapis.com/auth/classroom.announcements",
    "https://www.googleapis.com/auth/classroom.courseworkmaterials",
    "https://www.googleapis.com/auth/classroom.topics",
]
MCP_SCOPE = "classroom"


@dataclass(frozen=True)
class Settings:
    google_client_id: str
    google_client_secret: str
    public_base_url: str          # e.g. https://classroom-mcp.onrender.com (no trailing slash)
    encryption_key: str           # Fernet key (urlsafe base64, 32 bytes)
    allowed_emails: frozenset[str]
    timezone: str = "Asia/Dhaka"
    host: str = "0.0.0.0"
    port: int = 8000
    # Safety switch. False (the default) = set_grade and return_submission only SAY what they
    # would do and change nothing. Set CLASSROOM_WRITES_LIVE=true on the host to let them act.
    writes_live: bool = False

    @property
    def mcp_url(self) -> str:
        return f"{self.public_base_url}/mcp"

    @property
    def google_redirect_uri(self) -> str:
        return f"{self.public_base_url}/oauth/google/callback"


def load_settings(env: dict[str, str] | None = None) -> Settings:
    e = env if env is not None else os.environ

    def need(name: str) -> str:
        v = e.get(name, "").strip()
        if not v:
            raise RuntimeError(f"Missing required setting {name}")
        return v

    allowed = frozenset(x.strip().lower() for x in need("ALLOWED_EMAILS").split(",") if x.strip())
    return Settings(
        google_client_id=need("GOOGLE_CLIENT_ID"),
        google_client_secret=need("GOOGLE_CLIENT_SECRET"),
        public_base_url=need("PUBLIC_BASE_URL").rstrip("/"),
        encryption_key=need("TOKEN_ENCRYPTION_KEY"),
        allowed_emails=allowed,
        timezone=e.get("TIMEZONE", "Asia/Dhaka"),
        port=int(e.get("PORT", "8000")),
        writes_live=e.get("CLASSROOM_WRITES_LIVE", "").strip().lower() in ("1", "true", "yes", "on"),
    )
