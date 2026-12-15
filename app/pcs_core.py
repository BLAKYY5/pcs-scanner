"""PCS Scanner shared logic (no window): paths, settings, YouTube sign-in, updates, scanning.
Used by the app window, the tray recorder and the headless --scan mode."""
import os, sys, json, time, subprocess, urllib.request, urllib.error, logging

if os.name == 'nt':   # no console windows popping up for ffmpeg / ffprobe (also applies in the scanner's worker processes)
    _Popen = subprocess.Popen
    class _QuietPopen(_Popen):
        def __init__(self, *a, **k):
            k.setdefault('creationflags', 0x08000000)
            super().__init__(*a, **k)
    subprocess.Popen = _QuietPopen

APP = 'PCS Scanner'
EXE_URL = 'https://github.com/BLAKYY5/pcs-scanner/releases/latest/download/PCS-Scanner.exe'
HERE = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
if not getattr(sys, 'frozen', False):   # run from the source code: find the scanner next to the app folder
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'scanner'))
DATA = os.environ.get('PCS_DATA_DIR') or os.path.join(os.environ.get('LOCALAPPDATA', os.path.expanduser('~')), 'PCS Scanner')
OUT = os.path.join(DATA, 'scans')
os.makedirs(OUT, exist_ok=True)
os.environ['PCS_DATA_DIR'] = DATA
# bundled ffmpeg / ffprobe first on PATH
for d in (os.path.join(HERE, 'ffmpeg'), HERE):
    if os.path.exists(os.path.join(d, 'ffmpeg.exe')): os.environ['PATH'] = d + os.pathsep + os.environ.get('PATH', '')

def load_json(p, default):
    try: return json.load(open(p, encoding='utf-8'))
    except Exception: return default

BUILD = load_json(os.path.join(HERE, 'build.json'), {'version': 'dev', 'repo': ''})
SETTINGS_F = os.path.join(DATA, 'settings.json')
SETTINGS = load_json(SETTINGS_F, {'player': '', 'role': '', 'uploaded': [], 'library': []})
SETTINGS.setdefault('library', [])   # videos added by hand (the Recordings page lists them)
def save_settings(): json.dump(SETTINGS, open(SETTINGS_F, 'w', encoding='utf-8'), indent=1)

# ---------------- log (never a password in it) ----------------
# The OBS remote-control library logs its connection settings, password included, at INFO ("Connecting with
# parameters: ... password='...'"). Up to 1.10.10 that went to app.log. Now: that library logs warnings only, every
# line (its message, its Python traceback and stack) is passed through redact() on its way to the file, and lines
# already written are cleaned at start. What redact() hides: pcs_recorder/redaction.py (shared with crash reports).
LOG_F = os.path.join(DATA, 'app.log')
import re as _re
from pcs_recorder import redaction as _redaction

def redact(text):
    """Keys, invite codes, passwords, tokens, e-mails, IP addresses, hosts, Discord names, device names… taken out
    (pcs_recorder/redaction.py)."""
    return _redaction.redact(text)

class RedactFilter(logging.Filter):
    """Cleans each record before any handler writes it: message, exception text (exc_info) and stack (stack_info)."""
    def filter(self, record):
        try: _redaction.clean_record(record)
        except Exception: pass
        return True

class RedactFormatter(logging.Formatter):
    """The whole formatted line cleaned again (catches what a filter can't: text added by the formatter)."""
    def format(self, record):
        return redact(super().format(record))

def _scrub_mark(path):
    return path + '.redacted'

SCRUB_MAX = 50 * 1024 * 1024        # an old log over this size is not cleaned whole: only its end is kept (cleaned)
SCRUB_KEEP = 5 * 1024 * 1024

