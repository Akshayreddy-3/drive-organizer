#!/usr/bin/env python3
"""
app.py — Drive Organizer app (runs in your browser, on this computer only)

Start it with the packaged app (see BUILD.md), the launcher ("Drive Organizer.command"
on Mac, "Drive Organizer.bat" on Windows) or:  python3 app.py

Pages:
  Run       — rename scanned PDFs, upload to Drive (each with a preview first)
  History   — the upload tracker dashboard
  Settings  — your Drive destination link, your company list, Google sign-in, setup check

Each person's settings stay on their own computer: the Drive folder and scan folder
in .env, the company list encrypted in companies_reference.enc.
"""

import argparse
import csv
import io
import ipaddress
import json
import os
import platform
import plistlib
import re
import runpy
import subprocess
import sys
import threading
import urllib.request
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from dotenv import dotenv_values, set_key, unset_key

import time
from windows_session import WindowsSession
import app_updates
import secure_companies
from dashboard_server import DashboardHandler, PROJECT_DIR, load_tracker_data
from utils.platform import data_dir, get_desktop_path, setup_encoding

FROZEN = getattr(sys, "frozen", False)   # True in the packaged app (see BUILD.md), False when run from source
DATA_DIR = data_dir()                    # this user's settings and data; the project folder when run from source
ENV_FILE = os.path.join(DATA_DIR, ".env")
LOCAL_MODEL = "qwen3:4b"          # keep these four in sync with ai_pdf_renamer.py
VISION_MODEL = "gemma4:latest"
TEXT_ALIAS = "drive-organizer-text:latest"
VISION_ALIAS = "drive-organizer-vision:latest"


# ── Settings (.env) ──────────────────────────────────────────────────────────
def env() -> dict:
    return dotenv_values(ENV_FILE) if os.path.exists(ENV_FILE) else {}


def save_env(key: str, value: str):
    if not os.path.exists(ENV_FILE):
        open(ENV_FILE, "w").close()
    set_key(ENV_FILE, key, value)


def drive_folder_id(link: str):
    """Folder ID from a Drive folder link (or a bare ID); None if it isn't one."""
    link = link.strip()
    m = (re.search(r"/folders/([\w-]+)", link) or re.search(r"[?&]id=([\w-]+)", link)
         or re.fullmatch(r"([\w-]{10,})", link))
    return m.group(1) if m else None


DEFAULT_OLLAMA = "http://localhost:11434"


def is_private_host(host: str) -> bool:
    """True for addresses that stay on this computer or a private network: localhost, home/office
    networks, Tailscale (100.64.0.0/10 and *.ts.net), and plain machine names like 'mac-mini'."""
    if host == "localhost" or host.endswith((".local", ".ts.net")) or ("." not in host and ":" not in host):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip in ipaddress.ip_network("100.64.0.0/10")


def clean_ollama_url(text: str) -> str:
    """The server address in the form the renamer expects, or '' for 'use Ollama on this computer'.
    Raises ValueError with a readable message for anything it won't send letter text to."""
    text = text.strip()
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    try:
        parts = urlparse(text)
        port = parts.port
    except ValueError:
        raise ValueError("That doesn't look like a server address. Example: http://100.101.102.103:11434") from None
    host = parts.hostname
    if parts.scheme not in ("http", "https") or not host or parts.path not in ("", "/") or parts.query:
        raise ValueError("That doesn't look like a server address. Example: http://100.101.102.103:11434")
    if parts.scheme == "http" and not is_private_host(host):
        raise ValueError("That is an address on the public internet, and plain http would send your letters' "
                         "text unencrypted. Use the server's Tailscale address (starts with 100.) or name instead.")
    if port is None and parts.scheme == "http":
        port = 11434
    shown = f"[{host}]" if ":" in host else host
    return f"{parts.scheme}://{shown}" + (f":{port}" if port else "")


def set_ollama_url(text: str) -> str:
    """Save (or, when empty, remove) the server address in .env; returns what was saved."""
    url = clean_ollama_url(text)
    if url:
        save_env("OLLAMA_URL", url)
    elif os.path.exists(ENV_FILE):
        unset_key(ENV_FILE, "OLLAMA_URL")
    return url


def scan_folder() -> str:
    return env().get("SCAN_FOLDER") or str(get_desktop_path())


