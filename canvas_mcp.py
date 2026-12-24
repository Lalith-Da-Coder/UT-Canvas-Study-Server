import os, re, time, html, hashlib, json, requests
from pathlib import Path
from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, Callable, ParamSpec, TypedDict, Literal

from icalendar import Calendar
from pypdf import PdfReader
from pptx import Presentation
from mcp.server.mcpserver import MCPServer


class Event(TypedDict):
    uid: str
    id: str
    kind: Literal["assignment", "event"]
    title: str
    course: str
    course_id: str
    start: datetime
    all_day: bool
    url: str
    description: str

class Note(TypedDict):
    t: str
    text: str

class StatusRecord(TypedDict, total=False):
    done: bool
    updated: str
    notes: list[Note]

Status = dict[str, StatusRecord]        # uid -> record

class Cache(TypedDict):
    t: float
    events: list[Event]

P = ParamSpec("P")

ICS_URL: str = os.environ.get("CANVAS_ICS_URL", "")
CACHE_TTL: int = 600
CRUNCH_THRESHOLD: int = 3

BASE_DIR: Path = Path(__file__).resolve().parent
COURSES_DIR: Path = BASE_DIR / "courses"
COURSES_DIR.mkdir(parents=True, exist_ok=True)
STATUS_FILE: Path = BASE_DIR / "status.json"
HISTORY_FILE: Path = BASE_DIR / "history.json"


mcp: MCPServer = MCPServer("UT Canvas Study Server")
_cache: Cache = {"t": 0.0, "events": []}

def _clean_html(raw: str) -> str: 
    text: str = re.sub(r"<[^>]+>", " ", str(raw or ""))
    return " ".join(html.unescape(text).split())

def _parse_dt(dt_prop: Any) -> tuple[datetime | None, bool]:
    if not dt_prop:
        return None, False
    dt: Any | datetime = dt_prop.dt
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (dt.astimezone(), False)
    return (datetime.combine(dt, datetime.min.time()).astimezone(), True)


def _split_summary(summary: str) -> tuple[str, str]:
    m: re.Match[str] | None = re.match(r"^(.*?)\s*\[([^\]]+)\]\s*$", summary)
    return (m.group(1), m.group(2)) if m else (summary, "Unknown")

def _parse_ids(uid: str, url: str) -> tuple[Literal["assignment", "event"], str, str]:
    kind: Literal["assignment", "event"] = "assignment" if "assignment" in uid else "event"
    m: re.Match[str] | None = re.search(r"(\d+)\s*$", uid)
    short: str = m.group(1) if m else hashlib.sha1(uid.encode()).hexdigest()[:8]
    m = re.search(r"/courses/(\d+)", url) or re.search(r"course_(\d+)", url)
    course_id: str = m.group(1) if m else ""
    return kind, short, course_id

def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())

def _event_to_json(e: Event) -> dict[str, Any]:
    return {**e, "start": e["start"].isoformat()}

def _event_from_json(d: dict[str, Any]) -> Event | None:
    try: 
        return Event(
            uid=str(d["uid"]), id=str(d["id"]),
            kind="assignment" if d["kind"] == "assignment" else "event", title=str(d["title"]), 
            course=str(d["course"]), course_id=str(d["course_id"]),
            start=datetime.fromisoformat(d["start"]), all_day=bool(d["all_day"]),
            url=str(d["url"]), description=str(d["description"])
        )
    except (KeyError, ValueError, TypeError):
        return None


def _load_history() -> dict[str, Event]:
    try: 
        raw : dict[str, Any] = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    out: dict[str, Event] = {}
    for d in raw.get("events", []):
        e: Event | None = _event_from_json(d)
        if e is not None:
            out[e["uid"]] = e
    return out

def _save_history(events: dict[str, Event]) -> None:
    ordered: list[Event] = sorted(events.values(), key=lambda e: e["start"])
    payload: dict[str, Any] = {"version": 1, "events": [_event_to_json(e) for e in ordered]}
    tmp: Path = HISTORY_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(HISTORY_FILE)


