"""Tests for announcements, materials, questions, topics, scheduling, editing and deleting.

Most use Google's real API description (bundled with the client library) with a fake network,
so a wrong method, parameter or field name fails here instead of in the live Classroom.
"""
import json
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import httplib2
import pytest
from googleapiclient.discovery import build

from classroom_mcp.classroom import Classroom, ClassroomError
from classroom_mcp.config import GOOGLE_SCOPES
from test_writes import tools_for

NOW = datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)  # 16:00 in Dhaka
STUDENTS = {"students": [
    {"userId": "u1", "profile": {"name": {"fullName": "Khalid Noor"}, "emailAddress": "khalid@x.test"}},
    {"userId": "u2", "profile": {"name": {"fullName": "Bob Das"}, "emailAddress": "bob@x.test"}},
]}
TOPICS = {"topic": [{"topicId": "t1", "name": "Matrices"}, {"topicId": "t2", "name": "Mocks"}]}


class FakeGoogle:
    """Answers HTTP calls by (method, path ending) and remembers every call that was made."""

    def __init__(self, **answers):
        self.answers = {"GET students": STUDENTS, "GET topics": TOPICS}
        self.answers.update({k.replace("__", " "): v for k, v in answers.items()})
        self.calls = []

    def request(self, uri, method="GET", body=None, headers=None, **_):
        u = urlparse(uri)
        path = u.path.split("/courses/c1/")[1]
        self.calls.append((method, path, parse_qs(u.query), json.loads(body) if body else None))
        if method in ("POST", "PATCH"):
            old = self.answers.get(f"GET {path}", {})
            reply = {"id": "new", "alternateLink": "https://c.test", **old, **json.loads(body)}
        elif method == "DELETE":
            reply = {}
        else:
            reply = self.answers.get(f"GET {path}", {})
        return httplib2.Response({"status": 200, "content-type": "application/json"}), json.dumps(reply).encode()

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]


def service(fake):
    return build("classroom", "v1", http=fake, cache_discovery=False, static_discovery=True)


def room(fake):
    return Classroom(service(fake), "Asia/Dhaka", now_fn=lambda: NOW)


def schema_fields(name):
    svc = build("classroom", "v1", http=FakeGoogle(), cache_discovery=False, static_discovery=True)
    return set(svc._schema.get(name)["properties"])


# ---------- creating
def test_announcement_is_a_draft_by_default():
    g = FakeGoogle()
    out = room(g).create_announcement("c1", " Class at 7 ", links=["https://meet.test"])
    method, path, _, body = g.writes()[0]
    assert (method, path) == ("POST", "announcements")
    assert body == {"text": "Class at 7", "state": "DRAFT", "materials": [{"link": {"url": "https://meet.test"}}]}
    assert set(body) <= schema_fields("Announcement")
    assert out["state"] == "DRAFT" and out["post_id"] == "new" and out["assigned_to"] == "whole class"


def test_material_with_topic_file_and_one_student():
    g = FakeGoogle()
    out = room(g).create_material("c1", "Notes", "read this", drive_file_ids=["f1"], topic="matrices",
                                  publish=True, students=["bob@x.test"])
    method, path, _, body = g.writes()[0]
    assert (method, path) == ("POST", "courseWorkMaterials")
    assert body["topicId"] == "t1" and body["state"] == "PUBLISHED"
    assert body["individualStudentsOptions"] == {"studentIds": ["u2"]}
    assert set(body) <= schema_fields("CourseWorkMaterial")
    assert out["assigned_to"] == [{"name": "Bob Das", "email": "bob@x.test"}]


def test_short_answer_and_multiple_choice_questions():
    g = FakeGoogle()
    r = room(g)
    r.create_question("c1", "Define entropy")
    r.create_question("c1", "2+2?", choices=["3", "4"], max_points=1, due="2026-12-30 20:00")
    short, mcq = [c[3] for c in g.writes()]
    assert short["workType"] == "SHORT_ANSWER_QUESTION" and "multipleChoiceQuestion" not in short
    assert mcq["workType"] == "MULTIPLE_CHOICE_QUESTION"
    assert mcq["multipleChoiceQuestion"] == {"choices": ["3", "4"]}
    assert mcq["dueTime"] == {"hours": 14, "minutes": 0}
    assert set(mcq) <= schema_fields("CourseWork")


@pytest.mark.parametrize("choices", [[], ["only one"], ["a", " "], ["a", "A "]])
def test_bad_choices_post_nothing(choices):
    g = FakeGoogle()
    with pytest.raises(ClassroomError, match="choices"):
        room(g).create_question("c1", "Q", choices=choices)
    assert not g.writes()


