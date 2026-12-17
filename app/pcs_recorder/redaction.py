"""The one place that takes secrets and personal details out of text: every app.log line (message, Python traceback
and stack, through `pcs_core.redact` / `RedactFilter` / `RedactFormatter`), old app.log files at start
(`pcs_core.scrub_log`) and crash reports to the team hub (`crash.redact`). Both old names are thin wrappers of
`redact()` here, so the log and the reports always hide the same things.

Taken out:
- hub keys (`pcs_…` -> pcs_<key>) and invite codes (`pcsi_…` -> pcsi_<code>), Bearer / Basic tokens, Google tokens
  and client secrets, JWTs, any `password=` / `token=` / `secret=` / `api_key=`… value, `?key=` / `#code=` in links
- e-mail addresses, the Windows user folder in paths, "OneDrive - <name>"
- IP addresses, except 127.x / 0.0.0.0 / ::1: lan-ip#a1b2 (home network), ts-ip#a1b2 (Tailscale 100.64/10 and its
  fd7a:115c:a1e0:: range), ip#a1b2 (any other)
- the host of every link (scheme, port and path kept): the team hub's own host -> <hub>, others -> host#a1b2;
  `host='…'`, "Failed to resolve '…'" and any *.ts.net name too. localhost and the public services the app talks to
  (GitHub, Google / YouTube, Hugging Face, EEC, Microsoft's connectivity check) stay readable.
- Discord user names: "@name - Discord" / "#channel | server - Discord" window titles (OBS logs them for the voice
  app capture) and `username=` / `display_name=` / `nick=` values -> <name>
- audio device names (OBS logs "device name: …" and "Device '…'"; the PC's microphones by their full name) ->
  dev#a1b2, a short stable hash: the same device always gets the same tag, so devices can still be told apart.
- exact values this PC knows (`remember()`, `machine_secrets()`): the Windows user name and PC name, the hub's host.

The #a1b2 tags are the first 4 hex digits of a SHA-256 of the value (lower case): stable across lines, PCs and days,
and too short to say what the value was. Kept readable on purpose: versions (1.15.0), timestamps, durations, file
sizes, ports, GPU driver versions, OBS device ids.

Pure text work: standard library only, nothing here logs (it runs inside the log handler).
"""
from __future__ import annotations

import functools
import hashlib
import ipaddress
import os
import re
import threading
from pathlib import Path

VERSION = 3          # bump when what is hidden changes: an old app.log is then cleaned again once at start

_KNOWN: dict[str, str] = {}            # exact value -> replacement (remember())
_KNOWN_RX: re.Pattern | None = None
_LOCK = threading.Lock()
_MACHINE: list[tuple[str, str]] | None = None

# Names too common to be hidden as a Windows user / PC name (would blank ordinary words in the log).
_COMMON = {"user", "admin", "administrator", "public", "default", "owner", "guest", "apex", "obs", "pcs", "hub",
           "discord", "player", "coach", "team", "game", "gaming", "steam", "scan", "recorder", "home", "desktop"}

# Hosts that are public services, never personal: kept readable (a suffix match, so www.googleapis.com is covered).
PUBLIC_HOSTS = ("github.com", "githubusercontent.com", "google.com", "googleapis.com", "gstatic.com",
                "googleusercontent.com", "youtube.com", "youtu.be", "huggingface.co", "hf.co",
                "eternalesports.club", "msftconnecttest.com", "microsoft.com", "obsproject.com", "python.org",
                "example.com", "example.org")
_LOCAL_NAMES = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "::"}

TAG = re.compile(r"(?:dev|host|ip|lan-ip|ts-ip)#[0-9a-f]{4}")
_TS_V4 = ipaddress.ip_network("100.64.0.0/10")
_TS_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")


def tag(prefix: str, value) -> str:
    """A short stable stand-in for a value: dev#a1b2."""
    h = hashlib.sha256(str(value).strip().lower().encode("utf-8", "replace")).hexdigest()[:4]
    return f"{prefix}#{h}"


# ------------------------------------------------------------------ IP addresses and hosts

def ip_mask(text: str) -> str | None:
    """An IP address -> its stand-in (loopback / unspecified kept as is); None when `text` isn't an IP address."""
    s = text.strip("[]")
    try:
        ip = ipaddress.ip_address(s.split("%")[0])
    except ValueError:
        return None
    if ip.is_loopback or ip.is_unspecified:
        return text
    if ip in (_TS_V4 if ip.version == 4 else _TS_V6):
        kind = "ts-ip"
    elif ip.is_private or ip.is_link_local:
        kind = "lan-ip"
    else:
        kind = "ip"
    m = tag(kind, s)
    return f"[{m}]" if text.startswith("[") else m