def scrub_log(path=None):
    """Clean every secret redact() knows out of a log written by an older version (the whole file, not only lines
    with "password"). The file is rewritten next to itself, flushed to disk, and swapped in one step; if another
    program holds it open (Windows refuses the swap), it is left as it is and tried again at the next start.
    Once a file is clean, a small mark (`app.log.redacted`: the cleaner's version and the size) means it is not read
    again at the next starts: lines written since were cleaned on their way in. A log over SCRUB_MAX is not read
    whole (start-up must stay quick): its last SCRUB_KEEP are kept, cleaned, and the older part is dropped.
    -> number of lines cleaned (or dropped)."""
    path = path or LOG_F
    tmp, mark = path + '.scrub', _scrub_mark(path)
    try:
        size = os.path.getsize(path)
    except OSError:
        return 0
    try:
        with open(mark, encoding='utf-8') as f: done = json.load(f)
        if done.get('v') == _redaction.VERSION and size >= int(done.get('size', 0)): return 0
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    big = size > SCRUB_MAX
    try:
        with open(path, 'rb') as f:
            if big: f.seek(size - SCRUB_KEEP)
            data = f.read()
    except OSError:
        return 0
    lines, out, n = data.decode('utf-8', errors='surrogateescape').splitlines(keepends=True), [], 0
    if big:
        lines = lines[1:]                                     # the first line was cut in the middle
        out.append(f"{time.strftime('%Y-%m-%d %H:%M:%S')} INFO app: older lines of this log removed "
                   f"({size >> 20} MB, too big to clean at start)\n")
        n = 1
    for i in range(0, len(lines), 400):                       # in pieces: each rule runs only where it may apply
        part = lines[i:i + 400]
        text = ''.join(part)
        clean = redact(text)
        if clean != text:
            new = clean.splitlines(keepends=True)
            n += sum(a != b for a, b in zip(part, new)) if len(new) == len(part) else len(part)
        out.append(clean)
    clean = ''.join(out).encode('utf-8', errors='surrogateescape')
    if n:
        try:
            with open(tmp, 'wb') as f:
                f.write(clean)
                f.flush()
                os.fsync(f.fileno())                           # on disk before it replaces the old log
            os.replace(tmp, path)
        except OSError:
            try: os.remove(tmp)
            except OSError: pass
            return 0
    try:
        with open(mark, 'w', encoding='utf-8') as f: json.dump({'v': _redaction.VERSION, 'size': len(clean)}, f)
    except OSError:
        pass
    return n

def _remember_hub():
    """The team hub's host (from recorder.json) is known before the old log is cleaned, so it shows as <hub> there."""
    try:
        with open(os.path.join(DATA, 'recorder.json'), encoding='utf-8') as f: url = json.load(f).get('hub_url') or ''
        if url: _redaction.remember_host(url)
    except (OSError, ValueError, AttributeError, TypeError):
        pass

LOG_FORMAT = '%(asctime)s %(levelname)s %(name)s: %(message)s'

def setup_logging():
    _remember_hub()
    if not any(a in sys.argv for a in ('--scan', '--finish-update', '--selftest')):
        scrub_log()                                            # before the log is opened by this process
    logging.basicConfig(filename=LOG_F, level=logging.INFO, format=LOG_FORMAT)
    for h in logging.getLogger().handlers:
        if not any(isinstance(f, RedactFilter) for f in h.filters): h.addFilter(RedactFilter())
        if not isinstance(h.formatter, RedactFormatter):
            fmt = h.formatter
            h.setFormatter(RedactFormatter(fmt._fmt if fmt else LOG_FORMAT, fmt.datefmt if fmt else None))
    logging.getLogger('obsws_python').setLevel(logging.WARNING)
setup_logging()


# ---------------- sign-in tokens (YouTube) ----------------
# Kept encrypted for this Windows user (DPAPI, like the hub key): a copy of the data folder (sent for help, a
# backup) doesn't carry a working sign-in. A file in clear from an older version is encrypted the first time it is
# read. Same file names as before, so "signed in / expired / none" checks are unchanged.
_TOKEN_ENTROPY = b'PCS Scanner Google sign-in'

def read_token(path):
    """The saved sign-in (the dict google-auth wrote), or None when there is none or it can't be read here."""
    import base64
    try:
        with open(path, encoding='utf-8') as f: raw = f.read()
    except FileNotFoundError:
        return None
    try:
        d = json.loads(raw)
        if isinstance(d, dict) and 'dpapi' in d:
            from pcs_recorder.hub import _dpapi
            d = json.loads(_dpapi(base64.b64decode(d['dpapi']), False, _TOKEN_ENTROPY).decode('utf-8'))
        elif isinstance(d, dict) and os.name == 'nt':
            try: write_token(path, raw)                        # written in clear by an older version
            except Exception as e: logging.warning('sign-in not encrypted (%s)', e.__class__.__name__)
    except Exception as e:
        logging.warning('sign-in not readable (%s): sign in again', e.__class__.__name__)
        return None
    return d if isinstance(d, dict) else None

def write_token(path, text):
    """Save a sign-in (google-auth's JSON text), encrypted for this Windows user."""
    import base64
    if os.name == 'nt':
        from pcs_recorder.hub import _dpapi
        text = json.dumps({'dpapi': base64.b64encode(_dpapi(text.encode('utf-8'), True, _TOKEN_ENTROPY)).decode()})
    tmp = path + '.part'
    with open(tmp, 'w', encoding='utf-8') as f: f.write(text)
    os.replace(tmp, path)

def _saved_creds(path, scopes):
    from google.oauth2.credentials import Credentials
    info = read_token(path)
    if not info: return None
    try: return Credentials.from_authorized_user_info(info, scopes)
    except Exception: return None