def _merge_history(fresh: list[Event]) -> list[Event]:
    archive: dict[str, Event] = _load_history()
    if not fresh:
        return sorted(archive.values(), key=lambda e: e["start"])
    fresh_by_uid: dict[str, Event] = {e["uid"]: e for e in fresh}
    horizon: datetime = min(e["start"] for e in fresh)
    merged: dict[str, Event] = {
        uid: e for uid, e in archive.items()
            if uid in fresh_by_uid or e["start"] < horizon
    }
    merged.update(fresh_by_uid)
    if merged != archive:
        try: 
            _save_history(merged)
        except OSError:
            pass
    return sorted(merged.values(), key=lambda e: e["start"])

def _load_events() -> list[Event]:
    if not ICS_URL:
        raise RuntimeError("CANVAS_ICS_URL environment variable not set")
    if time.time() - _cache["t"] < CACHE_TTL and _cache["events"]:
        return _cache["events"]
    
    try:
        resp: requests.Response = requests.get(ICS_URL, timeout=20)
        resp.raise_for_status()
        cal: Calendar = Calendar.from_ical(resp.content)
    except Exception:
        if _cache["events"]:
            return _cache["events"]
        offline: list[Event] = sorted(_load_history().values(), key=lambda e: e["start"])
        if offline:
            return offline
        raise

    events: list[Event] = []
    for c in cal.walk("VEVENT"):
        start, all_day = _parse_dt(c.get("DTSTART"))
        if start is None:
            continue
        title, course = _split_summary(str(c.get("SUMMARY", "")))
        uid: str = str(c.get("UID", ""))
        url: str = str(c.get("URL", ""))
        kind, short, course_id = _parse_ids(uid, url)
        events.append({
            "uid": uid, "id": short, "kind": kind,
            "title": title, "course": course, "course_id": course_id,
            "start": start, "all_day": all_day, "url": url,
            "description": _clean_html(c.get("DESCRIPTION", "")),
        })

    merged: list[Event] = _merge_history(events)
    _cache.update(t=time.time(), events=merged)
    return merged

def _load_status() -> Status:
    try: 
        return json.loads(STATUS_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

def _save_status(status: Status) -> None:
    tmp = STATUS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(status, indent=2), encoding="utf-8")
    tmp.replace(STATUS_FILE)

def _is_done(e: Event, status: Status) -> bool:
    return bool(status.get(e["uid"], {}).get("done"))


def _now() -> datetime:
    return datetime.now().astimezone()


def _due(e: Event) -> datetime:
    """Real deadline. All-day items are due at the END of that day, not midnight."""
    if e["all_day"]:
        return e["start"] + timedelta(days=1) - timedelta(seconds=1)
    return e["start"]


def _fmt(e: Event, status: Status | None = None, with_desc: bool = False) -> str:
    status = status if status is not None else _load_status()
    rec: StatusRecord = status.get(e["uid"], {})
    when: str = e["start"].strftime("%a %b %d" if e["all_day"] else "%a %b %d, %I:%M %p")
    tag: str = ""
    if (rec.get("done")):
        tag = " [DONE]"
    elif e["kind"] == "assignment" and _due(e) < _now():
        tag = " [OVERDUE?]"
    line = f"- ({e["id"]}) [{e["course"]}] {e["title"]} - {when}{tag}"
    if (rec.get("notes")):
        line += f"  📝{len(rec.get("notes", []))}"
    if (e["url"]):
        line += f"\n {e["url"]}"
    if with_desc and e["description"]:
        line += f"\n {e["description"][:500]}"
    return line


def _filter(events: list[Event], start: datetime, end: datetime, course: str = "") -> list[Event]:
    out: list[Event] = [e for e in events if start <= _due(e) <= end]
    if course:
        out = [e for e in out if _norm(course) in _norm(e["course"])]
    return out

def _open_assignments(events: list[Event], status: Status, lookback_days: int = 14, course: str = "") -> list[Event]:
    cutoff = _now() - timedelta(days=lookback_days)
    out = [
        e for e in events
        if e["kind"] == "assignment" and _due(e) >= cutoff and not _is_done(e, status)
    ]
    if course:
        out = [e for e in out if _norm(course) in _norm(e["course"])]
    return out

