"""Download verified local vision models and Windows inference runtimes."""

import ctypes
import os
import re
import shutil
import tempfile
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path

import requests
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import QApplication

from step_desklet.win11.voice_models import file_hash, models_root


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    size: int
    sha256: str


MODEL = "Qwen3.5-2B-Q4_K_M.gguf"
PROJECTOR = "mmproj-F16.gguf"
HF_BASE = "https://huggingface.co/unsloth/Qwen3.5-2B-GGUF/resolve/main/"
GLM_BASE = "https://huggingface.co/unsloth/GLM-4.6V-Flash-GGUF/resolve/main/"
GLM = "GLM-4.6V-Flash-Q4_K_S.gguf"
QWEN_FILES = (
    Asset(MODEL, HF_BASE + MODEL, 1_280_835_840, "aaf42c8b7c3cab2bf3d69c355048d4a0ee9973d48f16c731c0520ee914699223"),
    Asset(PROJECTOR, HF_BASE + PROJECTOR, 668_227_264, "7035e9cb8d7c6a9681d07eef9a364783e86ea4cd73faab2eabb4f43a101830c7"),
)
GLM_FILES = (
    Asset(GLM, GLM_BASE + GLM, 5_758_486_112, "258e9d7ea3e9b1f9812cebc5a3f85e3f55e39b8a442f52b9b0728d20a4223515"),
    Asset(PROJECTOR, GLM_BASE + PROJECTOR, 1_786_960_000, "cbdf92acdfd2cbe3db4a94141d5e9dc60aa39bd7d365da5b3e3bc7366b007761"),
)
MODELS = {
    "qwen": ("Qwen3.5 2B", QWEN_FILES),
    "glm": ("GLM-4.6V-Flash", GLM_FILES),
}
LLAMA_RELEASE = "b12921"
LLAMA_BASE = f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMA_RELEASE}/"
RUNTIME_FILES = {
    ("cpu", "x64"): (25_565_632, "808655544475b6902463826516d6a7095e1c6f5cf10f13407dc73396006a5687"),
    ("vulkan", "x64"): (38_095_523, "b81aca8bbebc6f1f8992e4c528e9251a56074cf8ee3d50f72bc7054b661f82c7"),
    ("cpu", "arm64"): (13_517_794, "f1637d19fe913a88b6cecdd7b9e061517111798ff266ee04166cc43fb23ec08d"),
    ("vulkan", "arm64"): (25_591_304, "46ca25eef81619ea256ab65156a9a56427ece271db57b39e35d797bf5a4507f1"),
}
SERVER_NAME = "llama-server.exe"


def vision_root() -> Path:
    return models_root() / "vision"


def windows_arch() -> str:
    native = os.getenv("PROCESSOR_ARCHITEW6432") or os.getenv("PROCESSOR_ARCHITECTURE", "")
    return "arm64" if native.casefold() == "arm64" else "x64"


def vulkan_available() -> bool:
    if os.name != "nt":
        return False
    try:
        ctypes.WinDLL("vulkan-1.dll")
    except OSError:
        return False
    return True


def runtime_directory(root: Path, backend: str) -> Path:
    return root / f"llama-{LLAMA_RELEASE}-{windows_arch()}-{backend}"


def runtime_ready(directory: Path) -> bool:
    return (directory / ".verified").is_file() and (directory / SERVER_NAME).is_file()


def vision_ready(model: str, root: Path | None = None) -> bool:
    root = vision_root() if root is None else root
    try:
        return runtime_ready(runtime_directory(root, "cpu")) and all(
            (root / model / asset.name).stat().st_size == asset.size for asset in MODELS[model][1]
        )
    except OSError:
        return False


