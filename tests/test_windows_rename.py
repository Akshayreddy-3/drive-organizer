import io
import json
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import ai_pdf_renamer as renamer


class RenamePreviewTests(unittest.TestCase):
    def preview(self, platform, files, ocr, sender, vision=False):
        with tempfile.TemporaryDirectory() as folder:
            for name in files:
                Path(folder, name).touch()
            cache = Path(folder, "preview.json")
            output = io.StringIO()
            with patch.object(sys, "platform", platform), \
                 patch.object(sys, "argv", ["ai_pdf_renamer.py", folder, "--dry-run"]), \
                 patch.object(renamer, "CACHE_FILE", str(cache)), \
                 patch.object(renamer, "load_reference_list", return_value={"companies": [{"name": "Contoso Ltd"}]}), \
                 patch.object(renamer, "check_ollama", return_value={renamer.LOCAL_MODEL}), \
                 patch.object(renamer, "ollama_has_vision", return_value=vision), \
                 patch.object(renamer, "pdf_to_images", side_effect=lambda path: [Path(path).name]) as render, \
                 patch.object(renamer, "ocr_page", side_effect=ocr), \
                 patch.object(renamer, "extract_sender", side_effect=sender), redirect_stdout(output):
                renamer.main()
            self.assertEqual(sorted(p.name for p in Path(folder).glob("*.pdf")), sorted(files))
            self.assertEqual(render.call_count, len(files))
            return json.loads(cache.read_text(encoding="utf-8"))["results"], output.getvalue()

    def test_windows_reads_next_scan_while_waiting_for_sender_in_order(self):
        second_started = threading.Event()
        overlap = []

        def read(name):
            if name == "b.pdf":
                second_started.set()
            return ["Contoso Ltd", name]

        def sender(text, company, model):
            if "a.pdf" in text:
                overlap.append(second_started.wait(2))
            return "Northwind"

        results, log = self.preview("win32", ["b.pdf", "a.pdf"], read, sender)
        self.assertEqual(overlap, [True])
        self.assertEqual([r["original_file"] for r in results], ["a.pdf", "b.pdf"])
        self.assertEqual([r["new_filename"] for r in results],
                         ["Contoso Ltd - From Northwind.pdf", "Contoso Ltd - From Northwind (1).pdf"])
        self.assertIn("OCR", log)
        self.assertIn("matching + model", log)

    def test_windows_ocr_failure_reuses_correct_pages_for_vision_then_continues(self):
        def read(name):
            if name == "Contoso.pdf":
                raise ValueError("unreadable text")
            return ["Contoso Ltd"]

        with patch.object(renamer, "extract_sender_vision", return_value="Example Bank") as vision:
            results, _ = self.preview("win32", ["Contoso.pdf", "next.pdf"], read,
                                      lambda *args: "Northwind", vision=True)
        self.assertEqual(vision.call_args.args[0], ["Contoso.pdf"])
        self.assertEqual([r["sender"] for r in results], ["Example Bank", "Northwind"])

    def test_mac_keeps_sequential_preview(self):
        calls = []

        def read(name):
            calls.append(name)
            return ["Contoso Ltd"]

        def sender(*args):
            calls.append("model")
            return "Northwind"

        _, log = self.preview("darwin", ["a.pdf", "b.pdf"], read, sender)
        self.assertEqual(calls, ["a.pdf", "model", "b.pdf", "model"])
        self.assertNotIn("matching + model", log)