def _pick(ref: str, course: str = "") -> tuple[Event | None, str | None]:
    try: 
        events: list[Event] = _load_events()
    except Exception as ex:
        return None, f"Could not load Canvas feed: {ex}"
    
    ref_l: str = ref.strip().lower()
    by_id: list[Event] = [e for e in events if e["id"] == ref_l]
    if len(by_id) == 1:
        return by_id[0], None
    
    pool: list[Event] = events
    if course: 
        pool = [e for e in pool if _norm(course) in _norm(e["course"])]
    hits: list[Event] = [e for e in pool if ref_l in e["title"].lower()]
    exact: list[Event] = [e for e in hits if e["title"].lower() == ref_l]
    if len(exact) == 1:
        return exact[0], None
    if len(hits) == 1:
        return hits[0], None
    if not hits:
        return None, f"No event matches '{ref}'"
    now: datetime = _now()
    hits.sort(key = lambda e: abs((e["start"] - now).total_seconds()))
    listing: str = "\n".join(_fmt(e) for e in hits[:8])
    return None, f"'{ref}' is ambiguous. Re-run with an id in parentheses:\n{listing}"

def _course_folder(course_label: str) -> Path | None:
    n: str = _norm(course_label)
    for d in COURSES_DIR.iterdir():
        dn: str = _norm(d.name)
        if d.is_dir() and dn and (dn in n or n in dn):
            return d
    return None


def _guard(fn: Callable) -> Callable[P, str]:
    @wraps(fn)
    def wrapper(*a: P.args, **k: P.kwargs) -> str:
        try:
            return fn(*a, **k)
        except Exception as ex:
            return f"Error: {ex}"
    return wrapper


@mcp.tool()
@_guard
def get_upcoming_deadlines(days_ahead: int = 14, course: str = "", include_details: bool = False) -> str:
    try:
        events, status = _load_events(), _load_status()
    except Exception as ex: 
        return f"Could not load Canvas feed: {ex}"
    now: datetime = _now()
    hits: list[Event] = _filter(events, now, now + timedelta(days=days_ahead), course or "")
    if not hits:
        return f"Nothing due in the next {days_ahead} days."
    return "\n".join(_fmt(e,status, include_details) for e in hits)


@mcp.tool()
@_guard
def get_open_assignments(lookback_days: int = 14, course: str = "") -> str:
    try:
        events, status = _load_events(), _load_status()
    except Exception as ex: 
        return f"Could not load Canvas feed: {ex}"
    hits: list[Event] = _open_assignments(events, status, lookback_days, course)
    if not hits:
        return "No open assignments"
    return "\n".join(_fmt(e, status) for e in hits)


