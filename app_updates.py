"""Download stable releases from the project's GitHub repository."""
import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.request import Request, urlopen

from utils.platform import data_dir

REPO = "Akshayreddy-3/drive-organizer"
ASSETS = {"darwin": "Drive-Organizer-Mac.dmg", "win32": "Drive-Organizer-Setup.exe"}
ROOT = Path(__file__).resolve().parent
VERSION = (ROOT / "packaging" / "VERSION").read_text().strip()
lock = threading.RLock()
phase = "idle"
message = ""
release = None
staged = None
last_check = 0.0


def snapshot():
    with lock:
        return dict(current=VERSION, version=release["version"] if release else None,
                    phase=phase, message=message, installed=bool(getattr(sys, "frozen", False)))


def open_update(request, timeout):
    if sys.platform == "win32":
        import truststore
        context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        return urlopen(request, timeout=timeout, context=context)
    return urlopen(request, timeout=timeout)


def latest():
    req = Request(f"https://api.github.com/repos/{REPO}/releases/latest",
                  headers={"Accept": "application/vnd.github+json", "User-Agent": "Drive-Organizer"})
    with open_update(req, timeout=15) as response:
        data = json.load(response)
    tag = data["tag_name"]
    if data.get("draft") or data.get("prerelease") or not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise ValueError("Unrecognized stable release.")
    version = tag[1:]
    if tuple(map(int, version.split("."))) <= tuple(map(int, VERSION.split("."))):
        return None
    name = ASSETS[sys.platform]
    url = f"https://github.com/{REPO}/releases/download/{tag}/{name}"
    for asset in data["assets"]:
        if asset["name"] == name and asset["browser_download_url"] == url:
            digest = asset.get("digest") or ""
            if re.fullmatch(r"sha256:[0-9a-f]{64}", digest) and asset["size"] > 0:
                return dict(version=version, name=name, url=url, digest=digest[7:], size=asset["size"])
    raise ValueError("The verified installer for this computer is unavailable.")


def download(info, folder):
    target = folder / info["name"]
    digest = hashlib.sha256()
    size = 0
    with open_update(info["url"], timeout=45) as response, target.open("xb") as output:
        while chunk := response.read(1024 * 1024):
            size += len(chunk)
            if size > info["size"]:
                raise ValueError("Unexpected download size.")
            output.write(chunk)
            digest.update(chunk)
    if size != info["size"] or digest.hexdigest() != info["digest"]:
        raise ValueError("Update verification failed.")
    return target


def start(action):
    global phase, message, last_check
    with lock:
        if phase in ("checking", "downloading", "installing", "ready"):
            return snapshot()
        if action == "download" and (not release or not getattr(sys, "frozen", False)):
            raise ValueError("Download updates from the installed app.")
        if action == "auto" and time.monotonic() - last_check < 3600 and last_check:
            return snapshot()
        phase = "downloading" if action == "download" else "checking"
        message = ""
        if action != "download":
            last_check = time.monotonic()
        threading.Thread(target=worker, args=(action,), daemon=True).start()
        return snapshot()


def worker(action):
    global release, phase, message, staged
    folder = None
    try:
        if action == "download":
            folder = Path(tempfile.mkdtemp(prefix="drive-organizer-update-"))
            target = download(release, folder)
            with lock:
                staged, phase = target, "ready"
        else:
            info = latest()
            with lock:
                release, phase = info, "available" if info else "current"
    except Exception as exc:
        if folder:
            shutil.rmtree(folder, ignore_errors=True)
        with lock:
            phase, message = "error", str(exc)


def install():
    global phase
    with lock:
        if phase != "ready" or not staged or not getattr(sys, "frozen", False):
            raise ValueError("Download an update first.")
        env = dict(os.environ, DO_UPDATE=str(staged), DO_PID=str(os.getpid()),
                   PYINSTALLER_RESET_ENVIRONMENT="1")
        exe = Path(sys.executable)
        if sys.platform == "darwin":
            bundle = exe.parents[2]
            if bundle.suffix != ".app" or not os.access(bundle.parent, os.W_OK):
                raise ValueError("Move Drive Organizer to a writable Applications folder first.")
            env.update(DO_APP=str(bundle), DO_VERSION=release["version"])
            command = ["/bin/sh", str(ROOT / "packaging" / "apply_update.sh")]
        else:
            env["DO_APP"] = str(exe)
            script = (
                '$ErrorActionPreference="Stop"; Wait-Process -Id $env:DO_PID -ErrorAction SilentlyContinue; '
                '$dir=Split-Path -LiteralPath $env:DO_APP; '
                '$p=Start-Process -FilePath $env:DO_UPDATE -ArgumentList '
                """('/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /NOCLOSEAPPLICATIONS /DIR="' + $dir + '"') """
                '-PassThru -Wait; if($p.ExitCode -ne 0){Write-Output "Installer exit $($p.ExitCode)"}; '
                'Start-Process -FilePath $env:DO_APP; Remove-Item -LiteralPath $env:DO_UPDATE'
            )
            command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]
        with open(Path(data_dir()) / "last-update.log", "w") as log:
            subprocess.Popen(command, env=env, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        phase = "installing"
