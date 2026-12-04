"""Schedule and present liNi alarms through the Windows Task Scheduler."""

import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import wave
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime, timezone
from math import sin, tau
from pathlib import Path
from struct import pack
from xml.etree import ElementTree as ET

from step_desklet.core.organizer import (
    ALARM_FOLLOW_UP, LATE_WINDOW, OrganizerStore, Reminder, capture_command, format_due, reminder_details,
)
from step_desklet.core.skills import REMINDER_SKILL_ID, authorize_skill_execution, discover_skills

_ID = re.compile(r"[a-f0-9]{32}")
_SID = re.compile(r"\bS-1-(?:\d+-)+\d+\b")


def _run_windows_tool(name: str, *args):
    folder = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    try:
        return subprocess.run(
            [str(folder / (name + ".exe")), *args], capture_output=True, encoding="oem", errors="replace",
            timeout=8, creationflags=subprocess.CREATE_NO_WINDOW, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError("Windows Task Scheduler could not respond. Try again.") from error


def _task_name(reminder_id: str) -> str:
    if not _ID.fullmatch(reminder_id):
        raise ValueError("Unknown reminder.")
    return "liNi-Reminder-" + reminder_id


def _task_xml(item: Reminder, sid: str, executable: Path, arguments: list[str]) -> bytes:
    root = ET.Element("Task", version="1.2", xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task")

    def write(parent, values):
        for name, value in values.items():
            ET.SubElement(parent, name).text = value

    trigger = ET.SubElement(ET.SubElement(root, "Triggers"), "TimeTrigger")
    write(trigger, {
        "StartBoundary": datetime.fromtimestamp(item.due, timezone.utc).isoformat(timespec="seconds"),
        "EndBoundary": datetime.fromtimestamp(item.due + LATE_WINDOW, timezone.utc).isoformat(timespec="seconds"),
    })
    principal = ET.SubElement(ET.SubElement(root, "Principals"), "Principal", id="User")
    write(principal, {"UserId": sid, "LogonType": "InteractiveToken", "RunLevel": "LeastPrivilege"})
    write(ET.SubElement(root, "Settings"), {
        "MultipleInstancesPolicy": "IgnoreNew",
        "DisallowStartIfOnBatteries": "false",
        "StopIfGoingOnBatteries": "false",
        "StartWhenAvailable": "true",
        "ExecutionTimeLimit": "PT15M",
        "DeleteExpiredTaskAfter": "PT0S",
    })
    action = ET.SubElement(ET.SubElement(root, "Actions", Context="User"), "Exec")
    write(action, {"Command": str(executable), "Arguments": subprocess.list2cmdline(arguments)})
    return ET.tostring(root, encoding="utf-16", xml_declaration=True)


def register_reminder(item: Reminder) -> None:
    name = _task_name(item.id)
    executable = Path(sys.executable)
    arguments = ["--show-reminder", item.id]
    if not getattr(sys, "frozen", False):
        executable = executable.with_name("pythonw.exe")
        if not executable.is_file():
            raise RuntimeError("liNi's windowed Python launcher is missing. Reinstall liNi to schedule alerts.")
        arguments.insert(0, str(Path(__file__).resolve().parents[2] / "zylo_win11.py"))
    identity = _run_windows_tool("whoami", "/user", "/fo", "csv", "/nh")
    sid = _SID.search(identity.stdout) if identity.returncode == 0 else None
    if sid is None:
        raise RuntimeError("liNi could not identify the signed-in Windows user.")
    with tempfile.TemporaryDirectory(prefix="lini-reminder-") as staging:
        xml = Path(staging) / "reminder.xml"
        xml.write_bytes(_task_xml(item, sid[0], executable, arguments))
        result = _run_windows_tool("schtasks", "/Create", "/TN", name, "/XML", str(xml))
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"Windows Task Scheduler could not create the {item.kind.lower()}. {detail}".strip())


def cancel_reminder(reminder_id: str) -> bool:
    task = _task_name(reminder_id)
    if not OrganizerStore().cancel(reminder_id):
        return False
    # Removing the local record prevents delivery even if Windows has already removed the task.
    try:
        _run_windows_tool("schtasks", "/Delete", "/TN", task, "/F")
    except RuntimeError:
        pass
    return True


def run_organizer_command(prompt: str, *, alarm_context: bool = False) -> str:
    command = capture_command(prompt)
    if command is None:
        raise ValueError("Unknown notes or reminder command.")
    kind, detail = command
    if kind == ALARM_FOLLOW_UP:
        if not alarm_context:
            return "To create an alarm, say 'Set an alarm at 19:55', or open RAT → Alarms."
        kind = "alarm"
    if kind == "help":
        return (
            "Try ‘Set a timer for 10 minutes’, ‘Set an alarm at 7 AM’, or ‘Remind me tomorrow at 7 AM to revise’. "
            "Open RAT in Chats to see your upcoming alerts. Hover over an alert to delete it."
        )
    store = OrganizerStore()
    if kind == "note":
        if not detail:
            raise ValueError("Type ‘Note:’ followed by what you want to save.")
        store.save_note(detail)
        return "Saved to Quick Notes. Open Notes in Chats to view it."
    if kind == "list":
        upcoming = store.reminders()
        if not upcoming:
            return "You have no pending reminders, alarms, or timers."
        lines = [f"• {item.kind}: {item.label} · {format_due(item.due)}" for item in upcoming[:12]]
        if len(upcoming) > len(lines):
            lines.append("Open RAT in Chats to see the full list.")
        return "\n".join(lines)

    skill = discover_skills().get(REMINDER_SKILL_ID)
    if skill is None:
        raise RuntimeError("The reminder skill is available on Windows.")
    allowed, message = authorize_skill_execution(skill)
    if not allowed:
        raise RuntimeError(message)
    kind = kind.capitalize()
    due, label = reminder_details(kind, detail)
    item = store.schedule(kind, label, due, register_reminder)
    return f"{kind} set for {format_due(item.due)}. Open RAT → {kind}s to see it."


def _write_alert_tone(path: Path, kind: str) -> None:
    notes = {
        "Alarm": (880, 0, 880, 0, 1047, 0, 0, 0),
        "Reminder": (659, 0, 880),
        "Timer": (784, 0, 988, 0, 1175),
    }[kind]
    rate = 22_050
    length = round(rate * 0.18)
    fade = round(rate * 0.012)
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        for hz in notes:
            if hz == 0:
                wav.writeframesraw(bytes(length * 2))
                continue
            samples = (
                round(15_000 * min(1, i / fade, (length - 1 - i) / fade) * sin(tau * hz * i / rate))
                for i in range(length)
            )
            wav.writeframesraw(pack(f"<{length}h", *samples))


@contextmanager
def _alert_sound(kind: str):
    import winsound

    def stop():
        with suppress(RuntimeError):
            winsound.PlaySound(None, 0)

    flags = winsound.SND_ASYNC | winsound.SND_NODEFAULT
    if kind == "Alarm":
        flags |= winsound.SND_LOOP
    with ExitStack() as cleanup:
        try:
            directory = cleanup.enter_context(tempfile.TemporaryDirectory(prefix="lini-alert-", ignore_cleanup_errors=True))
            tone = Path(directory) / "alert.wav"
            _write_alert_tone(tone, kind)
            winsound.PlaySound(str(tone), winsound.SND_FILENAME | flags)
        except (OSError, RuntimeError):
            with suppress(RuntimeError):
                winsound.PlaySound("SystemExclamation", winsound.SND_ALIAS | flags)
        cleanup.callback(stop)
        yield


def show_reminder(reminder_id: str) -> int:
    """Task Scheduler entry point, independent of the main app's tray process."""
    if not _ID.fullmatch(reminder_id):
        return 1
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication, QLabel

    from step_desklet.win11.branding import set_zylo_app_user_model_id, zylo_app_icon
    from step_desklet.win11.organizer_pickers import CompactDialog, primary_button

    try:
        item = OrganizerStore().claim_due(reminder_id)
    except (OSError, sqlite3.Error):
        return 1
    if item is None:
        return 0

    set_zylo_app_user_model_id()
    app = QApplication([sys.argv[0]])
    app.setApplicationName("liNi")
    app.setWindowIcon(zylo_app_icon())
    dialog = CompactDialog(f"liNi {item.kind}", width=320, stay_on_top=True)
    label = QLabel(item.label)
    label.setObjectName("AlertTitle")
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    dialog.content.addWidget(label)
    due = QLabel(format_due(item.due))
    due.setProperty("muted", True)
    dialog.content.addWidget(due)
    dismiss = primary_button("Dismiss")
    dismiss.setDefault(True)
    dismiss.clicked.connect(dialog.accept)
    dialog.content.addWidget(dismiss, alignment=Qt.AlignmentFlag.AlignRight)

    with _alert_sound(item.kind):
        dialog.exec()
    return 0
