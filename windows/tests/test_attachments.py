"""Attachment extraction, persistence and source selection regressions."""

import hashlib
import io
import struct
import sys
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from step_desklet.core.chat_files import (
    attachment_database, import_attachments, load_documents, select_document_context,
)
from step_desklet.core.chats import ChatStore
from step_desklet.core.document_extract import OCR_SCRIPT, extract_attachment, gpu_ocr_engine, recognize_image


def make_pdf():
    streams = [
        b"BT /F1 12 Tf 72 720 Td (First page introduction) Tj ET",
        b"""BT /F1 12 Tf 72 720 Td (Quarterly figures) Tj ET
        72 675 m 300 675 l 72 650 m 300 650 l 72 625 m 300 625 l
        72 625 m 72 675 l 175 625 m 175 675 l 300 625 m 300 675 l S
        BT /F1 12 Tf 82 657 Td (Item) Tj 105 0 Td (Quantity) Tj ET
        BT /F1 12 Tf 82 633 Td (Apples) Tj 105 0 Td (42) Tj ET""",
    ]
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 6 0 R >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 7 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        *(f"<< /Length {len(text)} >>\nstream\n".encode() + text + b"\nendstream" for text in streams),
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    addresses = [0]
    for index, obj in enumerate(objects, 1):
        addresses.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(addresses)}\n0000000000 65535 f \n".encode())
    for offset in addresses[1:]:
        pdf.extend(f"{offset:010} 00000 n \n".encode())
    pdf.extend(f"trailer\n<< /Size {len(addresses)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(pdf)


class AttachmentTests(unittest.TestCase):
    def test_pdf_has_separate_pages_and_preserves_table_columns(self):
        result = extract_attachment(Path("figures.pdf"), make_pdf())
        self.assertFalse(result.warnings)
        sections = dict(result.sections)
        self.assertIn("First page introduction", sections["page 1"])
        self.assertIn("Quarterly figures", sections["page 2"])
        self.assertIn("Row 1: Item | Quantity", sections["page 2, table 1"])
        self.assertIn("Row 2: Apples | 42", sections["page 2, table 1"])

    def test_structured_formats_and_unicode(self):
        content = """<?xml version="1.0" encoding="utf-8"?>
          <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>
           <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Summary</w:t></w:r></w:p>
           <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Expenses</w:t></w:r></w:p></w:tc>
             <w:tc><w:p><w:r><w:t>1200</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
          </w:body></w:document>"""
        docx = io.BytesIO()
        with zipfile.ZipFile(docx, "w") as package:
            package.writestr("word/document.xml", content)
        result = extract_attachment(Path("summary.docx"), docx.getvalue())
        self.assertEqual(result.sections, [("heading 1", "Summary"), ("table 1", "Row 1: Expenses | 1200")])
        result = extract_attachment(Path("list.csv"), b'Item,Amount\r\n"Rice, large","120"\r\n')
        self.assertIn('["Rice, large", "120"]', result.sections[0][1])
        result = extract_attachment(Path("settings.json"), b'{"item":{"key":123}}')
        self.assertEqual(result.sections[0][0], 'key "item"')
        text = "\u09ac\u09be\u0982\u09b2\u09be \u09b2\u09c7\u0996\u09be"
        self.assertEqual(extract_attachment(Path("document.tx"), text.encode("utf-16")).sections, [("lines 1–1", text)])

    def test_executable_extracts_static_metadata_and_rejects_invalid_headers(self):
        data = bytearray(100)
        data[:2] = b"MZ"
        struct.pack_into("<I", data, 60, 64)
        struct.pack_into("<4sH", data, 64, b"PE\0\0", 0x8664)
        with patch("step_desklet.core.document_extract.windows_inspect",
                   return_value='{"FileVersion":"5.8.0.0","Signature":"NotSigned"}') as inspect:
            path = Path("installer.exe")
            metadata = extract_attachment(path, bytes(data)).sections[0][1]
            self.assertIn("Architecture: x64", metadata)
            self.assertIn("FileVersion: 5.8.0.0", metadata)
            self.assertIn(hashlib.sha256(data).hexdigest(), metadata)
            self.assertTrue(extract_attachment(path, b"this is plain text").warnings)
            inspect.assert_called_once()

    def test_gpu_ocr_uses_windows_fallback_for_an_unreliable_result(self):
        from PIL import Image

        image = Image.new("RGB", (128, 128), "white")
        engine = Mock(return_value=SimpleNamespace(txts=("Recognized text",), scores=(0.98,)))
        with (
            patch("step_desklet.core.document_extract.gpu_ocr_engine", return_value=engine),
            patch("step_desklet.core.document_extract.windows_inspect", return_value="Windows fallback") as fallback,
        ):
            self.assertEqual(recognize_image(image), "Recognized text")
            fallback.assert_not_called()
            engine.return_value.scores = (0.20,)
            self.assertEqual(recognize_image(image), "Windows fallback")
            self.assertEqual(fallback.call_args.args[0], OCR_SCRIPT)

    def test_directml_backend_is_selected_only_when_available(self):
        rapid = Mock()
        runtime = SimpleNamespace(get_available_providers=Mock(return_value=["DmlExecutionProvider"]))
        self.addCleanup(gpu_ocr_engine.cache_clear)
        with patch.dict(sys.modules, {"onnxruntime": runtime, "rapidocr": SimpleNamespace(RapidOCR=rapid)}):
            gpu_ocr_engine.cache_clear()
            self.assertIs(gpu_ocr_engine(), rapid.return_value)
            self.assertTrue(rapid.call_args.kwargs["params"]["EngineConfig.onnxruntime.use_dml"])
            gpu_ocr_engine.cache_clear()
            runtime.get_available_providers.return_value = ["CPUExecutionProvider"]
            self.assertIsNone(gpu_ocr_engine())
            rapid.assert_called_once()

    def test_chat_uses_saved_snapshot_and_removes_it_when_last_chat_is_deleted(self):
        with TemporaryDirectory() as workspace:
            root = Path(workspace)
            store = ChatStore(root / "chats.db", legacy=root / "old.json", boot="100")
            file = root / "figures.pdf"
            file.write_bytes(make_pdf())
            chat, first = store.begin("Summarize the attached file.", "groq", "chat")
            progress = Mock()
            self.assertEqual(import_attachments(store.path, chat, first, [str(file)], [], progress), [])
            progress.assert_called_once()
            self.assertEqual(store.messages(chat)[0]["attachments"][0]["name"], "figures.pdf")
            store.finish(chat, first, "Read.", "Read.", "groq")
            file.unlink()
            _, followup = store.begin("What is on page 2?", "groq", "chat", chat_id=chat)
            docs = load_documents(store.path, chat, followup)
            context = select_document_context("What is on page 2?", docs, followup, explicit=False, budget=3000)
            self.assertTrue(all(item["location"].startswith("page 2") for item in context["excerpts"]))
            self.assertIsNone(select_document_context("Open Calculator", docs, followup, explicit=False, budget=3000))
            branch = store.branch(chat, followup)
            self.assertEqual(store.messages(branch)[0]["attachments"][0]["id"], docs[0]["id"])
            store.delete(chat)
            with attachment_database(store.path) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM attachment_files").fetchone()[0], 1)
            store.delete(branch)
            with attachment_database(store.path) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM attachment_files").fetchone()[0], 0)

    def test_long_summary_selects_later_pages_and_disambiguates_same_names(self):
        docs = [
            {"id": file_id, "name": "Setup.exe", "last_message": file_id, "warnings": [],
             "sections": [(f"page {page}", f"Text for page {page} " * 65) for page in range(1, 10)]}
            for file_id in (2, 1)
        ]
        context = select_document_context("Compare it to the previous installer", docs, 2, explicit=True, budget=5000)
        self.assertEqual(context["files"], ["Setup.exe (attachment 1)", "Setup.exe (attachment 2)"])
        self.assertTrue(any(part["location"] == "page 9" for part in context["excerpts"]))
        self.assertTrue(context["partial"])
