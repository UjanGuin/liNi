"""Local command, storage, and native scheduler boundaries for Notes & Reminders."""

import io
import json
import time
import unittest
import wave
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree as ET

from step_desklet.core.chats import ACTIVE_CHAT, ChatStore
from step_desklet.core.organizer import (
    ALARM_FOLLOW_UP, ORGANIZER_PROVIDER, OrganizerStore, Reminder, capture_command, reminder_details,
)


class OrganizerTests(unittest.TestCase):
    def test_common_local_commands_and_times(self):
        now = datetime(2026, 12, 2, 18).timestamp()
        self.assertEqual(capture_command("Note: বাংলা\nsecond line"), ("note", "বাংলা\nsecond line"))
        self.assertIsNone(capture_command("How do I set an alarm?"))
        self.assertIsNone(capture_command("How do I set a 10s timer?"))
        self.assertIsNone(capture_command("set it again to blue"))
        self.assertIsNone(capture_command("set another 5 minutes"))
        self.assertEqual(capture_command("set again on 19 55"), (ALARM_FOLLOW_UP, "on 19 55"))
        for command, expected_kind, delay, label in (
            ("Start a timer for 1h 15m and 5s", "timer", 4505, "Timer"),
            ("set a 10s timer", "timer", 10, "Timer"),
            ("make a 10s timer", "timer", 10, "Timer"),
            ("Could you make a 10-second timer named Tea?", "timer", 10, "Tea?"),
            ("Make a timer for 10 seconds", "timer", 10, "Timer"),
            ("Remind me in 12 minutes to check the oven", "reminder", 720, "check the oven"),
            ("Remind me to revise in 20 minutes", "reminder", 1200, "revise"),
            ("Set an alarm at 7 AM", "alarm", 46800, "Alarm"),
            ("set a alarm on today 19:31", "alarm", 5460, "Alarm"),
            ("set an alarm on today 19 55", "alarm", 6900, "Alarm"),
            ("Set an alaram at 19:31 today called Study", "alarm", 5460, "Study"),
            ("Remind me tomorrow at 7 AM to revise", "reminder", 46800, "revise"),
        ):
            with self.subTest(command=command):
                kind, detail = capture_command(command)
                self.assertEqual(kind, expected_kind)
                self.assertEqual(reminder_details(kind.capitalize(), detail, now=now), (now + delay, label))
        for kind, detail in (("Timer", "for 0s"), ("Timer", "1m or 3m"), ("Alarm", "today at 7 AM"), ("Alarm", "at 7")):
            with self.subTest(detail=detail), self.assertRaises(ValueError):
                reminder_details(kind, detail, now=now)

    def test_note_persists_without_entering_provider_history(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            text = "Private thought"
            note_id = OrganizerStore(path / "organizer.db").save_note(text)
            notes = OrganizerStore(path / "organizer.db")
            self.assertEqual(notes.notes(), [(note_id, text)])
            chats = ChatStore(path / "chats.db", legacy=path / "legacy.json", boot="100")
            chat, message = chats.begin("Note: " + text, ORGANIZER_PROVIDER, "chat")
            chats.finish(chat, message, "Note saved.", "Note saved.", ORGANIZER_PROVIDER)
            self.assertEqual(chats.title(chat), "Notes & Reminders")
            self.assertEqual(chats.history(chat, 8), [])
            self.assertEqual(len(chats.messages(chat)), 2)
            notes.delete_note(note_id)
            self.assertEqual(notes.notes(), [])

    def test_failed_registration_rolls_back_and_alert_can_only_ring_once(self):
        with TemporaryDirectory() as folder:
            store = OrganizerStore(Path(folder) / "organizer.db")
            due = int(time.time()) + 120

            def reject(_item):
                raise RuntimeError("Windows scheduling failed")

            with self.assertRaisesRegex(RuntimeError, "scheduling failed"):
                store.schedule("Timer", "Tea", due, reject)
            self.assertEqual(store.reminders(), [])
            registrations = []
            item = store.schedule("Timer", "Tea", due, registrations.append)
            self.assertEqual(registrations, [item])
            self.assertIsNone(store.claim_due(item.id, now=due - 1))
            self.assertEqual(store.claim_due(item.id, now=due), item)
            self.assertIsNone(store.claim_due(item.id, now=due + 1))
            cancelled = store.schedule("Alarm", "Practice", due, registrations.append)
            self.assertTrue(store.cancel(cancelled.id))
            self.assertIsNone(store.claim_due(cancelled.id, now=due + 1))

    def test_alerts_play_app_tones_and_stop_when_dismissed(self):
        from step_desklet.win11.reminders import _alert_sound

        for kind in ("Alarm", "Reminder", "Timer"):
            with self.subTest(kind=kind):
                calls = []

                def play(name, flags):
                    calls.append((name, flags))
                    if name is not None:
                        with wave.open(name, "rb") as wav:
                            self.assertEqual(wav.getsampwidth(), 2)
                            self.assertGreater(wav.getnframes(), 4000)
                            self.assertNotEqual(set(wav.readframes(512)), {0})

                windows_sound = SimpleNamespace(
                    SND_ASYNC=1, SND_NODEFAULT=2, SND_LOOP=8, SND_FILENAME=16, SND_ALIAS=32, PlaySound=play,
                )
                with patch.dict("sys.modules", {"winsound": windows_sound}), _alert_sound(kind):
                    [(name, flags)] = calls
                    self.assertTrue(Path(name).is_file())
                    self.assertTrue(flags & windows_sound.SND_FILENAME)
                    self.assertTrue(flags & windows_sound.SND_ASYNC)
                    self.assertEqual(bool(flags & windows_sound.SND_LOOP), kind == "Alarm")
                self.assertEqual(calls[-1], (None, 0))
                self.assertFalse(Path(name).exists())

    def test_task_definition_stores_only_the_id_and_runs_for_the_current_user(self):
        from step_desklet.win11.reminders import _task_xml, register_reminder

        item = Reminder("a" * 32, "Alarm", "Private & <local> label", int(time.time()) + 120)
        root = ET.fromstring(_task_xml(item, "S-1-5-21-1", Path("C:/Program Files/pythonw.exe"), [
            "C:/Program Files/liNi/zylo_win11.py", "--show-reminder", item.id,
        ]))
        self.assertEqual(root.findtext(".//{*}LogonType"), "InteractiveToken")
        self.assertEqual(root.findtext(".//{*}RunLevel"), "LeastPrivilege")
        self.assertEqual(root.findtext(".//{*}DisallowStartIfOnBatteries"), "false")
        start = datetime.fromisoformat(root.findtext(".//{*}StartBoundary"))
        end = datetime.fromisoformat(root.findtext(".//{*}EndBoundary"))
        self.assertEqual(start.timestamp(), item.due)
        self.assertEqual(end - start, timedelta(days=1))
        self.assertTrue(root.findtext(".//{*}Arguments").startswith('"C:/Program Files/liNi/zylo_win11.py" '))
        self.assertNotIn(item.label, ET.tostring(root, encoding="unicode"))

        def run(program, *args):
            if program == "whoami":
                return SimpleNamespace(returncode=0, stdout='"desktop\\me","S-1-5-21-1"')
            self.assertEqual(args[:4], ("/Create", "/TN", "liNi-Reminder-" + item.id, "/XML"))
            scheduled = ET.parse(args[4]).getroot()
            self.assertTrue(scheduled.findtext(".//{*}Arguments").endswith("--show-reminder " + item.id))
            self.assertEqual(Path(scheduled.findtext(".//{*}Command")).name, "pythonw.exe")
            return SimpleNamespace(returncode=0)

        with TemporaryDirectory() as folder:
            executable = Path(folder) / "python.exe"
            with (
                patch("step_desklet.win11.reminders.sys.executable", str(executable)),
                patch("step_desklet.win11.reminders._run_windows_tool", side_effect=run) as native,
            ):
                with self.assertRaisesRegex(RuntimeError, "windowed Python launcher is missing"):
                    register_reminder(item)
                native.assert_not_called()
                executable.with_name("pythonw.exe").touch()
                register_reminder(item)
                self.assertEqual(native.call_count, 2)

    def test_request_worker_saves_notes_without_configuring_an_ai_provider(self):
        from step_desklet.win11.request_process import run_request_worker

        with TemporaryDirectory() as folder:
            root = Path(folder)
            payload = json.dumps({"operation": "organizer", "prompt": "Note: Keep this local"}) + "\n"
            output = io.StringIO()
            with (
                patch("sys.stdin", SimpleNamespace(buffer=io.BytesIO(payload.encode()))),
                patch("step_desklet.core.organizer.get_config_dir", return_value=root),
                patch("step_desklet.core.config.read_env_keys", side_effect=AssertionError("provider configured")),
                redirect_stdout(output),
            ):
                self.assertEqual(run_request_worker(), 0)
            messages = dict(json.loads(line) for line in output.getvalue().splitlines())
            self.assertIn("Saved to Quick Notes", messages["response"])
            self.assertEqual(OrganizerStore(root / "organizer.sqlite3").notes()[0][1], "Keep this local")

    def test_alarm_context_follows_user_requests_in_the_same_chat_only(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            store = ChatStore(root / "chat.db", legacy=root / "legacy.json", boot="100")
            chat, message = store.begin("set a alarm on today 19:31", "groq", "chat")
            store.finish(chat, message, "Both alarms have been set", "", "groq")
            store.begin("set again on 19 55", ORGANIZER_PROVIDER, "chat", chat_id=chat)
            self.assertTrue(store.has_alarm_context(ACTIVE_CHAT))
            self.assertTrue(store.has_alarm_context(chat))
            self.assertFalse(store.has_alarm_context(None))
            store.begin("Set a timer for 5 minutes", ORGANIZER_PROVIDER, "chat", chat_id=chat)
            self.assertFalse(store.has_alarm_context(chat))

    def test_chat_alerts_appear_in_rat_and_use_a_local_worker(self):
        from step_desklet.win11.request_process import run_request_worker

        now = datetime(2026, 12, 2, 18).timestamp()
        with (
            TemporaryDirectory() as folder,
            patch("step_desklet.core.organizer.get_config_dir", return_value=Path(folder)),
            patch("step_desklet.core.organizer.time.time", return_value=now),
            patch("step_desklet.win11.reminders.discover_skills", return_value={"reminder": object()}),
            patch("step_desklet.win11.reminders.authorize_skill_execution", return_value=(True, "")),
            patch("step_desklet.win11.reminders.register_reminder") as register,
            patch("step_desklet.core.config.read_env_keys", side_effect=AssertionError("provider configured")),
        ):
            for prompt, context, count in (
                ("set again on 19 55", False, 0),
                ("set a alarm on today 19:31", False, 1),
                ("set again on 19 55", True, 2),
                ("make a 10s timer", False, 3),
            ):
                with self.subTest(prompt=prompt, context=context):
                    payload = json.dumps({"operation": "organizer", "prompt": prompt, "alarm_context": context}) + "\n"
                    output = io.StringIO()
                    with patch("sys.stdin", SimpleNamespace(buffer=io.BytesIO(payload.encode()))), redirect_stdout(output):
                        self.assertEqual(run_request_worker(), 0)
                    messages = dict(json.loads(line) for line in output.getvalue().splitlines())
                    self.assertIn("RAT", messages["response"])
                    self.assertEqual(register.call_count, count)
            alerts = OrganizerStore().reminders()
            self.assertEqual([(alert.kind, alert.label, alert.due) for alert in alerts], [
                ("Timer", "Timer", now + 10), ("Alarm", "Alarm", now + 5460), ("Alarm", "Alarm", now + 6900),
            ])
