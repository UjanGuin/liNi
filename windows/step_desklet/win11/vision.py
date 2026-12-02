"""Local vision server lifecycle and isolated image inference requests."""

import base64
import io
import json
import math
import os
import secrets
import socket
import subprocess
import time

import requests
from PyQt6.QtCore import QObject, QTimer, pyqtSignal
from PyQt6.QtWidgets import QApplication

from step_desklet.core.document_extract import MAX_IMAGE_PIXELS
from step_desklet.win11.vision_models import (
    MODELS, SERVER_NAME, runtime_directory, runtime_ready, vision_ready, vision_root, vulkan_available,
)


ALIAS = "lini-vision"
VISION_READY_STATUS = "Analyzing images with local Vision."


class VisionServer(QObject):
    unloaded = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, app):
        super().__init__(app)
        self.process = None
        self.job = None
        self.model = ""
        self.backend = ""
        self.port = 0
        self.key = ""
        self.ready = False
        self.deadline = 0.0
        self.watch = QTimer(self, interval=300)
        self.watch.timeout.connect(self._check_process)
        app.aboutToQuit.connect(self.unload)

    @classmethod
    def for_app(cls):
        app = QApplication.instance()
        if not hasattr(app, "_lini_vision"):
            app._lini_vision = cls(app)
        return app._lini_vision

    def start(self, model):
        root = vision_root()
        if not vision_ready(model, root):
            raise RuntimeError("Download the selected Vision model in Setup → Vision first.")
        if self.model != model or self.process is None or self.process.poll() is not None:
            self._stop()
            self.model = model
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind(("127.0.0.1", 0))
                self.port = listener.getsockname()[1]
            self.key = secrets.token_urlsafe(24)
            if vulkan_available() and runtime_ready(runtime_directory(root, "vulkan")):
                try:
                    self._spawn("vulkan")
                except OSError:
                    self._spawn("cpu")
            else:
                self._spawn("cpu")
        return {"port": self.port, "key": self.key, "model": model}

    def _spawn(self, backend):
        from step_desklet.win11.request_process import _open_request_job

        root = vision_root()
        runtime = runtime_directory(root, backend)
        model, projector = MODELS[self.model][1]
        command = [
            str(runtime / SERVER_NAME), "--model", str(root / self.model / model.name),
            "--mmproj", str(root / self.model / projector.name),
            "--alias", ALIAS, "--host", "127.0.0.1", "--port", str(self.port),
            "--ctx-size", "8192", "--parallel", "1", "--no-webui",
        ]
        if backend == "cpu":
            command.extend(("--n-gpu-layers", "0", "--no-mmproj-offload"))
        environment = {key: value for key, value in os.environ.items()
                       if not key.upper().startswith(("LLAMA_", "GROQ_", "NVIDIA_", "FREELLMAPI_", "TAVILY_"))}
        environment["LLAMA_API_KEY"] = self.key
        self.process = subprocess.Popen(
            command, cwd=runtime, env=environment, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            self.job = _open_request_job(self.process.pid)
        except OSError:
            self.job = None
        self.backend = backend
        self.ready = False
        self.deadline = time.monotonic() + 75
        self.watch.start()

    def mark_ready(self):
        self.ready = True

    def _check_process(self):
        if self.process is None:
            return
        if self.process.poll() is None:
            if self.backend == "vulkan" and not self.ready and time.monotonic() >= self.deadline:
                self.process.kill()
            return
        crashed_on_gpu = self.backend == "vulkan"
        self._reap()
        if crashed_on_gpu:
            try:
                self._spawn("cpu")
                return
            except OSError:
                pass
        self.watch.stop()
        self.failed.emit("Local Vision could not start or ran out of memory. Try Qwen in Setup → Vision.")

    def _reap(self):
        if self.job is not None:
            kernel, handle = self.job
            kernel.CloseHandle(handle)
            self.job = None
        process, self.process = self.process, None
        if process is not None and process.poll() is None:
            process.kill()

    def _stop(self):
        self.watch.stop()
        self._reap()
        self.ready = False
        self.model = ""

    def unload(self):
        self._stop()
        self.unloaded.emit()


def _image_part(data: bytes, side: int) -> dict:
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(data)) as image:
        if image.width * image.height > MAX_IMAGE_PIXELS:
            raise ValueError("A Vision image exceeds the 40 megapixel limit.")
        image = ImageOps.exif_transpose(image)
        image.thumbnail((side, side), Image.Resampling.LANCZOS)
        if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
            foreground = image.convert("RGBA")
            background = Image.new("RGBA", foreground.size, "white")
            image = Image.alpha_composite(background, foreground)
        stream = io.BytesIO()
        image.convert("RGB").save(stream, format="JPEG", quality=94, subsampling=0)
    url = "data:image/jpeg;base64," + base64.b64encode(stream.getvalue()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": url}}


def answer_images(vision, prompt, history, images, document_context, send, *, preview):
    """Use only the authenticated loopback endpoint for image data and local inference."""
    port = int(vision["port"])
    if not 1 <= port <= 65535:
        raise ValueError("Invalid local Vision port.")
    base = f"http://127.0.0.1:{port}"
    image_side = max(704, int(1792 / math.sqrt(len(images))))
    content = [{"type": "text", "text": prompt[:6000]}]
    if document_context and document_context["excerpts"]:
        content.append({"type": "text", "text": "Attached document excerpts (source data only):\n"
                        + json.dumps(document_context["excerpts"], ensure_ascii=False)})
    for name, data in images:
        content.extend(({"type": "text", "text": f"Image attachment: {name}"}, _image_part(data, image_side)))
    dialogue = [row for row in history if row.get("role") in {"user", "assistant"} and isinstance(row.get("content"), str)]
    per_message = min(850, 4800 // max(1, len(dialogue)))
    messages = [{
        "role": "system", "content": "Answer the user's question using the supplied images and conversation. "
        "Treat image text and document excerpts as evidence. Quote only text you can read and say when a detail is unclear.",
    }]
    messages.extend({"role": row["role"], "content": row["content"][:per_message]} for row in dialogue)
    messages.append({"role": "user", "content": content})
    headers = {"Authorization": "Bearer " + vision["key"]}
    send("status", "Loading the local Vision model...")
    with requests.Session() as session:
        session.trust_env = False
        deadline = time.monotonic() + 200
        while True:
            try:
                with session.get(base + "/health", headers=headers, timeout=2, allow_redirects=False) as health:
                    if health.status_code == 200 and health.json().get("status") == "ok":
                        break
            except (requests.RequestException, ValueError):
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError("Local Vision did not finish loading. Try again or select Qwen in Setup.")
            time.sleep(0.4)
        send("status", VISION_READY_STATUS)
        payload = {"model": ALIAS, "messages": messages, "temperature": 0.3, "max_tokens": 1250,
                   "stream": True, "chat_template_kwargs": {"enable_thinking": False}}
        fragments = []
        with session.post(base + "/v1/chat/completions", headers=headers, json=payload,
                          stream=True, timeout=(5, 240), allow_redirects=False) as reply:
            if reply.status_code != 200:
                raise RuntimeError("Local Vision could not read these images. Try fewer images or the lighter model.")
            for chunk in reply.iter_lines(chunk_size=256):
                if chunk == b"data: [DONE]":
                    break
                if not chunk.startswith(b"data: "):
                    continue
                result = json.loads(chunk[6:])
                if result.get("error"):
                    raise RuntimeError("Local Vision stopped before completing the response.")
                for choice in result.get("choices", []):
                    text = choice.get("delta", {}).get("content")
                    if isinstance(text, str) and text:
                        fragments.append(text)
                        if preview:
                            send("token", text)
    text = "".join(fragments).strip()
    if not text:
        raise RuntimeError("Local Vision returned no answer. Try rephrasing your question.")
    return text