YT_SCOPES = ['https://www.googleapis.com/auth/youtube.upload']
YT_TOKEN_F = os.path.join(DATA, 'youtube_token.json')

def youtube_service(interactive=True):
    """YouTube upload, signed in separately from Drive (the player picks the team channel at sign-in)."""
    from google.auth.transport.requests import Request
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    creds = _saved_creds(YT_TOKEN_F, YT_SCOPES)
    if creds and creds.expired and creds.refresh_token:
        try: creds.refresh(Request())
        except Exception: creds = None
    if not creds or not creds.valid:
        if not interactive: return None
        client = os.path.join(HERE, 'client.json')
        if not os.path.exists(client): raise RuntimeError('This build has no Google sign-in ID (client.json). Ask your coach for a new build.')
        creds = InstalledAppFlow.from_client_secrets_file(client, YT_SCOPES).run_local_server(port=0, open_browser=True,
            success_message='PCS Scanner can now upload to the team YouTube channel. You can close this tab.')
        write_token(YT_TOKEN_F, creds.to_json())
    return build('youtube', 'v3', credentials=creds, cache_discovery=False)

# ---------------- the old Drive sign-in (removed at start) ----------------
# Up to 1.10.x results went to Google Drive with a sign-in of their own (the file below) holding only the
# drive.file permission. Drive results are gone since 1.11.0; the coach agreed (20 Nov 2026) to remove that file.
# Only that file, and only while it is plainly the old kind: every permission in it is a Drive one. A file with any
# other permission (YouTube, an account sign-in), without a list of permissions, or that can't be read here is left
# alone, and youtube_token.json is never touched.
OLD_DRIVE_TOKEN_F = os.path.join(DATA, 'google_token.json')
_OLD_DRIVE_SCOPE = 'https://www.googleapis.com/auth/drive'

def remove_old_drive_signin(path=None):
    """Remove the old Drive-only sign-in file. Returns True when it was removed."""
    path = path or OLD_DRIVE_TOKEN_F
    if os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(YT_TOKEN_F)): return False
    if not os.path.isfile(path): return False
    info = read_token(path)
    scopes = (info or {}).get('scopes')
    if isinstance(scopes, str): scopes = scopes.split()
    if not isinstance(scopes, list) or not scopes: return False
    if not all(isinstance(s, str) and (s == _OLD_DRIVE_SCOPE or s.startswith(_OLD_DRIVE_SCOPE + '.')) for s in scopes):
        return False
    try:
        os.remove(path)
    except OSError as e:
        logging.warning('old Drive sign-in not removed (%s)', e.__class__.__name__)
        return False
    logging.info('old Google Drive sign-in removed (not used since 1.11.0)')
    return True

# ---------------- team file: weapon icons for the kill feed ----------------
# The scanner names kill-feed weapons from a small private file the coach builds from the game's own icons. It is
# not in this (public) app: the coach shares it on Google Drive as "Anyone with the link" and each player pastes that
# link once in Settings. The app's Google sign-in can't be used for this: its drive.file permission only sees files
# the same person's app created.
ICONS_F = os.path.join(DATA, 'pcs_weapons.npz')
ICONS_MAX = 2 * 1024 * 1024

def drive_link_id(link):
    """The file ID in a Google Drive share link, or None (only Google Drive addresses are accepted)."""
    import re, urllib.parse
    try: u = urllib.parse.urlparse((link or '').strip())
    except Exception: return None
    if u.scheme != 'https' or u.hostname not in ('drive.google.com', 'docs.google.com'): return None
    m = re.search(r'/d/([A-Za-z0-9_-]{20,})', u.path) or re.search(r'(?:^|&)id=([A-Za-z0-9_-]{20,})(?:&|$)', u.query)
    return m.group(1) if m else None

def http_get(url, limit):
    req = urllib.request.Request(url, headers={'User-Agent': 'PCS-Scanner'})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read(limit + 1)

def icons_valid(data):
    """True for a weapon icons file: a small numpy archive of little grey pictures, nothing else."""
    import io
    import numpy as np
    try:
        if not data or len(data) > ICONS_MAX or data[:2] != b'PK': return False
        z = np.load(io.BytesIO(data), allow_pickle=False)
        if not 1 <= len(z.files) <= 300: return False
        return all(z[n].ndim == 2 and z[n].dtype == np.uint8 and z[n].shape[0] <= 64 and z[n].shape[1] <= 704 for n in z.files)
    except Exception:
        return False