def host_mask(host: str) -> str:
    """A host name or address -> what the log shows for it."""
    if not host or TAG.fullmatch(host.strip("[]")) or host.startswith("<"):
        return host
    h = host.lower().rstrip(".")
    if h in _LOCAL_NAMES:
        return host
    ip = ip_mask(host)
    if ip is not None:
        return ip
    if any(h == p or h.endswith("." + p) for p in PUBLIC_HOSTS):
        return host
    rep = _KNOWN.get(h)
    return rep if rep else tag("host", h)


def _url(m: re.Match) -> str:
    scheme, userinfo, host = m.group(1), m.group(2), m.group(3)
    return scheme + ("***@" if userinfo else "") + host_mask(host)


_VERSION_BEFORE = re.compile(r"(?i)(?:version|ver\.?|build|release|driver|v)[ \t]*[:=]?[ \t]*$")


def _ipv4(m: re.Match) -> str:
    """An address, unless it reads as a version number (version 1.0.0.0, driver 31.0.15.1, Chrome/131.0.0.0)."""
    if _VERSION_BEFORE.search(m.string[max(0, m.start() - 12):m.start()]):
        return m.group(0)
    return ip_mask(m.group(0)) or m.group(0)


def _ipv6(m: re.Match) -> str:
    s = m.group(0)
    if not re.search(r"\d", s) or s.count(":") < 2:
        return s
    return ip_mask(s) or s


# ------------------------------------------------------------------ keys and devices

def _hubkey(m: re.Match) -> str:
    s = m.group(0)
    body = s.split("_", 1)[1]
    if not re.search(r"[0-9A-Z]", body) or not re.search(r"[A-Za-z]", body):   # a lower-case name, not a key
        return s
    return "pcsi_<code>" if s.startswith("pcsi_") else "pcs_<key>"


def _bearer(m: re.Match) -> str:
    """Bearer / Basic + a token: it has a digit, a capital after its first letter, or base64 padding. A plain word
    ("basic settings") is left."""
    v = m.group(2)
    if re.search(r"\d", v) or re.search(r"[A-Z]", v[1:]) or v.endswith("="):
        return m.group(1) + " <token>"
    return m.group(0)


def _device(m: re.Match) -> str:
    name = m.group(2).strip()
    if not name or TAG.fullmatch(name) or name.lower() in ("default", "none", "(null)", "disabled"):
        return m.group(0)
    return m.group(1) + tag("dev", name) + m.group(3)


_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_HOSTCHARS = r"[^\s/:?#'\"<>\[\]\\@,;()&=*%]+"
_HOST = r"(?:(?:host|ip|lan-ip|ts-ip)#[0-9a-f]{4}|<\w[\w-]*>|" + _HOSTCHARS + r")"          # an earlier tag is kept as is

# key = value: the value ends at the line's end (a quote left open never eats the next lines)
_KV_VALUE = r"([ \t]*[\"']?[ \t]*[:=][ \t]*)(\"[^\"\r\n]*\"?|'[^'\r\n]*'?|[^\s,;&)\"']+)"

_IPV4_GATE = re.compile(r"\d\.\d{1,3}\.\d{1,3}\.\d")
_IPV6_FULL = re.compile(r"(?:[0-9A-Fa-f]{1,4}:){7}")