def download_asset(root: Path, asset: Asset, progress, cancel) -> Path | None:
    """Resume a partial download and promote it only after size and SHA-256 verification."""
    root.mkdir(parents=True, exist_ok=True)
    target = root / asset.name
    part = target.with_suffix(target.suffix + ".part")
    if cancel.is_set():
        return None
    if target.is_file() and target.stat().st_size == asset.size and file_hash(target) == asset.sha256:
        progress(asset.name, 100)
        return target
    offset = part.stat().st_size if part.is_file() else 0
    if offset > asset.size:
        part.unlink()
        offset = 0
    if offset < asset.size:
        headers = {"Accept-Encoding": "identity"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        with requests.get(asset.url, headers=headers, stream=True, timeout=(10, 25)) as reply:
            reply.raise_for_status()
            if reply.status_code == 206:
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", reply.headers.get("Content-Range", ""))
                if not match or int(match[1]) != offset or int(match[3]) != asset.size:
                    part.unlink(missing_ok=True)
                    raise ValueError(f"Could not resume {asset.name}. Retry the download.")
            elif reply.status_code == 200:
                offset = 0
            else:
                raise ValueError(f"The download of {asset.name} returned an unexpected response.")
            with part.open("ab" if offset else "wb") as output:
                previous = -1
                for chunk in reply.iter_content(1024 * 1024):
                    if cancel.is_set():
                        return None
                    offset += len(chunk)
                    if offset > asset.size:
                        raise ValueError(f"The download of {asset.name} exceeded its published size.")
                    output.write(chunk)
                    percent = min(99, offset * 100 // asset.size)
                    if percent != previous:
                        progress(asset.name, percent)
                        previous = percent
    if cancel.is_set():
        return None
    if offset != asset.size:
        raise ValueError(f"The download of {asset.name} is incomplete. Retry to resume it.")
    if file_hash(part) != asset.sha256:
        part.unlink()
        raise ValueError(f"Could not verify {asset.name}. Retry the download.")
    part.replace(target)
    progress(asset.name, 100)
    return target


def install_runtime(root: Path, backend: str, progress, cancel) -> bool:
    directory = runtime_directory(root, backend)
    if runtime_ready(directory):
        return True
    arch = windows_arch()
    name = f"llama-{LLAMA_RELEASE}-bin-win-{backend}-{arch}.zip"
    size, digest = RUNTIME_FILES[backend, arch]
    archive = download_asset(root, Asset(name, LLAMA_BASE + name, size, digest), progress, cancel)
    if archive is None:
        return False
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="runtime-", dir=root) as temporary:
        staging = Path(temporary)
        with zipfile.ZipFile(archive) as package:
            seen = set()
            for member in package.infolist():
                name = Path(member.filename).name
                lower = name.lower()
                if not (lower == SERVER_NAME or lower.endswith(".dll") or lower.startswith("license")):
                    continue
                if cancel.is_set():
                    return False
                if name in {".", ".."} or any(char in name for char in ":/\\") or lower in seen:
                    raise ValueError("The vision runtime archive has an unexpected layout.")
                with package.open(member) as source, (staging / name).open("xb") as output:
                    shutil.copyfileobj(source, output)
                seen.add(lower)
        if not (staging / SERVER_NAME).is_file():
            raise ValueError("The downloaded vision runtime does not contain llama-server.exe.")
        for file in staging.iterdir():
            file.replace(directory / file.name)
    (directory / ".verified").write_text(digest, encoding="ascii")
    archive.unlink(missing_ok=True)
    return True


def install_vision(root: Path, model: str, progress, cancel) -> str:
    # Install the small CPU runtime first so a GPU driver or driver update is never required.
    if not install_runtime(root, "cpu", progress, cancel):
        return "Download paused. Select Download to resume."
    for asset in MODELS[model][1]:
        if download_asset(root / model, asset, progress, cancel) is None:
            return "Download paused. Select Download to resume."
    if vulkan_available() and not cancel.is_set():
        try:
            if install_runtime(root, "vulkan", progress, cancel):
                return "Vision is ready. liNi will prefer the GPU when it can run the model."
        except (OSError, ValueError, requests.RequestException, zipfile.BadZipFile):
            return "Vision is ready on CPU. Retry the download to add GPU support."
    return "Vision is ready on CPU."


class VisionDownloads(QObject):
    progress = pyqtSignal(str, int)
    finished = pyqtSignal(str)

    def __init__(self, app):
        super().__init__(app)
        self.cancelled = threading.Event()
        self.running = False
        self.status = ""
        self.model = ""
        app.aboutToQuit.connect(self.cancelled.set)
        self.finished.connect(self._done)

    @classmethod
    def for_app(cls):
        app = QApplication.instance()
        if not hasattr(app, "_zylo_vision_downloads"):
            app._zylo_vision_downloads = cls(app)
        return app._zylo_vision_downloads

    def start(self, model):
        if self.running:
            return
        self.running = True
        self.model = model
        self.cancelled.clear()
        threading.Thread(target=self._download, args=(model,), name="liNi vision download", daemon=True).start()

    def _download(self, model):
        try:
            result = install_vision(vision_root(), model, self.progress.emit, self.cancelled)
        except (OSError, ValueError, requests.RequestException, zipfile.BadZipFile) as error:
            result = str(error) if isinstance(error, ValueError) else "Could not download Vision. Select Download to retry."
        self.finished.emit(result)

    def _done(self, status):
        self.running = False
        self.status = status
