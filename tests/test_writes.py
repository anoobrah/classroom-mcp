"""Tests for the write tools. A fake Classroom service stands in for Google, so nothing real is touched."""
from unittest.mock import MagicMock

import httplib2
import pytest
from googleapiclient.errors import HttpError

from classroom_mcp.classroom import Classroom, ClassroomError
from classroom_mcp.config import GOOGLE_SCOPES, Settings, load_settings
from classroom_mcp.server import ClassroomToolError, register_tools

CW = {"id": "cw1", "title": "9702 Energetics Test 1", "maxPoints": 40}


def make_service(sub_state="TURNED_IN", assigned_grade=None, coursework=CW):
    svc = MagicMock()
    cw = svc.courses.return_value.courseWork.return_value
    cw.get.return_value.execute.return_value = coursework
    subs = cw.studentSubmissions.return_value
    subs.get.return_value.execute.return_value = {
        "id": "s1", "userId": "u1", "state": sub_state, "assignedGrade": assigned_grade}
    return svc, cw, subs


def room(svc):
    return Classroom(svc, "Asia/Dhaka")


# ---------- set_grade
def test_set_grade_dry_run_changes_nothing():
    svc, _, subs = make_service()
    out = room(svc).set_grade("c1", "cw1", "s1", 31, live=False)
    assert out["dry_run"] is True and out["would_set"]["grade"] == 31
    subs.patch.assert_not_called()


def test_set_grade_live_writes_both_grades():
    svc, _, subs = make_service()
    out = room(svc).set_grade("c1", "cw1", "s1", 31.5, live=True)
    assert out["dry_run"] is False
    kwargs = subs.patch.call_args.kwargs
    assert kwargs["updateMask"] == "assignedGrade,draftGrade"
    assert kwargs["body"] == {"assignedGrade": 31.5, "draftGrade": 31.5}


@pytest.mark.parametrize("bad", [-1, 41])
def test_set_grade_out_of_range_is_refused(bad):
    svc, _, subs = make_service()
    with pytest.raises(ClassroomError):
        room(svc).set_grade("c1", "cw1", "s1", bad, live=True)
    subs.patch.assert_not_called()


def test_set_grade_needs_max_points():
    svc, _, subs = make_service(coursework={"id": "cw1", "title": "no points"})
    with pytest.raises(ClassroomError, match="maximum points"):
        room(svc).set_grade("c1", "cw1", "s1", 5, live=True)
    subs.patch.assert_not_called()


def test_set_grade_refuses_work_not_turned_in():
    svc, _, subs = make_service(sub_state="NEW")
    with pytest.raises(ClassroomError, match="not turned in"):
        room(svc).set_grade("c1", "cw1", "s1", 5, live=True)
    subs.patch.assert_not_called()


# ---------- return_submission
def test_return_dry_run_changes_nothing_and_warns_when_ungraded():
    svc, _, subs = make_service()
    out = room(svc).return_submission("c1", "cw1", "s1", live=False)
    assert out["dry_run"] is True and out["warnings"]
    subs.return_.assert_not_called()


def test_return_live_refuses_without_grade():
    svc, _, subs = make_service()
    with pytest.raises(ClassroomError, match="set_grade first"):
        room(svc).return_submission("c1", "cw1", "s1", live=True)
    subs.return_.assert_not_called()


def test_return_live_with_grade_returns():
    svc, _, subs = make_service(assigned_grade=31)
    out = room(svc).return_submission("c1", "cw1", "s1", live=True)
    assert out["returned"]["grade"] == 31
    assert subs.return_.call_args.kwargs["id"] == "s1"


def test_return_live_ungraded_allowed_when_asked():
    svc, _, subs = make_service()
    room(svc).return_submission("c1", "cw1", "s1", live=True, allow_ungraded=True)
    subs.return_.assert_called_once()


def test_return_refuses_already_returned():
    svc, _, subs = make_service(sub_state="RETURNED", assigned_grade=31)
    with pytest.raises(ClassroomError, match="already returned"):
        room(svc).return_submission("c1", "cw1", "s1", live=True)
    subs.return_.assert_not_called()


