import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
import app_updates as updates


class UpdateTests(unittest.TestCase):
    @unittest.skipUnless(updates.sys.platform == "win32", "Windows native certificate store")
    def test_windows_update_checks_certificates_and_hostnames(self):
        import ssl
        import truststore
        with patch.object(updates, "urlopen") as fetch:
            updates.open_update("https://api.github.com", timeout=15)
        context = fetch.call_args.kwargs["context"]
        self.assertIsInstance(context, truststore.SSLContext)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_stable_release_requires_matching_asset_and_hash(self):
        for platform, name in updates.ASSETS.items():
            asset = dict(name=name, browser_download_url=f"https://github.com/{updates.REPO}/releases/download/v1.10.0/{name}",
                         size=42, digest="sha256:" + "a" * 64)
            data = dict(tag_name="v1.10.0", assets=[asset])
            with self.subTest(platform=platform), patch.object(updates.sys, "platform", platform), \
                 patch.object(updates, "VERSION", "1.9.0"), patch.object(updates, "open_update") as fetch:
                fetch.side_effect = lambda *a, **kw: io.BytesIO(json.dumps(data).encode())
                self.assertEqual(updates.latest()["version"], "1.10.0")
                asset["digest"] = None
                with self.assertRaises(ValueError):
                    updates.latest()
                data["tag_name"] = "v1.8.0"
                self.assertIsNone(updates.latest())

    def test_download_rejects_corrupt_and_truncated_content(self):
        info = dict(url="https://example.test/update", size=4, name="installer", digest=hashlib.sha256(b"demo").hexdigest())
        for payload in (b"demo", b"oops", b"x", b"extra"):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as tmp, \
                 patch.object(updates, "urlopen", return_value=io.BytesIO(payload)):
                if payload == b"demo":
                    self.assertEqual(updates.download(info, Path(tmp)).read_bytes(), payload)
                else:
                    with self.assertRaises(ValueError):
                        updates.download(info, Path(tmp))

    def test_active_job_blocks_restart(self):
        with patch.dict(app.job, running=True), patch.object(updates, "install") as install:
            with self.assertRaisesRegex(ValueError, "current job"):
                app.AppHandler._handle(None, "/api/updates", {"action": "install"})
            install.assert_not_called()
