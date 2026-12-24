# UT Canvas Study Server

An [MCP](https://modelcontextprotocol.io) server that lets Claude (Claude Code or Claude Desktop) answer questions about your UT Canvas workload: what's due, what's still open, which days are crunch days, and what study material you have for each assignment.

It needs **no Canvas API token**. It reads your private Canvas **calendar feed (`.ics`)**, so it works even if your school doesn't let you generate access tokens.

## What it can do

| Tool | Purpose |
|---|---|
| `get_upcoming_deadlines` | Everything due in the next N days, optionally filtered by course |
| `get_open_assignments` | Assignments you haven't marked done (including recent overdue-looking ones) |
| `get_due_soon` | Open assignments due within N hours, with time remaining |
| `get_recent_deadlines` | What was due in the past N days |
| `get_week_agenda` | A Mon–Sun view grouped by day (`week_offset` 0 = this week) |
| `get_workload` | Open assignments per day, flagging crunch days (3+ due) |
| `search_events` | Keyword search across titles, courses and descriptions |
| `list_courses` | Courses in the feed and the local study folder each one maps to |
| `get_archive_info` | How much history is stored locally, its date range, and events per course |
| `mark_done` / `mark_open` | Track completion locally |
| `add_note` / `get_notes` | Attach persistent notes to an assignment |
| `study_plan` | One assignment's deadline, time left, description, your notes, competing work, and matching course files |
| `list_course_files` / `read_course_file` | Browse and read local `.pdf`, `.docx`, `.pptx`, `.txt`, `.md` files |

Assignments are identified by the short id in parentheses, e.g. `(7691365)`. You can also refer to one by a piece of its title; if that's ambiguous, Claude gets a list of candidates.

## Setup

Requires Python 3.13 (3.12+ works; the code uses nested quotes in f-strings).

```powershell
cd ut_canvas_mcp
python -m venv .venv
.venv\Scripts\pip install -r requirements.cfg
```

### 1. Get your calendar feed URL

In Canvas: **Calendar → Calendar Feed** (bottom right) and copy the `.ics` link.

> **Treat this URL like a password.** Anyone who has it can read your calendar. Never put it in the source code or commit it. The server reads it from the `CANVAS_ICS_URL` environment variable.

### 2a. Add to Claude Code

Put the server name first, then the options (`-e` accepts several values and will swallow the name otherwise):

```powershell
claude mcp add ut-canvas --scope user -e "CANVAS_ICS_URL=<your feed url>" -- "C:\path\to\ut_canvas_mcp\.venv\Scripts\python.exe" "C:\path\to\ut_canvas_mcp\canvas_mcp.py"
```

Start a new Claude Code session (tools load at session start). Check with `claude mcp list` or `/mcp`. Use `--scope local` instead of `user` if you only want it in one project.

### 2b. Add to Claude Desktop

Open **Settings → Developer → Edit Config** and add:

```json
{
  "mcpServers": {
    "ut-canvas": {
      "command": "C:\\path\\to\\ut_canvas_mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\ut_canvas_mcp\\canvas_mcp.py"],
      "env": { "CANVAS_ICS_URL": "<your feed url>" }
    }
  }
}
```

Use double backslashes. Then **fully quit** Claude Desktop (including the system tray icon) and reopen it. Logs are in `mcp-server-ut-canvas.log` in Claude's logs folder.

### 3. Try it

- "What assignments do I have open?"
- "What's due in the next 48 hours?"
- "Is there a crunch day coming up?"
- "Mark HW 3 as done."
- "Make a study plan for Exam 3."

## Local course files (optional)

Create one folder per course under `courses/`, named like the course code:

```
courses/
  CS314/
    lecture1.pdf
    notes.md
  M408D/
    ...
```

Folder names are matched to Canvas course names ignoring spaces, punctuation and case, so `CS314` matches "C S 314". Run `list_courses` to confirm each course shows `folder: <name>`. `study_plan` lists the matching files, and Claude can then read them with `read_course_file`.

## How it works

- Fetches the `.ics` feed and caches it for 10 minutes. If a refresh fails, it serves the last good copy, or the local archive if nothing is cached.
- **Keeps a history archive.** Canvas's feed only covers a rolling window, so every refresh is merged into `history.json`. Items that age out of the feed stay in the archive, and all tools (including `get_recent_deadlines` with a large `days_back`, and `search_events` with `include_past`) read from the merged set. The feed always wins for events it still contains, so renames and reschedules are picked up; an archived item that disappears while still inside the feed's date range is treated as deleted in Canvas and removed; an empty feed never prunes anything.
- Parses titles like `HW 3 [CS 314 12345]` into assignment and course, and reads Canvas ids from the event UID and URL.
- **All-day items are treated as due at the end of that day**, not midnight, so they aren't flagged overdue early.
- Completion marks and notes are stored in `status.json` next to the script (written atomically), keyed by the feed's event id.
- File access is restricted to `courses/`; paths that try to escape it (`..`) are rejected.

## Limitations

- **The feed has no submission status, scores or grades.** "Open" means *not marked done by you*. Items past their due date show `[OVERDUE?]` because the feed can't tell whether you submitted them.
- **The feed only covers a rolling window around today**, roughly the last few weeks plus upcoming items. The history archive keeps everything the server has *seen*, but it can't recover anything that fell out of the feed before it first ran, and it only grows when the server runs. If you go a month without using it, a month of items can age out unrecorded. To avoid gaps, refresh weekly (see below).
- Descriptions in the feed are often short; use the link on each item for the full assignment page.
- Canvas's feed format is only as stable as Canvas. If ids or courses ever come out wrong, check `_parse_ids` and `_split_summary` in `canvas_mcp.py`.

## Keeping the archive gap-free (optional)

The archive only records what the server sees, so a scheduled refresh keeps history complete even in weeks you don't use Claude. Create a weekly task in Windows Task Scheduler that runs (with `CANVAS_ICS_URL` set in the task's environment, or in a small `.bat` wrapper):

