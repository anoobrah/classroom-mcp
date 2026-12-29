A private Google Classroom connector for Claude. It lets a teacher ask Claude things like "Who hasn't turned in work for 9702?" or "What's due this week?", and also lets Claude post assignments, questions, materials and announcements, grade turned-in work and return it to students.

It is built as an MCP server in Python, signs in with Google OAuth, and is meant to be deployed on Render.

This is a personal tool for one teacher, not a public service. Only email addresses on an allow-list can sign in.

What Claude can do with it
Tool	What it does
list_courses	Lists your active courses (id, name, section, link).
find_course	Finds courses by name, section or id. For example, "9702" returns the course id.
list_assignments	Lists assignments in a course. which is upcoming (due within days, default 14), past_due or all.
get_missing_work	Lists students who haven't turned in work whose deadline passed more than grace_hours ago (default 24) and no longer than lookback_days ago (default 14). Leave course_id empty to check every active course.
get_submissions	Shows every student's submission for one assignment: submission_id, state, late flag, grade and attached files.
get_pending_submissions	Lists turned-in work that has not been returned yet (the "still to mark" list). Returned work drops off by itself, so no separate log is needed.
list_topics	Lists the topics (headings on the Classwork page).
list_posts	Lists published posts, drafts and scheduled posts, with the kind and post_id needed to edit or delete them.
create_assignment	Posts an assignment (title, description, max_points, due, Drive files and links).
post_question	Posts a short-answer question, or multiple choice when choices are given.
post_material	Shares notes, slides or links that students do not hand in.
post_announcement	Posts a message in the class Stream.
create_topic	Adds a topic.
edit_post	Changes a post's title, text, deadline, marks or topic, or publishes or schedules a draft.
delete_post	Deletes a post in two steps: the first call only shows it and gives a code, the second needs that code.
set_grade	Writes a grade (0 to max points) on one submission. Does not return it.
return_submission	Returns one turned-in submission to the student. Refuses if no grade is set yet, unless allow_ungraded=true.

The list_, find_ and get_ tools only read. The others change things in Classroom.

Options shared by the four posting tools:

publish=true posts right away. Without it the post is saved as a DRAFT.
schedule_at="YYYY-MM-DD HH:MM" posts at that time (your time zone).
students (exact emails or full names) gives the post to only those students. Leave it out for the whole class. If a name is not an exact match, or the list is empty, nothing is posted.
topic puts it under an existing topic (not for announcements).

Safety switch. set_grade and return_submission start in dry-run mode: they check everything and report what they would do (dry_run=true), but change nothing. Set CLASSROOM_WRITES_LIVE=true on the host to let them act. The switch does not cover posting, editing or deleting: those always act, with drafts and the two-step delete as their protection.

Google only lets the app that created a post edit, delete or grade it. So posts made by hand in Classroom cannot be changed or graded by this connector. Google also does not allow swapping the attached files of an existing post: post it again and delete the old one.

Google's API cannot attach a file to a student's submission, so a marked PDF has to reach the student another way (for example Drive sharing).

How it works
Claude connects to the server at /mcp.
The server sends you through Google sign-in. Your email must be in ALLOWED_EMAILS.
Your Google refresh token is encrypted (Fernet) and kept inside the token handed to your Claude. The server stores no database and writes nothing to disk.
When Claude calls a tool, the server uses that token to read your Classroom data and returns the result.

Google scopes requested:

classroom.courses.readonly
classroom.rosters.readonly
classroom.profile.emails
classroom.coursework.students (read and write: assignments, grades, returning work)
classroom.announcements, classroom.courseworkmaterials and classroom.topics (read and write)
openid and userinfo.email (to check who is signing in)

After updating from an older version, reconnect the connector in Claude once and approve every permission Google shows. Until then the older tools keep working and the new ones say to reconnect.
Project layout
src/classroom_mcp/
  server.py     MCP server, tools, and the /, /privacy and /healthz pages
  classroom.py  Wrapper around the Google Classroom API
  provider.py   Google OAuth sign-in for the MCP server
  crypto.py     Encryption for the sign-in tokens
  config.py     Settings read from environment variables
render.yaml     Render deployment config
pyproject.toml  Package and dependency config
Setup

You need Python 3.11 or newer and a Google Cloud project.

1. Create Google OAuth credentials
In Google Cloud Console, enable the Google Classroom API.
Create an OAuth client ID of type Web application.
Add this as an authorized redirect URI (use your own public URL):
https://YOUR-SERVICE.onrender.com/oauth/google/callback
Copy the client ID and client secret.
2. Generate an encryption key
bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

This prints a random key. Use it as TOKEN_ENCRYPTION_KEY.

3. Set environment variables
Variable	Required	Description
GOOGLE_CLIENT_ID	yes	OAuth client ID from step 1.
GOOGLE_CLIENT_SECRET	yes	OAuth client secret from step 1.
PUBLIC_BASE_URL	yes	Public URL of the server, with no trailing slash (e.g. https://classroom-mcp.onrender.com).
TOKEN_ENCRYPTION_KEY	yes	The Fernet key from step 2.
ALLOWED_EMAILS	yes	Comma-separated emails allowed to sign in.
CLASSROOM_WRITES_LIVE	no	Set to true to let set_grade and return_submission really change Classroom. Anything else (or unset) = dry run.
TIMEZONE	no	Used for deadlines. Default Asia/Dhaka.
PORT	no	Port to listen on. Default 8000.

Keep these secrets in your host's dashboard. Never commit them.

Run locally
bash
pip install -e .
classroom-mcp

pip install -e . installs the project in editable mode, and classroom-mcp starts the server. Google needs a public HTTPS address for sign-in, so for real use set PUBLIC_BASE_URL to a public URL (a tunnel works for testing).

Deploy on Render

The included render.yaml defines a free web service:

Build: pip install .
Start: classroom-mcp
Health check: /healthz

Create a new Render Blueprint from this repo, then fill in the secret variables (GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, PUBLIC_BASE_URL, TOKEN_ENCRYPTION_KEY, ALLOWED_EMAILS) in the Render dashboard. Free Render services sleep when idle, so the first request after a break can be slow.

Connect it to Claude
In Claude, add a custom connector.
Use the server URL: https://YOUR-SERVICE.onrender.com/mcp
Sign in with Google when asked.

Then try: "Find my 9702 course and tell me who is missing work."

Endpoints
Path	Purpose
/mcp	The MCP endpoint Claude connects to.
/oauth/google/callback	Google OAuth redirect.
/healthz	Health check (returns ok).
/	Short home page.
/privacy	Privacy policy.
Privacy
Access to the signed-in teacher's own Classroom data, only when Claude asks for it. It can read, and (when asked) create, edit and delete posts, set grades and return work in that teacher's own courses.
No database, no files written, nothing sold, shared or used for ads.
To revoke access, remove the app at myaccount.google.com/permissions.
License

No license has been added yet.