def clean_folder(text: str) -> str:
    """A typed or pasted folder in the form that is safe to keep in .env: forward slashes and no
    trailing separator. A Windows path ending in a backslash makes the rest of .env unreadable,
    and a network path (\\\\server\\share) is read back with a backslash missing."""
    text = text.strip().strip('"').strip()        # Windows "Copy as path" adds the quotes
    return Path(os.path.expanduser(text)).as_posix() if text else ""


LAUNCH_LABEL = "com.driveorganizer.app"


def autostart_path() -> str:
    """The file that makes this computer start the app at sign-in ('' where that isn't supported)."""
    if platform.system() == "Darwin":
        return os.path.expanduser(f"~/Library/LaunchAgents/{LAUNCH_LABEL}.plist")
    if platform.system() == "Windows":
        return os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu",
                            "Programs", "Startup", "Drive Organizer.vbs")
    return ""


def autostart_enabled() -> bool:
    path = autostart_path()
    return bool(path) and os.path.exists(path)


def app_command() -> list:
    """How to start this app: the packaged program itself, or python + app.py from source."""
    return [sys.executable] if FROZEN else [sys.executable, os.path.join(PROJECT_DIR, "app.py")]


def set_autostart(on: bool):
    """Turn 'start when I sign in' on or off for this user only (no administrator needed)."""
    path = autostart_path()
    if not path:
        raise ValueError("Starting automatically isn't available on this system.")
    if on and "/AppTranslocation/" in sys.executable:     # macOS runs a just-downloaded app from a temporary copy
        raise ValueError("Move Drive Organizer into your Applications folder and open it from there first.")
    if platform.system() == "Darwin":
        service = f"gui/{os.getuid()}/{LAUNCH_LABEL}"
        # A copy that macOS itself started at sign-in must not unload its own entry: that would stop
        # it in the middle of this request. It keeps running; the change applies from the next sign-in.
        started_by_macos = os.environ.get("XPC_SERVICE_NAME") == LAUNCH_LABEL
        if not started_by_macos:
            subprocess.run(["launchctl", "bootout", service], capture_output=True)     # replace any older copy
        if on:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                plistlib.dump({
                    "Label": LAUNCH_LABEL,
                    "ProgramArguments": app_command() + ["--no-open"],
                    "WorkingDirectory": DATA_DIR,
                    "RunAtLoad": True,
                    "KeepAlive": {"SuccessfulExit": False},      # restart if it crashes, not if it quits
                    "StandardOutPath": os.path.expanduser("~/Library/Logs/DriveOrganizer.log"),
                    "StandardErrorPath": os.path.expanduser("~/Library/Logs/DriveOrganizer.log"),
                }, f)
            started = None if started_by_macos else subprocess.run(
                ["launchctl", "bootstrap", f"gui/{os.getuid()}", path], capture_output=True, text=True)
            if started and started.returncode:
                os.remove(path)
                raise ValueError("macOS wouldn't start it: " + (started.stderr.strip() or "unknown error"))
        elif os.path.exists(path):
            os.remove(path)
    elif on:
        command = app_command()
        if command[0].lower().endswith("python.exe"):     # from source: pythonw shows no window
            command[0] = command[0][:-len("python.exe")] + "pythonw.exe"
        quoted = " ".join(f'""{part}""' for part in command)
        script = (f'Set s = CreateObject("WScript.Shell")\r\ns.CurrentDirectory = "{DATA_DIR}"\r\n'
                  f's.Run "{quoted} --no-open", 0, False\r\n')   # 0 = no window
        with open(path, "w", encoding="ascii", newline="") as f:
            f.write(script)
    elif os.path.exists(path):
        os.remove(path)


PICK_PROMPT = "Choose the folder with your scanned files"


