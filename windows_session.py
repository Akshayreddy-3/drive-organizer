"""Track open Organizer tabs and the Tailscale connection made for this session."""
import json
import os
import subprocess
import threading
from pathlib import Path


def tailscale(*args):
    exe = Path(os.environ["ProgramFiles"]) / "Tailscale" / "tailscale.exe"
    if not exe.is_file():
        raise ValueError("Install Tailscale for Windows and sign in once.")
    result = subprocess.run([str(exe), *args], capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=25, creationflags=subprocess.CREATE_NO_WINDOW)
    if args[0] == "status":
        # A stopped client can return a nonzero status alongside valid JSON.
        return json.loads(result.stdout)["BackendState"]
    if result.returncode:
        raise ValueError("Tailscale could not " + ("connect" if args[0] == "up" else "disconnect")
                         + ". Open Tailscale and check its status.")


class WindowsSession:
    def __init__(self, enabled, busy, shutdown):
        self.enabled = enabled
        self.busy = busy
        self.shutdown = shutdown
        self.lock = threading.RLock()
        self.tabs = 0
        self.owned = False
        self.timer = None
        self.message = ""

    def connect(self):
        with self.lock:
            try:
                status = tailscale("status", "--json")
                if status == "Stopped":
                    tailscale("up", "--timeout=15s")
                    self.owned = True
                elif status != "Running":
                    raise ValueError("Open Tailscale and finish signing in, then retry.")
                self.message = "Connected."
            except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
                self.message = str(exc)

    def disconnect(self):
        with self.lock:
            if self.owned:
                tailscale("down")
                self.owned = False

    def opened(self):
        with self.lock:
            self.tabs += 1
            if self.timer:
                self.timer.cancel()
            if self.tabs == 1 and self.enabled():
                self.connect()

    def closed(self):
        with self.lock:
            self.tabs -= 1
            if not self.tabs and self.enabled():
                self.schedule_close()

    def schedule_close(self):
        self.timer = threading.Timer(8, self.close_if_idle)
        self.timer.daemon = True
        self.timer.start()

    def close_if_idle(self):
        with self.lock:
            if self.tabs or not self.enabled():
                return
            if self.busy():
                self.schedule_close()
            else:
                self.shutdown()
