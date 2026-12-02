"""Store attachments locally and select source excerpts for the current question."""

import hashlib
import json
import re
import sqlite3
import tempfile
from collections import Counter, deque
from contextlib import closing, contextmanager
from pathlib import Path

from step_desklet.core.document_extract import (
    IMAGE_SUFFIXES, MAX_FILES, ExtractedDocument, attachment_limit, extract_attachment, inspect_attachment,
)


ATTACHMENT_SCHEMA = """
    CREATE TABLE IF NOT EXISTS attachment_files (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, digest TEXT NOT NULL, size INTEGER NOT NULL,
        content BLOB NOT NULL, sections TEXT NOT NULL, warnings TEXT NOT NULL,
        UNIQUE(name, digest)
    );
    CREATE TABLE IF NOT EXISTS message_files (
        message INTEGER NOT NULL REFERENCES messages ON DELETE CASCADE,
        file INTEGER NOT NULL REFERENCES attachment_files ON DELETE CASCADE,
        position INTEGER NOT NULL, PRIMARY KEY(message, file)
    );
    CREATE INDEX IF NOT EXISTS message_files_file ON message_files(file);
    CREATE TRIGGER IF NOT EXISTS discard_unused_attachment
    AFTER DELETE ON message_files
    WHEN NOT EXISTS(SELECT 1 FROM message_files WHERE file=OLD.file)
    BEGIN
        DELETE FROM attachment_files WHERE id=OLD.file;
    END;
"""

MAX_TURN_BYTES = 160 * 1024 * 1024
MAX_CONTEXT_FILES = 8
MAX_CHUNK_CHARS = 1300
STOP_WORDS = set("a about an and are as at be can compare describe did do does explain file files for from give has "
                 "i in is it me more of on or please show summarize tell than that the their them these they this to "
                 "use was were what when where which who why will with would you".split())
DOCUMENT_REQUEST = re.compile(
    r"\b(?:attach(?:ment|ed|ments)?|document|pdf|docx|csv|page\s+\d+|"
    r"installer|executable|sha-?256|file metadata|text file|word document|those files)\b", re.I,
)
FOLLOWUP_REQUEST = re.compile(
    r"^(?:please\s+)?(?:(?:summari[sz]e|compare|explain|translate|quote|extract)"
    r"(?:\s+(?:it|them|this|that|these|those|the above)\b|\s*[?.!]?$)"
    r"|tell me more\b|what about\b|continue[.?!]?$|what else[.?!]?$)", re.I,
)
ACTION_REQUEST = re.compile(
    r"^(?:please\s+|(?:can|could|would) you\s+)*(?:open|launch|run|find|locate|set|clear|"
    r"create|install|download|delete|move|copy|rename|search the web)\b", re.I,
)


@contextmanager
def attachment_database(path):
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        yield db


def _require_pending(db, chat, message):
    if not db.execute("SELECT 1 FROM messages WHERE id=? AND chat=? AND state='pending'", (message, chat)).fetchone():
        raise RuntimeError("The attachment's chat turn is no longer active.")


def _link(db, message, file_id, position):
    db.execute("INSERT OR IGNORE INTO message_files(message, file, position) VALUES (?, ?, ?)",
               (message, file_id, position))


