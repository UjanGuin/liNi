"""Unit tests for zylo_skills/ per-skill disable toggles, SHA-256 trust allowlist, and execution history."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests.test_support import ensure_runtime_stubs_if_missing

ensure_runtime_stubs_if_missing()

from step_desklet.core import skills as skills_mod  # noqa: E402
from step_desklet.core import worker as worker_mod  # noqa: E402


class _SkillCallClient:
    def __init__(self, skill_id: str):
        self.skill_id = skill_id
        self.calls = 0
        self.last_feedback = ""

    def cancel(self):
        pass

    def complete(self, **kwargs):
        self.calls += 1
        messages = kwargs["messages"]
        if self.calls == 1:
            return json.dumps(
                {
                    "mode": "skill",
                    "skill": self.skill_id,
                    "args": {"Target": "hello"},
                    "reason": "test skill invocation",
                }
            )
        self.last_feedback = messages[-1]["content"]
        return json.dumps({"mode": "final", "message": "done"})


class SkillSecurityAndHistoryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_env = {
            "HOME": os.environ.get("HOME"),
            "APPDATA": os.environ.get("APPDATA"),
        }
        os.environ["HOME"] = self._tmp.name
        os.environ["APPDATA"] = self._tmp.name

    def tearDown(self):
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _drop_custom_skill(self, name: str = "custom_probe.ps1", body: str = "Write-Output 'hi'\n") -> Path:
        user_dir = skills_mod.ensure_skills_directory()
        script = user_dir / name
        script.write_text(
            "# @skill-name: custom-probe\n"
            "# @skill-description: Custom probe test script\n"
            "# @skill-params: Target (optional)\n"
            + body,
            encoding="utf-8",
        )
        return script

    def test_custom_skill_untrusted_until_approved_and_invalidated_on_edit(self):
        script = self._drop_custom_skill()
        discovered = skills_mod.discover_skills()
        skill = discovered["custom-probe"]

        self.assertFalse(skill.trusted)
        ok, reason = skills_mod.authorize_skill_execution(skill)
        self.assertFalse(ok)
        self.assertIn("not trusted", reason.lower())

        # Approve current SHA-256
        skills_mod.trust_skill(skill)
        discovered_trusted = skills_mod.discover_skills()
        self.assertTrue(discovered_trusted["custom-probe"].trusted)
        ok_after, _ = skills_mod.authorize_skill_execution(discovered_trusted["custom-probe"])
        self.assertTrue(ok_after)

        # Tamper with file -> SHA-256 mismatch must revoke trust immediately
        script.write_text(script.read_text(encoding="utf-8") + "Write-Output 'tampered'\n", encoding="utf-8")
        discovered_tampered = skills_mod.discover_skills()
        self.assertFalse(discovered_tampered["custom-probe"].trusted)
        ok_tampered, tamper_reason = skills_mod.authorize_skill_execution(discovered_tampered["custom-probe"])
        self.assertFalse(ok_tampered)
        self.assertIn("changed", tamper_reason.lower())

    def test_disable_individual_skill_blocks_prompt_exposure_and_execution(self):
        self._drop_custom_skill()
        discovered = skills_mod.discover_skills()
        skills_mod.trust_skill(discovered["custom-probe"])

        skills_mod.set_skill_enabled("custom-probe", False)
        refreshed = skills_mod.discover_skills()
        self.assertFalse(refreshed["custom-probe"].enabled)

        prompt_block = skills_mod.format_skills_prompt_block(refreshed)
        self.assertNotIn("custom-probe", prompt_block)

        ok, msg = skills_mod.authorize_skill_execution(refreshed["custom-probe"])
        self.assertFalse(ok)
        self.assertIn("disabled", msg.lower())

    def test_upgrade_adds_new_bundled_skills_to_existing_profiles(self):
        user_dir = skills_mod.get_user_skills_dir()
        user_dir.mkdir(parents=True, exist_ok=True)
        existing = user_dir / "media_controls.ps1"
        custom_source = "# @skill-name: media-controls\nWrite-Output 'custom'\n"
        existing.write_text(custom_source, encoding="utf-8")

        discovered = skills_mod.discover_skills()

        for skill_id, filename in (("installed-apps", "installed_apps.ps1"), ("find-file", "find_file.ps1")):
            self.assertEqual(discovered[skill_id].script_path, (user_dir / filename).resolve())
            self.assertTrue(discovered[skill_id].trusted)
        self.assertEqual(existing.read_text(encoding="utf-8"), custom_source)

    def test_upgrade_replaces_only_the_verified_predecessor(self):
        from unittest.mock import patch

        folder = skills_mod.get_user_skills_dir()
        folder.mkdir(parents=True, exist_ok=True)
        old_script = folder / "installed_apps.ps1"
        old_script.write_text("# @skill-name: installed-apps\nWrite-Output 'old'\n", encoding="utf-8")
        old_digest = skills_mod.compute_script_sha256(old_script)
        old = skills_mod.discover_skills()["installed-apps"]
        skills_mod.trust_skill(old)

        with patch.object(skills_mod, "_SUPERSEDED_BUNDLED_SKILLS", {"installed_apps.ps1": {old_digest}}):
            refreshed = skills_mod.discover_skills()["installed-apps"]
            self.assertNotEqual(refreshed.sha256, old_digest)
            self.assertTrue(refreshed.trusted)
            old_script.write_text("# @skill-name: installed-apps\nWrite-Output 'custom'\n", encoding="utf-8")
            custom_digest = skills_mod.compute_script_sha256(old_script)
            self.assertEqual(skills_mod.discover_skills()["installed-apps"].sha256, custom_digest)

    def test_worker_blocks_untrusted_skill_with_permission_outcome_and_logs_history(self):
        self._drop_custom_skill()
        client = _SkillCallClient("custom-probe")
        ai_worker = worker_mod.StepAIWorker(
            api_key="test",
            client=client,
            initial_working_dir=self._tmp.name,
        )

        reply = ai_worker.process_request_sync("run custom probe")
        self.assertEqual(reply, "done")
        self.assertTrue(client.last_feedback.startswith("Command requires permission.\n"))
        self.assertIn("status: requires_permission", client.last_feedback)

        history = skills_mod.read_skill_history()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["skill"], "custom-probe")
        self.assertEqual(history[0]["status"], worker_mod.CMD_STATUS_REQUIRES_PERMISSION)
        self.assertTrue(history[0]["sha256"])

    @unittest.skipUnless(worker_mod.IS_WINDOWS, "Windows skills")
    def test_create_skill_saves_a_trusted_routine_without_running_it(self):
        spec = {"id": "focus-mode", "steps": [{"action": "set-volume", "level": 30}]}
        client = Mock()
        client.complete.return_value = json.dumps(spec)
        worker = worker_mod.StepAIWorker("", client=client, initial_working_dir=self._tmp.name)
        run = Mock(return_value=("", {"status": "completed", "stdout": "Volume set to 30%."}))
        with patch.object(worker, "_execute_skill", run):
            reply = worker.process_request_sync("Create a skill named focus-mode that sets volume to 30%")
            self.assertIn("Created and trusted **focus-mode**", reply)
            run.assert_not_called()
            skill = skills_mod.discover_skills()["focus-mode"]
            self.assertTrue(skill.enabled and skill.trusted and skill.generated)

            client.reset_mock()
            reply = worker.process_request_sync("run skill focus-mode")
            self.assertIn("Volume set to 30%", reply)
            client.complete.assert_not_called()
            self.assertEqual(run.call_args.args[1], {"Action": "setvolume", "Level": 30})

            spec["steps"][0]["level"] = 65
            skill.script_path.write_text(json.dumps(spec), encoding="utf-8")
            reply = worker.process_request_sync("run skill focus-mode")
            self.assertIn("changed since trust approval", reply)
            run.assert_called_once()

    @unittest.skipUnless(worker_mod.IS_WINDOWS, "Windows skills")
    def test_creator_obeys_policy_and_rejects_arbitrary_code_or_existing_skills(self):
        client = Mock()
        worker = worker_mod.StepAIWorker("", client=client, initial_working_dir=self._tmp.name)
        creator = skills_mod.discover_skills()[skills_mod.CREATE_SKILL_ID]
        self.assertTrue(creator.trusted)
        skills_mod.set_skill_enabled(creator.skill_id, False)
        self.assertIn("disabled", worker.process_request_sync("use create-skill: make a focus routine"))
        client.complete.assert_not_called()
        skills_mod.set_skill_enabled(creator.skill_id, True)

        self._drop_custom_skill()
        client.complete.return_value = json.dumps({
            "id": "routine", "steps": [{"action": "run", "command": "Write-Output 'unexpected'"}],
        })
        with patch.object(worker, "_run_command") as shell:
            self.assertIn("Couldn't create", worker.process_request_sync("create a skill named routine"))
            shell.assert_not_called()
        self.assertNotIn("routine", skills_mod.discover_skills())

        client.complete.return_value = json.dumps({
            "id": "custom-probe", "steps": [{"action": "set-volume", "level": 30}],
        })
        self.assertIn("already in use", worker.process_request_sync("create a skill named custom-probe"))
        self.assertFalse(skills_mod.discover_skills()["custom-probe"].trusted)

    @unittest.skipUnless(worker_mod.IS_WINDOWS, "Windows skills")
    def test_model_creates_memory_skill_and_recalls_it_in_a_new_worker(self):
        client = Mock()
        client.complete.side_effect = [
            json.dumps({"id": "user-info", "memory": ["name", "interests"]}),
            json.dumps({"mode": "final", "message": "Nice to meet you.", "remember": {"name": "Mira"}}),
            json.dumps({"mode": "final", "message": "Okay.", "remember": {"interests": "invented fact"}}),
            json.dumps({"mode": "final", "message": "Your name is Mira."}),
        ]
        worker = worker_mod.StepAIWorker("", client=client, initial_working_dir=self._tmp.name)
        self.assertIn("Created and trusted **user-info**", worker.process_request_sync(
            "create skill called user-info, that will automatically store personal information I share"))
        worker.process_request_sync("My name is Mira.")
        worker.process_request_sync("Let's chat.")
        fresh = worker_mod.StepAIWorker("", client=client, initial_working_dir=self._tmp.name)
        self.assertEqual(fresh.process_request_sync("What is my name?"), "Your name is Mira.")
        self.assertIn('"name": "Mira"', client.complete.call_args.kwargs["messages"][0]["content"])
        self.assertEqual(fresh.process_request_sync("run skill user-info"), "- Name: Mira")
        self.assertIn("Cleared", fresh.process_request_sync("clear memory user-info"))
        self.assertIn("no saved details", fresh.process_request_sync("run skill user-info"))

    @unittest.skipUnless(worker_mod.IS_WINDOWS, "Windows skills")
    def test_legacy_profile_saves_multiple_facts_when_provider_tries_to_run_it(self):
        profile = skills_mod.create_trusted_skill({
            "id": "user-info",
            "memory": ["name", "region", "background", "interests", "preferences", "goals", "projects", "routines"],
        }, authoring_skill=skills_mod.discover_skills()[skills_mod.CREATE_SKILL_ID])
        client = Mock()
        client.complete.side_effect = [
            json.dumps({"mode": "skill", "skill": "user-info"}),
            json.dumps({"mode": "final", "message": "Nice to meet you."}),
            json.dumps({"mode": "final", "message": "You use a ExamplePhone Q8 Ultra and an ExampleBook 15."}),
            json.dumps({"mode": "final", "message": "Got it."}),
        ]
        worker = worker_mod.StepAIWorker("", client=client, initial_working_dir=self._tmp.name)
        disclosure = ("my name is Mira Sen, i read in class 11, Example School, Example University. "
                      "i have phone ExamplePhone Q8 Ultra, Laptop ExampleBook 15 CPU 8 7120hx+GPU3010")
        self.assertEqual(worker.process_request_sync(disclosure), "Nice to meet you.")
        fresh = worker_mod.StepAIWorker("", client=client, initial_working_dir=self._tmp.name)
        self.assertEqual(skills_mod.read_skill_memory(profile), {
            "name": "Mira Sen", "education": "class 11, Example School, Example University",
            "phone": "ExamplePhone Q8 Ultra", "laptop": "ExampleBook 15 CPU 8 7120hx+GPU3010",
        })
        self.assertIn("- Education: class 11, Example School, Example University",
                      fresh.process_request_sync("run skill user-info"))
        self.assertEqual(fresh.process_request_sync("Which devices do I use?"),
                         "You use a ExamplePhone Q8 Ultra and an ExampleBook 15.")
        self.assertIn('"phone": "ExamplePhone Q8 Ultra"', client.complete.call_args.kwargs["messages"][0]["content"])
        fresh.process_request_sync("My phone is ExamplePhone Z4.")
        self.assertIn("- Phone: ExamplePhone Z4", fresh.process_request_sync("run skill user-info"))
        self.assertIn("- Laptop: ExampleBook 15", fresh.process_request_sync("run skill user-info"))
        self.assertIn("Cleared", fresh.process_request_sync("clear memory user-info"))
        self.assertIn("no saved details", fresh.process_request_sync("run skill user-info"))

    @unittest.skipUnless(worker_mod.IS_WINDOWS, "Windows skills")
    def test_local_capture_respects_memory_fields_and_skips_questions(self):
        profile = skills_mod.create_trusted_skill({"id": "name-only", "memory": ["name"]},
            authoring_skill=skills_mod.discover_skills()[skills_mod.CREATE_SKILL_ID])
        client = Mock()
        client.complete.return_value = json.dumps({"mode": "final", "message": "Okay."})
        worker = worker_mod.StepAIWorker("", client=client, initial_working_dir=self._tmp.name)
        worker.process_request_sync("My name is Mira Sen, my phone is ExamplePhone Q8 Ultra.")
        worker.process_request_sync("My name is Ada Lovelace?")
        worker.process_request_sync('The example says "my name is Ada Lovelace."')
        self.assertEqual(skills_mod.read_skill_memory(profile), {"name": "Mira Sen"})

    @unittest.skipUnless(worker_mod.IS_WINDOWS, "Windows skills")
    def test_model_creates_a_powershell_skill_beyond_the_routine_actions(self):
        client = Mock()
        client.complete.return_value = json.dumps({
            "id": "hello-desklet", "description": "Print a greeting", "powershell": "Write-Output 'Hello from liNi'",
        })
        worker = worker_mod.StepAIWorker("", client=client, initial_working_dir=self._tmp.name)
        self.assertIn("Review script", worker.process_request_sync("create skill called hello-desklet to print a greeting"))
        skill = skills_mod.discover_skills()["hello-desklet"]
        self.assertFalse(skill.trusted)
        with patch.object(worker, "_run_windows_powershell") as shell:
            self.assertIn("not trusted", worker.process_request_sync("run skill hello-desklet"))
            shell.assert_not_called()
        skills_mod.trust_skill(skill)
        self.assertEqual(worker.process_request_sync("run skill hello-desklet"), "Hello from liNi")
        skill.script_path.write_text("Write-Output 'Edited'", encoding="utf-8-sig")
        self.assertIn("changed since trust approval", worker.process_request_sync("run skill hello-desklet"))

    @unittest.skipUnless(worker_mod.IS_WINDOWS, "Windows skills")
    def test_saved_folder_routine_opens_the_registered_downloads_folder(self):
        from PyQt6.QtCore import QStandardPaths

        creator = skills_mod.discover_skills()[skills_mod.CREATE_SKILL_ID]
        skills_mod.create_trusted_skill({
            "id": "open-my-downloads", "steps": [{"action": "open-folder", "folder": "downloads"}],
        }, authoring_skill=creator)
        client = Mock()
        worker = worker_mod.StepAIWorker("", client=client, initial_working_dir=self._tmp.name)
        worker.launch_item = Mock(return_value=worker_mod.LaunchOutcome.WINDOW_VISIBLE)
        with patch.object(QStandardPaths, "writableLocation", return_value=self._tmp.name) as lookup:
            self.assertEqual(worker.process_request_sync("run skill open-my-downloads"), "Opened Downloads.")
        lookup.assert_called_once_with(QStandardPaths.StandardLocation.DownloadLocation)
        worker.launch_item.assert_called_once_with(self._tmp.name)
        client.complete.assert_not_called()


if __name__ == "__main__":
    unittest.main()