```powershell
C:\path\to\ut_canvas_mcp\.venv\Scripts\python.exe -c "import sys; sys.path.insert(0, r'C:\path\to\ut_canvas_mcp'); import canvas_mcp; canvas_mcp._load_events()"
```

Then ask Claude `get_archive_info` to confirm the event count and date range are growing.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `No module named 'mcp.server.fastmcp'` | You have `mcp` 2.x. This project uses `from mcp.server.mcpserver import MCPServer`; make sure you installed from `requirements.cfg` (`mcp<3`). |
| "CANVAS_ICS_URL environment variable not set" | The env var wasn't passed. Re-run `claude mcp add ... -e ...` or fix the `env` block in the Desktop config. |
| Tools don't appear | Start a new Claude Code session, or fully quit and reopen Claude Desktop. |
| "Nothing due" when you expect items | The feed only covers a limited window and may have nothing upcoming; open the `.ics` URL in a browser to see what Canvas is sending. |
| A course shows `folder: none` | Rename the folder under `courses/` so it contains the course code (e.g. `CS314`). |
| Server won't start | Run `.venv\Scripts\python.exe canvas_mcp.py` directly and read the error. |

## Privacy

- `status.json`, `history.json` and `courses/` hold personal data and are in `.gitignore`, as are `.venv/` and `__pycache__/`.
- The feed URL lives only in your Claude config (`~/.claude.json` or the Desktop config). Keep those files private.
- The server only makes one outbound request: fetching your Canvas feed.

## Project layout

```
canvas_mcp.py      the server (all tools)
requirements.cfg   pinned dependencies (pip install -r)
courses/           your local study materials (git-ignored)
status.json        done marks and notes (created on first use, git-ignored)
history.json       archive of every event the feed has shown (created on first refresh, git-ignored)
```