# (pattern, replacement, gate): the pattern only runs when the gate says the text may hold it (a word in the
# lower-cased text, or a function of it). Keeps a log line, or an old log read in pieces, quick to clean.
RULES: list[tuple[re.Pattern, object, object]] = [
    # keys and tokens
    # no lookarounds (security review L1, 17 Dec 2026): a key glued to text (%22pcs_...%22, pcs_<key>x, pcs_<key>-part)
    # is still a key; _hubkey leaves a plain lower-case name
    (re.compile(r"pcsi?_[A-Za-z0-9_-]{43,}"), _hubkey, ("pcs_", "pcsi_")),
    (re.compile(r"(?i)\b(bearer|basic)[ \t]+([A-Za-z0-9._~+/=-]{8,})"), _bearer, ("bearer", "basic")),
    (re.compile(r"ya29\.[\w.-]+"), "<google-token>", ("ya29.",)),
    (re.compile(r"1//[\w-]{20,}"), "<google-token>", ("1//",)),
    (re.compile(r"GOCSPX-[\w-]+"), "<google-secret>", ("gocspx-",)),
    (re.compile(r"eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]+"), "<token>", ("eyj",)),                    # JWT
    # (?<![\w-]), not \b: \b started a lazy scan at every "a-a-a-..." boundary (quadratic; security review L2)
    (re.compile(r"(?i)(?<![\w-])([\w-]*?(?:password|passwd|pwd|secret|token|api_?key|hub_?key|auth)(?![a-z])[\w-]*)"
                + _KV_VALUE), r"\1\2***",
     ("pass", "pwd", "secret", "token", "key", "auth")),
    (re.compile(r"(?i)([?&#](?:key|token|access_token|refresh_token|code|sig|signature|password)=)[^&\s#\"']+"),
     r"\1***", ("key=", "token=", "code=", "sig=", "signature=", "password=")),
    # people
    (re.compile(r"[\w.+-]{1,64}@(?:[\w-]{1,63}\.)+[A-Za-z]{2,24}(?![\w-])"), "<email>", ("@",)),
    (re.compile(r"(?i)\b([a-z]:[\\/]+(?:users|documents and settings)[\\/]+)([^\\/:*?\"<>|\r\n]+)"), r"\1<user>",
     ("users", "documents and settings")),
    (re.compile(r"(?i)\b(onedrive - )([^\\/\r\n]+)"), r"\1<name>", ("onedrive - ",)),
    (re.compile(r"(?i)(drive\.google\.com/\S*?/d/|[?&]id=)[\w-]{20,}"), r"\1<id>", ("drive.google.com", "id=")),
    (re.compile(r"(?<![\w<])[@#][^\r\n:'\"\[\]<>]{1,100}?(?=\s+-\s+Discord\b)"), "<discord-name>", ("discord",)),
    (re.compile(r"(?i)\b((?:discord_?)?(?:user_?name|display_?name|global_?name|nick(?:name)?)|discord_?user)"
                + _KV_VALUE), r"\1\2<name>", ("name", "nick", "discord")),
    # audio devices (OBS log)
    (re.compile(r"(?i)(\bdevice name:[ \t]*)([^\r\n]+?)([ \t\r]*)$", re.M), _device, ("device name:",)),
    (re.compile(r"(?i)(\bdevice[ \t]+')([^'\r\n]{1,150})(')"), _device, ("device",)),
    # network: links, hosts, addresses
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]{1,15}://)([^\s/@'\"<>]*@)?(\[[0-9a-f:.%\w#-]+\]|" + _HOST + r")"), _url,
     ("://",)),
    (re.compile(r"(?i)\b(host\s*=\s*['\"]?)(" + _HOST + r")"), lambda m: m.group(1) + host_mask(m.group(2)), ("host",)),
    (re.compile(r"(?i)\b(connection to[ \t]+)(" + _HOST + r")"), lambda m: m.group(1) + host_mask(m.group(2)),
     ("connection to",)),
    (re.compile(r"(?i)\b(resolve\s+['\"])([^'\"\s]+)"), lambda m: m.group(1) + host_mask(m.group(2)), ("resolve",)),
    (re.compile(r"(?i)(?<![\w.#-])[a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net\b"), lambda m: host_mask(m.group(0)),
     (".ts.net",)),
    (re.compile(r"(?<![\w./\\-])" + _OCTET + r"(?:\." + _OCTET + r"){3}(?![\w-]|\.\d)"), _ipv4,
     lambda low: _IPV4_GATE.search(low) is not None),
    (re.compile(r"(?<![\w:.])(?=[0-9A-Fa-f:]*::|(?:[0-9A-Fa-f]{1,4}:){7})[0-9A-Fa-f:]{2,39}(?:%\w+)?(?![\w:])"),
     _ipv6, lambda low: "::" in low or (low.count(":") >= 7 and _IPV6_FULL.search(low) is not None)),
]
PATTERNS: list[tuple[re.Pattern, object]] = [(p, r) for p, r, _ in RULES]


def _gate_open(gate, low: str) -> bool:
    if gate is None:
        return True
    if callable(gate):
        return gate(low)
    return any(w in low for w in gate)


# ------------------------------------------------------------------ exact values of this PC

def _value_rx(values) -> re.Pattern | None:
    vals = sorted((v for v in values if v), key=len, reverse=True)
    if not vals:
        return None
    # no word boundary (security review L1, 17 Dec 2026): an exact known value glued to other text is still hidden
    return re.compile("(?:" + "|".join(re.escape(v) for v in vals) + ")", re.IGNORECASE)


def remember(value: str, replacement: str) -> None:
    """Hide this exact value (any case) from now on, in the log and in reports."""
    global _KNOWN_RX
    value = str(value or "").strip()
    if len(value) < 3 or value.lower() in _COMMON or _KNOWN.get(value.lower()) == replacement:
        return
    with _LOCK:
        _KNOWN[value.lower()] = replacement
        _KNOWN_RX = _value_rx(_KNOWN)


