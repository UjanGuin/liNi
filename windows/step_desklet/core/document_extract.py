"""Local extraction for files attached to liNi Chats."""

import base64
import csv
import hashlib
import io
import json
import math
import os
import re
import struct
import subprocess
import sys
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from contextlib import redirect_stdout
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

SUPPORTED_SUFFIXES = {".pdf", ".txt", ".tx", ".md", ".csv", ".json", ".docx", ".png", ".jpg", ".jpeg", ".bmp", ".webp", ".exe"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}
MAX_FILES = 5
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_EXE_BYTES = 150 * 1024 * 1024
MAX_EXTRACTED_CHARS = 600_000
MAX_PDF_PAGES = 250
MAX_OCR_PAGES = 40
MAX_IMAGE_PIXELS = 40_000_000


@dataclass
class ExtractedDocument:
    sections: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    remaining: int = MAX_EXTRACTED_CHARS

    def add(self, location: str, text: str) -> None:
        text = clean_text(text)
        if not text or self.remaining <= 0:
            return
        if len(text) > self.remaining:
            self.warnings.append("The extracted-text limit was reached.")
        shown = text[:self.remaining]
        self.sections.append((location, shown))
        self.remaining -= len(shown)


def clean_text(text: str) -> str:
    normalized = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", normalized)
    return re.sub(r"\n{4,}", "\n\n\n", normalized).strip("\n ")


def attachment_limit(suffix: str) -> int:
    return MAX_EXE_BYTES if suffix == ".exe" else MAX_FILE_BYTES


def inspect_attachment(path: Path) -> int:
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise ValueError("This file type isn't supported.")
    if not path.is_file():
        raise ValueError("Choose a local file.")
    size = path.stat().st_size
    if size > attachment_limit(suffix):
        raise ValueError(f"This file exceeds the {attachment_limit(suffix) // (1024 * 1024)} MB limit.")
    if not size:
        raise ValueError("The file is empty.")
    return size


