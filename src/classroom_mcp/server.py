"""MCP server: Classroom tools (read, post, edit, delete, grade, return) behind Google sign-in."""
from __future__ import annotations

import argparse
import logging
import sys
from typing import Any

import httpx
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from .classroom import Classroom, ClassroomError
from .config import MCP_SCOPE, Settings, load_settings
from .provider import GOOGLE_TOKEN_URL, ClassroomProvider

log = logging.getLogger("classroom_mcp")

INSTRUCTIONS = """Google Classroom helper for a teacher.
- Use find_course to turn a name like "9702" into a course id.
- get_missing_work lists students who have not turned in work whose deadline has passed.
- get_pending_submissions lists turned-in scripts that are not returned yet (the "still to mark" list).
- create_assignment, post_question, post_material and post_announcement make posts. Each is a DRAFT unless
  publish=true (students see it at once) or schedule_at is given (students see it at that time).
  Before publishing or scheduling, show the teacher the class, who gets it, the text, files, marks and
  deadline, and wait for their yes. When unsure who should get it, ask. Never guess a student.
- list_posts finds a post's kind and post_id, drafts included. edit_post changes a post.
- delete_post needs two calls: the first only shows the post and gives a confirm_code; call it again with
  that code only after the teacher has said yes to deleting that post.
- edit_post and delete_post work only on posts THIS connector created. Attached files cannot be swapped on an
  existing post: post it again and delete the old one.
- list_topics and create_topic manage the headings on the Classwork page.
- set_grade writes a mark; return_submission gives the work back to the student.
  Call set_grade first, then return_submission. Both can act only on assignments that THIS connector created.
- set_grade and return_submission are in dry-run mode unless the server owner turned writes on:
  when a result says dry_run=true, nothing was changed in Classroom. Always tell the teacher which mode you saw.
- Nothing here sends email. Marked papers must be delivered another way (for example Drive sharing)."""

HOME_HTML = (
    "<!doctype html><title>Classroom MCP</title><h1>Classroom MCP</h1>"
    "<p>A private connector that lets one teacher's Claude assistant read their own "
    "Google Classroom courses, deadlines and submissions, post and manage class posts, and grade and return student work. "
    "It is not a public service.</p>"
    "<p><a href='/privacy'>Privacy policy</a></p>"
)
PRIVACY_HTML = (
    "<!doctype html><title>Classroom MCP privacy policy</title><h1>Privacy policy</h1>"
    "<p>Classroom MCP is a private tool used by a single teacher. Only accounts on its allow-list can sign in.</p>"
    "<p>After sign-in it reads the signed-in teacher's own Google Classroom courses, "
    "rosters, topics, posts and student submissions, only when the teacher's Claude assistant asks for them. "
    "When the teacher asks, it can also create, edit and delete assignments, questions, materials, announcements and topics, "
    "set grades and return student work in the teacher's own courses.</p>"
    "<p>It does not keep this data: nothing is written to a database or disk, and nothing is sold, shared or used "
    "for advertising. Sign-in tokens are encrypted and held only inside the tokens given to the teacher's own Claude. "
    "Google user data is used only to answer the teacher's requests.</p>"
    "<p>To revoke access, remove the app at myaccount.google.com/permissions.</p>"
)

_creds_cache: dict[str, Credentials] = {}


class ClassroomToolError(ToolError):
    """Shown to Claude as plain text instead of a generic failure."""


def _service_for_request(settings: Settings):
    tok = get_access_token()
    if tok is None or not tok.claims or "grt" not in tok.claims:
        raise ClassroomToolError("Not signed in. Reconnect the Classroom connector in Claude.")
    grt = tok.claims["grt"]
    creds = _creds_cache.get(grt)
    if creds is None:
        creds = Credentials(
            token=None, refresh_token=grt, token_uri=GOOGLE_TOKEN_URL,
            client_id=settings.google_client_id, client_secret=settings.google_client_secret,
        )
        _creds_cache[grt] = creds
    if not creds.valid:
        try:
            creds.refresh(GoogleRequest())
        except Exception as e:  # noqa: BLE001 - surfaced as a readable message
            _creds_cache.pop(grt, None)
            raise ClassroomToolError("Google refused the saved sign-in. Reconnect the Classroom connector.") from e
    return build("classroom", "v1", credentials=creds, cache_discovery=False, static_discovery=True)


