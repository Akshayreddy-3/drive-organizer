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


class WindowsOCRTests(unittest.TestCase):
    def test_windows_limits_detection_work_and_reuses_engine(self):
        with patch.object(sys, "platform", "win32"), \
             patch.object(renamer, "ocrmac", None), patch.object(renamer, "_rapid_engine", None), \
             patch.object(renamer, "windows_fast_ocr", side_effect=[[], RuntimeError("missing model")]), \
             patch.object(renamer, "numpy", create=True), patch.object(renamer, "RapidOCR", create=True) as engine:
            engine.return_value.return_value.txts = ["Northwind", "Contoso Ltd"]
            self.assertEqual(renamer.ocr_images(["page one", "page two"]),
                             "Northwind\nContoso Ltd\nNorthwind\nContoso Ltd")
            engine.assert_called_once()
            params = engine.call_args.kwargs["params"]
            self.assertEqual(params["Det.limit_type"], "max")
            self.assertEqual(params["Det.limit_side_len"], 1024)
            self.assertEqual(params["EngineConfig.onnxruntime.intra_op_num_threads"], 2)

    def test_fast_english_text_skips_rapidocr(self):
        lines = ["Northwind Utilities", "Contoso Ltd"]
        with patch.object(sys, "platform", "win32"), patch.object(renamer, "ocrmac", None), \
             patch.object(renamer, "windows_fast_ocr", return_value=lines), \
             patch.object(renamer, "_rapid_engine") as engine:
            self.assertEqual(renamer.ocr_page(None), lines)
            engine.assert_not_called()


class WindowsSenderTests(unittest.TestCase):
    def test_short_request_includes_signature_and_retries_with_body(self):
        letter = "\n".join(["Letterhead"] * 16 + ["Northwind Utilities"] + ["Payment"] * 36 + ["Signature"])
        prompts = []

        def reply(req, timeout):
            prompts.append(json.loads(req.data)["messages"][0]["content"])
            name = "Northwind Utilities" if len(prompts) == 2 else "UNKNOWN"
            answer = json.dumps({"sender": name, "sender_as_printed": name})
            return io.BytesIO(json.dumps({"message": {"content": answer}}).encode())

        with patch.object(sys, "platform", "win32"), patch.object(renamer.urllib.request, "urlopen", reply), \
             redirect_stdout(io.StringIO()) as log:
            self.assertEqual(renamer.extract_sender(letter, "Contoso Ltd"), "Northwind Utilities")
        self.assertEqual(len(prompts), 2)
        self.assertIn("Signature", prompts[0])
        self.assertNotIn("Northwind Utilities", prompts[0])
        self.assertIn("Northwind Utilities", prompts[1])
        self.assertEqual(log.getvalue().count("Ollama"), 2)
