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
        class Page(str):
            def getextrema(self):
                return [(0, 255)] * 3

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
                 patch.object(renamer, "pdf_to_images", side_effect=lambda path: [Page(Path(path).name)]) as render, \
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


class WindowsPreviewQualityTests(unittest.TestCase):
    def test_exact_letterhead_requires_independent_recipient_and_no_competing_agency(self):
        company = "Contoso Ltd"
        with patch.object(sys, "platform", "win32"), patch.object(renamer, "ollama_chat") as chat:
            for header, sender in renamer.AGENCY_HEADERS.items():
                self.assertEqual(renamer.extract_sender(f"{header.upper()}\n123 Main Street\n{company}", company), sender)
            chat.assert_not_called()
        for lines in (["IRS", company], ["Internal Revenue Service", "Other Company"],
                      ["Internal Revenue Service", "Indiana Department of Revenue", company],
                      ["Notice", "Subject", "References", "Internal Revenue Service", company]):
            self.assertIsNone(renamer.agency_sender(lines, company))

    def test_return_address_evidence_in_first_request(self):
        letter = "\n".join(["Notice"] * 16 + ["Northwind Utilities", "PO Box 234"] + ["Terms"] * 30)
        answer = {"sender": "Northwind", "sender_as_printed": "Northwind Utilities"}
        with patch.object(sys, "platform", "win32"), patch.object(renamer, "ollama_chat", return_value=answer) as chat:
            self.assertEqual(renamer.extract_sender(letter, "Contoso Ltd"), "Northwind")
            chat.assert_called_once()
            self.assertIn("Northwind Utilities\nPO Box 234", chat.call_args.args[0]["messages"][0]["content"])

    def test_blank_page_skipped_but_faint_text_kept(self):
        blank = renamer.Image.new("RGB", (40, 40), "white")
        faint = blank.copy()
        faint.putpixel((10, 10), (230, 230, 230))
        with patch.object(renamer, "pdf_to_images", return_value=[blank, faint]), \
             patch.object(renamer, "ocr_page", return_value=["Notice"]) as ocr:
            text, images, error, _ = next(renamer.windows_preview_scans(".", ["test.pdf"], True))
        ocr.assert_called_once_with(faint)
        self.assertEqual((text, images, error), ("Notice", [faint], None))

    def test_recipient_keeps_full_page_and_sender_has_short_timeout(self):
        import base64
        page = renamer.Image.new("RGB", (1600, 2000), "white")
        calls = []

        def reply(req, timeout):
            msg = json.loads(req.data)["messages"][0]
            if "images" not in msg:
                calls.append(("text", timeout))
                raise TimeoutError()
            with renamer.Image.open(io.BytesIO(base64.b64decode(msg["images"][0]))) as img:
                calls.append((img.size, timeout))
            if timeout <= 30:
                raise TimeoutError()
            return io.BytesIO(json.dumps({"message": {"content": json.dumps({"recipient": "Contoso Ltd"})}}).encode())

        with patch.object(sys, "platform", "win32"), patch.object(renamer.urllib.request, "urlopen", reply):
            names = renamer.name_index([{"name": "Contoso Ltd"}])
            self.assertEqual(renamer.read_recipient("invoice", "", names, True, [page]), ("Contoso Ltd", "vision model"))
            self.assertEqual(renamer.extract_sender_vision([page], "Contoso Ltd"), "UNKNOWN")
        self.assertEqual(calls[:2], [("text", 600), ((1600, 2000), 600)])
        self.assertEqual(calls[2][0], (1024, 1280))
        self.assertTrue(0 < calls[2][1] <= 30)
        self.assertEqual(renamer.WINDOWS_SENDER_TIMEOUT, 30)
        self.assertEqual(page.size, (1600, 2000))

    def test_apply_unknown_sender_but_leave_unmatched_company_alone(self):
        with tempfile.TemporaryDirectory() as folder:
            known, unknown = Path(folder, "a.pdf"), Path(folder, "b.pdf")
            known.write_bytes(b"known")
            unknown.write_bytes(b"unknown")
            pages = [renamer.Image.new("RGB", (40, 40), "black")]
            stages = []

            def chat(body, stage, **kwargs):
                stages.append(stage)
                if stage == "sender vision":
                    raise TimeoutError()
                return {}

            with patch.object(sys, "platform", "win32"), \
                 patch.object(renamer, "CACHE_FILE", str(Path(folder, "cache.json"))), \
                 patch.object(renamer, "load_reference_list", return_value={"companies": [{"name": "Contoso Ltd"}]}), \
                 patch.object(renamer, "check_ollama", return_value={renamer.LOCAL_MODEL}), \
                 patch.object(renamer, "ollama_has_vision", return_value=True), \
                 patch.object(renamer, "pdf_to_images", return_value=pages), \
                 patch.object(renamer, "ocr_page", side_effect=[["Contoso Ltd"], ["Invoice"]]), \
                 patch.object(renamer, "ollama_chat", side_effect=chat), redirect_stdout(io.StringIO()) as output:
                with patch.object(sys, "argv", ["rename", folder, "--dry-run"]):
                    renamer.main()
                self.assertTrue(known.exists())
                self.assertIn("recipient not found", output.getvalue())
                renamer.apply_cached_renames(folder)
            self.assertEqual(stages, ["sender text", "sender vision", "recipient text model", "recipient vision model"])
            self.assertEqual(Path(folder, "Contoso Ltd - From UNKNOWN.pdf").read_bytes(), b"known")
            self.assertEqual(unknown.read_bytes(), b"unknown")

    def test_all_unresolved_preview_supersedes_old_plan(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(sys, "platform", "win32"), \
             patch.object(renamer, "CACHE_FILE", str(Path(folder, "preview.json"))), redirect_stdout(io.StringIO()):
            original = Path(folder, "a.pdf")
            original.touch()
            renamer.save_rename_cache(folder, [{"original_file": original.name, "company": "Contoso Ltd", "sender": "IRS"}])
            renamer.save_rename_cache(folder, [{"original_file": original.name, "error": "recipient not found"}])
            renamer.apply_cached_renames(folder)
            self.assertTrue(original.exists())

    def test_sender_wait_is_bounded_even_when_transport_blocks(self):
        release = threading.Event()
        page = renamer.Image.new("RGB", (40, 40), "black")

        def slow_reply(body, stage, **kwargs):
            release.wait(2)
            return {"sender": "Late answer"}

        try:
            with patch.object(sys, "platform", "win32"), patch.object(renamer, "WINDOWS_SENDER_TIMEOUT", 0.05), \
                 patch.object(renamer, "ollama_chat", slow_reply):
                self.assertEqual(renamer.extract_sender_vision([page], "Contoso Ltd"), "UNKNOWN")
        finally:
            release.set()

    def test_first_page_success_skips_second_and_retry_shares_deadline(self):
        pages = [renamer.Image.new("RGB", (64, 64), color) for color in ("red", "blue")]
        with patch.object(sys, "platform", "win32"), patch.object(renamer, "ollama_chat") as chat:
            chat.return_value = {"sender": "Northwind"}
            self.assertEqual(renamer.extract_sender_vision(pages, "Contoso"), "Northwind")
            chat.assert_called_once()
            chat.reset_mock()
            chat.side_effect = [{"sender": "UNKNOWN"}, {"sender": "Northwind"}]
            self.assertEqual(renamer.extract_sender_vision(pages, "Contoso"), "Northwind")
            first, second = chat.call_args_list
            self.assertEqual(first.kwargs["deadline"], second.kwargs["deadline"])
            images = [call.args[0]["messages"][0]["images"] for call in (first, second)]
            self.assertEqual([len(group) for group in images], [1, 1])
            self.assertNotEqual(*images)

    def test_mac_sends_both_pages_in_one_request(self):
        pages = [renamer.Image.new("RGB", (64, 64), color) for color in ("red", "blue")]
        with patch.object(sys, "platform", "darwin"), patch.object(renamer, "ollama_chat") as chat:
            chat.return_value = {"sender": "Northwind"}
            self.assertEqual(renamer.extract_sender_vision(pages, "Contoso"), "Northwind")
            chat.assert_called_once()
            self.assertEqual(len(chat.call_args.args[0]["messages"][0]["images"]), 2)
            self.assertEqual(chat.call_args.kwargs, {})
