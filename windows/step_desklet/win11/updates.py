"""Find and verify Windows installers from liNi's public GitHub releases."""

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from tempfile import mkdtemp

from PyQt6.QtCore import QObject, QTimer, QUrl, pyqtSignal
from PyQt6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PyQt6.QtWidgets import QApplication, QMessageBox

from step_desklet.core.version import APP_VERSION


REPOSITORY = "UjanGuin/liNi"
RELEASES_URL = f"https://api.github.com/repos/{REPOSITORY}/releases?per_page=30"
INSTALLER_NAME = "liNi-Setup-Windows-x64.exe"
MAX_RELEASES_BYTES = 2 * 1024 * 1024
MAX_INSTALLER_BYTES = 128 * 1024 * 1024
MAX_RELEASE_NOTES_CHARS = 16_000
DOWNLOAD_HOSTS = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}


@dataclass(frozen=True)
class Release:
    version: tuple[int, ...]
    url: str
    size: int
    sha256: str
    notes: str = ""

    @property
    def label(self):
        parts = self.version
        while len(parts) > 2 and not parts[-1]:
            parts = parts[:-1]
        return ".".join(map(str, parts))


def latest_windows_update(releases, *, include_installed=False):
    if not isinstance(releases, list):
        raise ValueError("Unexpected release response")
    current_version = tuple(map(int, APP_VERSION.split(".")))
    current_version += (0,) * (4 - len(current_version))
    latest = None
    for release in releases:
        if not isinstance(release, dict) or release.get("draft") is not False or release.get("prerelease") is not False:
            continue
        tag = release.get("tag_name")
        if not isinstance(tag, str):
            continue
        part = r"(0|[1-9][0-9]{0,5})"
        match = re.fullmatch(rf"windows-v{part}\.{part}(?:\.{part}(?:\.{part})?)?", tag)
        if not match:
            continue
        version = tuple(int(component or "0") for component in match.groups())
        if version < current_version or (version == current_version and (latest is not None or not include_installed)):
            continue
        url = f"https://github.com/{REPOSITORY}/releases/download/{tag}/{INSTALLER_NAME}"
        assets = release.get("assets")
        if not isinstance(assets, list):
            continue
        for asset in assets:
            if (not isinstance(asset, dict) or asset.get("name") != INSTALLER_NAME
                    or asset.get("state") != "uploaded" or asset.get("browser_download_url") != url):
                continue
            size = asset.get("size")
            digest = asset.get("digest")
            if (type(size) is int and 0 < size <= MAX_INSTALLER_BYTES
                    and isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest)):
                notes = release.get("body")
                notes = notes.strip()[:MAX_RELEASE_NOTES_CHARS] if isinstance(notes, str) else ""
                latest = Release(version if version[3] else version[:3], url, size, digest[7:].lower(), notes)
                current_version = version
                break
    return latest