def pick_folder() -> str:
    """Show the system's own folder chooser on this computer; '' if the user cancels."""
    system = platform.system()
    if system == "Darwin":
        cmd = ["osascript", "-e", f'POSIX path of (choose folder with prompt "{PICK_PROMPT}")']
    elif system == "Windows":
        cmd = ["powershell", "-NoProfile", "-STA", "-Command",
               "$ErrorActionPreference = 'Stop'; "
               "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
               "Add-Type -AssemblyName System.Windows.Forms; "
               "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
               f"$d.Description = '{PICK_PROMPT}'; "
               "$top = New-Object System.Windows.Forms.Form -Property @{TopMost = $true}; "
               "$top.ShowInTaskbar = $false; $top.Opacity = 0; $top.Show(); $top.Activate(); "
               "if ($d.ShowDialog($top) -eq 'OK') { [Console]::Out.Write($d.SelectedPath) }"]
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            raise ValueError(f"Folder picker failed. Paste the folder path instead. {result.stderr.strip()}")
        return clean_folder(result.stdout)
    else:
        raise ValueError("Type the folder path instead; there is no folder chooser on this system.")
    return clean_folder(subprocess.run(cmd, capture_output=True, text=True,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout)


def project_path(value, default_name: str) -> str:
    return os.path.join(DATA_DIR, value or default_name)   # absolute values pass through


def save_credentials(text: str):
    """Save the Google access file (credentials.json) chosen in Settings."""
    problem = "That isn't a Google access file. Choose the credentials.json you were given."
    try:
        data = json.loads(text)
    except ValueError:
        raise ValueError(problem) from None
    if not isinstance(data, dict) or not {"installed", "web"} & set(data):
        raise ValueError(problem)
    with open(project_path(env().get("CREDENTIALS_FILE"), "credentials.json"), "w", encoding="utf-8") as f:
        f.write(text)


# ── Company list ─────────────────────────────────────────────────────────────
def load_companies() -> list:
    """Raises RuntimeError if a saved list exists but can't be opened (missing or wrong key)."""
    return secure_companies.load_encrypted_reference(strict=True).get("companies", [])


def clean_companies(rows) -> list:
    """Validate what the Settings page sends; raises ValueError with a readable message."""
    if not isinstance(rows, list):
        raise ValueError("Expected a list of companies.")
    cleaned, seen = [], set()
    for row in rows:
        name = str(row.get("name", "")).strip() if isinstance(row, dict) else ""
        if not name:
            continue
        if name.lower() in seen:
            raise ValueError(f'"{name}" is in the list twice.')
        seen.add(name.lower())
        addresses = row.get("addresses", [])
        if not isinstance(addresses, list):
            raise ValueError(f'Addresses for "{name}" must be a list.')
        cleaned.append({"name": name,
                        "addresses": [str(a).strip() for a in addresses if str(a).strip()]})
    return cleaned


def parse_import(text: str) -> list:
    """Companies from a pasted/loaded file: this app's JSON, or CSV with the name in
    the first column and one address in each following column."""
    try:
        data = json.loads(text)
        return clean_companies(data.get("companies", []) if isinstance(data, dict) else data)
    except json.JSONDecodeError:
        pass
    merged = {}
    for i, row in enumerate(csv.reader(io.StringIO(text))):
        cells = [c.strip() for c in row]
        if not cells or not cells[0]:
            continue
        if i == 0 and cells[0].lower() in ("name", "company", "company name"):
            continue
        entry = merged.setdefault(cells[0].lower(), {"name": cells[0], "addresses": []})
        entry["addresses"] += [c for c in cells[1:] if c and c not in entry["addresses"]]
    return list(merged.values())


# ── Setup check ──────────────────────────────────────────────────────────────
def ollama_status(url: str) -> str:
    """'ready', 'no-model' or 'offline'."""
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/api/tags", timeout=2) as resp:
            names = {m["name"] for m in json.loads(resp.read()).get("models", [])}
    except Exception:
        return "offline"
    return "ready" if names & {TEXT_ALIAS, LOCAL_MODEL, f"{LOCAL_MODEL}:latest"} else "no-model"


# ── Models: chosen once on the server, so every computer that uses it switches together ──
def server_models(url: str) -> list:
    try:
        with urllib.request.urlopen(f"{url}/api/tags", timeout=5) as resp:
            return json.loads(resp.read()).get("models", [])
    except Exception:
        raise ValueError("Can't reach the model server. Check that it is on and Tailscale is connected.") from None


def model_choice(url: str) -> dict:
    """The server's models, and the ones chosen for reading text and pictures."""
    models = server_models(url)
    own = [m for m in models if m["name"] not in (TEXT_ALIAS, VISION_ALIAS)]

    def chosen(alias, default):
        digest = next((m.get("digest") for m in models if m["name"] == alias), None)
        if digest is None:
            return default
        return next((m["name"] for m in own if m.get("digest") == digest), default)

    return {"models": [{"name": m["name"], "vision": "vision" in (m.get("capabilities") or [])} for m in own],
            "text": chosen(TEXT_ALIAS, LOCAL_MODEL), "vision": chosen(VISION_ALIAS, VISION_MODEL)}


def choose_models(url: str, text: str, vision: str):
    """Point the two fixed names on the server at the chosen models (Ollama's copy shares the files)."""
    found = {m["name"]: m for m in model_choice(url)["models"]}
    if text not in found:
        raise ValueError("Pick a reading model from the list.")
    if not found.get(vision, {}).get("vision"):
        raise ValueError("Pick a picture model from the list (only models that can read pictures are shown).")
    for source, alias in ((text, TEXT_ALIAS), (vision, VISION_ALIAS)):
        req = urllib.request.Request(f"{url}/api/copy", data=json.dumps({"source": source, "destination": alias}).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=30).close()
        except Exception as err:
            raise ValueError(f"The server didn't save the choice: {err}") from None


def state() -> dict:
    e = env()
    folder_id = e.get("BASE_FOLDER_ID") or ""
    try:
        companies_count, companies_error = len(load_companies()), ""
    except RuntimeError as err:
        companies_count, companies_error = 0, str(err)
    return {
        "platform": platform.system(),
        "manage_tailscale": e.get("MANAGE_TAILSCALE") == "1",
        "tailscale_status": windows_session.message,
        "local_model": LOCAL_MODEL,
        "can_autostart": bool(autostart_path()),
        "autostart": autostart_enabled(),
        "scan_folder": scan_folder(),
        "drive_link": f"https://drive.google.com/drive/folders/{folder_id}" if folder_id else "",
        "companies_count": companies_count,
        "companies_error": companies_error,
        "has_credentials": os.path.exists(project_path(e.get("CREDENTIALS_FILE"), "credentials.json")),
        "signed_in": os.path.exists(project_path(e.get("TOKEN_FILE"), "token.json")),
        "ollama_url": e.get("OLLAMA_URL") or "",
        "ollama": ollama_status(e.get("OLLAMA_URL") or DEFAULT_OLLAMA),
    }


# ── Jobs: run the existing scripts and collect their output ─────────────────
ACTIONS = {
    "rename_preview": lambda folder: ["ai_pdf_renamer.py", folder, "--dry-run"],
    "rename_apply":   lambda folder: ["ai_pdf_renamer.py", folder, "--apply"],
    "upload_preview": lambda folder: ["run_upload.py", "--preview", "--path", folder],
    "upload":         lambda folder: ["run_upload.py", "--path", folder],
    "signin":         lambda folder: ["-c", "from src.drive_client import DriveClient; DriveClient()"],
}

job = {"action": None, "lines": [], "running": False, "code": None, "proc": None}
job_lock = threading.Lock()


def start_job(action: str, folder: str):
    """Start one action; raises ValueError (shown to the user) if it can't run."""
    if action not in ACTIONS:
        raise ValueError("Unknown action.")
    if action != "signin" and not os.path.isdir(folder):
        raise ValueError(f"Folder not found: {folder}")
    if action == "rename_preview" and not load_companies():
        raise ValueError("Your company list is empty. Add your companies in Settings first.")
    if action.startswith("upload") and not env().get("BASE_FOLDER_ID"):
        raise ValueError("No Drive destination yet. Add your Drive folder link in Settings first.")

    with job_lock:
        if app_updates.snapshot()["phase"] == "installing":
            raise ValueError("The app is restarting for an update.")
        if job["running"]:
            raise ValueError("Something is already running. Wait for it to finish or press Stop.")
        # .env is re-read here so a setting saved a moment ago applies to this run
        child_env = {**os.environ, **{k: v for k, v in env().items() if v is not None},
                     "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
        proc = subprocess.Popen([sys.executable] + ACTIONS[action](folder), cwd=DATA_DIR,
                                env=child_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        job.update(action=action, lines=[], running=True, code=None, proc=proc)

    def collect():
        for line in proc.stdout:
            job["lines"].append(line.rstrip("\n"))
        job.update(code=proc.wait(), running=False)

    threading.Thread(target=collect, daemon=True).start()


def quit_app():
    """Stop the app. The packaged app has no window to close, so the page has a Quit button."""
    if job["running"]:
        job["proc"].terminate()
    try:
        windows_session.disconnect()
    finally:
        os._exit(0)


windows_session = WindowsSession(
    lambda: env().get("MANAGE_TAILSCALE") == "1",
    lambda: job["running"] or app_updates.snapshot()["phase"] in ("downloading", "installing"),
    quit_app,
)


def serve_as_mac_app(server, url: str):
    """Packaged Mac app: serve in the background and let macOS tell us when the app is opened
    again while it is already running, so a second double-click brings the page back."""
    from AppKit import NSApplication, NSObject

    class Delegate(NSObject):
        def applicationShouldHandleReopen_hasVisibleWindows_(self, app, has_windows):
            webbrowser.open(url)
            return True

        def applicationWillTerminate_(self, notification):
            if job["running"]:
                job["proc"].terminate()

    threading.Thread(target=server.serve_forever, daemon=True).start()
    app = NSApplication.sharedApplication()
    delegate = Delegate.alloc().init()
    app.setDelegate_(delegate)
    app.run()


def run_script(argv: list):
    """Packaged app only: there is no separate python, so the app re-runs itself to run one
    of its own scripts ("ai_pdf_renamer.py <folder> --dry-run") or a one-line command ("-c ...")."""
    if argv[0] == "-c":
        exec(argv[1], {"__name__": "__main__"})
    else:
        sys.argv = argv
        runpy.run_module(os.path.basename(argv[0])[:-3], run_name="__main__")


class AppServer(ThreadingHTTPServer):
    """Only one copy of the app may hold the port, so a second start fails and hands over to the
    running one. Windows' "reuse address" and newer Pythons' "reuse port" would let it share."""
    allow_reuse_address = platform.system() != "Windows"
    allow_reuse_port = False


# ── HTTP ─────────────────────────────────────────────────────────────────────
class AppHandler(DashboardHandler):
    """The app's pages and API, on top of the tracker dashboard's routes."""

    def _is_local(self) -> bool:
        """Only answer requests addressed to this computer (blocks DNS-rebinding pages)."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host in ("localhost", "127.0.0.1"):
            return True
        self._send_json({"error": "Forbidden"}, status=403)
        return False

    def do_GET(self):
        if not self._is_local():
            return
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/app.html"):
            self.path = "/app.html"
            return SimpleHTTPRequestHandler.do_GET(self)
        if parsed.path == "/api/session" and platform.system() == "Windows":
            if self.headers.get("Sec-Fetch-Site") != "same-origin" or self.headers.get("Accept") != "text/event-stream":
                return self._send_json({"error": "Forbidden"}, status=403)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            windows_session.opened()
            try:
                self.wfile.write(b"event: connected\ndata: ready\n\n")
                while True:
                    self.wfile.write(b": open\n\n")
                    self.wfile.flush()
                    time.sleep(2)
            except OSError:
                pass
            finally:
                windows_session.closed()
            return
        if parsed.path == "/api/state":
            return self._send_json(state())
        if parsed.path == "/api/companies":
            try:
                return self._send_json({"companies": load_companies()})
            except RuntimeError as err:      # an unreadable list is an error, never an empty list
                return self._send_json({"error": str(err)}, status=500)
        if parsed.path == "/api/models":
            try:
                return self._send_json(model_choice(env().get("OLLAMA_URL") or DEFAULT_OLLAMA))
            except ValueError as err:
                return self._send_json({"error": str(err)}, status=400)
        if parsed.path == "/api/updates":
            return self._send_json(app_updates.snapshot())
        if parsed.path == "/api/job":
            since = int(parsed.query.split("=")[1]) if parsed.query.startswith("since=") else 0
            return self._send_json({"action": job["action"], "running": job["running"],
                                    "code": job["code"], "lines": job["lines"][since:]})
        if parsed.path == "/tracker_data.json":      # empty history instead of a 404 before the first upload
            return self._send_json(load_tracker_data())
        return super().do_GET()

    def do_POST(self):
        if not self._is_local():
            return
        # Other websites can't send JSON here without permission this server never gives
        if self.headers.get_content_type() != "application/json":
            return self._send_json({"error": "Forbidden"}, status=403)
        path = urlparse(self.path).path
        if path == "/api/updates" and self.headers.get("Origin") not in (
                None, "http://" + self.headers.get("Host", "")):
            return self._send_json({"error": "Forbidden"}, status=403)
        if path.startswith("/api/verify"):
            return super().do_POST()
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            self._send_json(self._handle(path, body))
        except (ValueError, RuntimeError) as e:      # bad input, or a company list that can't be opened
            self._send_json({"error": str(e)}, status=400)
        except Exception as e:
            self._send_json({"error": f"{type(e).__name__}: {e}"}, status=500)

    def _handle(self, path: str, body: dict) -> dict:
        if path == "/api/updates":
            action = body.get("action")
            if action in ("auto", "check", "download"):
                return app_updates.start(action)
            if action != "install":
                raise ValueError("Unknown update action.")
            with job_lock:
                if job["running"]:
                    raise ValueError("Finish the current job before restarting.")
                app_updates.install()
                threading.Timer(0.5, quit_app).start()
            return app_updates.snapshot()
        if path == "/api/settings":
            folder_id = drive_folder_id(body.get("drive_link", ""))
            if not folder_id:
                raise ValueError("That doesn't look like a Google Drive folder link. Open the folder "
                                 "in Drive and copy the address from the browser.")
            save_env("BASE_FOLDER_ID", folder_id)
        elif path == "/api/companies":
            companies = clean_companies(body.get("companies"))
            secure_companies.save_encrypted_reference({"companies": companies})
        elif path == "/api/companies/import":
            return {"companies": parse_import(body.get("text", ""))}
        elif path == "/api/run":
            folder = clean_folder(str(body.get("folder") or "")) or scan_folder()
            start_job(body.get("action"), folder)
            if body.get("action") != "signin":
                save_env("SCAN_FOLDER", folder)
        elif path == "/api/ollama":
            url = set_ollama_url(str(body.get("url", "")))
            return {"ok": True, "url": url, "status": ollama_status(url or DEFAULT_OLLAMA)}
        elif path == "/api/models":
            choose_models(env().get("OLLAMA_URL") or DEFAULT_OLLAMA, str(body.get("text", "")), str(body.get("vision", "")))
        elif path == "/api/credentials":
            save_credentials(str(body.get("text", "")))
        elif path == "/api/quit":
            threading.Timer(0.3, quit_app).start()       # after this answer has been sent
        elif path == "/api/tailscale" and platform.system() == "Windows":
            on = body.get("on")
            if not isinstance(on, bool):
                raise ValueError("Choose On or Off.")
            with windows_session.lock:
                if on:
                    save_env("MANAGE_TAILSCALE", "1")
                    windows_session.connect()
                else:
                    windows_session.disconnect()
                    save_env("MANAGE_TAILSCALE", "0")
                    windows_session.message = ""
        elif path == "/api/autostart":
            set_autostart(bool(body.get("on")))
        elif path == "/api/pick-folder":
            return {"folder": pick_folder()}
        elif path == "/api/stop":
            if job["running"]:
                job["proc"].terminate()
        elif path == "/api/signout":
            token = project_path(env().get("TOKEN_FILE"), "token.json")
            if os.path.exists(token):
                os.remove(token)
        else:
            raise ValueError("Not found")
        return {"ok": True}

    def log_message(self, format, *args):
        pass   # the page polls every second; don't flood the launcher window


def main():
    parser = argparse.ArgumentParser(description="Drive Organizer app")
    parser.add_argument("--port", type=int, default=8686)
    parser.add_argument("--no-open", action="store_true", help="Don't open the browser")
    parser.add_argument("--headless", action="store_true", help="Serve without a macOS desktop session")
    args = parser.parse_args()
    setup_encoding()

    url = f"http://localhost:{args.port}"
    try:
        server = AppServer(("127.0.0.1", args.port), AppHandler)   # this computer only
    except OSError:
        print(f"Drive Organizer is already running at {url}")
        if not args.no_open:
            webbrowser.open(url)
        return

    print(f"\n  📁 Drive Organizer is running at {url}")
    print("     Keep this window open while you use the app. Close it (or press Ctrl+C) to quit.\n")
    if not args.no_open:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    if FROZEN and platform.system() == "Darwin" and not args.headless:
        return serve_as_mac_app(server, url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if job["running"]:
            job["proc"].terminate()
        print("\n  👋 Drive Organizer stopped.\n")


if __name__ == "__main__":
    if FROZEN and len(sys.argv) > 1 and (sys.argv[1] == "-c" or sys.argv[1].endswith(".py")):
        run_script(sys.argv[1:])
    else:
        main()
