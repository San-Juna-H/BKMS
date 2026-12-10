"""Resume-safe, local Korean PDF OCR using macOS Vision."""

import argparse
import concurrent.futures
import hashlib
import json
import platform
import queue
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

from .store import load_pages, open_database, store_page, validate_record


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("data/sample.pdf"))
    parser.add_argument("--database", type=Path, default=Path("data/draft.sqlite"))
    parser.add_argument("--work-dir", "--output", dest="output", type=Path, default=Path("data/ocr"))
    parser.add_argument("--dpi", type=int, default=400)
    parser.add_argument("--tile-size", type=int, default=2400)
    parser.add_argument("--overlap", type=int, default=192)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args(argv)
    if platform.system() != "Darwin":
        parser.error("Apple Vision OCR requires macOS.")
    if args.workers < 1 or args.dpi <= 0 or args.tile_size < 0 or args.overlap < 0:
        parser.error("Invalid OCR settings.")
    if args.tile_size and args.overlap >= args.tile_size:
        parser.error("Overlap must be smaller than tile size.")
    source = args.input.resolve(strict=True)
    output = args.output.resolve()
    database = args.database.resolve()
    swift = Path(__file__).resolve().with_name("ocr_pdf.swift")
    output.mkdir(parents=True, exist_ok=True)
    page_dir = output / "pages"
    log_dir = output / "logs"
    page_dir.mkdir(exist_ok=True)
    log_dir.mkdir(exist_ok=True)
    manifest_path = output / "manifest.json"
    fingerprint = {
        "source_sha256": sha256(source),
        "source_bytes": source.stat().st_size,
        "ocr_source_sha256": sha256(swift),
        "dpi": args.dpi,
        "tile_size": args.tile_size,
        "overlap": args.overlap if args.tile_size else 0,
        "languages": ["ko-KR", "en-US"],
        "language_correction": False,
        "macos_version": platform.mac_ver()[0],
    }
    previous = json.loads(manifest_path.read_text()) if manifest_path.exists() else None
    if previous and previous.get("fingerprint") != fingerprint:
        parser.error("Output belongs to a different PDF or OCR configuration. Use a new --output directory.")
    if not previous and any(page_dir.glob("page-*.json")):
        parser.error("Unidentified cached pages exist. Use a new --output directory.")
    started = time.monotonic()
    events = queue.Queue()
    with tempfile.TemporaryDirectory(prefix="bkms-ocr-") as build:
        binary = Path(build) / "ocr_pdf"
        subprocess.run(["swiftc", "-O", str(swift), "-o", str(binary)], check=True)
        info = json.loads(subprocess.check_output([str(binary), "--info", str(source)], text=True))
        total = info["page_count"]
        db = open_database(database, source, total)
        manifest = {
            "schema_version": 1,
            "source_file": source.name,
            "source_path": str(source),
            "page_count": total,
            "database": str(database),
            "table": "pages",
            "fingerprint": fingerprint,
            "workers": args.workers,
            "status": "running",
            "bbox_coordinates": "[x0,y0,x1,y1] in rendered pixels, origin top-left after PDF page rotation",
            "reading_order": "OCR lines sorted by top coordinate then left coordinate; not reconstructed table or drawing semantics",
            "confidence_note": "OCR engine score, not a calibrated probability of correctness",
        }
        write_json(manifest_path, manifest)
        stored = load_pages(db, fingerprint)
        ingested = []
        # Reuse any OCR files produced before switching to database storage.
        with db:
            for path in sorted(page_dir.glob("page-*.json")):
                cached = json.loads(path.read_text(encoding="utf-8"))
                page = cached["page_no"]
                if not 1 <= page <= total:
                    raise ValueError(f"Cached page is outside PDF: {page}")
                validate_record(cached, source.name, page)
                store_page(db, cached, fingerprint)
                stored[page] = cached
                ingested.append(path)
        for path in ingested:
            path.unlink()
        pending = []
        for page in range(1, total + 1):
            if page not in stored:
                pending.append(page)
        completed = total - len(pending)
        print(
            f"OCR pages={total} stored_in_db={completed} pending={len(pending)} workers={args.workers}",
            flush=True,
        )

        def worker(worker_id, pages):
            command = [
                str(binary),
                str(source),
                str(page_dir),
                str(args.dpi),
                str(args.tile_size),
                str(fingerprint["overlap"]),
                ",".join(map(str, pages)),
            ]
            with (log_dir / f"worker-{worker_id}.log").open("a", encoding="utf-8") as log:
                process = subprocess.Popen(
                    command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
                )
                try:
                    for line in process.stdout:
                        log.write(line)
                        log.flush()
                        events.put(line.strip())
                    return process.wait()
                finally:
                    if process.poll() is None:
                        process.terminate()
                        process.wait()

        chunks = [pending[i :: args.workers] for i in range(args.workers)]
        last_report = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = [pool.submit(worker, i, pages) for i, pages in enumerate(chunks) if pages]
            while any(not f.done() for f in futures) or not events.empty():
                try:
                    line = events.get(timeout=5)
                except queue.Empty:
                    continue
                if line.startswith("page="):
                    page = int(line.split()[0].split("=")[1])
                    path = page_dir / f"page-{page:04d}.json"
                    record = json.loads(path.read_text(encoding="utf-8"))
                    validate_record(record, source.name, page)
                    with db:
                        store_page(db, record, fingerprint)
                    path.unlink()
                    completed += 1
                elif line.startswith("ERROR"):
                    print(line, flush=True)
                if completed % 10 == 0 or time.monotonic() - last_report >= 30:
                    print(
                        f"progress={completed}/{total} elapsed={time.monotonic() - started:.1f}s latest={line}",
                        flush=True,
                    )
                    last_report = time.monotonic()
            failures = [f.result() for f in futures if f.result() != 0]
        if failures:
            manifest["status"] = "incomplete"
            write_json(manifest_path, manifest)
            raise RuntimeError("Some OCR workers failed; rerun to resume failed pages. See logs/.")

        saved = load_pages(db, fingerprint)
        records = []
        for page in range(1, total + 1):
            record = saved[page]
            validate_record(record, source.name, page)
            records.append(record)
        assert sha256(source) == fingerprint["source_sha256"], "Source PDF changed during OCR"
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        db.close()
        if not any(page_dir.iterdir()):
            page_dir.rmdir()
        page_quality = []
        for record in records:
            confidences = [line["confidence"] for line in record["lines"]]
            page_quality.append(
                {
                    "page_no": record["page_no"],
                    "characters": len(record["page_text"]),
                    "lines": len(confidences),
                    "median_confidence": statistics.median(confidences) if confidences else None,
                    "lines_below_0_5": sum(score < 0.5 for score in confidences),
                }
            )
        summary = {
            "page_count": total,
            "pages_with_text": sum(bool(r["page_text"]) for r in records),
            "empty_pages": [r["page_no"] for r in records if not r["page_text"]],
            "total_characters": sum(len(r["page_text"]) for r in records),
            "total_lines": sum(len(r["lines"]) for r in records),
            "page_quality": page_quality,
        }
        write_json(output / "summary.json", summary)
        manifest.update(
            status="complete",
            last_run_seconds=time.monotonic() - started,
            total_render_seconds=sum(r["render_seconds"] for r in records),
            total_ocr_seconds=sum(r["ocr_seconds"] for r in records),
        )
        write_json(manifest_path, manifest)
        print(
            json.dumps({k: v for k, v in summary.items() if k != "page_quality"}, ensure_ascii=False),
            flush=True,
        )
        print(f"DATABASE {database}\nTABLE pages ({total} rows)", flush=True)


if __name__ == "__main__":
    main()