# ---------- create_coursework
def created_body(svc):
    return svc.courses.return_value.courseWork.return_value.create.call_args.kwargs["body"]


def test_create_defaults_to_draft_and_converts_due_to_utc():
    svc, cw, _ = make_service()
    cw.create.return_value.execute.return_value = {"id": "new", "title": "T", "state": "DRAFT", "maxPoints": 40}
    out = room(svc).create_coursework("c1", " T ", "desc", 40, due="2026-12-20 18:00",
                                      drive_file_ids=["f1"], links=["https://x.test"])
    body = created_body(svc)
    assert body["state"] == "DRAFT" and body["title"] == "T" and body["workType"] == "ASSIGNMENT"
    # Dhaka is UTC+6, so 18:00 local is 12:00 UTC
    assert body["dueDate"] == {"year": 2026, "month": 12, "day": 20}
    assert body["dueTime"] == {"hours": 12, "minutes": 0}
    assert body["materials"][0] == {"driveFile": {"driveFile": {"id": "f1"}, "shareMode": "VIEW"}}
    assert body["materials"][1] == {"link": {"url": "https://x.test"}}
    assert out["course_work_id"] == "new"


def test_create_publish_flag():
    svc, cw, _ = make_service()
    cw.create.return_value.execute.return_value = {"id": "new"}
    room(svc).create_coursework("c1", "T", publish=True)
    assert created_body(svc)["state"] == "PUBLISHED"


@pytest.mark.parametrize("kwargs", [{"title": "  "}, {"title": "T", "max_points": 0}, {"title": "T", "due": "tomorrow"}])
def test_create_rejects_bad_input_before_calling_google(kwargs):
    svc, cw, _ = make_service()
    with pytest.raises(ClassroomError):
        room(svc).create_coursework("c1", **kwargs)
    cw.create.assert_not_called()


# ---------- assign to specific students
def svc_with_roster():
    svc, cw, _ = make_service()
    cw.create.return_value.execute.return_value = {"id": "new", "title": "T", "state": "DRAFT"}
    students = svc.courses.return_value.students.return_value
    students.list.return_value.execute.return_value = {"students": [
        {"userId": "u1", "profile": {"name": {"fullName": "Alice Rahman"}, "emailAddress": "alice@x.test"}},
        {"userId": "u2", "profile": {"name": {"fullName": "Alice Khan"}, "emailAddress": "akhan@x.test"}},
        {"userId": "u3", "profile": {"name": {"fullName": "Bob Das"}, "emailAddress": "bob@x.test"}},
    ]}
    return svc, cw


def test_create_for_specific_students_by_email():
    svc, cw = svc_with_roster()
    out = room(svc).create_coursework("c1", "T", students=["alice@x.test", "bob@x.test"])
    body = created_body(svc)
    assert body["assigneeMode"] == "INDIVIDUAL_STUDENTS"
    assert body["individualStudentsOptions"] == {"studentIds": ["u1", "u3"]}
    assert [a["email"] for a in out["assigned_to"]] == ["alice@x.test", "bob@x.test"]


def test_create_without_students_is_whole_class():
    svc, cw = svc_with_roster()
    out = room(svc).create_coursework("c1", "T")
    body = created_body(svc)
    assert "assigneeMode" not in body and "individualStudentsOptions" not in body
    assert out["assigned_to"] == "whole class"


@pytest.mark.parametrize("wanted", [["Alice"], ["Bob"], ["nobody@x.test"], ["  "], []])
def test_ambiguous_unknown_or_empty_student_posts_nothing(wanted):
    svc, cw = svc_with_roster()
    with pytest.raises(ClassroomError, match="Nothing was posted"):
        room(svc).create_coursework("c1", "T", students=wanted)
    cw.create.assert_not_called()


def test_student_matched_by_full_name_in_any_case():
    svc, cw = svc_with_roster()
    room(svc).create_coursework("c1", "T", students=["bob das"])
    assert created_body(svc)["individualStudentsOptions"] == {"studentIds": ["u3"]}