def test_schedule_is_stored_in_utc_and_stays_a_draft_until_then():
    g = FakeGoogle()
    out = room(g).create_coursework("c1", "T", schedule_at="2026-12-30 09:00", due="2026-12-31 20:00")
    body = g.writes()[0][3]
    assert body["scheduledTime"] == "2026-12-30T03:00:00Z" and body["state"] == "DRAFT"
    assert out["scheduled_for"].startswith("2026-12-30 09:00")


@pytest.mark.parametrize("kw", [
    {"schedule_at": "2026-12-29 15:59"},                             # already past
    {"schedule_at": "tomorrow"},
    {"schedule_at": "2026-12-30 09:00", "publish": True},             # now or later, not both
    {"schedule_at": "2026-12-30 09:00", "due": "2026-12-30 08:00"},   # due before it appears
    {"topic": "Physics"},                                             # no such topic
    {"links": ["https://x.test"] * 21},
])
def test_bad_requests_post_nothing(kw):
    g = FakeGoogle()
    with pytest.raises(ClassroomError):
        room(g).create_coursework("c1", "T", **kw)
    assert not g.writes()


def test_unknown_topic_lists_the_real_ones():
    with pytest.raises(ClassroomError, match="Matrices, Mocks"):
        room(FakeGoogle()).create_material("c1", "T", topic="Physics")


def test_empty_announcement_is_refused():
    g = FakeGoogle()
    with pytest.raises(ClassroomError):
        room(g).create_announcement("c1", "  ")
    assert not g.writes()


# ---------- choosing students (the two bugs)
def test_part_of_a_name_never_picks_someone():
    g = FakeGoogle()
    with pytest.raises(ClassroomError, match="Did you mean: Khalid Noor") as e:
        room(g).create_coursework("c1", "T", students=["Ali"], publish=True)
    assert "Nothing was posted" in str(e.value)
    assert not g.writes()


def test_empty_student_list_is_not_the_whole_class():
    for make in ("create_coursework", "create_material", "create_announcement", "create_question"):
        g = FakeGoogle()
        with pytest.raises(ClassroomError, match="Nothing was posted"):
            getattr(room(g), make)("c1", "T", students=[], publish=True)
        assert not g.writes()


# ---------- topics
def test_create_topic_refuses_duplicates():
    g = FakeGoogle()
    assert room(g).create_topic("c1", " Vectors ")["name"] == "Vectors"
    assert g.writes()[0][1] == "topics"
    with pytest.raises(ClassroomError, match="already"):
        room(g).create_topic("c1", "MATRICES")
    assert len(g.writes()) == 1


# ---------- listing
def test_list_posts_covers_every_kind_with_drafts():
    g = FakeGoogle(**{
        "GET announcements": {"announcements": [{"id": "a1", "text": "hi", "state": "PUBLISHED", "updateTime": "2"}]},
        "GET courseWorkMaterials": {"courseWorkMaterial": [{"id": "m1", "title": "Notes", "state": "DRAFT", "updateTime": "3"}]},
        "GET courseWork": {"courseWork": [
            {"id": "w1", "title": "HW", "workType": "ASSIGNMENT", "state": "PUBLISHED", "updateTime": "1"},
            {"id": "q1", "title": "Q", "workType": "SHORT_ANSWER_QUESTION", "state": "PUBLISHED", "updateTime": "4"}]},
    })
    rows = room(g).posts("c1")
    assert [(r["kind"], r["post_id"]) for r in rows] == [
        ("question", "q1"), ("material", "m1"), ("announcement", "a1"), ("assignment", "w1")]
    sent = {k: v for c in g.calls for k, v in c[2].items() if k.endswith("States")}
    assert len(sent) == 3 and all(v == ["PUBLISHED", "DRAFT"] for v in sent.values())
    assert [r["post_id"] for r in room(g).posts("c1", "question")] == ["q1"]


# ---------- editing
HW = {"id": "w1", "title": "HW", "workType": "ASSIGNMENT", "state": "PUBLISHED", "updateTime": "x"}


def test_edit_sends_only_what_changed():
    g = FakeGoogle(**{"GET courseWork/w1": HW})
    room(g).edit_post("c1", "assignment", "w1", due="2026-12-30 20:00")
    method, path, query, body = g.writes()[0]
    assert (method, path) == ("PATCH", "courseWork/w1")
    assert query["updateMask"] == ["dueDate,dueTime"]
    assert set(body) == {"dueDate", "dueTime"}


def test_edit_can_remove_the_deadline():
    g = FakeGoogle(**{"GET courseWork/w1": HW})
    room(g).edit_post("c1", "assignment", "w1", remove_due=True)
    assert g.writes()[0][2]["updateMask"] == ["dueDate,dueTime"] and g.writes()[0][3] == {}


def test_edit_announcement_text_and_publish_a_draft():
    g = FakeGoogle(**{"GET announcements/a1": {"id": "a1", "text": "old", "state": "DRAFT"}})
    room(g).edit_post("c1", "announcement", "a1", text="new", publish=True)
    assert g.writes()[0][2]["updateMask"] == ["text,state"]
    assert g.writes()[0][3] == {"text": "new", "state": "PUBLISHED"}


