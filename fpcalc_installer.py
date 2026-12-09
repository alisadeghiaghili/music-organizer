#!/usr/bin/env python3
"""fpcalc_installer.py — silent background downloader for fpcalc binary"""

import os, sys, platform, zipfile, tarfile, tempfile, shutil, threading
import urllib.request
from pathlib import Path

from music_organizer.__about__ import __version__

# fpcalc is published as a GitHub release asset. The old acoustid.org/files
# path is dead (404) and broke the in-app "Enable fingerprinting" download, so
# all URLs are built from one verified base. Keep FPCALC_VERSION in sync when
# bumping. Integrity: downloads are HTTPS from the official acoustid/chromaprint
# release assets; the old FPCALC_HASHES table was never populated (every entry
# None → the "verification" was a no-op) and has been removed rather than
# shipping a fake guarantee.
FPCALC_VERSION = "1.6.1"
_FPCALC_BASE = f"https://github.com/acoustid/chromaprint/releases/download/v{FPCALC_VERSION}"

FPCALC_URLS = {
    ("Windows", "AMD64"):  f"{_FPCALC_BASE}/chromaprint-fpcalc-{FPCALC_VERSION}-windows-x86_64.zip",
    ("Windows", "x86"):    f"{_FPCALC_BASE}/chromaprint-fpcalc-{FPCALC_VERSION}-windows-x86_64.zip",
    ("Darwin",  "arm64"):  f"{_FPCALC_BASE}/chromaprint-fpcalc-{FPCALC_VERSION}-macos-arm64.tar.gz",
    ("Darwin",  "x86_64"): f"{_FPCALC_BASE}/chromaprint-fpcalc-{FPCALC_VERSION}-macos-x86_64.tar.gz",
    ("Linux",   "aarch64"):f"{_FPCALC_BASE}/chromaprint-fpcalc-{FPCALC_VERSION}-linux-arm64.tar.gz",
    ("Linux",   "x86_64"): f"{_FPCALC_BASE}/chromaprint-fpcalc-{FPCALC_VERSION}-linux-x86_64.tar.gz",
}


def get_download_url():
    system  = platform.system()
    machine = platform.machine()
    url = FPCALC_URLS.get((system, machine))
    if not url:
        for (s, _), u in FPCALC_URLS.items():
            if s == system:
                url = u
                break
    return url


def install_dir():
    """
    Returns the folder that contains the running exe (or script).
    Works correctly both when running as a PyInstaller onefile exe
    and when running as a plain .py script.
    """
    if getattr(sys, 'frozen', False):
        # PyInstaller sets sys.executable to the actual .exe path
        return Path(sys.executable).parent.resolve()
    # Normal script execution
    return Path(sys.argv[0]).parent.resolve()


def fpcalc_target():
    fname = "fpcalc.exe" if platform.system() == "Windows" else "fpcalc"
    return install_dir() / fname


def _archive_suffix(url):
    """Temp-file suffix for a release archive URL (.zip or .tar.gz)."""
    return ".zip" if url.lower().endswith(".zip") else ".tar.gz"


def _fetch_and_extract(progress_cb=None):
    """Download the fpcalc release archive and extract the binary.

    Returns the path of the installed binary. Raises on any failure — the
    caller (download_fpcalc) is responsible for turning exceptions into
    error_cb reports.
    """
    url = get_download_url()
    if not url:
        raise RuntimeError(
            f"No fpcalc binary available for "
            f"{platform.system()} {platform.machine()}"
        )

    req = urllib.request.Request(
        url, headers={"User-Agent": f"MusicOrganizer/{__version__}"}
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        total = int(resp.headers.get("Content-Length", 0))
        tmp = tempfile.NamedTemporaryFile(
            delete=False, suffix=_archive_suffix(url))
        downloaded = 0
        try:
            while True:
                data = resp.read(8192)
                if not data:
                    break
                tmp.write(data)
                downloaded += len(data)
                if progress_cb:
                    progress_cb(downloaded, total)
        finally:
            tmp_path = tmp.name
            tmp.close()

    target = fpcalc_target()
    fname = "fpcalc.exe" if platform.system() == "Windows" else "fpcalc"

    # Extract the fpcalc binary from the archive.
    try:
        if tmp_path.endswith(".zip"):
            with zipfile.ZipFile(tmp_path) as z:
                for name in z.namelist():
                    if name.endswith(fname):
                        with z.open(name) as src, open(target, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        break
                else:
                    raise RuntimeError(f"fpcalc binary not found inside {url}")
        else:
            with tarfile.open(tmp_path) as t:
                for member in t.getmembers():
                    if member.name.endswith(fname):
                        f = t.extractfile(member)
                        if f:
                            with open(target, "wb") as dst:
                                shutil.copyfileobj(f, dst)
                            break
                else:
                    raise RuntimeError(f"fpcalc binary not found inside {url}")
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    if platform.system() != "Windows":
        target.chmod(0o755)
    return target


def download_fpcalc(progress_cb=None, done_cb=None, error_cb=None):
    """Start the download in a daemon thread; report via callbacks.

    ``done_cb(path)`` is invoked *outside* the failure-handling try block:
    when it used to run inside, a TypeError in the caller's own callback was
    swallowed and reported as a download failure (the webview GUI's
    fingerprinting install could never report success).
    """
    def _run():
        try:
            target = _fetch_and_extract(progress_cb)
        except Exception as e:
            if error_cb:
                error_cb(e)
            return
        if done_cb:
            done_cb(str(target))

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t