def fetch_icons(link=None):
    """Download the weapon icons from the team link. -> (status, text for the player);
    status: none (no link) / bad_link / error / same / updated."""
    link = SETTINGS.get('team_link', '') if link is None else link
    if not (link or '').strip(): return 'none', ''
    fid = drive_link_id(link)
    if not fid: return 'bad_link', "That isn't a Google Drive link. Paste the link your coach sent."
    try:
        data = http_get(f'https://drive.google.com/uc?export=download&id={fid}', ICONS_MAX)
    except Exception as e:
        logging.info('team link: download failed (%s)', type(e).__name__)
        return 'error', "The team link couldn't be reached. It is tried again later."
    if not icons_valid(data):
        return 'error', "The team link didn't give the weapon icons. Ask your coach to check the link."
    try:
        if os.path.exists(ICONS_F) and open(ICONS_F, 'rb').read() == data: return 'same', 'Weapon icons are up to date.'
        tmp = ICONS_F + '.part'
        with open(tmp, 'wb') as f: f.write(data)
        os.replace(tmp, ICONS_F)
    except Exception:
        logging.exception('team link: saving the icons')
        return 'error', "The weapon icons couldn't be saved on this PC."
    return 'updated', 'Weapon icons updated: new scans name the weapons in the kill feed.'

# ---------------- updates ----------------
def vtuple(v):
    try: return tuple(int(x) for x in v.lstrip('v').split('.'))
    except Exception: return (0,)

# Experimental updates (coach, 15 Dec 2026): a version can go out as a GitHub *prerelease* first (VERSION with a suffix,
# like 1.16.0-beta.1): the coach and the players who turned on Settings → "Experimental updates" get it; everyone else
# keeps getting only normal releases, as before. Turning the switch off never goes back to an older version: the app
# waits for the next normal release that is newer than what it runs.
_VERSION_RE = _re.compile(r'v?(\d{1,4}(?:\.\d{1,4}){0,3})(?:-([0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*))?')

def vkey(v):
    """Sort key of a version or release tag, prerelease suffix included (semver order): 1.15.0 < 1.16.0-beta.1 <
    1.16.0-beta.2 < 1.16.0-rc.1 < 1.16.0 < 1.16.1. Anything else (dev-12, transcripts-1, '') sorts below every version."""
    m = _VERSION_RE.fullmatch(str(v or '').strip())
    if not m: return ((0,), 0, ())
    nums = tuple(int(x) for x in m.group(1).split('.'))
    if not m.group(2): return (nums, 1, ())                          # a normal release: above its own prereleases
    return (nums, 0, tuple((0, int(p), '') if p.isdigit() else (1, 0, p) for p in m.group(2).split('.')))

def is_version_tag(tag):
    """A release tag the updater may take: v<version>[-<prerelease>] (not transcripts-1 and the like)."""
    return bool(str(tag or '').startswith('v') and _VERSION_RE.fullmatch(str(tag)))

def is_prerelease(tag):
    return bool(is_version_tag(tag) and _VERSION_RE.fullmatch(str(tag)).group(2))

def experimental_updates():
    """Settings → Experimental updates (off unless the player turned it on)."""
    return SETTINGS.get('experimental_updates') is True

def _older_or_same():
    """-> f(tag): True when that version is not newer than this app; None when this build is offered nothing (a test
    build without its `base`). A test build is offered a real release made from the same code or newer."""
    current = str(BUILD.get('version', 'dev'))
    if current.startswith('dev'):
        current = BUILD.get('base')
        if not current: return None
        return lambda tag: vkey(tag) < vkey(current)
    return lambda tag: vkey(tag) <= vkey(current)

# Updates from the team hub (Dec 2026): the scanner repo is going private, players then get the app only from the
# hub. With a hub address and a key, the hub's GET /api/app/latest decides: a newer build = the update (downloaded
# from the hub with the key in the header, resumable, must match the hub's SHA-256), not newer = nothing. The hub
# without the route (an older hub: 404 / 405), without a build (404 no_build), unreachable or refusing the key =
# GitHub releases exactly as before (until the repo is private).
HUB_UPDATE = object()       # check_update_hub's "ask GitHub instead"

def check_update_hub(hub_url):
    """The hub's newest app build: (tag, download_url, page, size, "sha256:<hex>", hub_url), None when it isn't newer
    than this app, or HUB_UPDATE when the hub can't say (then GitHub is asked, as before)."""
    import re as _r
    if not hub_url: return HUB_UPDATE
    try:
        from pcs_recorder import hub
        if not hub.get_key(): return HUB_UPDATE
        r = hub.request(hub_url, 'GET', '/api/app/latest', timeout=8)
        if r.status_code != 200: return HUB_UPDATE           # older hub (404 / 405), no build yet (404 no_build), errors
        d = r.json()
        version, sha, size = str(d.get('version') or ''), str(d.get('sha256') or '').lower(), d.get('size')
        if not (_r.fullmatch(r'\d{1,4}\.\d{1,4}\.\d{1,4}', version) and _r.fullmatch(r'[0-9a-f]{64}', sha)
                and isinstance(size, int) and not isinstance(size, bool) and size > 0):
            logging.info('update check: the hub gave no usable build')
            return HUB_UPDATE
    except Exception as e:                                   # no answer, key refused, not JSON
        logging.info('update check: hub not asked (%s)', type(e).__name__)
        return HUB_UPDATE
    older_or_same = _older_or_same()
    if older_or_same is None or older_or_same(version): return None
    return f'v{version}', f'{hub_url}/api/app/download/{version}', hub_url + '/', size, 'sha256:' + sha, hub_url

