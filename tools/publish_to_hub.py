#!/usr/bin/env python3
"""Put a PCS Scanner release on the team hub, so players' apps update from the hub (developer tool, not in the exe).

  python tools/publish_to_hub.py --tag v1.15.0                      # dry run: download, check, say what it would do
  python tools/publish_to_hub.py --tag v1.15.0 --write              # upload it to the hub
  python tools/publish_to_hub.py --exe dist/PCS-Scanner.exe --version 1.15.0 [--tag v1.15.0] --write

--tag downloads the release's PCS-Scanner.exe with gh (signed in as the coach; works for a private repo too) and
checks it against the SHA-256 GitHub lists for it (`digest`): a release without a digest is refused. --exe takes a
local file instead; with --tag too, it must match that release's digest. The hub checks the SHA-256 again when the
upload finishes (hub `/api/uploads` kind `app`, coach key, parts of at most 50 MB: works through Cloudflare).

The hub address: --hub, else the app's own (Settings → Team hub, `recorder.json`). The coach key: the environment
variable PCS_HUB_KEY, else the app's saved key (`hub_key.dat`, readable only by this Windows user), else a prompt.
It is sent only in the Authorization header, never printed, logged or put in an address. Never put it in a GitHub
secret: GitHub never uploads builds to the hub; the coach runs this after a release.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "app"))
REPO = "BLAKYY5/pcs-scanner"
ASSET = "PCS-Scanner.exe"
KEY_RE = re.compile(r"pcs_[A-Za-z0-9_-]{43}")
VERSION_RE = re.compile(r"v?(\d{1,4}\.\d{1,4}\.\d{1,4})")
PART = 50 * 1024 * 1024
GH = shutil.which("gh") or r"C:\Program Files\GitHub CLI\gh.exe"


def say(msg: str) -> None:
    print(msg, flush=True)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def release_digest(tag: str, repo: str) -> tuple[str, int]:
    """GitHub's SHA-256 and size of the release's exe (gh, signed in)."""
    out = subprocess.run([GH, "release", "view", tag, "--repo", repo, "--json", "assets"], capture_output=True,
                         text=True, check=True).stdout
    asset = next((a for a in json.loads(out).get("assets", []) if a.get("name") == ASSET), None)
    if not asset:
        raise SystemExit(f"Release {tag} has no {ASSET}.")
    digest = str(asset.get("digest") or "").lower()
    if not digest.startswith("sha256:") or not re.fullmatch(r"[0-9a-f]{64}", digest[7:]):
        raise SystemExit(f"Release {tag} lists no SHA-256 for {ASSET}: refused (the hub needs a checked file).")
    return digest[7:], int(asset.get("size") or 0)


def download_release(tag: str, repo: str, folder: Path) -> Path:
    subprocess.run([GH, "release", "download", tag, "--repo", repo, "--pattern", ASSET, "--dir", str(folder),
                    "--clobber"], check=True)
    return folder / ASSET


def hub_from_app() -> str:
    from pcs_recorder import settings
    try:
        raw = json.loads(settings.SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return settings.hub_address(raw.get("hub_url") or "")


def coach_key() -> str:
    key = os.environ.get("PCS_HUB_KEY", "").strip()
    if not key:
        try:
            from pcs_recorder import hub
            key = hub._read_key() or ""                 # the app's saved key (DPAPI, this Windows user only)
        except Exception:
            key = ""
    if not key and sys.stdin.isatty():
        key = getpass.getpass("Coach hub key (not shown): ").strip()
    if not KEY_RE.fullmatch(key):
        raise SystemExit("No coach key: set PCS_HUB_KEY, sign in to the hub in the app, or type it when asked.")
    return key


def _fail(r) -> str:
    try:
        d = r.json()
        return f"{r.status_code} {d.get('error') or ''}: {d.get('detail') or ''}".strip()
    except ValueError:
        return str(r.status_code)


def upload(hub: str, key: str, exe: Path, version: str, sha: str, notes: str, replace: bool) -> dict:
    """/api/uploads kind app: start, parts of at most 50 MB (a lost part is sent again from the hub's count), finish."""
    import requests
    s = requests.Session()
    s.headers["Authorization"] = "Bearer " + key
    s.headers["User-Agent"] = "PCS-Scanner publish_to_hub"
    size = exe.stat().st_size
    r = s.post(hub + "/api/uploads", json={"kind": "app", "name": ASSET, "size": size, "sha256": sha,
                                           "version": version, "notes": notes, "replace": replace}, timeout=30)
    try:
        code = r.json().get("error") if r.status_code == 404 else None
    except ValueError:
        code = None
    if r.status_code == 405 or (r.status_code == 404 and not code):
        raise SystemExit("This hub can't take app builds yet (hub PR 'App updates from the hub' not deployed).")
    if r.status_code != 200:
        raise SystemExit("The hub refused the upload: " + _fail(r))
    uid, part, received = r.json()["id"], min(int(r.json().get("part_max") or PART), PART), 0
    with open(exe, "rb") as f:
        fails = 0
        while received < size:
            f.seek(received)
            data = f.read(min(part, size - received))
            try:
                r = s.put(f"{hub}/api/uploads/{uid}", params={"offset": received}, data=data, timeout=600,
                          headers={"Content-Type": "application/octet-stream"})
            except requests.RequestException as e:
                fails += 1
                if fails > 3:
                    raise SystemExit(f"Upload stopped ({type(e).__name__}). Run it again.")
                r = s.get(f"{hub}/api/uploads/{uid}", timeout=30)
            if r.status_code in (200, 409) and "received" in r.json():
                received = int(r.json()["received"])
                say(f"  {received * 100 // size} % ({received // (1024 * 1024)} of {size // (1024 * 1024)} MB)")
                continue
            raise SystemExit("The hub refused a part: " + _fail(r))
    r = s.post(f"{hub}/api/uploads/{uid}/finish", timeout=600)
    if r.status_code != 200:
        raise SystemExit("The hub refused the build: " + _fail(r))
    return r.json()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tag", help="release tag, e.g. v1.15.0 (downloaded with gh and checked against GitHub's digest)")
    ap.add_argument("--exe", help="a local PCS-Scanner.exe instead of the release's")
    ap.add_argument("--version", help="the build's version (default: from --tag)")
    ap.add_argument("--hub", help="hub address (default: the app's, from Settings → Team hub)")
    ap.add_argument("--repo", default=REPO)
    ap.add_argument("--notes", default="", help="short text shown with the build (optional)")
    ap.add_argument("--replace", action="store_true", help="swap another file already on the hub under this version")
    ap.add_argument("--write", action="store_true", help="really upload (default: dry run)")
    a = ap.parse_args(argv)
    if not a.tag and not a.exe:
        ap.error("give --tag or --exe")
    m = VERSION_RE.fullmatch((a.version or a.tag or "").strip())
    if not m:
        ap.error("a release version is needed: --tag v1.2.3 or --version 1.2.3")
    version = m.group(1)
    from pcs_recorder import settings
    hub = settings.hub_address(a.hub) if a.hub else hub_from_app()
    if not hub:
        ap.error("no hub address: give --hub")
    tmp = None
    try:
        want, gh_size = (release_digest(a.tag, a.repo) if a.tag else (None, 0))
        if a.exe:
            exe = Path(a.exe)
        else:
            tmp = Path(tempfile.mkdtemp(prefix="pcs-publish-"))
            say(f"Downloading {a.tag} from {a.repo} ...")
            exe = download_release(a.tag, a.repo, tmp)
        if not exe.is_file():
            raise SystemExit(f"No file at {exe}")
        with open(exe, "rb") as f:
            if f.read(2) != b"MZ":
                raise SystemExit(f"{exe} isn't a Windows program.")
        sha = sha256(exe)
        if want and sha != want:
            raise SystemExit(f"{exe.name} doesn't match release {a.tag}: SHA-256 {sha}, GitHub lists {want}.")
        if gh_size and exe.stat().st_size != gh_size:
            raise SystemExit(f"{exe.name} has {exe.stat().st_size} bytes, GitHub lists {gh_size}.")
        say(f"Build {version}: {exe.stat().st_size // (1024 * 1024)} MB, SHA-256 {sha}"
            + (f" (matches GitHub's {a.tag})" if want else " (not checked against a GitHub release)"))
        if not a.write:
            say(f"Dry run: would upload it to {hub} as version {version}. Add --write to do it.")
            return 0
        key = coach_key()
        ans = upload(hub, key, exe, version, sha, a.notes, a.replace)
        say(f"On the hub: {ans.get('version')} ({'new' if ans.get('changed') else 'already there, unchanged'}).")
        import requests
        lt = requests.get(hub + "/api/app/latest", headers={"Authorization": "Bearer " + key}, timeout=30)
        if lt.status_code == 200:
            d = lt.json()
            say(f"Players are offered: {d.get('version')} (SHA-256 {'matches' if d.get('sha256') == sha else 'differs'}).")
        return 0
    except subprocess.CalledProcessError as e:
        raise SystemExit(f"gh failed ({e.returncode}): is it installed and signed in?")
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