# ---------- Google errors become readable
def test_403_explains_what_to_do():
    svc, cw, _ = make_service()
    err = HttpError(httplib2.Response({"status": 403}), b'{"error": {"message": "nope"}}')
    cw.create.return_value.execute.side_effect = err
    with pytest.raises(ClassroomError, match="reconnect"):
        room(svc).create_coursework("c1", "T")


# ---------- pending list
def test_pending_lists_only_turned_in_work():
    svc = MagicMock()
    courses = svc.courses.return_value
    courses.list.return_value.execute.return_value = {"courses": [{"id": "c1", "name": "9702"}]}
    courses.students.return_value.list.return_value.execute.return_value = {"students": [
        {"userId": "u1", "profile": {"name": {"fullName": "Ana"}, "emailAddress": "ana@x.test"}}]}
    cw = courses.courseWork.return_value
    cw.list.return_value.execute.return_value = {"courseWork": [CW]}
    cw.studentSubmissions.return_value.list.return_value.execute.return_value = {"studentSubmissions": [
        {"id": "s1", "userId": "u1", "state": "TURNED_IN", "assignmentSubmission": {"attachments": [
            {"driveFile": {"id": "f9", "title": "script.pdf", "alternateLink": "https://d"}}]}},
        {"id": "s2", "userId": "u2", "state": "RETURNED"},
        {"id": "s3", "userId": "u3", "state": "NEW"}]}
    rows = room(svc).pending_submissions()
    assert [r["submission_id"] for r in rows] == ["s1"]
    assert rows[0]["name"] == "Ana" and rows[0]["attachments"][0]["id"] == "f9"
    assert rows[0]["course_name"] == "9702" and rows[0]["max_points"] == 40


# ---------- settings
BASE_ENV = {"GOOGLE_CLIENT_ID": "i", "GOOGLE_CLIENT_SECRET": "s", "PUBLIC_BASE_URL": "https://x.test",
            "TOKEN_ENCRYPTION_KEY": "k", "ALLOWED_EMAILS": "a@x.test"}


def test_writes_are_off_by_default_and_switch_on_with_env():
    assert load_settings(BASE_ENV).writes_live is False
    assert load_settings({**BASE_ENV, "CLASSROOM_WRITES_LIVE": "true"}).writes_live is True
    assert load_settings({**BASE_ENV, "CLASSROOM_WRITES_LIVE": "nope"}).writes_live is False


def test_write_scope_requested_and_read_only_one_gone():
    assert "https://www.googleapis.com/auth/classroom.coursework.students" in GOOGLE_SCOPES
    assert not any(s.endswith("coursework.students.readonly") for s in GOOGLE_SCOPES)


# ---------- the tools as Claude sees them
class FakeMCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


def tools_for(svc, live):
    settings = Settings("i", "s", "https://x.test", "k", frozenset({"a@x.test"}), writes_live=live)
    mcp = FakeMCP()
    register_tools(mcp, settings, service_factory=lambda: svc)
    return mcp.tools


def test_all_tools_are_registered():
    names = set(tools_for(MagicMock(), False))
    assert {"list_courses", "find_course", "list_assignments", "get_missing_work", "get_submissions",
            "get_pending_submissions", "create_assignment", "set_grade", "return_submission"} <= names


def test_tool_follows_the_switch():
    svc, _, subs = make_service()
    assert tools_for(svc, False)["set_grade"]("c1", "cw1", "s1", 10)["dry_run"] is True
    subs.patch.assert_not_called()
    assert tools_for(svc, True)["set_grade"]("c1", "cw1", "s1", 10)["dry_run"] is False
    subs.patch.assert_called_once()


def test_tool_errors_are_readable_for_claude():
    svc, _, _ = make_service()
    with pytest.raises(ClassroomToolError, match="outside 0 to 40"):
        tools_for(svc, True)["set_grade"]("c1", "cw1", "s1", 99)