def check_update(hub_url='', experimental=None):
    """The newest version: from the team hub when it has builds (check_update_hub), else the latest GitHub release of
    the app repo. -> (tag, exe_url, page, size, digest[, hub_url]) or None. experimental (default: the Settings switch)
    = GitHub prereleases count too (check_update_experimental); the newer of that and the hub's build wins."""
    if experimental is None: experimental = experimental_updates()
    hub_u = HUB_UPDATE
    if hub_url:
        hub_u = check_update_hub(hub_url)
        if hub_u is not HUB_UPDATE and not experimental: return hub_u
    repo = BUILD.get('repo')
    older_or_same = _older_or_same()
    if experimental:
        g = check_update_experimental(repo, older_or_same) if repo and older_or_same else None
        if hub_u is HUB_UPDATE: return g
        if g and (not hub_u or vkey(g[0]) > vkey(hub_u[0])): return g
        return hub_u
    if not repo or older_or_same is None: return None
    try:
        req = urllib.request.Request(f'https://api.github.com/repos/{repo}/releases/latest', headers={'Accept': 'application/vnd.github+json', 'User-Agent': APP})
        rel = json.load(urllib.request.urlopen(req, timeout=8))
        tag = rel.get('tag_name', '')
        if older_or_same(tag): return None
        asset = next((a for a in rel.get('assets', []) if a['name'].lower().endswith('.exe')), None)
        if not asset or not update_url_ok(asset.get('browser_download_url')): return None
        return tag, asset['browser_download_url'], rel.get('html_url'), asset.get('size'), asset.get('digest')
    except Exception:
        return None

def check_update_experimental(repo, older_or_same):
    """Experimental updates on: the newest of the repo's recent releases, prereleases included (drafts never), that is
    newer than this app. Only v<version> tags with the app's .exe at an https release address of this repo (the same
    download, digest and --finish-update path as a normal release). -> as check_update, or None."""
    try:
        req = urllib.request.Request(f'https://api.github.com/repos/{repo}/releases?per_page=30',
                                     headers={'Accept': 'application/vnd.github+json', 'User-Agent': APP})
        rels = json.load(urllib.request.urlopen(req, timeout=8))
        best = None
        for rel in rels if isinstance(rels, list) else []:
            tag = rel.get('tag_name', '')
            if rel.get('draft') or not is_version_tag(tag) or older_or_same(tag): continue
            asset = next((a for a in rel.get('assets', []) if a.get('name', '').lower().endswith('.exe')), None)
            if not asset or not update_url_ok(asset.get('browser_download_url')): continue
            if best is None or vkey(tag) > vkey(best[0]):
                best = (tag, asset['browser_download_url'], rel.get('html_url'), asset.get('size'), asset.get('digest'))
        return best
    except Exception:
        return None

UPDATE_LOG = os.path.join(DATA, 'update.log')
# The new exe comes only from this app's GitHub releases, over HTTPS (redirects included), and must match the SHA-256
# GitHub lists for the release file (`digest`), so a changed or damaged download is never started.
UPDATE_HOSTS = ('github.com',)                                   # where the release link may point
UPDATE_REDIRECT_HOSTS = ('github.com', 'objects.githubusercontent.com', 'release-assets.githubusercontent.com')

def update_url_ok(url, hosts=UPDATE_HOSTS):
    """An https address of this app's own releases (the repo the build was made from)."""
    import urllib.parse
    try: u = urllib.parse.urlsplit(str(url or ''))
    except ValueError: return False
    if u.scheme != 'https' or (u.hostname or '').lower() not in hosts or u.username or u.password: return False
    if hosts is UPDATE_HOSTS:
        repo = str(BUILD.get('repo') or '').strip('/').lower()
        if not repo or not u.path.lower().startswith(f'/{repo}/releases/download/'): return False
    return True

class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not update_url_ok(newurl, UPDATE_REDIRECT_HOSTS):
            raise urllib.error.URLError('update download redirected to an unexpected address')
        return super().redirect_request(req, fp, code, msg, headers, newurl)

