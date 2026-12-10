"""Read the existing page rows and resolve virtual page evidence by primary key."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
from numbers import Integral
from pathlib import Path

import pandas as pd
import pymupdf


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def load_pages(database):
    uri = Path(database).resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        pages = pd.read_sql_query(
            "SELECT page_id,page_no,drawing_no,title,page_text,ocr_metadata,ocr_status FROM pages ORDER BY page_no",
            conn,
        )
    validate_pages(pages)
    return pages


def validate_pages(pages):
    if pages.empty or pages.page_id.duplicated().any() or pages.page_no.duplicated().any():
        raise ValueError("Expected nonempty, uniquely identified pages from a single PDF")
    for row in pages.to_dict("records"):
        if (
            any(
                not isinstance(row[key], Integral) or isinstance(row[key], bool)
                for key in ("page_id", "page_no")
            )
            or row["page_no"] < 1
        ):
            raise ValueError("page_id must be an integer and page_no a positive integer")


class PageSource:
    def __init__(self, pdf_path, pages, dpi=300):
        validate_pages(pages)
        if not 72 <= dpi <= 600:
            raise ValueError("DPI must be between 72 and 600")
        self.path, self.dpi = Path(pdf_path).resolve(), dpi
        self.sha256 = sha256_file(self.path)
        self.pages = {int(r["page_id"]): r for r in pages.to_dict("records")}
        for row in self.pages.values():
            metadata = json.loads(row["ocr_metadata"] or "{}")
            expected = metadata.get("source_sha256") or metadata.get("fingerprint", {}).get("source_sha256")
            if expected and expected != self.sha256:
                raise ValueError(f"PDF does not match OCR source for page {row['page_id']}")
        self.document = pymupdf.open(self.path)
        if any(not 1 <= int(r["page_no"]) <= len(self.document) for r in self.pages.values()):
            self.document.close()
            raise ValueError("Page number outside the supplied PDF")
        self.temp = tempfile.TemporaryDirectory(prefix="bkms-pages-")
        self.cache = {}

    def page(self, row, page_key="page_id"):
        if page_key not in row or row[page_key] is None:
            raise ValueError(
                f"Cannot resolve page_image without {page_key}; specify the source key explicitly"
            )
        key = row[page_key]
        if not isinstance(key, Integral) or isinstance(key, bool):
            raise TypeError("page_image requires an integer page identifier")
        return self.pages[key]

    def image(self, row, page_key="page_id"):
        page = self.page(row, page_key)
        key = page["page_id"]
        if key not in self.cache:
            path = Path(self.temp.name) / f"page-{page['page_no']}.png"
            self.document[int(page["page_no"]) - 1].get_pixmap(dpi=self.dpi, alpha=False).save(path)
            self.cache[key] = path
        return self.cache[key]

    def close(self):
        self.document.close()
        self.temp.cleanup()