@mcp.tool()
@_guard
def get_due_soon(hours: int = 48) -> str:
    try:
        events, status = _load_events(), _load_status()
    except Exception as ex: 
        return f"Could not load Canvas feed: {ex}"
    now: datetime = _now()
    hits: list[Event] = [e for e in _open_assignments(events, status, 0) if _due(e) <= now + timedelta(hours=hours)]
    if not hits: 
        return f"Nothing open is due in the next {hours} hours."
    lines: list[str] = []
    for e in hits:
        left: timedelta = _due(e) - now
        h: int = int(left.total_seconds() // 3600)
        lines.append(f"{_fmt(e, status)}\n\t~{h}h left")
    return "\n".join(lines)


@mcp.tool()
@_guard
def get_recent_deadlines(days_back: int = 7, course: str = "") -> str:
    try:
        events, status = _load_events(), _load_status()
    except Exception as ex: 
        return f"Could not load Canvas feed: {ex}"
    now: datetime = _now()
    hits: list[Event] = _filter(events, now - timedelta(days=days_back), now, course or "")
    if not hits:
        return f"Nothing was due in the past {days_back} days."
    return "\n".join(_fmt(e, status) for e in hits)

@mcp.tool()
@_guard
def get_week_agenda(week_offset: int = 0) -> str:
    try:
        events, status = _load_events(), _load_status()
    except Exception as ex: 
        return f"Could not load Canvas feed: {ex}"
    today: datetime = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    monday: datetime = today - timedelta(days=today.weekday()) + timedelta(weeks=week_offset)
    out: list[str] = []
    for i in range(7):
        day: datetime = monday + timedelta(days=i)
        items: list[Event] = _filter(events, day, day + timedelta(days=1) - timedelta(microseconds=1))
        out.append(f"## {day.strftime("%A %b %d")}")
        if items:
            out.extend(_fmt(e, status) for e in items)
        else :
            out.append("(nothing)")
    return "\n".join(out)


@mcp.tool()
@_guard
def get_workload(days: int = 14) -> str:
    try:
        events, status = _load_events(), _load_status()
    except Exception as ex: 
        return f"Could not load Canvas feed: {ex}"
    today: datetime = _now().replace(hour = 0, minute=0, second=0, microsecond=0)
    lines: list[str] = []
    for i in range(days):
        day: datetime = today + timedelta(i)
        items: list[Event] = [e for e in _filter(events, day, day + timedelta(days=1) - timedelta(microseconds=1))
            if e["kind"] == "assignment" and not _is_done(e, status)
        ]

        if not items:
            continue
            
        flag: str = " ⚠ CRUNCH" if len(items) >= CRUNCH_THRESHOLD else ""
        names: str = "; ".join(f"{e["title"]} ({e["course"]})" for e in items)
        lines.append(f"{day.strftime("%a %b %d")}: {len(items)} due{flag} - {names}")
    return "\n".join(lines) or f"No open assignments in the next {days} days."


@mcp.tool()
@_guard
def search_events(query: str, include_past: bool = False) -> str:
    try:
        events, status = _load_events(), _load_status()
    except Exception as ex: 
        return f"Could not load Canvas feed: {ex}"
    now: datetime = _now()
    hits: list[Event] = [e for e in events if (include_past or _due(e) >= now) and query.lower() in f"{e["title"]} {e["course"]} {e["description"]}".lower()]
    return "\n".join(_fmt(e, status, True) for e in hits[:25]) or "No matches."


@mcp.tool()
@_guard
def list_courses() -> str:
    try: 
        events: list[Event] = _load_events()
    except Exception as ex:
        return f"Could not load Canvas feed: {ex}"
    seen: dict[str, str] = {}
    for e in events:
        seen.setdefault(e["course"], e["course_id"])
    lines: list[str] = []
    for name in sorted(seen):
        folder: Path | None = _course_folder(name)
        lines.append(f"{name}  (course id {seen[name] or "?"})  folder: {folder.name if folder else "none"}")
    return "\n".join(lines)

def _set_done(ref: str, course: str, done: bool) -> str:
    e, err = _pick(ref, course)
    if e is None:
        return err or "Not found."
    status: Status = _load_status()
    rec: StatusRecord = status.setdefault(e["uid"], {})
    rec["done"] = done
    rec["updated"] = _now().isoformat()
    _save_status(status)
    return f"Marked {"DONE" if done else "OPEN"}: [{e["course"]}] {e["title"]} ({e["id"]})"


@mcp.tool()
@_guard
def mark_done(ref: str, course: str = "") -> str:
    res: str | None = _set_done(ref, course, True)
    return res if res else ""

@mcp.tool()
@_guard
def mark_open(ref: str, course: str = "") -> str:
    res: str | None = _set_done(ref, course, False)
    return res if res else ""

@mcp.tool()
@_guard
def add_note(ref: str, text: str, course: str = "") -> str:
    e, err = _pick(ref, course)
    if e is None: 
        return err or "Not found."
    status: Status = _load_status()
    rec: StatusRecord = status.setdefault(e["uid"], {})
    rec.setdefault("notes", []).append({"t": _now().isoformat(timespec="minutes"), "text": text})
    _save_status(status)
    return f"Note added to [{e["course"]}] {e["title"]} ({e["id"]})."


@mcp.tool()
@_guard
def get_notes(ref: str, course: str = "") -> str:
    e, err = _pick(ref, course)
    if e is None: 
        return err or "Not found."
    notes: list[Note] = _load_status().get(e["uid"], {}).get("notes", [])
    if not notes:
        return "No notes."
    return "\n".join(f"{n["t"]}: {n["text"]}" for n in notes)

@mcp.tool()
@_guard
def study_plan(ref: str, course: str = "") -> str:
    e, err = _pick(ref, course)
    if e is None: 
        return err or "Not found."
    try:
        events, status = _load_events(), _load_status()
    except Exception as ex: 
        return f"Could not load Canvas feed: {ex}"
    now: datetime = _now()
    left: timedelta = _due(e) - now
    days, hours = left.days, left.seconds // 3600
    state: str = "DONE" if _is_done(e, status) else ("past due" if left.total_seconds() < 0 else f"{days}d {hours}h left")

    out: list[str] = [_fmt(e, status, True), f"Status: {state}"] 

    notes: list[Note] = status.get(e["uid"], {}).get("notes", [])
    if notes:
        out.append("Notes:\n"+ "\n".join(f"  {n["t"]}: {n["text"]}" for n in notes))
    
    window: list[Event] = _filter(events, now, _due(e) + timedelta(days=3))
    competing: list[Event] = [x for x in window
        if x["uid"] != e["uid"] and x["kind"] == "assignment" and not _is_done(x, status)
    ]

    if competing:
        out.append("Other open work in that window:\n" + "\n".join(_fmt(x, status) for x in competing))
    
    folder: Path | None = _course_folder(e["course"])
    if folder:
        files: list[str] = [str(f.relative_to(folder)) for f in sorted(folder.rglob("*")) if f.is_file()]
        out.append(f"Local files in courses/{folder.name}:\n" + "\n".join(f"  {f}" for f in files)
            if files else f"Folder courses/{folder.name} exists but is empty."
        )
    else:
        out.append("No local course folder matched. Create courses/<course code>/ to add materials.")
        
    return "\n".join(out)
    


def _safe_path(course: str, filename: str = "") -> Path:
    root: Path = COURSES_DIR.resolve()
    p: Path = (COURSES_DIR / course / filename).resolve()
    if p != root and root not in p.parents:
        raise ValueError("Path escapes the courses directory.")
    return p


@mcp.tool()
@_guard
def list_course_files(course: str = "") -> str:
    try: 
        base: Path = _safe_path(course)
    except ValueError as ex:
        return str(ex)
    if not base.exists():
        return "No such course folder."
    if not course:
        return "\n".join(sorted(d.name for d in base.iterdir() if d.is_dir())) or "No course folders yet."
    return "\n".join(str(f.relative_to(base)) for f in sorted(base.rglob("*")) if f.is_file()) or "Empty."

@mcp.tool()
@_guard
def read_course_file(course: str, filename: str, max_chars: int = 20000) -> str:
    try:
        p: Path = _safe_path(course, filename)
    except ValueError as ex:
        return str(ex)
    if not p.is_file():
        return "File not found."
    ext: str = p.suffix.lower()
    try: 
        if ext == ".pdf":
            text = "\n".join((pg.extract_text() or "") for pg in PdfReader(p).pages)
        elif ext == ".docx":
            import docx
            text = "\n".join(par.text for par in docx.Document(str(p)).paragraphs)
        elif ext == ".pptx":
            text = "\n".join(
                f"--- Slide {i} ---\n" + "\n".join(
                    sh.text_frame.text for sh in s.shapes if sh.has_text_frame
                ) for i, s in enumerate(Presentation(str(p)).slides, 1)
            )
        elif ext in {".txt", ".md"}:
            text = p.read_text(encoding="utf-8", errors="replace")
        else:
            return f"Unsupported file type: {ext}"
    except Exception as ex:
        return f"Failed to read: {ex}"
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n\n[truncated, {len(text)} chars total]"
    return text or "(no extractable text)"

@mcp.tool()
@_guard
def get_archive_info() -> str:
    _load_events()
    archive: dict[str, Event] = _load_history()
    if not archive:
        return "Archive is Empty."
    ordered: list[Event] = sorted(archive.values(), key=lambda e: e["start"])
    per_course: Counter[str] = Counter(e["course"] for e in ordered)
    first: str = ordered[0]["start"].strftime("%b %d %Y")
    last: str = ordered[-1]["start"].strftime("%b %d %Y")
    lines: list[str] = [f"{len(ordered)} events archived, {first} -> {last}"]
    lines += [f"  {course}: {n}" for course, n in sorted(per_course.items())]
    return "\n".join(lines)

if __name__ == "__main__":
    mcp.run()