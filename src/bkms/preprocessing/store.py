"""SQLite storage for one PDF, with one row per page and transactional OCR updates."""

import json
import sqlite3
from datetime import UTC, datetime


def validate_record(record, source_name, page_no):
    assert record["page_no"] == page_no and record["status"] == "ok"
    assert record["source_file"] == source_name
    assert record["page_text"] == "\n".join(line["text"] for line in record["lines"])
    for line in record["lines"]:
        x0, y0, x1, y1 = line["bbox"]
        assert -1 <= x0 < x1 <= record["image_width"] + 1
        assert -1 <= y0 < y1 <= record["image_height"] + 1
        assert 0 <= line["confidence"] <= 1


PAGE_SCHEMA = """CREATE TABLE pages (
    page_id INTEGER PRIMARY KEY,
    page_no INTEGER NOT NULL UNIQUE CHECK (typeof(page_no) = 'integer' AND page_no >= 1),
    drawing_no TEXT,
    title TEXT,
    page_text TEXT NOT NULL DEFAULT '',
    ocr_lines TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(ocr_lines)),
    ocr_metadata TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(ocr_metadata)),
    ocr_status TEXT NOT NULL DEFAULT 'pending' CHECK (ocr_status IN ('pending','ok')),
    ocr_updated_at TEXT
)"""


def open_database(path, source, page_count):
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        if tables - {"pages"}:
            raise ValueError("Expected a single pages table. Use a new --database path.")
        connection.execute("BEGIN IMMEDIATE")
        with connection:
            if "pages" not in tables:
                connection.execute(PAGE_SCHEMA)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(pages)")}
            if "source_file_id" in columns:
                raise ValueError("Unsupported pages schema. Use a new --database path.")
            page_numbers = [
                row[0] for row in connection.execute("SELECT page_no FROM pages ORDER BY page_no")
            ]
            if not page_numbers:
                connection.executemany(
                    "INSERT INTO pages(page_id, page_no) VALUES (?, ?)",
                    ((n, n) for n in range(1, page_count + 1)),
                )
            elif page_numbers != list(range(1, page_count + 1)):
                raise ValueError("The page rows do not match the source PDF's page count.")
            additions = {
                "page_text": "TEXT NOT NULL DEFAULT ''",
                "ocr_lines": "TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(ocr_lines))",
                "ocr_metadata": "TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(ocr_metadata))",
                "ocr_status": "TEXT NOT NULL DEFAULT 'pending' CHECK (ocr_status IN ('pending','ok'))",
                "ocr_updated_at": "TEXT",
            }
            for name, definition in additions.items():
                if name not in columns:
                    connection.execute(f"ALTER TABLE pages ADD COLUMN {name} {definition}")
            connection.execute("CREATE INDEX IF NOT EXISTS pages_drawing_no_idx ON pages(drawing_no)")
        return connection
    except BaseException:
        connection.close()
        raise


def store_page(connection, record, fingerprint):
    validate_record(record, record["source_file"], record["page_no"])
    metadata = {
        key: value
        for key, value in record.items()
        if key not in ("page_id", "page_no", "page_text", "lines", "status")
    }
    metadata["fingerprint"] = fingerprint
    metadata["source_sha256"] = fingerprint["source_sha256"]
    cursor = connection.execute(
        """UPDATE pages
        SET page_text=?, ocr_lines=?, ocr_metadata=?, ocr_status='ok', ocr_updated_at=?
        WHERE page_no=?""",
        (
            record["page_text"],
            json.dumps(record["lines"], ensure_ascii=False, separators=(",", ":")),
            json.dumps(metadata, ensure_ascii=False, separators=(",", ":")),
            datetime.now(UTC).isoformat(),
            record["page_no"],
        ),
    )
    if cursor.rowcount != 1:
        raise ValueError(f"Expected exactly one database row for page {record['page_no']}")


def load_pages(connection, fingerprint):
    records = {}
    for page_id, page_no, text, lines, metadata, status in connection.execute(
        "SELECT page_id, page_no, page_text, ocr_lines, ocr_metadata, ocr_status FROM pages ORDER BY page_no"
    ):
        if status != "ok":
            continue
        metadata = json.loads(metadata)
        prior_hash = metadata.get("source_sha256")
        if prior_hash and prior_hash != fingerprint["source_sha256"]:
            raise ValueError("Database contains OCR from a different PDF. Use a separate --database.")
        if metadata.get("fingerprint") != fingerprint:
            continue
        records[page_no] = {
            **metadata,
            "page_id": page_id,
            "page_no": page_no,
            "page_text": text,
            "lines": json.loads(lines),
            "status": status,
        }
    return records
