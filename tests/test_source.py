import hashlib
import json

import pymupdf
import pytest

from bkms.source import PageSource


def test_resolves_noncontiguous_ids_and_checks_pdf_fingerprint(tmp_path, pages):
    path = tmp_path / "sample.pdf"
    doc = pymupdf.open()
    doc.new_page(width=100, height=200)
    doc.new_page(width=120, height=240).set_rotation(90)
    doc.save(path)
    doc.close()
    pages["ocr_metadata"] = json.dumps({"source_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    source = PageSource(path, pages, dpi=72)
    try:
        image = source.image({"section_page_id": 30}, "section_page_id")
        pixmap = pymupdf.Pixmap(image)
        assert (pixmap.width, pixmap.height) == (240, 120)
        assert source.image({"page_id": 30}) == image
    finally:
        source.close()
    assert not image.exists()
    pages["ocr_metadata"] = json.dumps({"source_sha256": "wrong"})
    with pytest.raises(ValueError, match="does not match"):
        PageSource(path, pages)


@pytest.mark.parametrize("value", [10.9, "10", True, None])
def test_source_does_not_coerce_invalid_ids_to_another_page(tmp_path, pages, value):
    path = tmp_path / "blank.pdf"
    with pymupdf.open() as doc:
        doc.new_page()
        doc.new_page()
        doc.save(path)
    source = PageSource(path, pages, dpi=72)
    try:
        with pytest.raises((TypeError, ValueError)):
            source.page({"page_id": value})
        assert source.cache == {}
    finally:
        source.close()
