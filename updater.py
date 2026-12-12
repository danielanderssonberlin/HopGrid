"""
HopGrid – Updates aus den GitHub-Releases.

    check()    fragt das neueste Release ab und liefert ein Update-Objekt oder None
    install()  lädt die passende Datei, prüft sie und tauscht die laufende App aus
    restart()  startet die neue Version mit denselben Argumenten

Nur die gebaute App (PyInstaller) tauscht sich selbst aus. Aus dem Quellcode
gestartet, wird nur auf das neue Release hingewiesen.

Prüfung des Downloads:
  - Herkunft: nur https://github.com/<REPO>/releases/download/…
  - SHA-256 aus der GitHub-API (Feld "digest"), wenn vorhanden
  - macOS: Signatur der neuen App muss dieselbe Anforderung erfüllen wie die laufende
    (eigenes Zertifikat "HopGrid Code Signing"), sonst kein Austausch
"""

import hashlib
import json
import os
import platform
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.request

from version import VERSION

REPO = "danielanderssonberlin/HopGrid"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases/latest"
DOWNLOAD_PREFIX = f"https://github.com/{REPO}/releases/download/"
CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000
USER_AGENT = f"HopGrid/{VERSION}"


class UpdateError(Exception):
    pass


def parse_version(text):
    parts = []
    for piece in str(text).strip().lstrip("vV").split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts + [0] * (3 - len(parts)))[:3]


def frozen():
    return bool(getattr(sys, "frozen", False))


def asset_name():
    if sys.platform == "win32":
        return "HopGrid.exe"
    if sys.platform == "darwin":
        arch = "arm64" if platform.machine() in ("arm64", "aarch64") else "x86_64"
        return f"HopGrid-macOS-{arch}.zip"
    return None


def app_bundle():
    """Pfad der laufenden HopGrid.app (macOS) bzw. der .exe (Windows)."""
    exe = os.path.realpath(sys.executable)
    if sys.platform == "darwin":
        marker = ".app/Contents/MacOS/"
        if marker in exe:
            return exe.split(marker)[0] + ".app"
        return None
    return exe


class Update:
    def __init__(self, version, url, size, sha256, notes):
        self.version = version
        self.url = url
        self.size = size
        self.sha256 = sha256
        self.notes = notes

    @property
    def can_install(self):
        return frozen() and self.url is not None and app_bundle() is not None


def _ssl_context():
    # Python von python.org (und damit die gebaute App) bringt keine CA-Liste mit
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/vnd.github+json"})
    return urllib.request.urlopen(req, timeout=timeout, context=_ssl_context())


def check():
    """Neues Release? Liefert Update oder None. Netzwerkfehler -> None."""
    try:
        with _get(API_LATEST) as resp:
            data = json.load(resp)
    except Exception:
        return None
    tag = str(data.get("tag_name", ""))
    if not tag or data.get("draft") or data.get("prerelease"):
        return None
    if parse_version(tag) <= parse_version(VERSION):
        return None
    wanted = asset_name()
    url = size = sha = None
    for asset in data.get("assets") or []:
        if asset.get("name") == wanted:
            url = str(asset.get("browser_download_url", ""))
            size = int(asset.get("size") or 0)
            digest = str(asset.get("digest") or "")
            if digest.startswith("sha256:"):
                sha = digest.split(":", 1)[1].lower()
            break
    if url and not url.startswith(DOWNLOAD_PREFIX):
        url = None
    return Update(tag.lstrip("vV"), url, size, sha, str(data.get("body") or "")[:2000])


def _download(update, dest, progress):
    hasher = hashlib.sha256()
    done = 0
    with _get(update.url, timeout=60) as resp, open(dest, "wb") as out:
        total = int(resp.headers.get("Content-Length") or update.size or 0)
        while True:
            chunk = resp.read(1 << 16)
            if not chunk:
                break
            out.write(chunk)
            hasher.update(chunk)
            done += len(chunk)
            if progress and total:
                progress(min(1.0, done / total))
    if update.size and done != update.size:
        raise UpdateError("Download unvollständig")
    if update.sha256 and hasher.hexdigest() != update.sha256:
        raise UpdateError("Prüfsumme stimmt nicht – Download verworfen")