def remember_host(url: str) -> None:
    """The team hub's address: its host shows as <hub> (not for localhost / an IP: those have their own masks)."""
    try:
        from urllib.parse import urlsplit
        host = (urlsplit(url if "://" in str(url) else "http://" + str(url)).hostname or "").lower()
    except ValueError:
        return
    if host and host not in _LOCAL_NAMES and ip_mask(host) is None:
        remember(host, "<hub>")


def machine_secrets() -> list[tuple[str, str]]:
    """The Windows user name and the PC's name (read once)."""
    global _MACHINE
    if _MACHINE is None:
        out = []
        for n in {os.environ.get("USERNAME", ""), Path.home().name}:
            if n and len(n) >= 3 and n.lower() not in _COMMON:
                out.append((n, "<user>"))
        pc = os.environ.get("COMPUTERNAME", "")
        if pc and len(pc) >= 3 and pc.lower() not in _COMMON:
            out.append((pc, "<pc>"))
        _MACHINE = out
    return list(_MACHINE)


@functools.lru_cache(maxsize=32)
def _people_rx(users: tuple, pcs: tuple):
    """Windows user names: only as a path segment (C:\\Users\\<name>, \\\\server\\<name>, any case: Windows paths) or
    after user / username / account / owner. A name is also an ordinary word ("Max retries"), so never anywhere
    else. PC names: exact case, as a whole word."""
    out = []
    if users:
        alt = "|".join(re.escape(u) for u in sorted(users, key=len, reverse=True))
        out.append((re.compile(r"(?i)(?<=[\\/])(?:" + alt + r")(?=[\\/\"']|[ \t]*$|[ \t]*[\r\n])", re.M), "<user>"))
        out.append((re.compile(r"(?i)\b((?:user(?:[ _]?name)?|account|owner)[ \t]*[:=]?[ \t]*[\"']?)(?:" + alt
                               + r")(?![A-Za-z0-9])"), r"\1<user>"))
    if pcs:
        alt = "|".join(re.escape(p) for p in sorted(pcs, key=len, reverse=True))
        out.append((re.compile(r"(?<![\w-])(?:" + alt + r")(?![\w-])"), "<pc>"))
    return out


def _replace_values(t: str, pairs) -> str:
    """Exact values: the Windows user name and PC name by context (_people_rx), the rest (keys, passwords, hosts,
    device names) in any case as whole values."""
    users, pcs, rest = [], [], {}
    for v, r in pairs or ():
        v = str(v or "")
        if len(v) < 3:
            continue
        if r == "<user>":
            users.append(v)
        elif r == "<pc>":
            pcs.append(v)
        else:
            rest[v.lower()] = r
    if users or pcs:
        for rx, rep in _people_rx(tuple(sorted(set(users))), tuple(sorted(set(pcs)))):
            t = rx.sub(rep, t)
    if rest:
        t = _value_rx(rest).sub(lambda m: rest.get(m.group(0).lower(), m.group(0)), t)
    return t


# ------------------------------------------------------------------ the cleaner

def redact(text, secrets=None, machine: bool = True) -> str:
    """Text (a line or a block) with every secret and personal detail above taken out. `secrets`: more exact values
    with their replacement [(value, replacement)]; `machine`: also hide the Windows user and PC name."""
    t = "" if text is None else str(text)
    if not t:
        return t
    if secrets or machine:
        t = _replace_values(t, list(secrets or ()) + (machine_secrets() if machine else []))
    rx = _KNOWN_RX
    if rx is not None:
        known = _KNOWN
        t = rx.sub(lambda m: known.get(m.group(0).lower(), m.group(0)), t)
    low = t.lower()
    for pat, rep, gate in RULES:
        if _gate_open(gate, low):
            t2 = pat.sub(rep, t)
            if t2 != t:
                t, low = t2, t2.lower()
    return t


def clean_record(record) -> None:
    """A logging record, cleaned in place: its message, its traceback (exc_info) and its stack (stack_info)."""
    import logging
    try:
        msg = record.getMessage()
    except Exception:
        msg = None
    if msg is not None:
        clean = redact(msg)
        if clean != msg:
            record.msg, record.args = clean, None
    if record.exc_info and not record.exc_text:
        try:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        except Exception:
            record.exc_text = None
    if record.exc_text:
        record.exc_text = redact(record.exc_text)
    if record.stack_info:
        record.stack_info = redact(record.stack_info)