def register_tools(mcp: MCPServer, settings: Settings, service_factory=None) -> None:
    factory = service_factory or (lambda: _service_for_request(settings))

    def room() -> Classroom:
        return Classroom(factory(), settings.timezone)

    def guard(fn):
        try:
            return fn()
        except ClassroomError as e:
            raise ClassroomToolError(str(e)) from e

    @mcp.tool()
    def list_courses() -> dict[str, Any]:
        """List the teacher's active Classroom courses (id, name, section)."""
        cs = guard(lambda: room().courses())
        return {"courses": [{"id": c["id"], "name": c.get("name"), "section": c.get("section"),
                             "link": c.get("alternateLink")} for c in cs]}

    @mcp.tool()
    def find_course(query: str) -> dict[str, Any]:
        """Find active courses whose name, section or id contains the text, e.g. "9702"."""
        cs = guard(lambda: room().find_courses(query))
        return {"matches": [{"id": c["id"], "name": c.get("name"), "section": c.get("section")} for c in cs]}

    @mcp.tool()
    def list_assignments(course_id: str, which: str = "upcoming", days: int = 14) -> dict[str, Any]:
        """Assignments in a course. which = "upcoming" (due within `days`), "past_due" or "all"."""
        if which not in ("upcoming", "past_due", "all"):
            raise ClassroomToolError('which must be "upcoming", "past_due" or "all"')
        return {"assignments": guard(lambda: room().assignments(course_id, which, days))}

    @mcp.tool()
    def get_missing_work(course_id: str | None = None, grace_hours: int = 24, lookback_days: int = 14) -> dict[str, Any]:
        """Students who have not turned in work whose deadline passed more than `grace_hours` ago
        (and not longer than `lookback_days` ago). Leave course_id empty to check every active course."""
        def run():
            r = room()
            ids = [course_id] if course_id else [c["id"] for c in r.courses()]
            names = {c["id"]: c.get("name") for c in r.courses()} if not course_id else {}
            out = []
            for cid in ids:
                rep = r.missing_work(cid, grace_hours, lookback_days)
                rep["course_name"] = names.get(cid)
                out.append(rep)
            return {"courses": out}
        return guard(run)

    @mcp.tool()
    def get_submissions(course_id: str, course_work_id: str) -> dict[str, Any]:
        """Every student's submission for one assignment: state, late flag, grade and attached files."""
        return {"submissions": guard(lambda: room().submission_details(course_id, course_work_id))}

    @mcp.tool()
    def get_pending_submissions(course_id: str | None = None) -> dict[str, Any]:
        """Turned-in student work that has not been returned yet, with the files to mark and each
        submission_id. Returned work drops off this list by itself. Leave course_id empty for every course."""
        return {"pending": guard(lambda: room().pending_submissions(course_id))}

    @mcp.tool()
    def create_assignment(course_id: str, title: str, description: str = "", max_points: float | None = None,
                          due: str | None = None, drive_file_ids: list[str] | None = None,
                          links: list[str] | None = None, publish: bool = False,
                          students: list[str] | None = None, topic: str | None = None,
                          schedule_at: str | None = None) -> dict[str, Any]:
        """Post an assignment in a course. `due` and `schedule_at` are "YYYY-MM-DD HH:MM" in the teacher's
        time zone. `drive_file_ids` are attached to students as view-only. Saved as a DRAFT unless
        publish=true (now) or schedule_at (later) is given.
        `students`: exact emails or full names, to give it to ONLY those students; leave it out for the
        whole class. If any is not an exact match, nothing is posted. assigned_to in the result shows who got it.
        `topic`: the name of an existing topic (see list_topics).
        Only assignments created here can be graded and returned by this connector later, so set max_points."""
        return guard(lambda: room().create_coursework(course_id, title, description, max_points, due,
                                                       drive_file_ids, links, publish, students, topic, schedule_at))

    @mcp.tool()
    def post_question(course_id: str, title: str, choices: list[str] | None = None, description: str = "",
                      max_points: float | None = None, due: str | None = None,
                      drive_file_ids: list[str] | None = None, links: list[str] | None = None,
                      publish: bool = False, students: list[str] | None = None, topic: str | None = None,
                      schedule_at: str | None = None) -> dict[str, Any]:
        """Post one question; `title` is the question itself. With `choices` (2 or more) it is multiple choice,
        without them it is a short answer. Classroom has no place for the correct choice, so do not put it in
        the post. The other options work as in create_assignment."""
        return guard(lambda: room().create_question(course_id, title, choices, description, max_points, due,
                                                    drive_file_ids, links, publish, students, topic, schedule_at))

    @mcp.tool()
    def post_material(course_id: str, title: str, description: str = "", drive_file_ids: list[str] | None = None,
                      links: list[str] | None = None, publish: bool = False, students: list[str] | None = None,
                      topic: str | None = None, schedule_at: str | None = None) -> dict[str, Any]:
        """Share class material (notes, slides, links) that students do not hand in.
        The options work as in create_assignment."""
        return guard(lambda: room().create_material(course_id, title, description, drive_file_ids, links, publish,
                                                    students, topic, schedule_at))

    @mcp.tool()
    def post_announcement(course_id: str, text: str, drive_file_ids: list[str] | None = None,
                          links: list[str] | None = None, publish: bool = False,
                          students: list[str] | None = None, schedule_at: str | None = None) -> dict[str, Any]:
        """Post a message in the class Stream. The options work as in create_assignment."""
        return guard(lambda: room().create_announcement(course_id, text, drive_file_ids, links, publish,
                                                        students, schedule_at))

    @mcp.tool()
    def list_topics(course_id: str) -> dict[str, Any]:
        """The topics (headings on the Classwork page) of a course."""
        return {"topics": guard(lambda: room().topics(course_id))}

    @mcp.tool()
    def create_topic(course_id: str, name: str) -> dict[str, Any]:
        """Add a topic to a course. Students can see topics once something is posted under them."""
        return guard(lambda: room().create_topic(course_id, name))

    @mcp.tool()
    def list_posts(course_id: str, kind: str = "all") -> dict[str, Any]:
        """Published posts, drafts and scheduled posts with their kind and post_id, newest change first.
        kind = "all", "assignment", "question", "material" or "announcement"."""
        return {"posts": guard(lambda: room().posts(course_id, kind))}

    @mcp.tool()
    def edit_post(course_id: str, kind: str, post_id: str, title: str | None = None, text: str | None = None,
                  due: str | None = None, remove_due: bool = False, max_points: float | None = None,
                  topic: str | None = None, schedule_at: str | None = None, publish: bool = False) -> dict[str, Any]:
        """Change a post this connector created; only the parts you give are changed. `text` is an
        announcement's message, or the description of any other post. publish=true makes a draft visible now;
        schedule_at sets when a draft will appear. Files and the list of students cannot be changed here."""
        return guard(lambda: room().edit_post(course_id, kind, post_id, title, text, due, remove_due, max_points,
                                              topic, schedule_at, publish))

    @mcp.tool()
    def delete_post(course_id: str, kind: str, post_id: str, confirm_code: str = "") -> dict[str, Any]:
        """Delete a post this connector created, in two steps. First call it WITHOUT confirm_code: it deletes
        nothing, shows the post and gives a code. Show that to the teacher; only after they say yes to
        deleting this post, call it again with the code."""
        return guard(lambda: room().delete_post(course_id, kind, post_id, confirm_code))

    @mcp.tool()
    def set_grade(course_id: str, course_work_id: str, submission_id: str, grade: float) -> dict[str, Any]:
        """Write a grade (0 to the assignment's max points) on one student's submission. In dry-run mode
        it only reports what it would do (dry_run=true in the result). Does not return the work."""
        return guard(lambda: room().set_grade(course_id, course_work_id, submission_id, grade, settings.writes_live))

    @mcp.tool()
    def return_submission(course_id: str, course_work_id: str, submission_id: str,
                          allow_ungraded: bool = False) -> dict[str, Any]:
        """Return one turned-in submission to the student. Refuses if no grade is set yet, unless
        allow_ungraded=true. In dry-run mode it only reports what it would do (dry_run=true in the result)."""
        return guard(lambda: room().return_submission(course_id, course_work_id, submission_id,
                                                       settings.writes_live, allow_ungraded))