def import_attachments(db_path, chat, message, paths, reused_files, status, *, local_vision=False):
    """Extract immutable snapshots in the request worker, then link them to this turn."""
    problems = []
    used = 0
    if reused_files:
        with attachment_database(db_path) as db:
            _require_pending(db, chat, message)
            for position, file_id in enumerate(reused_files[:MAX_FILES]):
                row = db.execute("SELECT size FROM attachment_files WHERE id=?", (file_id,)).fetchone()
                if row:
                    used += row["size"]
                    _link(db, message, file_id, position)
                else:
                    problems.append("A previously attached file is no longer available.")
    for position, raw_path in enumerate(paths[:MAX_FILES - len(reused_files)], len(reused_files)):
        path = Path(raw_path)
        try:
            size = inspect_attachment(path)
            if used + size > MAX_TURN_BYTES:
                raise ValueError("The selected files exceed the combined 160 MB limit.")
            status(f"Reading attachment {position + 1}: {path.name}")
            with path.open("rb") as stream:
                data = stream.read(min(attachment_limit(path.suffix.lower()), MAX_TURN_BYTES - used) + 1)
            if not data or len(data) > min(attachment_limit(path.suffix.lower()), MAX_TURN_BYTES - used):
                raise ValueError("The file changed size while being attached.")
            used += len(data)
        except (OSError, ValueError) as error:
            problems.append(f"{path.name}: {error}")
            continue
        digest = hashlib.sha256(data).hexdigest()
        with attachment_database(db_path) as db:
            previous = db.execute("SELECT id FROM attachment_files WHERE name=? AND digest=?", (path.name, digest)).fetchone()
            if previous:
                _require_pending(db, chat, message)
                _link(db, message, previous["id"], position)
                continue
        if local_vision and path.suffix.lower() in IMAGE_SUFFIXES:
            extracted = ExtractedDocument()
        elif path.suffix.lower() == ".exe":
            with tempfile.TemporaryDirectory(prefix="lini-inspect-") as folder:
                snapshot = Path(folder) / "attachment.exe"
                snapshot.write_bytes(data)
                extracted = extract_attachment(snapshot, data)
        else:
            extracted = extract_attachment(path, data)
        with attachment_database(db_path) as db:
            _require_pending(db, chat, message)
            db.execute("""
                INSERT INTO attachment_files(name, digest, size, content, sections, warnings)
                VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(name, digest) DO NOTHING
            """, (path.name, digest, len(data), data,
                  json.dumps(extracted.sections, ensure_ascii=False), json.dumps(extracted.warnings, ensure_ascii=False)))
            file_id = db.execute("SELECT id FROM attachment_files WHERE name=? AND digest=?", (path.name, digest)).fetchone()[0]
            _link(db, message, file_id, position)
    return problems


def load_turn_images(db_path, chat, message):
    with attachment_database(db_path) as db:
        rows = db.execute("""
            SELECT f.id, f.name FROM messages m JOIN message_files mf ON m.id=mf.message
            JOIN attachment_files f ON f.id=mf.file WHERE m.chat=? AND m.id=? ORDER BY mf.position
        """, (chat, message)).fetchall()
        return [(row["name"], db.execute("SELECT content FROM attachment_files WHERE id=?", (row["id"],)).fetchone()[0])
                for row in rows if Path(row["name"]).suffix.lower() in IMAGE_SUFFIXES]


def load_documents(db_path, chat, message):
    with attachment_database(db_path) as db:
        # Return only the latest link to each local snapshot. Never load its binary data for a model request.
        rows = db.execute("""
            WITH relevant AS (
                SELECT mf.file, MAX(m.id) AS last_message
                FROM message_files mf JOIN messages m ON m.id=mf.message
                WHERE m.chat=? AND (m.id=? OR (m.state='done' AND m.context IS NOT NULL))
                GROUP BY mf.file
            )
            SELECT f.id, f.name, f.sections, f.warnings, r.last_message
            FROM relevant r JOIN attachment_files f ON f.id=r.file
            ORDER BY r.last_message DESC, f.id LIMIT ?
        """, (chat, message, MAX_CONTEXT_FILES))
        return [{**dict(row), "sections": json.loads(row["sections"]), "warnings": json.loads(row["warnings"])} for row in rows]


def _terms(text):
    return set(re.findall(r"[^\W_]{2,}", text.casefold())) - STOP_WORDS


