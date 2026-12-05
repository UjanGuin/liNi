"""Local notes and one-time reminders shared by liNi's windows and workers."""

import math
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time as clock_time, timedelta
from pathlib import Path
from uuid import uuid4

from step_desklet.core.config import get_config_dir

ORGANIZER_PROVIDER = "local-organizer"
ALARM_FOLLOW_UP = "alarm-follow-up"
REMINDER_KINDS = ("Reminder", "Alarm", "Timer")
MAX_DELAY = 365 * 24 * 60 * 60
LATE_WINDOW = 24 * 60 * 60

_NOTE = re.compile(r"(?:/note\b|note\s*:|(?:take|save|add)\s+(?:a\s+)?note\b)\s*:?\s*(.*)", re.I | re.S)
_TIMER_ACTION = r"(?:set|start|create|make)\s+(?:(?:a|the)\s+)?"
_REMINDER = re.compile(
    r"(?:(?P<reminder>/remind\b|remind\s+me\b|(?:set|add|create)\s+(?:a\s+)?reminder\b)"
    r"|(?P<alarm>/alarm\b|(?:set|add|create|make)\s+(?:(?:an?|the)\s+)?alar(?:a)?m\b)"
    rf"|(?P<timer>/timer\b|{_TIMER_ACTION}timer\b))\s*:?[ \t]*(?P<detail>.*)",
    re.I | re.S,
)
_COMMAND_PREFIX = re.compile(r"^(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?", re.I)
_ALARM_REPEAT = re.compile(
    r"(?:set|schedule)\s+(?:(?:it\s+)?again|another(?:\s+one)?)\s+"
    r"(?P<detail>(?:(?:on|at|for)\s+)?"
    r"(?=today\b|tomorrow\b|\d{4}-\d{2}-\d{2}\b|\d{1,2}(?:(?::|\s+)\d{2}\b|\s*(?:am|pm)\b)).+)",
    re.I,
)
_LIST = re.compile(r"(?:show|list)\s+(?:my\s+)?(?:reminders|alarms|timers)[.!]?", re.I)
_HELP = re.compile(r"(?:run|use)\s+(?:skill\s+)?reminder[.!]?", re.I)
_LABEL = re.compile(r"\s+(?:to|called|named)\s+", re.I)
_LEADING_LABEL = re.compile(r"to\s+(.+?)\s+(in\s+\d.*|(?:at|today|tomorrow)\s+\d.*|tomorrow\s+at\s+\d.*)", re.I)
_DURATION_PART = re.compile(
    r"(\d{1,6})(?:\s+|-)?(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b", re.I,
)
_DURATION_JOIN = re.compile(r"(?:\s|,)*(?:\band\b\s*)?", re.I)
_TIMER_WITH_DURATION = re.compile(
    rf"{_TIMER_ACTION}(?P<duration>{_DURATION_PART.pattern}(?:{_DURATION_JOIN.pattern}{_DURATION_PART.pattern})*)"
    rf"\s+timer\b(?P<suffix>(?:{_LABEL.pattern}.*|[.!?])?)", re.I | re.S,
)
_CLOCK_DAY = r"today|tomorrow|\d{4}-\d{2}-\d{2}"
_CLOCK = re.compile(
    rf"(?:(?:on\s+)?(?P<day>{_CLOCK_DAY})\s+)?(?:(?:at|on)\s+)?"
    r"(?P<hour>\d{1,2})(?:(?::|\s+)(?P<minute>\d{2}))?(?:\s*(?P<meridian>am|pm))?"
    rf"(?:\s+(?:on\s+)?(?P<day_after>{_CLOCK_DAY}))?", re.I,
)


@dataclass(frozen=True)
class Reminder:
    id: str
    kind: str
    label: str
    due: int


def format_due(due: int) -> str:
    return datetime.fromtimestamp(due).strftime("%a, %d %b %Y at %H:%M:%S")


def capture_command(prompt: str):
    """Recognize local commands and alarm follow-ups."""
    text = _COMMAND_PREFIX.sub("", prompt.strip(), count=1)
    if match := _NOTE.fullmatch(text):
        return "note", match[1].strip()
    if match := _REMINDER.fullmatch(text):
        kind = next(kind for kind in ("reminder", "alarm", "timer") if match[kind])
        return kind, match["detail"].strip()
    if match := _TIMER_WITH_DURATION.fullmatch(text):
        return "timer", match["duration"] + match["suffix"]
    if match := _ALARM_REPEAT.fullmatch(text):
        return ALARM_FOLLOW_UP, match["detail"]
    if _LIST.fullmatch(text):
        return "list", ""
    if _HELP.fullmatch(text):
        return "help", ""
    return None


def duration_seconds(text: str) -> int:
    position = 0
    seconds = 0
    scales = {"h": 3600, "m": 60, "s": 1}
    for part in _DURATION_PART.finditer(text):
        if not _DURATION_JOIN.fullmatch(text[position:part.start()]):
            break
        seconds += int(part[1]) * scales[part[2][0].lower()]
        position = part.end()
    if text[position:].strip() or not 0 < seconds <= MAX_DELAY:
        raise ValueError("Enter a duration such as 10 minutes or 1 hour 30 minutes.")
    return seconds


