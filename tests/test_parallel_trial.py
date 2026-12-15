"""Isolated preview trial. No real files, network access or application settings."""
import io
import multiprocessing
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import ai_pdf_renamer as r

COMPANIES = [{"name": "Fabrikam Holdings LLC"}, {"name": "Contoso Limited"}]


def make_scan(path, index):
    with r.fitz.open() as doc:
        page = doc.new_page(width=612, height=792)
        if index != 3:
            page.insert_text((48, 60), "Northwind Utilities", fontsize=20)
        page.insert_text((48, 120), COMPANIES[index % 2]["name"], fontsize=16)
        for row in range(20):
            page.insert_text((48, 180 + row * 24), f"Customer statement {index} item {row} for your records.", fontsize=11)
        raster = page.get_pixmap(matrix=r.fitz.Matrix(2, 2)).tobytes("png")
    with r.fitz.open() as scan:
        scan.new_page(width=612, height=792).insert_image((0, 0, 612, 792), stream=raster)
        scan.save(str(path))


def read(path):
    start = time.perf_counter()
    pages = r.pdf_to_images(str(path))
    if sys.platform == "win32":
        pages = [p for p in pages if not all(lo >= 250 and hi - lo <= 2 for lo, hi in p.getextrema())]
    return r.ocr_images(pages), time.perf_counter() - start


def trial(paths, parallel, slots):
    server = threading.Semaphore(slots)
    vision = threading.Lock()
    tracker = r.NameTracker()
    durations = []
    results = []

    def simulate(body, stage, **kwargs):
        with server:
            if stage == "sender vision":
                time.sleep(3)
                return {"sender": "Example Bank"}
            time.sleep(5)
            if "northwind" in body["messages"][0]["content"].lower():
                return {"sender": "Northwind Utilities", "sender_as_printed": "Northwind Utilities"}
            return {"sender": "UNKNOWN"}

    def identify(path, text, images=None):
        company, _ = r.match_company(path.name, text, COMPANIES)
        if not company:
            raise AssertionError(f"OCR missed company in {path.name}: {text[:110]}")
        sender = r.extract_sender(text, company)
        if sender == "UNKNOWN":
            with vision:
                sender = r.extract_sender_vision(images or r.pdf_to_images(str(path)), company)
        return company, sender

    def finish(path, pair):
        name = r.rename_pdf(str(path), *pair, dry_run=True, name_tracker=tracker)
        results.append((path.name, name))

    start = time.perf_counter()
    with patch.object(r, "ollama_chat", simulate), redirect_stdout(io.StringIO()):
        if parallel:
            # Separate processes isolate PyMuPDF and the native OCR engines.
            with ProcessPoolExecutor(2, mp_context=multiprocessing.get_context("spawn")) as pool, \
                 ThreadPoolExecutor(2) as models:
                jobs = []
                for path, (text, seconds) in zip(paths, pool.map(read, paths, buffersize=2)):
                    durations.append(seconds)
                    jobs.append((path, models.submit(identify, path, text)))
                for path, job in jobs:
                    finish(path, job.result())
        elif sys.platform == "win32":
            scans = r.windows_preview_scans(str(paths[0].parent), [p.name for p in paths], True)
            for path, (text, images, error, seconds) in zip(paths, scans):
                if error:
                    raise AssertionError(error)
                durations.append(seconds)
                finish(path, identify(path, text, images))
        else:
            for path in paths:
                text, seconds = read(path)
                durations.append(seconds)
                finish(path, identify(path, text))
    print(f"TRIAL parallel={parallel} server_slots={slots} elapsed={time.perf_counter()-start:.2f}s "
          f"mean_ocr={sum(durations)/len(paths):.2f}s files={len(results)}", flush=True)
    return results


class ParallelPreviewTrial(unittest.TestCase):
    def test_compare(self):
        with tempfile.TemporaryDirectory() as folder:
            paths = [Path(folder, f"scan_{i}.pdf") for i in range(6)]
            for i, path in enumerate(paths):
                make_scan(path, i)
            baseline = trial(paths, False, 1)
            self.assertEqual(len(baseline), len(paths))
            for i, (_, name) in enumerate(baseline):
                self.assertTrue(name.startswith(COMPANIES[i % 2]["name"] + " - From " +
                                                ("Example Bank" if i == 3 else "Northwind Utilities")), name)
            for slots in (1, 2):
                self.assertEqual(trial(paths, True, slots), baseline)
            self.assertEqual(sorted(Path(folder).iterdir()), paths)
            print("TRIAL identical preview names, order and duplicates. No files changed.", flush=True)