def download(url, dest, progress=None, size=None):
    """Download to dest over HTTPS only. -> SHA-256 (hex) of what was written. progress(done, total) after each
    chunk (total: the server's length, else size, else 0 = unknown)."""
    import hashlib
    opener = urllib.request.build_opener(_HttpsOnlyRedirect)
    h = hashlib.sha256()
    req = urllib.request.Request(url, headers={'User-Agent': APP})
    with opener.open(req, timeout=60) as r, open(dest, 'wb') as out:
        try: total = int(r.headers.get('Content-Length') or 0) or int(size or 0)
        except (TypeError, ValueError, AttributeError): total = int(size or 0)
        done = 0
        if progress: progress(0, total)
        while True:
            chunk = r.read(1 << 20)
            if not chunk: break
            h.update(chunk)
            out.write(chunk)
            done += len(chunk)
            if progress: progress(done, total)
    return h.hexdigest()

def hub_update_url_ok(url, hub_url):
    """A download address of the configured team hub's app builds (http allowed: Tailscale / home network, as every
    hub request): same scheme, host and port as the hub address, path /api/app/download/<version>, nothing else."""
    import re as _r, urllib.parse
    try: u, h = urllib.parse.urlsplit(str(url or '')), urllib.parse.urlsplit(str(hub_url or ''))
    except ValueError: return False
    if h.scheme not in ('http', 'https') or not h.hostname or u.username or u.password or u.query or u.fragment: return False
    try:
        if (u.scheme, (u.hostname or '').lower(), u.port) != (h.scheme, h.hostname.lower(), h.port): return False
    except ValueError: return False
    if not str(url).startswith(str(hub_url) + '/api/app/download/'): return False
    return bool(_r.fullmatch(_r.escape(h.path.rstrip('/')) + r'/api/app/download/\d{1,4}\.\d{1,4}\.\d{1,4}', u.path))

def hub_download(url, hub_url, dest, progress=None, size=None, tries=4):
    """Download an app build from the team hub to dest, with the key in the header (pcs_recorder.hub.request: never in
    the address, never logged). Resumable: a dest left by an earlier try goes on from its end (Range); a lost
    connection is tried again from where it stopped, up to `tries` times. -> SHA-256 (hex) of the whole file."""
    import hashlib
    from pcs_recorder import hub
    for attempt in range(tries):
        have = os.path.getsize(dest) if os.path.exists(dest) else 0
        if size and have > size:
            os.remove(dest); have = 0
        if size and have == size: break
        headers = {'Range': f'bytes={have}-'} if have else {}
        try:
            r = hub.request(hub_url, 'GET', url[len(hub_url):], timeout=60, stream=True, headers=headers)
            with r:
                if r.status_code == 200: have, mode = 0, 'wb'            # the hub sent it all: start over
                elif r.status_code == 206 and str(r.headers.get('Content-Range', '')).startswith(f'bytes {have}-'): mode = 'ab'
                elif r.status_code == 416 and size and have == size: break
                else: raise RuntimeError(f"The team hub didn't send the update (error {r.status_code}). Try Update again later.")
                total = int(size or 0) or (have + int(r.headers.get('Content-Length') or 0))
                done = have
                if progress: progress(done, total)
                with open(dest, mode) as out:
                    for chunk in r.iter_content(1 << 16):      # small pieces: little lost when it breaks
                        if not chunk: continue
                        out.write(chunk)
                        done += len(chunk)
                        if progress: progress(done, total)
            if not size or done >= size: break
        except hub.HubError as e:
            if e.kind != 'network' or attempt + 1 >= tries: raise
            ulog(f'hub download stopped at {os.path.getsize(dest) if os.path.exists(dest) else 0} bytes: {e.reach or "network"}; going on')
            time.sleep(min(8, 2 ** attempt))
        except OSError as e:                                  # requests' connection errors mid-file are OSErrors too
            if attempt + 1 >= tries: raise
            ulog(f'hub download stopped ({type(e).__name__}); going on')
            time.sleep(min(8, 2 ** attempt))
    h = hashlib.sha256()
    with open(dest, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''): h.update(block)
    return h.hexdigest()

