"""Thin wrapper over the Google Classroom API plus the deadline logic.

Reads are plain. The three writes (create_coursework, set_grade, return_submission) check
everything first, and set_grade / return_submission only act when `live` is True.
"""
from __future__ import annotations

from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from googleapiclient.errors import HttpError

NOT_SUBMITTED = {"NEW", "CREATED", "RECLAIMED_BY_STUDENT"}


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
                f"Google refused to {what} (403). Two common causes: (1) the connector was signed in "
                "before write permission existed, so reconnect it in Claude and approve the new "
                "permission; (2) this assignment was not created by this connector, and Google only "
                f"lets the app that created an assignment change its grades. Google said: {_reason(e)}"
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
            raise ClassroomError(f"Google Classroom said no ({e.status_code}): {getattr(e, 'reason', e)}") from e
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

    # ---- writes
    def create_coursework(self, course_id: str, title: str, description: str = "", max_points: float | None = None,
                          due: str | None = None, drive_file_ids: list[str] | None = None,
                          links: list[str] | None = None, publish: bool = False,
                          students: list[str] | None = None) -> dict[str, Any]:
        """Post an assignment. `due` is 'YYYY-MM-DD HH:MM' in the teacher's own time zone.
        Posted as a DRAFT unless publish=True, so nothing reaches students by accident.
        `students` (emails or full names) limits the assignment to those students only; leave it
        empty to give it to the whole class."""
        if not title.strip():
            raise ClassroomError("The assignment needs a title.")
        if max_points is not None and max_points <= 0:
            raise ClassroomError("max_points must be more than 0.")
        body: dict[str, Any] = {
            "title": title.strip(), "description": description, "workType": "ASSIGNMENT",
            "state": "PUBLISHED" if publish else "DRAFT",
        }
        picked: list[dict[str, str]] = []
        if students:
            picked = self._resolve_students(course_id, students)
            body["assigneeMode"] = "INDIVIDUAL_STUDENTS"
            body["individualStudentsOptions"] = {"studentIds": [p["user_id"] for p in picked]}
        if max_points is not None:
            body["maxPoints"] = max_points
        if due:
            try:
                local = datetime.strptime(due.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=self.tz)
            except ValueError as e:
                raise ClassroomError("due must look like 2026-12-20 18:00 (teacher's time zone).") from e
            utc = local.astimezone(timezone.utc)
            body["dueDate"] = {"year": utc.year, "month": utc.month, "day": utc.day}
            body["dueTime"] = {"hours": utc.hour, "minutes": utc.minute}
        materials = [{"driveFile": {"driveFile": {"id": i}, "shareMode": "VIEW"}} for i in (drive_file_ids or [])]
        materials += [{"link": {"url": u}} for u in (links or [])]
        if materials:
            body["materials"] = materials
        cw = _call(self.svc.courses().courseWork().create(courseId=course_id, body=body), "post the assignment")
        out = {"course_work_id": cw.get("id"), "title": cw.get("title"), "state": cw.get("state"),
               "max_points": cw.get("maxPoints"), "link": cw.get("alternateLink"),
               "assigned_to": "whole class"}
        if picked:
            out["assigned_to"] = [{"name": p["name"], "email": p["email"]} for p in picked]
        return out

    def _resolve_students(self, course_id: str, wanted: list[str]) -> list[dict[str, str]]:
        """Match each requested email or name to exactly one student in the course.
        Refuses (so nothing is posted) if any entry is missing or matches more than one student."""
        roster = self.roster(course_id)
        picked: dict[str, dict[str, str]] = {}
        for raw in wanted:
            key = raw.strip().lower()
            if not key:
                continue
            exact = [(uid, s) for uid, s in roster.items()
                     if s["email"].lower() == key or s["name"].lower() == key]
            hits = exact or [(uid, s) for uid, s in roster.items() if key in s["name"].lower()]
            if not hits:
                raise ClassroomError(f"No student in this course matches '{raw}'. Nothing was posted.")
            if len(hits) > 1:
                names = ", ".join(f"{s['name']} <{s['email']}>" for _, s in hits)
                raise ClassroomError(f"'{raw}' matches more than one student ({names}). "
                                     "Use the email address. Nothing was posted.")
            uid, s = hits[0]
            picked[uid] = {"user_id": uid, "name": s["name"], "email": s["email"]}
        if not picked:
            raise ClassroomError("The students list was empty. Nothing was posted.")
        return list(picked.values())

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
