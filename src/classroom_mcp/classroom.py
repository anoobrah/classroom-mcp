"""Thin wrapper over the Google Classroom API plus the deadline logic.

Reads are plain. Every write checks everything first. New posts are drafts unless told to publish
or schedule, delete_post needs a code from a first "show me" call, and set_grade /
return_submission only act when `live` is True.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from googleapiclient.errors import HttpError

NOT_SUBMITTED = {"NEW", "CREATED", "RECLAIMED_BY_STUDENT"}
KINDS = ("assignment", "question", "material", "announcement")
MAX_ATTACHMENTS = 20  # Google's limit per post
RECONNECT = ("the connector was signed in before it had this permission, so reconnect it in Claude and "
             "approve every permission Google shows")


class ClassroomError(Exception):
    """A readable problem to show Claude."""


def _reason(e: HttpError) -> str:
    return str(getattr(e, "reason", e))


def _call(request, what: str) -> dict[str, Any]:
    """Run one Classroom request. Turn Google's errors into messages that say what to do."""
    try:
        return request.execute()
    except HttpError as e:
        if e.status_code == 403:
            raise ClassroomError(
                f"Google refused to {what} (403). Two common causes: (1) {RECONNECT}; (2) this post was "
                "not created by this connector, and Google only lets the app that created a post change it, "
                f"delete it or grade it. Google said: {_reason(e)}"
            ) from e
        raise ClassroomError(f"Google Classroom said no while trying to {what} ({e.status_code}): {_reason(e)}") from e


def _attachments(sub: dict[str, Any]) -> list[dict[str, Any]]:
    files = []
    for att in sub.get("assignmentSubmission", {}).get("attachments", []):
        if "driveFile" in att:
            f = att["driveFile"]
            files.append({"kind": "drive", "id": f.get("id"), "title": f.get("title"), "link": f.get("alternateLink")})
        elif "link" in att:
            files.append({"kind": "link", "title": att["link"].get("title"), "link": att["link"].get("url")})
    return files


def _paged(request_fn, key: str, **kwargs) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    token = None
    while True:
        try:
            resp = request_fn(pageToken=token, **kwargs).execute()
        except HttpError as e:
            hint = f" Most likely {RECONNECT}." if e.status_code == 403 else ""
            raise ClassroomError(f"Google Classroom said no ({e.status_code}): {_reason(e)}.{hint}") from e
        out.extend(resp.get(key, []))
        token = resp.get("nextPageToken")
        if not token:
            return out


def due_datetime(cw: dict[str, Any], tz: ZoneInfo) -> datetime | None:
    """Classroom stores due date/time in UTC. No time given = end of that day in the teacher's zone."""
    d = cw.get("dueDate")
    if not d:
        return None
    t = cw.get("dueTime")
    if t:
        return datetime(d["year"], d["month"], d["day"], t.get("hours", 0), t.get("minutes", 0), tzinfo=timezone.utc)
    return datetime.combine(datetime(d["year"], d["month"], d["day"]).date(), dtime(23, 59), tzinfo=tz)


