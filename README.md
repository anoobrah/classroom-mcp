A private, read-only Google Classroom connector for Claude. It lets a teacher ask Claude things like "Who hasn't turned in work for 9702?" or "What's due this week?" and get answers straight from their own Google Classroom.

It is built as an MCP server in Python, signs in with Google OAuth, and is meant to be deployed on Render.

This is a personal tool for one teacher, not a public service. Only email addresses on an allow-list can sign in.

What Claude can do with it
Tool	What it does
list_courses	Lists your active courses (id, name, section, link).
find_course	Finds courses by name, section or id. For example, "9702" returns the course id.
list_assignments	Lists assignments in a course. which is upcoming (due within days, default 14), past_due or all.
get_missing_work	Lists students who haven't turned in work whose deadline passed more than grace_hours ago (default 24) and no longer than lookback_days ago (default 14). Leave course_id empty to check every active course.
get_submissions	Shows every student's submission for one assignment: state, late flag, grade and attached files.

Every tool only reads. Nothing here sends email, posts to Classroom or changes grades.

How it works
Claude connects to the server at /mcp.
The server sends you through Google sign-in. Your email must be in ALLOWED_EMAILS.
Your Google refresh token is encrypted (Fernet) and kept inside the token handed to your Claude. The server stores no database and writes nothing to disk.
When Claude calls a tool, the server uses that token to read your Classroom data and returns the result.

Google scopes requested (all read-only):

classroom.courses.readonly
classroom.rosters.readonly
classroom.profile.emails
classroom.coursework.students.readonly
openid and userinfo.email (to check who is signing in)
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
Read-only access to the signed-in teacher's own Classroom data, only when Claude asks for it.
No database, no files written, nothing sold, shared or used for ads.
To revoke access, remove the app at myaccount.google.com/permissions.
License

No license has been added yet.