def ulog(msg):
    try:
        with open(UPDATE_LOG, 'a', encoding='utf-8') as f: f.write(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {msg}\n')
    except OSError: pass

def staged_path(cur=None):
    cur = cur or sys.executable
    return os.path.join(os.path.dirname(cur), 'PCS-Scanner.update.exe')

def install_update(url, log, size=None, show=False, digest=None, step=None, hub=None):
    """Download the new exe next to the current one and start it with --finish-update: once this app has
    closed, the new exe copies itself over the old one and starts it (log in update.log). show = the player pressed
    Update in the open window: the new version opens its window; otherwise it starts in the tray. digest = GitHub's
    (or the hub's) "sha256:<hex>" of the release file: the download must match it. step(name, done=0, total=0) tells
    the window's "Updating" screen where it is: 'download' (bytes so far, of total), 'check' (size + SHA-256),
    'restart'. hub = the team hub address the update comes from (check_update_hub): only that hub's download address,
    the key in the header, resumable, and a SHA-256 is required (no size-only fallback)."""
    step = step or (lambda name, done=0, total=0: None)
    if not getattr(sys, 'frozen', False): return False
    want = str(digest or '').lower()
    want = want[7:] if want.startswith('sha256:') else ''
    if hub:
        if not hub_update_url_ok(url, hub):
            ulog(f'refused: not a download address of the team hub: {redact(str(url))}')
            raise RuntimeError("The update address isn't your team hub's. Try Update again later.")
        if not _re.fullmatch(r'[0-9a-f]{64}', want):
            ulog('refused: the hub gave no SHA-256 for the update')
            raise RuntimeError("The team hub didn't say how to check the update. Try Update again later.")
    elif not update_url_ok(url):
        ulog(f'refused: not a release address of this app: {url}')
        raise RuntimeError("The update address isn't this app's GitHub release. Download it from the release page.")
    cur = sys.executable
    new = staged_path(cur)
    log('Downloading the update…')
    ulog(f'download {redact(str(url))} -> {new}' + (' (team hub)' if hub else ''))
    if hub:
        tmp = f'{new}.{want[:16]}.part'                       # kept after a broken download: the next try goes on
        _drop_other_parts(new, tmp)
        sha = hub_download(url, hub, tmp, progress=lambda done, total: step('download', done, total), size=size)
    else:
        tmp = new + '.part'
        try:
            sha = download(url, tmp, progress=lambda done, total: step('download', done, total), size=size)
        except Exception:
            if os.path.exists(tmp): os.remove(tmp)
            raise
    got = os.path.getsize(tmp)
    step('check', got, size or got)
    with open(tmp, 'rb') as f: head = f.read(2)
    if head != b'MZ' or (size and got != size):
        if not (hub and head == b'MZ' and size and got < size): os.remove(tmp)   # a hub download goes on next time
        ulog(f'bad download: {got} bytes (expected {size}), header {head!r}')
        raise RuntimeError('The download was incomplete. Try Update again.')
    if want and sha != want:
        os.remove(tmp)
        ulog(f'bad download: SHA-256 {sha}, the {"hub" if hub else "release"} says {want}')
        raise RuntimeError("The download doesn't match the release. Try Update again later.")
    ulog(f'SHA-256 {sha}' + ((' matches the hub' if hub else ' matches the release') if want else ' (the release lists none: size checked only)'))
    os.replace(tmp, new)
    ulog(f'downloaded {got} bytes; starting the finisher')
    step('restart', got, size or got)
    spawn_detached([new, '--finish-update', cur, str(os.getpid())] + (['--show'] if show else []))
    log('Update downloaded: PCS Scanner restarts in a few seconds.')
    return True

def _drop_other_parts(new, keep):
    """Unfinished hub downloads of another build (another SHA-256) next to the app: removed."""
    folder, base = os.path.dirname(new), os.path.basename(new) + '.'
    try: names = os.listdir(folder)
    except OSError: return
    for n in names:
        p = os.path.join(folder, n)
        if n.startswith(base) and n.endswith('.part') and os.path.abspath(p) != os.path.abspath(keep):
            try: os.remove(p)
            except OSError: pass

def spawn_detached(cmd):
    """Start a process that outlives this one, even if this app runs inside a Windows job that closes its
    children when it exits (the old updater's restart could be killed that way)."""
    DETACHED, NEW_GROUP, BREAKAWAY = 0x00000008, 0x00000200, 0x01000000
    try:
        return subprocess.Popen(cmd, creationflags=DETACHED | NEW_GROUP | BREAKAWAY, close_fds=True)
    except OSError:
        return subprocess.Popen(cmd, creationflags=DETACHED | NEW_GROUP, close_fds=True)

def relaunch_args(cur, ok, show):
    """How the finisher starts the app again. Updated: in the tray (--background) with --updated (the new version
    says so in a corner message and never closes itself), or with its window when the player pressed Update in the
    open window. Copy failed: the old version, with its window (it wasn't updated: no "updated" message)."""
    if not ok or show: return [cur]
    return [cur, '--background', '--updated']

def finish_update(cur, old_pid, show=False):
    """Runs in the new exe: wait for the old app to close, copy over it, start it. Never leaves the player
    without an app: if the copy fails, the old version is started again. Without --show (Update pressed in the corner
    message or the tray) the new version starts in the tray (the corner message tells the player). Installed versions
    (1.10.12+) start every new release with this command line: keep `--finish-update <old exe> <old pid> [--show]`
    and one .exe file (PCS-Scanner.exe) per release, which they take as the update."""
    import shutil
    ulog(f'finisher started (waiting for {old_pid})')
    try:
        import psutil
        try: psutil.Process(int(old_pid)).wait(timeout=60)
        except psutil.NoSuchProcess: pass
    except Exception as e:
        ulog(f'wait: {e}'); time.sleep(8)
    ok = False
    for i in range(60):                                    # the old exe can stay locked a moment after exiting
        try:
            shutil.copy2(sys.executable, cur)
            ok = True
            break
        except OSError as e:
            if i == 0 or i % 10 == 9: ulog(f'copy attempt {i + 1}: {e}')
            time.sleep(1)
    args = relaunch_args(cur, ok, show)
    ulog(('copied, starting the new version' if ok else 'copy failed: starting the old version again')
         + (' (window)' if len(args) == 1 else ' (tray)'))
    spawn_detached(args)

def cleanup_staged():
    """Remove the downloaded installer once the new version runs from its usual place."""
    p = staged_path()
    if getattr(sys, 'frozen', False) and os.path.abspath(sys.executable) != os.path.abspath(p) and os.path.exists(p):
        try: os.remove(p)
        except OSError: pass

BUNDLE_MARKERS = ('pcs_maps.json', 'pcs_fonts.json', 'build.json', os.path.join('web', 'index.html'))

def clean_old_unpacked(tmp=None, current=None, min_age_s=600, now=None):
    """The exe unpacks itself (~600 MB) to a temporary folder (_MEI + digits) at every start and removes it when it
    ends; a crash, a forced stop or Windows shutting down leaves it on C:. At start, the app removes such leftovers,
    and only its own: a folder named like that, holding this app's files (BUNDLE_MARKERS and Python's DLL), not the one
    this process runs from, unpacked more than min_age_s ago (not one being unpacked right now), and not in use: a
    running copy of the app keeps Python's DLL loaded, which Windows refuses to delete, so that DLL goes first and a
    refusal leaves the folder untouched. Returns [(folder, bytes)] removed."""
    import re, shutil, tempfile
    tmp = tmp or tempfile.gettempdir()
    current = os.path.normcase(os.path.abspath(current if current is not None else getattr(sys, '_MEIPASS', '') or '?'))
    now = now if now is not None else time.time()
    out = []
    try: names = os.listdir(tmp)
    except OSError: return out
    for name in names:
        p = os.path.join(tmp, name)
        ours = re.fullmatch(r'_MEI\d+\.pcs-old', name)       # renamed by an earlier start, removal unfinished
        if not (ours or re.fullmatch(r'_MEI\d+', name)) or not os.path.isdir(p) or os.path.islink(p): continue
        if os.path.normcase(os.path.abspath(p)) == current: continue
        if not ours:
            try:
                st = os.stat(p)
                if now - getattr(st, 'st_birthtime', st.st_ctime) < min_age_s: continue
                if not all(os.path.isfile(os.path.join(p, m)) for m in BUNDLE_MARKERS): continue    # not this app's
                dlls = [f for f in os.listdir(p) if re.fullmatch(r'python3\d*\.dll', f, re.I)]
                if not dlls: continue
                json.load(open(os.path.join(p, 'build.json'), encoding='utf-8-sig'))['version']
            except Exception: continue
            try:
                for f in dlls: os.remove(os.path.join(p, f))       # in use by a running copy: refused, folder kept
            except OSError: continue
            try: os.rename(p, p + '.pcs-old'); p += '.pcs-old'
            except OSError: pass
        size = 0
        for root, _, files in os.walk(p):
            for f in files:
                try: size += os.path.getsize(os.path.join(root, f))
                except OSError: pass
        shutil.rmtree(p, ignore_errors=True)
        if not os.path.exists(p): out.append((p, size))
    if out:
        logging.info('removed %d leftover unpacked copies of the app (%.0f MB)', len(out), sum(s for _, s in out) / 2 ** 20)
    return out

# ---------------- scanning ----------------
def run_scan(files, log, out=OUT, mode=None):
    import pcs_scan
    argv = sys.argv
    try:                                 # the player's highlight rules (Settings -> Highlights)
        from pcs_recorder import settings as rec_settings
        rules = ['--highlights', rec_settings.saved_highlight_rules()]
    except Exception:
        rules = []
    try:
        sys.argv = ['pcs_scan'] + list(files) + ['--out', out] + (['--mode', mode] if mode else []) + rules
        pcs_scan.main()
    finally:
        sys.argv = argv
    outs = []
    for f in files:
        base = os.path.splitext(os.path.basename(f))[0]
        for ext in ('.scan.json', '.feed.json'):
            p = os.path.join(out, base + ext)
            if os.path.exists(p): outs.append(p)
    return outs