def _chunks(document):
    for location, section in document["sections"]:
        start = 0
        while start < len(section):
            end = min(len(section), start + MAX_CHUNK_CHARS)
            if end < len(section):
                newline = section.rfind("\n", start + MAX_CHUNK_CHARS // 2, end)
                if newline != -1:
                    end = newline + 1
            fragment = section[start:end].strip("\n")
            if fragment.strip():
                yield location, fragment
            start = end


def _overview_indices(count):
    """Sample the beginning, end and intervening sections of long documents."""
    if not count:
        return
    yield 0
    if count == 1:
        return
    yield count - 1
    ranges = deque([(0, count - 1)])
    while ranges:
        left, right = ranges.popleft()
        if right - left > 1:
            middle = (left + right) // 2
            yield middle
            ranges.extend(((left, middle), (middle, right)))


def select_document_context(prompt, documents, message, *, explicit, budget):
    if not documents or (not explicit and ACTION_REQUEST.match(prompt)):
        return None
    names = [doc for doc in documents if doc["name"].casefold() in prompt.casefold()]
    fresh = [doc for doc in documents if doc["last_message"] == message]
    if explicit and not fresh:
        return None
    # A new upload can be compared with earlier files named in the same question.
    chosen = list({doc["id"]: doc for doc in [*fresh, *names]}.values())
    if fresh and len(chosen) == 1 and re.search(r"\b(?:previous|earlier|prior|compare|difference)\b", prompt, re.I):
        previous = next((doc for doc in documents if doc["last_message"] != message), None)
        if previous:
            chosen.append(previous)
    if not chosen:
        chosen = documents
    keywords = _terms(prompt)
    repeated_names = Counter(doc["name"].casefold() for doc in chosen)
    labels = {doc["id"]: (f"{doc['name']} (attachment {index})"
                         if repeated_names[doc["name"].casefold()] > 1 else doc["name"])
              for index, doc in enumerate(chosen, 1)}
    candidates = []
    for doc in chosen:
        fragments = list(_chunks(doc))
        for index in _overview_indices(len(fragments)):
            location, fragment = fragments[index]
            candidates.append((doc["id"], labels[doc["id"]], location, fragment, _terms(fragment), index))
    frequency = Counter(word for _, _, _, _, words, _ in candidates for word in words & keywords)
    requested_pages = set(re.findall(r"\bpages?\s+(\d+)", prompt, re.I))
    document_request = DOCUMENT_REQUEST.search(prompt)
    if not (explicit or names or document_request or FOLLOWUP_REQUEST.match(prompt) or
            any(len(words & keywords) >= 2 for _, _, _, _, words, _ in candidates)):
        return None

    def score(candidate):
        _, _, location, _, words, _ = candidate
        page = re.match(r"page (\d+)\b", location)
        return (100 if page and page[1] in requested_pages else 0) + sum(
            1 / frequency[word] ** 0.5 for word in words & keywords
        )

    ranked = sorted(enumerate(candidates), key=lambda item: score(item[1]), reverse=True)
    warnings = [f"{labels[doc['id']]}: {warning}" for doc in chosen for warning in doc["warnings"]]
    if not explicit and not candidates and not warnings:
        return None
    excerpts = []
    used = 0
    seen_files = set()
    selected = set()
    for round_robin in (True, False):
        for index, (file_id, name, location, fragment, _, page_order) in ranked:
            if index in selected or (round_robin and file_id in seen_files):
                continue
            if requested_pages and not fresh and score(candidates[index]) < 100:
                continue
            entry = {"file": name, "location": location, "text": fragment}
            cost = len(json.dumps(entry, ensure_ascii=False))
            if used + cost > budget:
                continue
            used += cost
            excerpts.append((file_id, page_order, entry))
            selected.add(index)
            seen_files.add(file_id)
    if requested_pages and not excerpts:
        warnings.append("The requested pages had no readable text among the selected attachments.")
    order = {doc["id"]: position for position, doc in enumerate(chosen)}
    ordered = [entry for _, _, entry in sorted(excerpts, key=lambda record: (order[record[0]], record[1]))]
    return {"files": list(labels.values()), "excerpts": ordered, "warnings": warnings[:12],
            "partial": len(excerpts) < len(candidates)}
