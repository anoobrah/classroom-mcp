"""Thin, read-only wrapper over the Google Classroom API plus the deadline logic."""
from __future__ import annotations

from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from googleapiclient.errors import HttpError

NOT_SUBMITTED = {"NEW", "CREATED", "RECLAIMED_BY_STUDENT"}


class ClassroomError(Exception):
    """A readable problem to show Claude."""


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
            files = []
            for att in sub.get("assignmentSubmission", {}).get("attachments", []):
                if "driveFile" in att:
                    f = att["driveFile"]
                    files.append({"kind": "drive", "id": f.get("id"), "title": f.get("title"), "link": f.get("alternateLink")})
                elif "link" in att:
                    files.append({"kind": "link", "title": att["link"].get("title"), "link": att["link"].get("url")})
            who = roster.get(sub["userId"], {"name": "(unknown)", "email": ""})
            out.append({
                "user_id": sub["userId"], **who, "state": sub.get("state"), "late": sub.get("late", False),
                "grade": sub.get("assignedGrade"), "draft_grade": sub.get("draftGrade"),
                "updated": sub.get("updateTime"), "attachments": files,
            })
        return out
