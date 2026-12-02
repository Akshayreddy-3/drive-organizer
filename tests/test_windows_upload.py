import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import run_upload


class WindowsUploadTests(unittest.TestCase):
    def test_preview_prints_selected_folder_and_company_summary(self):
        with tempfile.TemporaryDirectory() as folder:
            for sender in ("Atlas", "Birch"):
                Path(folder, f"Example Co - From {sender}.pdf").touch()
            output = io.StringIO()
            with patch.object(run_upload, "BASE_FOLDER_ID", "sample-destination"), \
                 patch.object(sys, "argv", ["run_upload.py", "--preview", "--path", folder]), \
                 patch.object(sys, "platform", "win32"), patch.object(run_upload, "DriveClient"), \
                 patch.object(run_upload, "FolderNavigator"), patch.object(run_upload, "DataTracker"), \
                 patch("subprocess.run", side_effect=AssertionError("unexpected child process")), \
                 redirect_stdout(output):
                run_upload.main()
            log = output.getvalue()
            self.assertIn(f"Counting in: {folder} (2 items)", log)
            self.assertIn("Company Summary (Total Files)", log)
            self.assertIn("2 file(s) across 1 company", log)


class WindowsPickerTests(unittest.TestCase):
    def test_selection_cancel_and_failure(self):
        import app
        from pathlib import PureWindowsPath
        from subprocess import CompletedProcess

        for selected in (r"C:\Sample Scans\Café", ""):
            with self.subTest(selected=selected), patch.object(app.platform, "system", return_value="Windows"), \
                 patch.object(app, "Path", PureWindowsPath), patch.object(app.subprocess, "run") as picker:
                picker.return_value = CompletedProcess([], 0, selected, "")
                self.assertEqual(app.pick_folder(), PureWindowsPath(selected).as_posix() if selected else "")
                self.assertEqual(picker.call_args.kwargs["encoding"], "utf-8")
        with patch.object(app.platform, "system", return_value="Windows"), patch.object(app.subprocess, "run") as picker:
            picker.return_value = CompletedProcess([], 1, "", "Sample picker error")
            with self.assertRaisesRegex(ValueError, "Sample picker error"):
                app.pick_folder()