class UpdateService(QObject):
    changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.available = None
        self.release_notes = None
        self.busy = False
        self.status = "Ready to check for updates."
        self._network = QNetworkAccessManager(self)
        self._reply = None
        self._download_parent = None
        self._download_after_check = None
        self._closed = False

    def _report(self, status, *, busy=False):
        self.status = status
        self.busy = busy
        self.changed.emit()

    def _get(self, url, consume, finish, *, download=False):
        request = QNetworkRequest(QUrl(url))
        request.setRawHeader(b"User-Agent", f"liNi/{APP_VERSION}".encode("ascii"))
        request.setRawHeader(b"Accept", b"application/octet-stream" if download else b"application/vnd.github+json")
        request.setAttribute(QNetworkRequest.Attribute.CacheLoadControlAttribute,
                             QNetworkRequest.CacheLoadControl.AlwaysNetwork)
        request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                             QNetworkRequest.RedirectPolicy.UserVerifiedRedirectPolicy if download
                             else QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        request.setMaximumRedirectsAllowed(4)
        request.setTransferTimeout(15_000)
        reply = self._reply = self._network.get(request)
        reply.setReadBufferSize(256 * 1024)
        failed_data = False

        def redirect(url):
            if (url.scheme() == "https" and url.host() in DOWNLOAD_HOSTS
                    and not url.userInfo() and url.port(443) == 443):
                reply.redirectAllowed.emit()
            else:
                reply.abort()

        if download:
            reply.redirected.connect(redirect)

        def read():
            nonlocal failed_data
            if failed_data or self._closed:
                return
            data = bytes(reply.readAll())
            if data:
                try:
                    consume(data)
                except (OSError, ValueError):
                    failed_data = True
                    if not reply.isFinished():
                        reply.abort()

        def completed():
            read()
            self._reply = None
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            ok = status == 200 and reply.error() == QNetworkReply.NetworkError.NoError and not failed_data
            reply.deleteLater()
            finish(ok and not self._closed)

        reply.readyRead.connect(read)
        reply.finished.connect(completed)
        deadline = QTimer(reply, singleShot=True)
        deadline.timeout.connect(reply.abort)
        deadline.start(90_000 if download else 30_000)
        reply.finished.connect(deadline.stop)

    def check(self, *, download_for=None):
        if self._closed:
            return
        if self.busy:
            # A Setup recheck can reuse an in-flight startup check.
            if download_for is not None and self._download_parent is None:
                self._download_after_check = download_for
            return
        self._download_after_check = download_for
        body = bytearray()

        def collect(data):
            if len(body) + len(data) > MAX_RELEASES_BYTES:
                raise ValueError("Release response too large")
            body.extend(data)

        def checked(ok):
            parent, self._download_after_check = self._download_after_check, None
            if self._closed:
                return
            if ok:
                try:
                    releases = json.loads(body)
                    self.available = latest_windows_update(releases)
                    self.release_notes = self.available or latest_windows_update(releases, include_installed=True)
                except ValueError:
                    ok = False
            if not ok:
                self._report("Could not check GitHub. Try Recheck.")
            elif self.available is None:
                self._report("You’re up to date.")
            elif parent is not None:
                self._download(parent)
            else:
                self._report(f"liNi {self.available.label} is available.")

        self._report("Checking GitHub for updates…", busy=True)
        self._get(RELEASES_URL, collect, checked)

    def download(self, parent):
        if not self._closed and not self.busy and self.available is not None:
            self._download(parent)

    def _download(self, parent):
        release = self.available
        self._download_parent = parent
        folder = None
        try:
            folder = Path(mkdtemp(prefix="lini-update-"))
            path = folder / INSTALLER_NAME
            output = path.open("xb")
        except OSError:
            if folder is not None:
                try:
                    folder.rmdir()
                except OSError:
                    pass
            self._download_parent = None
            self._report("Could not save the installer. Try again.")
            return
        digest = hashlib.sha256()
        received = 0

        def write(data):
            nonlocal received
            received += len(data)
            if received > release.size:
                raise ValueError("Installer is larger than its release asset")
            output.write(data)
            digest.update(data)

        def downloaded(ok):
            launched = False
            try:
                output.close()
                if self._closed:
                    return
                if not ok or received != release.size or digest.hexdigest() != release.sha256:
                    self._report("The installer download could not be verified. Try again.")
                    QMessageBox.warning(self._visible_parent(), "liNi update", self.status)
                    return
                launched = self._offer_install(release, path)
            except OSError:
                if not self._closed:
                    self._report("Could not open the installer. Try again.")
                    QMessageBox.warning(self._visible_parent(), "liNi update", self.status)
            finally:
                self._download_parent = None
                if not launched:
                    try:
                        path.unlink(missing_ok=True)
                        folder.rmdir()
                    except OSError:
                        pass

        self._report(f"Downloading liNi {release.label}…", busy=True)
        self._get(release.url, write, downloaded, download=True)

    def _visible_parent(self):
        parent = self._download_parent
        try:
            if parent is not None and parent.isVisible():
                return parent
        except RuntimeError:
            pass
        return QApplication.activeWindow()

    def _offer_install(self, release, path):
        self._report(f"liNi {release.label} is ready to install.", busy=True)
        prompt = QMessageBox(
            QMessageBox.Icon.Question, "Install liNi update",
            f"Install liNi {release.label}? liNi will close and open the Windows installer.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            self._visible_parent(),
        )
        prompt.button(QMessageBox.StandardButton.Yes).setText("Open installer")
        prompt.button(QMessageBox.StandardButton.No).setText("Later")
        prompt.setDefaultButton(QMessageBox.StandardButton.No)
        if prompt.exec() != QMessageBox.StandardButton.Yes or self._closed:
            if not self._closed:
                self._report(f"liNi {release.label} is available.")
            return False
        # Preserve the Internet zone so Windows can apply its usual download checks.
        Path(f"{path}:Zone.Identifier").write_text("[ZoneTransfer]\nZoneId=3\n", encoding="ascii")
        os.startfile(path)
        QApplication.quit()
        return True

    def close(self):
        self._closed = True
        if self._reply is not None:
            self._reply.abort()
