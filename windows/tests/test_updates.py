import hashlib
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PyQt6.QtWidgets import QApplication, QMessageBox, QWidget

from step_desklet.win11.updates import INSTALLER_NAME, REPOSITORY, UpdateService, latest_windows_update


def windows_release(tag="windows-v99.2", content=b"installer", **fields):
    return {
        "tag_name": tag, "draft": False, "prerelease": False,
        "assets": [{
            "name": INSTALLER_NAME, "state": "uploaded", "size": len(content),
            "digest": "sha256:" + hashlib.sha256(content).hexdigest(),
            "browser_download_url": f"https://github.com/{REPOSITORY}/releases/download/{tag}/{INSTALLER_NAME}",
        }],
        **fields,
    }


class UpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_selects_newest_stable_windows_release_with_a_verifiable_installer(self):
        bad_url = windows_release("windows-v99.9")
        bad_url["assets"][0]["browser_download_url"] = "https://example.com/installer.exe"
        missing_digest = windows_release("windows-v99.10")
        del missing_digest["assets"][0]["digest"]
        with patch("step_desklet.win11.updates.APP_VERSION", "4.1.0"):
            release = latest_windows_update([
                windows_release("windows-v4.2"), windows_release("v99.3"),
                windows_release("windows-v99.4", draft=True),
                windows_release("windows-v99.5", prerelease=True),
                bad_url, missing_digest, windows_release("windows-v4.1.1"),
            ])
            self.assertEqual(release.version, (4, 2, 0))
            self.assertIsNone(latest_windows_update([windows_release("windows-v4.1")]))

    def test_notes_follow_the_installable_update_or_current_release(self):
        releases = [
            windows_release("windows-v5.2", body="  ## New release  "),
            windows_release("windows-v5.1", body="Installed release"),
            windows_release("windows-v5.3", body="Draft notes", draft=True),
        ]
        with (
            patch("step_desklet.win11.updates.APP_VERSION", "5.1.0"),
            patch.object(UpdateService, "_get", side_effect=lambda _, read, finish: (
                read(json.dumps(releases).encode()), finish(True),
            )),
        ):
            service = UpdateService()
            service.check()
            self.assertEqual(service.release_notes.notes, "## New release")
            self.assertIs(service.release_notes, service.available)
            releases.pop(0)
            service.check()
            self.assertIsNone(service.available)
            self.assertEqual(service.release_notes.notes, "Installed release")

    @unittest.skipUnless(os.name == "nt", "Windows installer launch and Internet zone")
    def test_recheck_downloads_verifies_and_asks_before_launching(self):
        with TemporaryDirectory() as root:
            for content, response, expected in (
                (b"tampering", QMessageBox.StandardButton.Yes, False),
                (b"installer", QMessageBox.StandardButton.No, False),
                (b"installer", QMessageBox.StandardButton.Yes, True),
            ):
                with self.subTest(content=content, response=response):
                    service = UpdateService()
                    parent = QWidget()
                    pending = []

                    def get(url, consume, finish, *, download=False):
                        pending.append((consume, finish))

                    target = Path(root) / "download"
                    target.mkdir()
                    with (
                        patch.object(service, "_get", side_effect=get),
                        patch("step_desklet.win11.updates.mkdtemp", return_value=str(target)),
                        patch.object(QMessageBox, "warning"),
                        patch.object(QMessageBox, "exec", return_value=response) as confirm,
                        patch("step_desklet.win11.updates.os.startfile") as launch,
                        patch.object(QApplication, "quit") as quit_app,
                    ):
                        service.check(download_for=parent)
                        consume, finish = pending.pop()
                        consume(json.dumps([windows_release()]).encode())
                        finish(True)
                        consume, finish = pending.pop()
                        consume(content[:3])
                        consume(content[3:])
                        finish(True)
                    self.assertEqual(confirm.called, content == b"installer")
                    self.assertEqual(launch.called, expected)
                    self.assertEqual(quit_app.called, expected)
                    file = target / INSTALLER_NAME
                    self.assertEqual(file.exists(), expected)
                    if expected:
                        self.assertIn("ZoneId=3", Path(f"{file}:Zone.Identifier").read_text())
                        file.unlink()
                        target.rmdir()