def build_server(settings: Settings, service_factory=None) -> tuple[MCPServer, ClassroomProvider]:
    provider = ClassroomProvider(settings, httpx.AsyncClient(timeout=20))
    mcp = MCPServer(
        "Classroom",
        instructions=INSTRUCTIONS,
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=settings.public_base_url,
            resource_server_url=settings.mcp_url,
            validate_token_resource=False,
            required_scopes=[MCP_SCOPE],
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[MCP_SCOPE], default_scopes=[MCP_SCOPE]),
        ),
    )
    mcp.custom_route("/oauth/google/callback", methods=["GET"])(provider.google_callback)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request):  # noqa: ARG001
        from starlette.responses import PlainTextResponse
        return PlainTextResponse("ok")

    @mcp.custom_route("/", methods=["GET"])
    async def home(request):  # noqa: ARG001
        from starlette.responses import HTMLResponse
        return HTMLResponse(HOME_HTML)

    @mcp.custom_route("/privacy", methods=["GET"])
    async def privacy(request):  # noqa: ARG001
        from starlette.responses import HTMLResponse
        return HTMLResponse(PRIVACY_HTML)

    register_tools(mcp, settings, service_factory)
    return mcp, provider


def make_app(mcp: MCPServer):
    """The one place the web app is built, shared by production and the tests."""
    return mcp.streamable_http_app(
        stateless_http=True, json_response=True,
        # Public server: every request must carry a valid bearer token, so the localhost-only host check is off.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


def main(argv: list[str] | None = None) -> None:
    argparse.ArgumentParser(description="Classroom MCP server").parse_args(argv)
    settings = load_settings()
    logging.basicConfig(level="INFO", stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    mcp, _ = build_server(settings)
    log.info("Serving MCP at %s", settings.mcp_url)
    import uvicorn
    uvicorn.run(make_app(mcp), host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