class Classroom:
    def __init__(self, service, tz_name: str = "Asia/Dhaka", now_fn=None):
        self.svc = service
        self.tz = ZoneInfo(tz_name)
        self._now = now_fn or (lambda: datetime.now(timezone.utc))

    # ---- raw reads
    def courses(self, state: str = "ACTIVE") -> list[dict[str, Any]]:
        return _paged(self.svc.courses().list, "courses", teacherId="me", courseStates=[state], pageSize=100)

    def roster(self, course_id: str) -> dict[str, dict[str, str]]:
        students = _paged(self.svc.courses().students().list, "students", courseId=course_id, pageSize=100)
        out = {}
        for s in students:
            prof = s.get("profile", {})
            out[s["userId"]] = {
                "name": prof.get("name", {}).get("fullName", "(unknown)"),
                "email": prof.get("emailAddress", ""),
            }
        return out

    def coursework(self, course_id: str) -> list[dict[str, Any]]:
        return _paged(self.svc.courses().courseWork().list, "courseWork", courseId=course_id,
                      courseWorkStates=["PUBLISHED"], pageSize=100)

    def submissions(self, course_id: str, coursework_id: str) -> list[dict[str, Any]]:
        return _paged(self.svc.courses().courseWork().studentSubmissions().list, "studentSubmissions",
                      courseId=course_id, courseWorkId=coursework_id, pageSize=100)

    # ---- helpers for tools
    def find_courses(self, query: str) -> list[dict[str, Any]]:
        q = query.strip().lower()
        hits = []
        for c in self.courses():
            hay = " ".join(str(c.get(k, "")) for k in ("id", "name", "section", "descriptionHeading", "room")).lower()
            if q in hay:
                hits.append(c)
        return hits

    def local(self, dt: datetime | None) -> str | None:
        return dt.astimezone(self.tz).strftime("%Y-%m-%d %H:%M %Z") if dt else None

    def assignments(self, course_id: str, which: str = "all", days: int = 14) -> list[dict[str, Any]]:
        now = self._now()
        rows = []
        for cw in self.coursework(course_id):
            due = due_datetime(cw, self.tz)
            if which == "past_due" and not (due and due < now):
                continue
            if which == "upcoming" and not (due and now <= due <= now + timedelta(days=days)):
                continue
            rows.append({
                "course_work_id": cw["id"], "title": cw.get("title", ""),
                "type": cw.get("workType"), "due": self.local(due), "due_utc": due.isoformat() if due else None,
                "max_points": cw.get("maxPoints"), "link": cw.get("alternateLink"),
            })
        rows.sort(key=lambda r: r["due_utc"] or "9999")
        return rows

    def missing_work(self, course_id: str, grace_hours: int = 24, lookback_days: int = 14) -> dict[str, Any]:
        """Assignments whose deadline (plus grace) has passed, with the students who have not turned in."""
        now = self._now()
        roster = self.roster(course_id)
        report = []
        for cw in self.coursework(course_id):
            due = due_datetime(cw, self.tz)
            if not due or now < due + timedelta(hours=grace_hours) or due < now - timedelta(days=lookback_days):
                continue
            missing = []
            for sub in self.submissions(course_id, cw["id"]):
                if sub.get("state") in NOT_SUBMITTED:
                    who = roster.get(sub["userId"], {"name": "(unknown)", "email": ""})
                    missing.append({"user_id": sub["userId"], **who})
            report.append({
                "course_work_id": cw["id"], "title": cw.get("title", ""), "due": self.local(due),
                "link": cw.get("alternateLink"), "missing": missing,
            })
        report.sort(key=lambda r: r["due"] or "")
        return {"course_id": course_id, "grace_hours": grace_hours, "assignments": report}

    def submission_details(self, course_id: str, coursework_id: str) -> list[dict[str, Any]]:
        roster = self.roster(course_id)
        out = []
        for sub in self.submissions(course_id, coursework_id):
            who = roster.get(sub["userId"], {"name": "(unknown)", "email": ""})
            out.append({
                "submission_id": sub.get("id"),
                "user_id": sub["userId"], **who, "state": sub.get("state"), "late": sub.get("late", False),
                "grade": sub.get("assignedGrade"), "draft_grade": sub.get("draftGrade"),
                "updated": sub.get("updateTime"), "attachments": _attachments(sub),
            })
        return out

    def pending_submissions(self, course_id: str | None = None) -> list[dict[str, Any]]:
        """Every turned-in script that has not been returned yet. Returned work drops out by itself,
        so this list is also the 'still to mark' list: no separate log is needed."""
        ids = [course_id] if course_id else [c["id"] for c in self.courses()]
        names = {c["id"]: c.get("name") for c in self.courses()} if not course_id else {}
        out = []
        for cid in ids:
            roster = None
            for cw in self.coursework(cid):
                turned_in = [s for s in self.submissions(cid, cw["id"]) if s.get("state") == "TURNED_IN"]
                if not turned_in:
                    continue
                roster = roster if roster is not None else self.roster(cid)
                due = due_datetime(cw, self.tz)
                for sub in turned_in:
                    who = roster.get(sub["userId"], {"name": "(unknown)", "email": ""})
                    out.append({
                        "course_id": cid, "course_name": names.get(cid),
                        "course_work_id": cw["id"], "title": cw.get("title", ""),
                        "description": cw.get("description", ""), "max_points": cw.get("maxPoints"),
                        "due": self.local(due), "submission_id": sub.get("id"),
                        "user_id": sub["userId"], **who, "late": sub.get("late", False),
                        "updated": sub.get("updateTime"), "attachments": _attachments(sub),
                        "materials": cw.get("materials", []),
                    })
        return out

    # ---- single-item reads used by the writes
    def get_coursework(self, course_id: str, coursework_id: str) -> dict[str, Any]:
        return _call(self.svc.courses().courseWork().get(courseId=course_id, id=coursework_id),
                     "read the assignment")

    def get_submission(self, course_id: str, coursework_id: str, submission_id: str) -> dict[str, Any]:
        return _call(self.svc.courses().courseWork().studentSubmissions().get(
            courseId=course_id, courseWorkId=coursework_id, id=submission_id), "read the submission")

    # ---- pieces shared by every kind of post
    def _parse_local(self, text: str, field: str) -> datetime:
        try:
            return datetime.strptime(text.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=self.tz)
        except ValueError as e:
            raise ClassroomError(f"{field} must look like 2026-12-20 18:00 (teacher's time zone).") from e

    @staticmethod
    def _due_fields(due: datetime) -> dict[str, Any]:
        utc = due.astimezone(timezone.utc)
        return {"dueDate": {"year": utc.year, "month": utc.month, "day": utc.day},
                "dueTime": {"hours": utc.hour, "minutes": utc.minute}}

    def _schedule_field(self, schedule_at: str) -> str:
        when = self._parse_local(schedule_at, "schedule_at")
        if when <= self._now():
            raise ClassroomError("schedule_at is already in the past. Nothing was changed.")
        return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _create(self, course_id: str, kind: str, body: dict[str, Any], *, drive_file_ids: list[str] | None,
                links: list[str] | None, publish: bool, schedule_at: str | None, students: list[str] | None,
                topic: str | None = None, due: str | None = None) -> dict[str, Any]:
        """Add the parts every post shares, then create it. Any problem raises before Google is asked to post."""
        if publish and schedule_at:
            raise ClassroomError("Choose publish now or schedule_at, not both. Nothing was posted.")
        body["state"] = "PUBLISHED" if publish else "DRAFT"
        if schedule_at:
            body["scheduledTime"] = self._schedule_field(schedule_at)
        if due:
            due_at = self._parse_local(due, "due")
            if schedule_at and due_at <= self._parse_local(schedule_at, "schedule_at"):
                raise ClassroomError("The deadline is before the post would appear. Nothing was posted.")
            body.update(self._due_fields(due_at))
        materials = [{"driveFile": {"driveFile": {"id": i}, "shareMode": "VIEW"}} for i in (drive_file_ids or [])]
        materials += [{"link": {"url": u}} for u in (links or [])]
        if len(materials) > MAX_ATTACHMENTS:
            raise ClassroomError(f"A post can have at most {MAX_ATTACHMENTS} files and links. Nothing was posted.")
        if materials:
            body["materials"] = materials
        picked: list[dict[str, str]] = []
        if students is not None:  # an empty list is refused: it must never turn into "everyone"
            picked = self._resolve_students(course_id, students)
            body["assigneeMode"] = "INDIVIDUAL_STUDENTS"
            body["individualStudentsOptions"] = {"studentIds": [p["user_id"] for p in picked]}
        if topic:
            body["topicId"] = self._topic_id(course_id, topic)
        post = _call(self._api(kind).create(courseId=course_id, body=body), f"post the {kind}")
        out = self._post_row(kind, post)
        out["assigned_to"] = [{"name": p["name"], "email": p["email"]} for p in picked] if picked else "whole class"
        return out

    def _api(self, kind: str):
        courses = self.svc.courses()
        if kind in ("assignment", "question"):
            return courses.courseWork()
        if kind == "material":
            return courses.courseWorkMaterials()
        if kind == "announcement":
            return courses.announcements()
        raise ClassroomError(f"kind must be one of: {', '.join(KINDS)}.")

    def _post_row(self, kind: str, post: dict[str, Any]) -> dict[str, Any]:
        row = {"kind": kind, "post_id": post.get("id"), "state": post.get("state"),
               "link": post.get("alternateLink")}
        if kind == "announcement":
            row["text"] = post.get("text", "")
        else:
            row["title"] = post.get("title", "")
        if kind in ("assignment", "question"):
            row["course_work_id"] = post.get("id")
            row["max_points"] = post.get("maxPoints")
            row["due"] = self.local(due_datetime(post, self.tz))
        if post.get("scheduledTime") and post.get("state") == "DRAFT":
            row["scheduled_for"] = self.local(datetime.fromisoformat(post["scheduledTime"].replace("Z", "+00:00")))
        return row

    def _resolve_students(self, course_id: str, wanted: list[str]) -> list[dict[str, str]]:
        """Match each email or full name to exactly one student in the course. Part of a name is never
        enough (it could be someone else), so it only produces a suggestion and nothing is posted."""
        roster = self.roster(course_id)
        picked: dict[str, dict[str, str]] = {}
        for raw in wanted:
            key = raw.strip().lower()
            if not key:
                continue
            hits = [(uid, s) for uid, s in roster.items() if key in (s["email"].lower(), s["name"].lower())]
            if not hits:
                close = [f"{s['name']} <{s['email']}>" for s in roster.values() if key in s["name"].lower()]
                hint = f" Did you mean: {', '.join(close)}?" if close else ""
                raise ClassroomError(f"No student in this course is exactly '{raw}'.{hint} Nothing was posted.")
            if len(hits) > 1:
                names = ", ".join(f"{s['name']} <{s['email']}>" for _, s in hits)
                raise ClassroomError(f"'{raw}' matches more than one student ({names}). "
                                     "Use the email address. Nothing was posted.")
            uid, s = hits[0]
            picked[uid] = {"user_id": uid, "name": s["name"], "email": s["email"]}
        if not picked:
            raise ClassroomError("The students list was empty. Leave students out completely to mean the "
                                 "whole class. Nothing was posted.")
        return list(picked.values())

    # ---- topics
    def topics(self, course_id: str) -> list[dict[str, Any]]:
        rows = _paged(self.svc.courses().topics().list, "topic", courseId=course_id, pageSize=100)
        return [{"topic_id": t["topicId"], "name": t.get("name", "")} for t in rows]

    def _topic_id(self, course_id: str, name: str) -> str:
        topics = self.topics(course_id)
        for t in topics:
            if t["name"].strip().lower() == name.strip().lower():
                return t["topic_id"]
        have = ", ".join(t["name"] for t in topics) or "none yet"
        raise ClassroomError(f"There is no topic called '{name}' (topics here: {have}). "
                             "Create it first with create_topic. Nothing was changed.")

    def create_topic(self, course_id: str, name: str) -> dict[str, Any]:
        name = name.strip()
        if not name:
            raise ClassroomError("The topic needs a name.")
        if any(t["name"].strip().lower() == name.lower() for t in self.topics(course_id)):
            raise ClassroomError(f"A topic called '{name}' already exists. Nothing was changed.")
        t = _call(self.svc.courses().topics().create(courseId=course_id, body={"name": name}), "create the topic")
        return {"topic_id": t.get("topicId"), "name": t.get("name")}

    # ---- creating posts
    @staticmethod
    def _titled(title: str, description: str, max_points: float | None = None) -> dict[str, Any]:
        if not title.strip():
            raise ClassroomError("The post needs a title.")
        if max_points is not None and max_points <= 0:
            raise ClassroomError("max_points must be more than 0.")
        body: dict[str, Any] = {"title": title.strip(), "description": description}
        if max_points is not None:
            body["maxPoints"] = max_points
        return body

    def create_coursework(self, course_id: str, title: str, description: str = "", max_points: float | None = None,
                          due: str | None = None, drive_file_ids: list[str] | None = None,
                          links: list[str] | None = None, publish: bool = False,
                          students: list[str] | None = None, topic: str | None = None,
                          schedule_at: str | None = None) -> dict[str, Any]:
        """Post an assignment. `due` and `schedule_at` are 'YYYY-MM-DD HH:MM' in the teacher's own time zone.
        A DRAFT unless publish=True, so nothing reaches students by accident. `students` (emails or
        full names) limits it to those students; leave it out (None) for the whole class."""
        body = {**self._titled(title, description, max_points), "workType": "ASSIGNMENT"}
        return self._create(course_id, "assignment", body, drive_file_ids=drive_file_ids, links=links,
                            publish=publish, schedule_at=schedule_at, students=students, topic=topic, due=due)

    def create_question(self, course_id: str, title: str, choices: list[str] | None = None, description: str = "",
                        max_points: float | None = None, due: str | None = None,
                        drive_file_ids: list[str] | None = None, links: list[str] | None = None,
                        publish: bool = False, students: list[str] | None = None, topic: str | None = None,
                        schedule_at: str | None = None) -> dict[str, Any]:
        """Post a question: multiple choice when `choices` is given, otherwise short answer."""
        body = {**self._titled(title, description, max_points), "workType": "SHORT_ANSWER_QUESTION"}
        if choices is not None:
            clean = [c.strip() for c in choices]
            if len(clean) < 2 or not all(clean) or len({c.lower() for c in clean}) != len(clean):
                raise ClassroomError("Multiple choice needs at least 2 different, non-empty choices. Nothing was posted.")
            body["workType"] = "MULTIPLE_CHOICE_QUESTION"
            body["multipleChoiceQuestion"] = {"choices": clean}
        return self._create(course_id, "question", body, drive_file_ids=drive_file_ids, links=links,
                            publish=publish, schedule_at=schedule_at, students=students, topic=topic, due=due)

    def create_material(self, course_id: str, title: str, description: str = "",
                        drive_file_ids: list[str] | None = None, links: list[str] | None = None,
                        publish: bool = False, students: list[str] | None = None, topic: str | None = None,
                        schedule_at: str | None = None) -> dict[str, Any]:
        """Share notes, slides or links that students do not have to hand in."""
        return self._create(course_id, "material", self._titled(title, description), drive_file_ids=drive_file_ids,
                            links=links, publish=publish, schedule_at=schedule_at, students=students, topic=topic)

    def create_announcement(self, course_id: str, text: str, drive_file_ids: list[str] | None = None,
                            links: list[str] | None = None, publish: bool = False,
                            students: list[str] | None = None, schedule_at: str | None = None) -> dict[str, Any]:
        """Post a message in the class Stream."""
        if not text.strip():
            raise ClassroomError("The announcement needs some text.")
        return self._create(course_id, "announcement", {"text": text.strip()}, drive_file_ids=drive_file_ids,
                            links=links, publish=publish, schedule_at=schedule_at, students=students)

    # ---- finding, editing and deleting posts
    def posts(self, course_id: str, kind: str = "all") -> list[dict[str, Any]]:
        """Published posts and drafts, most recently changed first."""
        if kind != "all" and kind not in KINDS:
            raise ClassroomError(f"kind must be all or one of: {', '.join(KINDS)}.")
        states = ["PUBLISHED", "DRAFT"]
        found: list[tuple[str, dict[str, Any]]] = []
        if kind in ("all", "announcement"):
            found += [("announcement", p) for p in _paged(self._api("announcement").list, "announcements",
                      courseId=course_id, announcementStates=states, pageSize=100)]
        if kind in ("all", "material"):
            found += [("material", p) for p in _paged(self._api("material").list, "courseWorkMaterial",
                      courseId=course_id, courseWorkMaterialStates=states, pageSize=100)]
        if kind in ("all", "assignment", "question"):
            for p in _paged(self._api("assignment").list, "courseWork",
                            courseId=course_id, courseWorkStates=states, pageSize=100):
                found.append((self._work_kind(p), p))
        found = [f for f in found if kind in ("all", f[0])]
        found.sort(key=lambda f: f[1].get("updateTime", ""), reverse=True)
        return [self._post_row(k, p) for k, p in found]

    @staticmethod
    def _work_kind(cw: dict[str, Any]) -> str:
        return "question" if str(cw.get("workType", "")).endswith("_QUESTION") else "assignment"

    def _get_post(self, course_id: str, kind: str, post_id: str) -> dict[str, Any]:
        post = _call(self._api(kind).get(courseId=course_id, id=post_id), f"read the {kind}")
        if kind in ("assignment", "question") and self._work_kind(post) != kind:
            raise ClassroomError(f"That post is not a {kind}, it is a {self._work_kind(post)}. Nothing was changed.")
        return post

    def edit_post(self, course_id: str, kind: str, post_id: str, title: str | None = None, text: str | None = None,
                  due: str | None = None, remove_due: bool = False, max_points: float | None = None,
                  topic: str | None = None, schedule_at: str | None = None, publish: bool = False) -> dict[str, Any]:
        """Change only the parts that are given. `text` is the announcement's message, or the description
        of any other post. Google does not allow changing the attached files."""
        api = self._api(kind)
        if kind == "announcement" and (title is not None or topic):
            raise ClassroomError("Announcements have no title or topic. Nothing was changed.")
        if kind in ("announcement", "material") and (due or remove_due or max_points is not None):
            raise ClassroomError("Only assignments and questions have deadlines and marks. Nothing was changed.")
        if due and remove_due:
            raise ClassroomError("Choose a new deadline or remove_due, not both. Nothing was changed.")
        if publish and schedule_at:
            raise ClassroomError("Choose publish now or schedule_at, not both. Nothing was changed.")
        body: dict[str, Any] = {}
        mask: list[str] = []
        if title is not None:
            if not title.strip():
                raise ClassroomError("The title cannot be empty. Nothing was changed.")
            body["title"] = title.strip()
        if text is not None:
            if kind == "announcement" and not text.strip():
                raise ClassroomError("The announcement cannot be empty. Nothing was changed.")
            body["text" if kind == "announcement" else "description"] = text
        if due:
            body.update(self._due_fields(self._parse_local(due, "due")))
        if remove_due:
            mask += ["dueDate", "dueTime"]  # named in the mask but absent from the body = cleared
        if max_points is not None:
            if max_points <= 0:
                raise ClassroomError("max_points must be more than 0. Nothing was changed.")
            body["maxPoints"] = max_points
        if schedule_at:
            body["scheduledTime"] = self._schedule_field(schedule_at)
        if publish:
            body["state"] = "PUBLISHED"
        if not (body or mask or topic):
            raise ClassroomError("Nothing to change was given.")
        current = self._get_post(course_id, kind, post_id)
        if schedule_at and current.get("state") != "DRAFT":
            raise ClassroomError("This post is already published, so it cannot be scheduled. Nothing was changed.")
        if topic:
            body["topicId"] = self._topic_id(course_id, topic)
        mask = list(body) + mask
        post = _call(api.patch(courseId=course_id, id=post_id, updateMask=",".join(mask), body=body),
                     f"change the {kind}")
        return {**self._post_row(kind, post), "changed": mask}

    def delete_post(self, course_id: str, kind: str, post_id: str, confirm_code: str = "") -> dict[str, Any]:
        """Two steps. Without a code: show what would go and give a code. With that code: delete.
        The code depends on the post's last change, so it stops working if the post is edited meanwhile."""
        post = self._get_post(course_id, kind, post_id)
        row = self._post_row(kind, post)
        turned_in = 0
        if kind in ("assignment", "question"):
            turned_in = sum(1 for s in self.submissions(course_id, post_id)
                            if s.get("state") in ("TURNED_IN", "RETURNED"))
            row["student_work_turned_in"] = turned_in
        seed = f"{course_id}|{kind}|{post_id}|{post.get('updateTime')}|{turned_in}"
        code = hashlib.sha256(seed.encode()).hexdigest()[:8]
        if not confirm_code:
            return {"deleted": False, "would_delete": row, "confirm_code": code,
                    "message": "Nothing was deleted yet. Show this to the teacher. Only after they say yes, call "
                               "delete_post again with this confirm_code. It cannot be undone from here."}
        if confirm_code != code:
            raise ClassroomError("That confirm_code is wrong, or the post changed since it was shown. Nothing was "
                                 "deleted. Call delete_post without a code to look again.")
        _call(self._api(kind).delete(courseId=course_id, id=post_id), f"delete the {kind}")
        return {"deleted": True, "was": row}

    # ---- grading
    def set_grade(self, course_id: str, coursework_id: str, submission_id: str, grade: float,
                  live: bool) -> dict[str, Any]:
        cw = self.get_coursework(course_id, coursework_id)
        max_points = cw.get("maxPoints")
        if max_points is None:
            raise ClassroomError("This assignment has no maximum points, so Classroom will not take a grade.")
        if grade < 0 or grade > max_points:
            raise ClassroomError(f"Grade {grade} is outside 0 to {max_points}. Nothing was changed.")
        sub = self.get_submission(course_id, coursework_id, submission_id)
        if sub.get("state") not in ("TURNED_IN", "RETURNED"):
            raise ClassroomError(f"This submission is {sub.get('state')}, not turned in. Nothing was changed.")
        plan = {"submission_id": submission_id, "assignment": cw.get("title"), "grade": grade,
                "max_points": max_points, "previous_grade": sub.get("assignedGrade")}
        if not live:
            return {"dry_run": True, "message": "Dry run: nothing was written to Classroom.", "would_set": plan}
        _call(self.svc.courses().courseWork().studentSubmissions().patch(
            courseId=course_id, courseWorkId=coursework_id, id=submission_id,
            updateMask="assignedGrade,draftGrade", body={"assignedGrade": grade, "draftGrade": grade}),
            "set the grade")
        return {"dry_run": False, "set": plan}

    def return_submission(self, course_id: str, coursework_id: str, submission_id: str,
                          live: bool, allow_ungraded: bool = False) -> dict[str, Any]:
        cw = self.get_coursework(course_id, coursework_id)
        sub = self.get_submission(course_id, coursework_id, submission_id)
        if sub.get("state") == "RETURNED":
            raise ClassroomError("This submission was already returned. Nothing was changed.")
        if sub.get("state") != "TURNED_IN":
            raise ClassroomError(f"This submission is {sub.get('state')}, not turned in. Nothing was changed.")
        warnings = []
        needs_grade = cw.get("maxPoints") is not None and sub.get("assignedGrade") is None and not allow_ungraded
        if needs_grade:
            if live:
                raise ClassroomError("No grade is set yet. Call set_grade first (or pass allow_ungraded=true).")
            warnings.append("No grade is set yet. A live run would refuse until set_grade has been done.")
        plan = {"submission_id": submission_id, "assignment": cw.get("title"), "grade": sub.get("assignedGrade")}
        if not live:
            return {"dry_run": True, "message": "Dry run: nothing was returned to the student.",
                    "would_return": plan, "warnings": warnings}
        _call(self.svc.courses().courseWork().studentSubmissions().return_(
            courseId=course_id, courseWorkId=coursework_id, id=submission_id, body={}), "return the work")
        return {"dry_run": False, "returned": plan}