@pytest.mark.parametrize("kind,pid,kw", [
    ("announcement", "a1", {"title": "x"}),
    ("announcement", "a1", {"topic": "Matrices"}),
    ("material", "m1", {"due": "2026-12-30 20:00"}),
    ("material", "m1", {"max_points": 5}),
    ("assignment", "w1", {}),
    ("assignment", "w1", {"title": " "}),
    ("assignment", "w1", {"due": "2026-12-30 20:00", "remove_due": True}),
    ("assignment", "w1", {"schedule_at": "2026-12-30 09:00"}),        # already published
    ("question", "w1", {"title": "x"}),                                # w1 is an assignment
    ("homework", "w1", {"title": "x"}),
])
def test_bad_edits_change_nothing(kind, pid, kw):
    g = FakeGoogle(**{"GET courseWork/w1": HW, "GET announcements/a1": {"id": "a1", "state": "DRAFT"},
                      "GET courseWorkMaterials/m1": {"id": "m1", "state": "DRAFT"}})
    with pytest.raises(ClassroomError):
        room(g).edit_post("c1", kind, pid, **kw)
    assert not g.writes()


# ---------- deleting takes two steps
SUBS = {"studentSubmissions": [{"id": "s1", "userId": "u1", "state": "TURNED_IN"},
                               {"id": "s2", "userId": "u2", "state": "CREATED"}]}


def test_delete_first_only_shows_then_deletes_with_the_code():
    g = FakeGoogle(**{"GET courseWork/w1": HW, "GET courseWork/w1/studentSubmissions": SUBS})
    first = room(g).delete_post("c1", "assignment", "w1")
    assert first["deleted"] is False and first["would_delete"]["title"] == "HW"
    assert first["would_delete"]["student_work_turned_in"] == 1
    assert not g.writes()
    done = room(g).delete_post("c1", "assignment", "w1", first["confirm_code"])
    assert done["deleted"] is True
    assert g.writes() == [("DELETE", "courseWork/w1", {"alt": ["json"]}, None)]


def test_delete_with_a_wrong_or_old_code_deletes_nothing():
    g = FakeGoogle(**{"GET courseWork/w1": HW, "GET courseWork/w1/studentSubmissions": SUBS})
    code = room(g).delete_post("c1", "assignment", "w1")["confirm_code"]
    g.answers["GET courseWork/w1"] = {**HW, "updateTime": "changed since"}
    for bad in (code, "yes"):
        with pytest.raises(ClassroomError, match="Nothing was deleted"):
            room(g).delete_post("c1", "assignment", "w1", bad)
    assert not g.writes()


@pytest.mark.parametrize("kind,path", [("announcement", "announcements/p"), ("material", "courseWorkMaterials/p")])
def test_delete_other_kinds(kind, path):
    g = FakeGoogle(**{f"GET {path}": {"id": "p", "text": "t", "title": "t", "updateTime": "x"}})
    code = room(g).delete_post("c1", kind, "p")["confirm_code"]
    room(g).delete_post("c1", kind, "p", code)
    assert g.writes()[0][:2] == ("DELETE", path)


# ---------- permissions and tools
def test_new_permissions_are_requested():
    for s in ("classroom.announcements", "classroom.courseworkmaterials", "classroom.topics"):
        assert f"https://www.googleapis.com/auth/{s}" in GOOGLE_SCOPES


def test_missing_permission_on_a_list_says_reconnect():
    class Refuses(FakeGoogle):
        def request(self, uri, *args, **kw):
            return httplib2.Response({"status": 403}), b'{"error": {"message": "insufficient scopes"}}'
    with pytest.raises(ClassroomError, match="reconnect"):
        room(Refuses()).topics("c1")


def test_every_new_tool_works_end_to_end():
    g = FakeGoogle(**{"GET courseWork/w1": HW, "GET courseWork/w1/studentSubmissions": SUBS})
    t = tools_for(service(g), False)
    assert t["post_announcement"]("c1", "hello")["state"] == "DRAFT"
    assert t["post_material"]("c1", "Notes", topic="Mocks")["state"] == "DRAFT"
    assert t["post_question"]("c1", "Q", choices=["a", "b"])["state"] == "DRAFT"
    assert t["create_assignment"]("c1", "HW", topic="Mocks")["state"] == "DRAFT"
    assert t["list_topics"]("c1")["topics"][0]["name"] == "Matrices"
    assert t["create_topic"]("c1", "New")["name"] == "New"
    assert "posts" in t["list_posts"]("c1")
    assert t["edit_post"]("c1", "assignment", "w1", title="HW2")["title"] == "HW2"
    assert t["delete_post"]("c1", "assignment", "w1")["deleted"] is False