def read_text(data: bytes) -> str:
    for bom, encoding in ((b"\xff\xfe\x00\x00", "utf-32"), (b"\x00\x00\xfe\xff", "utf-32"),
                          (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if data.startswith(bom):
            return data.decode(encoding)
    if b"\0" in data[:4096]:
        sample = data[:4096]
        even_zeroes = sample[::2].count(0)
        odd_zeroes = sample[1::2].count(0)
        if abs(even_zeroes - odd_zeroes) > len(sample) // 8:
            return data.decode("utf-16-le" if odd_zeroes > even_zeroes else "utf-16-be")
        raise ValueError("The file contains binary data.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        from charset_normalizer import from_bytes

        match = from_bytes(data).best()
        if match is not None:
            return str(match)
        return data.decode("cp1252")


def add_lines(document: ExtractedDocument, text: str, label: str = "lines", *, group: int = 40) -> None:
    lines = text.splitlines()
    for start in range(0, len(lines), group):
        end = min(start + group, len(lines))
        document.add(f"{label} {start + 1}–{end}", "\n".join(lines[start:end]))
        if document.remaining <= 0:
            if end < len(lines):
                document.warnings.append("Additional lines were omitted at the extracted-text limit.")
            break


def extract_csv(document: ExtractedDocument, text: str) -> None:
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = csv.reader(io.StringIO(text, newline=""), dialect, strict=True)
    header = next(rows, [])
    if not header:
        return
    heading = "Columns: " + json.dumps(header, ensure_ascii=False)
    batch = []
    for index, row in enumerate(rows, 2):
        batch.append(f"Row {index}: " + json.dumps(row, ensure_ascii=False))
        if len(batch) == 20:
            document.add(f"rows {index - 19}–{index}", heading + "\n" + "\n".join(batch))
            batch.clear()
        if document.remaining <= 0:
            return
    if batch:
        document.add("remaining rows", heading + "\n" + "\n".join(batch))
    if not document.sections:
        document.add("row 1", heading)


def extract_json(document: ExtractedDocument, data: bytes) -> None:
    value = json.loads(read_text(data))
    if isinstance(value, dict):
        groups = ((f'key {json.dumps(key, ensure_ascii=False)}', item) for key, item in value.items())
    elif isinstance(value, list):
        groups = ((f"items {index + 1}–{min(index + 10, len(value))}", value[index:index + 10])
                  for index in range(0, len(value), 10))
    else:
        groups = (("JSON value", value),)
    for label, item in groups:
        document.add(label, json.dumps(item, ensure_ascii=False, indent=2))
        if document.remaining <= 0:
            break


WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def word_paragraph(element: ET.Element) -> str:
    segments = []
    for item in element.iter():
        if item.tag == WORD_NS + "t":
            segments.append(item.text or "")
        elif item.tag == WORD_NS + "tab":
            segments.append("\t")
        elif item.tag in {WORD_NS + "br", WORD_NS + "cr"}:
            segments.append("\n")
    return "".join(segments)


def table_text(rows) -> str:
    return "\n".join(
        f"Row {index}: " + " | ".join((entry or "").replace("\n", " / ") for entry in row)
        for index, row in enumerate(rows, 1)
    )


def extract_docx(document: ExtractedDocument, data: bytes) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        info = archive.getinfo("word/document.xml")
        if info.file_size > 12 * 1024 * 1024:
            raise ValueError("The Word document XML exceeds the size limit.")
        xml = archive.read(info)
    if b"<!DOCTYPE" in xml.upper():
        raise ValueError("Unsupported Word document XML.")
    root = ET.fromstring(xml)
    body = root.find(WORD_NS + "body")
    if body is None:
        raise ValueError("The Word document has no readable body.")
    paragraph, table = 0, 0
    for item in body:
        if item.tag == WORD_NS + "p":
            paragraph += 1
            style = item.find(f"{WORD_NS}pPr/{WORD_NS}pStyle")
            role = "heading" if style is not None and style.get(WORD_NS + "val", "").startswith("Heading") else "paragraph"
            document.add(f"{role} {paragraph}", word_paragraph(item))
        elif item.tag == WORD_NS + "tbl":
            table += 1
            rows = [
                ["\n".join(word_paragraph(p) for p in cell.findall(WORD_NS + "p"))
                 for cell in row.findall(WORD_NS + "tc")]
                for row in item.findall(WORD_NS + "tr")
            ]
            document.add(f"table {table}", table_text(rows))
        if document.remaining <= 0:
            break


OCR_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapPixelFormat, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapAlphaMode, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStreamWithContentType, Windows.Storage.Streams, ContentType=WindowsRuntime]
$null = [Windows.Storage.FileAccessMode, Windows.Storage, ContentType=WindowsRuntime]
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethodDefinition -and
    $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation' + [char]96 + '1'
} | Select-Object -First 1
function Await-Result($operation, [Type] $type) {
    $task = $asTask.MakeGenericMethod($type).Invoke($null, @($operation))
    $task.GetAwaiter().GetResult()
}
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) {
    $language = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | Select-Object -First 1
    if ($null -ne $language) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($language) }
}
if ($null -eq $engine) { exit 20 }
$file = Await-Result ([Windows.Storage.StorageFile]::GetFileFromPathAsync($env:LINI_ATTACHMENT_SNAPSHOT)) ([Windows.Storage.StorageFile])
$stream = Await-Result ($file.OpenReadAsync()) ([Windows.Storage.Streams.IRandomAccessStreamWithContentType])
try {
    $decoder = Await-Result ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $source = Await-Result ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $bitmap = $null
    try {
        $bitmap = [Windows.Graphics.Imaging.SoftwareBitmap]::Convert(
            $source, [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8,
            [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied
        )
        $result = Await-Result ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        [Console]::WriteLine(($result.Lines | ForEach-Object { $_.Text }) -join [Environment]::NewLine)
    } finally {
        if ($null -ne $bitmap) { $bitmap.Dispose() }
        $source.Dispose()
    }
} finally { $stream.Dispose() }
"""

EXE_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$file = Get-Item -LiteralPath $env:LINI_ATTACHMENT_SNAPSHOT
$info = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($file.FullName)
$signatureStatus = 'Unavailable'
$publisher = $null
try {
    $signature = Get-AuthenticodeSignature -LiteralPath $file.FullName
    $signatureStatus = $signature.Status.ToString()
    $publisher = $signature.SignerCertificate.Subject
} catch {}
[Console]::WriteLine((@{
    FileVersion = $info.FileVersion
    ProductVersion = $info.ProductVersion
    ProductName = $info.ProductName
    CompanyName = $info.CompanyName
    Signature = $signatureStatus
    Publisher = $publisher
} | ConvertTo-Json -Compress))
"""


def windows_inspect(script: str, path: Path, timeout: int) -> str:
    if os.name != "nt":
        raise OSError("Windows inspection is unavailable on this platform.")
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    result = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        env={
            **os.environ,
            "PSModulePath": str(powershell.parent / "Modules"),
            "LINI_ATTACHMENT_SNAPSHOT": str(path.resolve()),
        },
        capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode == 20:
        raise OSError("No Windows OCR language is installed. Add an OCR language in Windows Settings.")
    if result.returncode:
        raise OSError("Windows couldn't inspect this file. Check that the required Windows components are available.")
    return result.stdout.strip()


@lru_cache(maxsize=1)
def gpu_ocr_engine():
    with redirect_stdout(sys.stderr):
        try:
            import onnxruntime
            from rapidocr import RapidOCR

            if "DmlExecutionProvider" in onnxruntime.get_available_providers():
                return RapidOCR(params={
                    "EngineConfig.onnxruntime.use_dml": True,
                    "Global.log_level": "error",
                })
        except Exception:
            # DirectML is optional and depends on the installed interpreter and graphics driver.
            pass
    return None


def recognize_image(image) -> str:
    from PIL import Image, ImageOps

    width, height = image.size
    if width * height > MAX_IMAGE_PIXELS:
        raise ValueError("The image exceeds the 40 megapixel OCR limit.")
    image = ImageOps.exif_transpose(image)
    image.thumbnail((2500, 2500), Image.Resampling.LANCZOS)
    if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
        foreground = image.convert("RGBA")
        background = Image.new("RGBA", image.size, "white")
        image = Image.alpha_composite(background, foreground)
    image = ImageOps.autocontrast(image.convert("L"), cutoff=1)
    with tempfile.TemporaryDirectory(prefix="lini-ocr-") as folder:
        path = Path(folder) / "page.png"
        image.save(path)
        if engine := gpu_ocr_engine():
            try:
                with redirect_stdout(sys.stderr):
                    result = engine(path.read_bytes())
                lines = result.txts or ()
                scores = result.scores or ()
                if lines and scores and sum(scores) / len(scores) >= 0.72:
                    return "\n".join(lines)
            except Exception:
                # An unsupported GPU, failed inference, or poor result can use Windows OCR instead.
                pass
        return windows_inspect(OCR_SCRIPT, path, 25)


def extract_pdf(document: ExtractedDocument, data: bytes) -> None:
    import pdfplumber

    with pdfplumber.open(io.BytesIO(data)) as pdf:
        ocr_count = 0
        skipped_ocr = []
        page_errors = []
        for index, page in enumerate(pdf.pages[:MAX_PDF_PAGES], 1):
            try:
                layout = page.dedupe_chars()
                text = layout.extract_text(layout=True) or ""
                visible_chars = sum(c.isalnum() for c in text)
                if (visible_chars < 40 and page.images) or "\ufffd" in text:
                    if ocr_count < MAX_OCR_PAGES:
                        ocr_count += 1
                        try:
                            resolution = min(300, math.floor(2450 * 72 / max(page.width, page.height, 1)))
                            ocr = recognize_image(page.to_image(resolution=max(1, resolution)).original)
                            if sum(c.isalnum() for c in ocr) > visible_chars:
                                document.add(f"page {index} (OCR)", ocr)
                                continue
                        except (OSError, ValueError, subprocess.SubprocessError):
                            pass
                    skipped_ocr.append(index)
                tables = layout.find_tables() if visible_chars else []
                if tables:
                    for table in tables:
                        layout = layout.outside_bbox(table.bbox)
                    text = layout.extract_text(layout=True) or ""
                document.add(f"page {index}", text)
                for number, table in enumerate(tables, 1):
                    document.add(f"page {index}, table {number}", table_text(table.extract()))
            except (ValueError, IndexError, TypeError, OSError):
                page_errors.append(index)
            finally:
                page.close()
            if document.remaining <= 0:
                document.warnings.append("Remaining PDF content may be omitted at the extracted-text limit.")
                break
        if len(pdf.pages) > MAX_PDF_PAGES:
            document.warnings.append(f"Only the first {MAX_PDF_PAGES} of {len(pdf.pages)} pages were processed.")
        if skipped_ocr:
            pages = ", ".join(map(str, skipped_ocr))
            document.warnings.append(f"OCR did not recover reliable text on pages {pages}. Check Windows OCR languages and scan quality.")
        if page_errors:
            document.warnings.append("Could not extract pages " + ", ".join(map(str, page_errors)) + ".")


def extract_exe(document: ExtractedDocument, path: Path, data: bytes) -> None:
    if not data.startswith(b"MZ") or len(data) < 64:
        raise ValueError("The file does not have a Windows executable header.")
    offset = struct.unpack_from("<I", data, 60)[0]
    if offset < 64 or offset + 24 > len(data) or data[offset:offset + 4] != b"PE\0\0":
        raise ValueError("The executable has an invalid PE header.")
    machine = struct.unpack_from("<H", data, offset + 4)[0]
    architecture = {0x14C: "x86", 0x8664: "x64", 0xAA64: "ARM64", 0x1C4: "ARM"}.get(machine, f"0x{machine:04X}")
    info = {"Size in bytes": len(data), "Architecture": architecture, "SHA-256": hashlib.sha256(data).hexdigest()}
    try:
        info.update(json.loads(windows_inspect(EXE_SCRIPT, path, 25)))
    except (OSError, ValueError, subprocess.SubprocessError):
        document.warnings.append("Windows could not read version resources or verify the Authenticode signature.")
    document.add("executable metadata", "\n".join(f"{key}: {value}" for key, value in info.items() if value not in ("", None)))


def extract_attachment(path: Path, data: bytes) -> ExtractedDocument:
    document = ExtractedDocument()
    suffix = path.suffix.lower()
    try:
        if suffix == ".pdf":
            extract_pdf(document, data)
        elif suffix == ".docx":
            extract_docx(document, data)
        elif suffix == ".exe":
            extract_exe(document, path, data)
        elif suffix in IMAGE_SUFFIXES:
            from PIL import Image

            with Image.open(io.BytesIO(data)) as image:
                document.add("image (OCR)", recognize_image(image))
        elif suffix == ".json":
            extract_json(document, data)
        elif suffix == ".csv":
            extract_csv(document, read_text(data))
        else:
            add_lines(document, read_text(data))
    except Exception as error:
        # Third-party parsers use format-specific exceptions for damaged or encrypted files.
        message = clean_text(str(error)).split("\n", 1)[0][:220]
        document.warnings.append(message or f"The {suffix} file could not be read.")
    if not document.sections and not document.warnings:
        document.warnings.append("No readable text was found.")
    return document