def install(update, progress=None):
    """Lädt und ersetzt die App. Liefert den Pfad, der neu gestartet werden soll."""
    if not update.can_install:
        raise UpdateError("Automatisches Update nur in der installierten App möglich")
    target = app_bundle()
    if not os.access(os.path.dirname(target), os.W_OK):
        raise UpdateError(f"Keine Schreibrechte für {os.path.dirname(target)}")
    work = tempfile.mkdtemp(prefix="hopgrid-update-")
    try:
        if sys.platform == "win32":
            return _install_windows(update, target, work, progress)
        return _install_mac(update, target, work, progress)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _install_windows(update, exe, work, progress):
    new = os.path.join(work, "HopGrid.exe")
    _download(update, new, progress)
    folder = os.path.dirname(exe)
    staged = os.path.join(folder, "HopGrid.new.exe")
    old = os.path.join(folder, "HopGrid.old.exe")
    shutil.copyfile(new, staged)
    try:
        if os.path.exists(old):
            os.remove(old)
    except OSError:
        pass
    # Eine laufende .exe darf umbenannt, aber nicht überschrieben werden
    os.replace(exe, old)
    try:
        os.replace(staged, exe)
    except OSError:
        os.replace(old, exe)
        raise
    return exe


def _designated_requirement(path):
    out = subprocess.run(["codesign", "-d", "-r-", path], capture_output=True, text=True)
    for line in (out.stdout + out.stderr).splitlines():
        if line.startswith("designated =>"):
            return line.split("=>", 1)[1].strip()
    return None


def _install_mac(update, app, work, progress):
    archive = os.path.join(work, "HopGrid.zip")
    _download(update, archive, progress)
    unpacked = os.path.join(work, "unpacked")
    subprocess.run(["ditto", "-x", "-k", archive, unpacked], check=True, capture_output=True)
    new_app = os.path.join(unpacked, "HopGrid.app")
    if not os.path.isdir(new_app):
        raise UpdateError("Archiv enthält keine HopGrid.app")
    check = subprocess.run(["codesign", "--verify", "--deep", "--strict", new_app],
                           capture_output=True, text=True)
    if check.returncode != 0:
        raise UpdateError("Signatur der neuen Version ungültig")
    requirement = _designated_requirement(app)
    if requirement and "certificate" in requirement:
        same = subprocess.run(["codesign", "--verify", f"-R={requirement}", new_app],
                              capture_output=True, text=True)
        if same.returncode != 0:
            raise UpdateError("Neue Version ist nicht mit dem HopGrid-Zertifikat signiert")
    subprocess.run(["xattr", "-dr", "com.apple.quarantine", new_app], capture_output=True)

    old = app + ".old"
    shutil.rmtree(old, ignore_errors=True)
    os.rename(app, old)
    try:
        shutil.move(new_app, app)
    except Exception:
        shutil.rmtree(app, ignore_errors=True)
        os.rename(old, app)
        raise
    shutil.rmtree(old, ignore_errors=True)
    return app


def restart(path):
    """Neue Version starten (mit denselben Argumenten) – danach den eigenen Prozess beenden."""
    args = [a for a in sys.argv[1:] if not a.startswith("-psn_")]
    env = dict(os.environ)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"  # neue App nicht mit unseren Pfaden starten
    # Neu starten erst, wenn dieser Prozess weg ist (Port der Freigabe, Dock-Symbol)
    if sys.platform == "darwin":
        cmd = ["open", "-n", path] + (["--args"] + args if args else [])
        subprocess.Popen(["/bin/sh", "-c", 'sleep 2; exec "$@"', "sh"] + cmd,
                         start_new_session=True, env=env)
    else:
        line = 'ping -n 3 127.0.0.1 >nul & start "" ' + subprocess.list2cmdline([path] + args)
        flags = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(["cmd", "/c", line], creationflags=flags, close_fds=True, env=env)


def cleanup_old():
    """Rest des letzten Updates entfernen (Windows: HopGrid.old.exe)."""
    if not frozen():
        return
    target = app_bundle()
    if not target:
        return
    old = (os.path.join(os.path.dirname(target), "HopGrid.old.exe")
           if sys.platform == "win32" else target + ".old")
    try:
        if os.path.isdir(old):
            shutil.rmtree(old)
        elif os.path.exists(old):
            os.remove(old)
    except OSError:
        pass
