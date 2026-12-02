import hashlib
import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from step_desklet.core.chats import ChatStore
from step_desklet.win11 import vision_models
from step_desklet.win11.request_process import _run_vision_turn
from step_desklet.win11.vision import VISION_READY_STATUS, VisionServer, answer_images


class VisionTests(unittest.TestCase):
    def test_verified_download_resumes_and_promotes_complete_file(self):
        data = b"GGUF-model-example"
        asset = vision_models.Asset("vision.gguf", "https://example.invalid/vision.gguf",
                                    len(data), hashlib.sha256(data).hexdigest())
        with TemporaryDirectory() as workspace:
            root = Path(workspace)
            part = root / "vision.gguf.part"
            part.write_bytes(data[:6])
            response = Mock(status_code=206, headers={"Content-Range": f"bytes 6-{len(data) - 1}/{len(data)}"})
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            response.iter_content.return_value = [data[6:]]
            with patch.object(vision_models.requests, "get", return_value=response) as get:
                model = vision_models.download_asset(root, asset, Mock(), threading.Event())
            self.assertEqual(model.read_bytes(), data)
            self.assertFalse(part.exists())
            self.assertEqual(get.call_args.kwargs["headers"]["Range"], "bytes=6-")

    def test_same_named_projectors_are_verified_in_separate_folders(self):
        with TemporaryDirectory() as workspace:
            root = Path(workspace)
            progress, cancel = Mock(), threading.Event()
            with (
                patch.object(vision_models, "install_runtime", return_value=True),
                patch.object(vision_models, "vulkan_available", return_value=False),
                patch.object(vision_models, "download_asset", return_value=root / "file") as download,
            ):
                vision_models.install_vision(root, "qwen", progress, cancel)
                vision_models.install_vision(root, "glm", progress, cancel)
            files = [(call.args[0].name, call.args[1].name, call.args[1].sha256) for call in download.call_args_list]
            self.assertEqual([folder for folder, name, _ in files if name == "mmproj-F16.gguf"], ["qwen", "glm"])
            self.assertEqual(len({digest for _, name, digest in files if name == "mmproj-F16.gguf"}), 2)

    def test_vision_turn_sends_only_turn_images_and_keeps_history(self):
        with TemporaryDirectory() as workspace:
            root = Path(workspace)
            store = ChatStore(root / "chats.db", legacy=root / "before.json", boot="100")
            chat, first = store.begin("Initial question", "groq", "chat")
            store.finish(chat, first, "Initial answer", "Initial answer", "groq")
            _, message = store.begin("Describe it", "vision-qwen", "chat", chat_id=chat)
            image = root / "image.png"
            image.write_bytes(b"image fixture; decoded by the local model in production")
            history = store.history(chat, 8)
            vision = {"port": 20200, "key": "local-key", "model": "qwen"}
            events = Mock()
            request = {
                "prompt": "Describe it", "vision": vision, "history": history, "preview": True,
                "attachment_request": {
                    "database": store.path, "chat": chat, "message": message, "paths": [str(image)], "reused": [],
                },
            }
            with patch("step_desklet.win11.vision.answer_images", return_value="Image answer") as local:
                _run_vision_turn(request, events)
            args = local.call_args.args
            self.assertEqual(args[:3], (vision, "Describe it", history))
            self.assertEqual(args[3], [("image.png", image.read_bytes())])
            events.assert_any_call("context", "Image answer")
            events.assert_any_call("response", "Image answer")
            store.finish(chat, message, "Image answer", "Image answer", "vision-qwen")
            self.assertEqual(store.history(chat, 8)[-1], {"role": "assistant", "content": "Image answer"})

    def test_image_data_never_leaves_authenticated_loopback_endpoint(self):
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        health = Mock(status_code=200)
        health.json.return_value = {"status": "ok"}
        health.__enter__ = Mock(return_value=health)
        health.__exit__ = Mock(return_value=False)
        client.get.return_value = health
        reply = Mock(status_code=200)
        reply.__enter__ = Mock(return_value=reply)
        reply.__exit__ = Mock(return_value=False)
        reply.iter_lines.return_value = [
            b"data: " + json.dumps({"choices": [{"delta": {"content": "Local answer"}}]}).encode(),
            b"data: [DONE]",
        ]
        client.post.return_value = reply
        events = Mock()
        image = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}}
        with (
            patch("step_desklet.win11.vision.requests.Session", return_value=client),
            patch("step_desklet.win11.vision._image_part", return_value=image),
        ):
            answer = answer_images(
                {"port": 22700, "key": "local-key", "model": "qwen"},
                "Question", [{"role": "assistant", "content": "Earlier answer"}],
                [("image.jpg", b"jpeg")], None, events, preview=True,
            )
        self.assertFalse(client.trust_env)
        self.assertEqual(client.post.call_args.args[0], "http://127.0.0.1:22700/v1/chat/completions")
        self.assertFalse(client.post.call_args.kwargs["allow_redirects"])
        self.assertEqual(client.post.call_args.kwargs["headers"], {"Authorization": "Bearer local-key"})
        self.assertIn(image, client.post.call_args.kwargs["json"]["messages"][-1]["content"])
        self.assertEqual(answer, "Local answer")
        events.assert_any_call("status", VISION_READY_STATUS)
        events.assert_any_call("token", "Local answer")

    def test_failed_gpu_startup_runs_cpu_and_unload_terminates_it(self):
        from PyQt6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        server = VisionServer(app)
        self.addCleanup(server.unload)
        gpu = Mock()
        cpu = Mock()
        gpu.poll.return_value = 1
        cpu.poll.return_value = None
        with (
            patch("step_desklet.win11.vision.vision_ready", return_value=True),
            patch("step_desklet.win11.vision.vulkan_available", return_value=True),
            patch("step_desklet.win11.vision.runtime_ready", return_value=True),
            patch("step_desklet.win11.vision.subprocess.Popen", side_effect=[gpu, cpu]) as spawn,
            patch("step_desklet.win11.request_process._open_request_job", side_effect=OSError),
        ):
            endpoint = server.start("qwen")
            server._check_process()
            self.assertEqual(server.backend, "cpu")
            self.assertIn("--n-gpu-layers", spawn.call_args.args[0])
            self.assertEqual(server.port, endpoint["port"])
            server.unload()
            cpu.kill.assert_called_once()
            self.assertIsNone(server.process)

    def test_switching_model_restarts_the_server_with_the_matching_projector(self):
        from PyQt6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        server = VisionServer(app)
        self.addCleanup(server.unload)
        qwen, glm = Mock(), Mock()
        qwen.poll.return_value = glm.poll.return_value = None
        with (
            patch("step_desklet.win11.vision.vision_ready", return_value=True),
            patch("step_desklet.win11.vision.vulkan_available", return_value=False),
            patch("step_desklet.win11.vision.subprocess.Popen", side_effect=[qwen, glm]) as spawn,
            patch("step_desklet.win11.request_process._open_request_job", side_effect=OSError),
        ):
            first = server.start("qwen")
            self.assertEqual(server.start("qwen"), first)
            second = server.start("glm")
            self.assertEqual(second["model"], "glm")
            qwen.kill.assert_called_once()
            self.assertEqual(spawn.call_count, 2)
            command = spawn.call_args.args[0]
            for flag in ("--model", "--mmproj"):
                self.assertEqual(Path(command[command.index(flag) + 1]).parent.name, "glm")