def reminder_details(kind: str, text: str, *, now: float | None = None) -> tuple[int, str]:
    now = time.time() if now is None else now
    timing, *label = _LABEL.split(text, maxsplit=1)
    if kind == "Reminder" and (leading := _LEADING_LABEL.fullmatch(text)):
        timing, label = leading[2], [leading[1]]
    timing = timing.strip().rstrip(".!?")
    relative = re.match(r"(in|for)\s+", timing, re.I)
    if kind == "Timer" or (relative and relative[1].lower() == "in"):
        seconds = duration_seconds(timing[relative.end():] if relative else timing)
        return math.ceil(now + seconds), (label[0].strip() if label else "") or kind

    timing = re.sub(r"^for\s+", "", timing, count=1, flags=re.I)
    match = _CLOCK.fullmatch(timing)
    if not match or not (match["minute"] or match["meridian"]) or (match["day"] and match["day_after"]):
        raise ValueError("Enter a time such as 7 AM, 18:30, or tomorrow at 7 AM.")
    day_text = (match["day"] or match["day_after"] or "").lower()
    hour, minute = int(match["hour"]), int(match["minute"] or 0)
    meridian = match["meridian"]
    if meridian:
        if not 1 <= hour <= 12:
            raise ValueError("Use an hour between 1 and 12 with AM or PM.")
        hour = hour % 12 + (12 if meridian.lower() == "pm" else 0)
    today = datetime.fromtimestamp(now).date()
    day = today + timedelta(days=day_text == "tomorrow") if day_text in ("", "today", "tomorrow") else date.fromisoformat(day_text)
    local = datetime.combine(day, clock_time(hour, minute))
    if not day_text and local.timestamp() <= now:
        local += timedelta(days=1)
    due = int(local.timestamp())
    if datetime.fromtimestamp(due) != local:
        raise ValueError("That time is skipped by the local clock change. Choose another time.")
    if not now < due <= now + MAX_DELAY:
        raise ValueError("Choose a future time within one year.")
    return due, (label[0].strip() if label else "") or kind


class OrganizerStore:
    def __init__(self, path: Path | None = None):
        self.path = path or get_config_dir() / "organizer.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS notes (
                    id TEXT PRIMARY KEY, text TEXT NOT NULL, updated REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reminders (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, label TEXT NOT NULL, due INTEGER NOT NULL
                );
            """)

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.path, timeout=12)) as db, db:
            yield db

    def notes(self, *, with_dates=False):
        with self._db() as db:
            rows = db.execute("SELECT id, text, updated FROM notes ORDER BY updated DESC, id").fetchall()
            return rows if with_dates else [(note_id, text) for note_id, text, _ in rows]

    def save_note(self, text: str, note_id: str | None = None) -> str:
        text = text.strip()
        if not text or len(text) > 65_536:
            raise ValueError("Enter a note between 1 and 65,536 characters.")
        with self._db() as db:
            if note_id is None:
                note_id = uuid4().hex
                db.execute("INSERT INTO notes VALUES (?, ?, ?)", (note_id, text, time.time()))
            elif not db.execute("UPDATE notes SET text=?, updated=? WHERE id=?", (text, time.time(), note_id)).rowcount:
                raise ValueError("That note was deleted. Save the text as a new note.")
        return note_id

    def delete_note(self, note_id: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM notes WHERE id=?", (note_id,))

    def reminders(self) -> list[Reminder]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM reminders WHERE due>=? ORDER BY due, id", (time.time() - LATE_WINDOW,))
            return [Reminder(*row) for row in rows]

    def schedule(self, kind: str, label: str, due: int, register) -> Reminder:
        now = time.time()
        if kind not in REMINDER_KINDS or not now < due <= math.ceil(now + MAX_DELAY):
            raise ValueError("Choose a future time within one year.")
        label = label.strip() or kind
        if len(label) > 240:
            raise ValueError("Use a reminder label of 240 characters or fewer.")
        item = Reminder(uuid4().hex, kind, label, due)
        with self._db() as db:
            db.execute("DELETE FROM reminders WHERE due < ?", (now - LATE_WINDOW,))
            db.execute("INSERT INTO reminders VALUES (?, ?, ?, ?)", (item.id, item.kind, item.label, item.due))
            register(item)
        return item

    def cancel(self, reminder_id: str) -> bool:
        with self._db() as db:
            return bool(db.execute("DELETE FROM reminders WHERE id=?", (reminder_id,)).rowcount)

    def claim_due(self, reminder_id: str, *, now: float | None = None) -> Reminder | None:
        now = time.time() if now is None else now
        with self._db() as db:
            row = db.execute(
                "DELETE FROM reminders WHERE id=? AND due<=? AND due>=? RETURNING id, kind, label, due",
                (reminder_id, now, now - LATE_WINDOW),
            ).fetchone()
            return Reminder(*row) if row else None
