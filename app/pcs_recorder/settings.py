"""Auto-record settings, saved next to the app's other settings:
%LOCALAPPDATA%\\PCS Scanner\\recorder.json"""
from __future__ import annotations

import json
import os
import re
import secrets
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

APP_DIR = Path(os.environ.get("PCS_DATA_DIR")
               or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PCS Scanner")
SETTINGS_FILE = APP_DIR / "recorder.json"
MIN_MAX_GB = 20          # below this a single scrim block may not fit
MAX_KEEP_DAYS = 90
MIN_MBPS, MAX_MBPS = 8, 60   # 8 = the floor that keeps HUD text readable (Twitch VODs are 8-10)
# Default video bitrate per encoder (coach's decision, 18 Nov 2026, from the bitrate study): AV1 at 10 Mbit/s reads
# the same as 12 (8 loses squads-left reads and a landing); HEVC and H.264 need 12 (H.264 at 8 gave wrong results).
AV1_MBPS, OTHER_MBPS = 10, 12
OLD_DEFAULT_MBPS = 12        # the single default up to 1.10.11: a saved 12 was never chosen by hand (load())
# NVIDIA HEVC / H.264: constant quality with a cap instead of a fixed bitrate (coach's decision, 16 Dec 2026, from the
# NVENC bitrate ladder on an RTX 3060: HEVC cq 32 capped at 24 Mbit/s averaged 16.6 Mbit/s, about 7.5 GB/h, and read
# better than HEVC 12 / 16 Mbit/s CBR with no critical game difference; H.264 cq 29 capped at 24 averaged 21.8).
# Only while the bitrate is automatic: a value picked by hand stays a fixed bitrate. AMD, Intel and AV1 (not on that
# test) keep their fixed bitrate. Average Mbit/s = the size estimate (disk check, GB per hour).
NV_CQ = {"hevc": 32, "h264": 29}
NV_CQ_AVG_MBPS = {"hevc": 17, "h264": 22}
NV_CQ_CAP_MBPS = 24


def as_int(v) -> int | None:
    """A whole number from Settings or recorder.json, or None: an empty box arrives as null (NaN), and a bool, a
    non-finite number or text that isn't a number is no number either (review 20 Nov 2026, L2)."""
    if isinstance(v, bool) or v is None:
        return None
    try:
        if isinstance(v, float):
            return int(v) if v == v and abs(v) != float("inf") else None
        return int(str(v).strip())
    except (TypeError, ValueError, OverflowError):
        return None


def default_mbps(encoder: str) -> int:
    """The recommended bitrate for this OBS encoder: 10 for AV1, 12 for HEVC / H.264 and before the encoder test."""
    return AV1_MBPS if "av1" in (encoder or "").lower() else OTHER_MBPS


def nv_codec(encoder: str) -> str | None:
    """"hevc" or "h264" for an NVIDIA HEVC / H.264 OBS encoder (new and legacy ids); None for AV1 and other vendors."""
    e = (encoder or "").lower()
    if "nvenc" not in e or "av1" in e:
        return None
    return "hevc" if "hevc" in e else "h264"
# voice app on track 2: name shown to the player, program(s) whose sound is recorded.
# TeamSpeak: the classic client (TeamSpeak 3) and the newer one (TeamSpeak 5/6) have different programs;
# both are listened to, only the one that runs makes sound.
VOICE_APPS = {"discord": ("Discord", ("Discord.exe",)),
              "teamspeak": ("TeamSpeak", ("ts3client_win64.exe", "TeamSpeak.exe")),
              "other": ("", ())}
_EXE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()+\-]{0,59}\.exe", re.IGNORECASE)
NOT_VOICE = {"r5apex.exe", "r5apex_dx12.exe", "obs64.exe", "explorer.exe", "pcs-scanner.exe"}


def valid_exe(name) -> str | None:
    """A program name like "Mumble.exe": a file name only (no folder, no drive, nothing a shell would read),
    ending in .exe; None otherwise. Apex, OBS and Explorer are refused (track 2 is for voice comms)."""
    n = str(name or "").strip()
    if not _EXE_RE.fullmatch(n) or n.lower() in NOT_VOICE:
        return None
    return n

@dataclass
class Settings:
    enabled: bool = False                              # auto-record on/off (turned on from the app window)
    start_with_windows: bool = True                    # app starts in the tray when Windows starts
    player: str = ""                                   # same EEC name as in the app
    hub_url: str = ""                                  # team hub, e.g. http://pcs-hub:8420 (empty = results stay on this PC)
    hub_url_old: str = ""                              # the address before the app moved it to TEAM_HUB by itself (move_hub)
    hub_url_held: str = ""                             # proved to be the team hub's, not moved: the hub backup copy needs it
    hub_url_stay: str = ""                             # the player went back to this one: never moved again
    folder: str = str(Path.home() / "Videos" / "PCS Recordings")
    keep_days: int = 7                                 # delete recordings older than this
    max_gb: int = 100                                  # the recorder's files never take more than this
    bitrate_mbps: int = OTHER_MBPS                     # constant bitrate; 12 Mbit/s ~ 5.4 GB per hour
    bitrate_auto: bool = True                          # bitrate follows the encoder (default_mbps) until set by hand
    hevc_unplayable: bool = False                      # H.264 chosen because this PC can't play HEVC (obs.hevc_switch)
    game_audio: bool = True                            # track 1: Apex's own sound only
    comms_consent: bool = False                        # the team agreed that voice comms are recorded
    discord_audio: bool = True                         # track 2: the voice app only (needs comms_consent + record_call)
    record_call: bool = False                          # the player's yes to the voice call (track 2) being recorded
    record_call_asked: bool = False                    # he answered it (setup step or Settings; coach's decision 2, 15 Dec 2026)
    voice_app: str = "discord"                         # track 2's program: discord | teamspeak | other
    voice_exe: str = ""                                # for "other": its program name, e.g. "Mumble.exe"
    mic_audio: bool = True                             # track 3: the player's microphone (needs comms_consent)
    mic_device: str = "default"                        # microphone for track 3 (OBS device id; "default" = Windows' own)
    send_mic: bool = True                              # mic track goes to the team with the scan results
    crash_reports: bool = True                         # send crash reports to the team hub (only when on the hub)
    server_scan: bool = False                          # scan on the team server (serverscan.py), this PC if it can't
    share_tracks: bool = False                         # my mic track shared with my team, theirs fetched by themselves
    share_asked: bool = False                          # the player answered the mic sharing question (setup step)
    share_clips: bool = False                          # my voice may go into teammates' clips (a separate yes, 20 Nov 2026)
    voice_asked: bool = False                          # comms consent / "Send my mic" answered or changed: a no may go to the hub
    voice_told_no: bool = False                        # the hub took his voice no (it deleted his mic tracks): not sent again
    transcript_consent: bool = False                   # comms transcripts (not built yet): each player says yes
    transcript_asked: bool = False                     # the player answered the transcripts question (setup step)
    transcripts_withdraw: bool = False                 # said no after yes: the hub must still be told (decision 21)
    hk_mute_game: str = "ctrl+alt+1"                   # hotkeys while recording ("" = none)
    hk_mute_discord: str = "ctrl+alt+2"
    hk_mute_mic: str = "ctrl+alt+3"
    hk_mark: str = "ctrl+alt+m"                        # "mark this moment" for the review
    hk_sounds: bool = True                             # short soft sound when a hotkey is used (chimes.py)
    hk_sound_volume: str = "quiet"                     # quiet | normal (coach, 6 Dec 2026: softer, quiet by default)
    nogame_keep_h: int = 24                            # recordings with no game: deleted after this (0 = at once)
    min_record_min: int = 5                            # shorter sessions not kept unless Apex crashed and restarted (0 = keep all)
    yt_enabled: bool = False                           # one YouTube video per scrim block, to the team channel
    yt_privacy: str = "unlisted"                       # unlisted | private
    yt_audio: str = "game"                             # game | mix (game + Discord + mic, needs comms_consent)
    yt_scrims_only: bool = True                        # skip blocks without a scrim game (ranked, pubs)
    yt_eec_verified: bool = True                       # by itself only scrims the scan saw AND the EEC lobby matches
    yt_gap_min: int = 45                               # recordings closer than this belong to the same block
    yt_since: float = 0.0                              # only blocks recorded after upload was turned on
    yt_team: str = "PCS"                               # team name in titles and descriptions
    yt_wait_eec: bool = True                           # wait for the EEC lobby link before uploading…
    yt_wait_eec_h: int = 12                            # …at most this long, then upload without it
    yt_when: str = "after_block"                       # after_block | night (while nobody uses the PC)
    night_from: int = 1                                # night window, hours (may cross midnight)
    night_to: int = 7
    night_idle_min: int = 20                           # no mouse/keyboard for this long first
    night_shutdown: bool = False                       # turn the PC off once the night uploads are done
    auto_scan: bool = True                             # scan after Apex closes unless the player clicks Skip
    scan_delay_s: int = 60                             # countdown before the scan starts on its own
    hl_chain_s: int = 8                                # highlights: takedowns this close (s) are one chain
    hl_multi_min: int = 3                              # ...this many enemies in a chain = a multi-kill highlight
    hl_double_s: int = 5                               # ...2 enemies this close (s) = a quick double
    capture: str = "window"                            # window | game | display
    obs_port: int = 4466
    obs_password: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    obs_password_new: bool = False                     # replaced once after versions <= 1.10.10 logged it (obs.py)
    encoder: str = ""                                  # found by the first-run encoder test
    # Settings → Games (coach's request, 19 Nov 2026): heavy work waits while any game runs, not only Apex
    game_pause: bool = True                            # pause heavy work while any game runs (Apex always pauses it)
    game_fullscreen: bool = False                      # also count a full-screen program in front (videos would too)
    game_exes: list = field(default_factory=list)      # the player's own games, by program name ("game.exe")
    game_ignore: list = field(default_factory=list)    # programs found as games that are not ("Remove")

    def repair_numbers(self) -> None:
        """Every whole-number setting that isn't one (null saved by an empty box in older versions, text, true / false)
        goes back to its default, so clamp() and every later save work (review 20 Nov 2026, L2)."""
        for f in fields(self):
            if f.type in ("int", int):
                v = as_int(getattr(self, f.name))
                setattr(self, f.name, f.default if v is None else v)

    def clamp(self) -> "Settings":
        self.repair_numbers()
        self.keep_days = max(1, min(MAX_KEEP_DAYS, int(self.keep_days)))
        self.max_gb = max(MIN_MAX_GB, int(self.max_gb))
        if self.bitrate_auto:
            self.bitrate_mbps = default_mbps(self.encoder)
        self.bitrate_mbps = max(MIN_MBPS, min(MAX_MBPS, int(self.bitrate_mbps)))
        self.scan_delay_s = max(5, min(600, int(self.scan_delay_s)))
        self.clamp_highlights()
        self.hub_url = hub_address(self.hub_url)
        for k in ("hub_url_old", "hub_url_held", "hub_url_stay"):
            setattr(self, k, hub_address(getattr(self, k)))
        for k in ("hk_mute_game", "hk_mute_discord", "hk_mute_mic", "hk_mark"):
            v = (getattr(self, k) or "").strip().lower().replace(" ", "")
            setattr(self, k, v if v == "" or parse_hotkey(v) else "")
        self.hk_sound_volume = self.hk_sound_volume if self.hk_sound_volume in ("quiet", "normal") else "quiet"
        self.yt_privacy = self.yt_privacy if self.yt_privacy in ("unlisted", "private") else "unlisted"
        self.yt_audio = self.yt_audio if self.yt_audio in ("game", "mix") else "game"
        self.yt_gap_min = max(10, min(240, int(self.yt_gap_min)))
        self.yt_wait_eec_h = max(1, min(72, int(self.yt_wait_eec_h)))
        self.nogame_keep_h = max(0, min(24 * 30, int(self.nogame_keep_h)))
        self.min_record_min = max(0, min(30, int(self.min_record_min)))
        self.yt_team = (self.yt_team or "").strip()[:30]
        self.yt_when = self.yt_when if self.yt_when in ("after_block", "night") else "after_block"
        self.night_from, self.night_to = int(self.night_from) % 24, int(self.night_to) % 24
        if self.night_from == self.night_to:
            self.night_to = (self.night_from + 6) % 24
        self.night_idle_min = max(5, min(180, int(self.night_idle_min)))
        if self.capture not in ("window", "game", "display"):
            self.capture = "window"
        self.voice_app = self.voice_app if self.voice_app in VOICE_APPS else "discord"
        self.voice_exe = valid_exe(self.voice_exe) or ""
        from .games import exe_list
        self.game_pause, self.game_fullscreen = bool(self.game_pause), bool(self.game_fullscreen)
        self.game_exes = exe_list(self.game_exes)
        self.game_ignore = [e for e in exe_list(self.game_ignore) if e not in self.game_exes]
        return self

    def clamp_highlights(self) -> None:          # same ranges as pcs_highlights.rules
        self.hl_chain_s = max(2, min(30, int(self.hl_chain_s)))
        self.hl_multi_min = max(2, min(6, int(self.hl_multi_min)))
        self.hl_double_s = max(1, min(self.hl_chain_s, int(self.hl_double_s)))

    def highlight_rules(self) -> str:
        """The highlight rules for the scanner (`--highlights`): chain seconds, enemies for a multi-kill, double seconds."""
        return f"{self.hl_chain_s},{self.hl_multi_min},{self.hl_double_s}"

    def mbps_for(self, encoder: str) -> int:
        """Bitrate to record with on this encoder: the player's own value, or the encoder's default
        (the encoder test tries each candidate at its own default)."""
        return default_mbps(encoder) if self.bitrate_auto else self.bitrate_mbps

    def cq_for(self, encoder: str) -> int | None:
        """Constant-quality level to record with on this encoder (NVIDIA HEVC / H.264 while the bitrate is
        automatic), or None = fixed bitrate (mbps_for)."""
        codec = nv_codec(encoder)
        return NV_CQ[codec] if codec and self.bitrate_auto else None

    def video_mbps(self) -> float:
        """Expected average video Mbit/s on the current encoder, for size estimates."""
        codec = nv_codec(self.encoder)
        return NV_CQ_AVG_MBPS[codec] if self.cq_for(self.encoder) else self.bitrate_mbps

    def set_bitrate(self, mbps) -> None:
        """A bitrate from the Settings page. The page sends the shown value with every save, so an unchanged value
        keeps the setting as it was; a new value is the player's own unless it is the encoder's default."""
        mbps = max(MIN_MBPS, min(MAX_MBPS, int(mbps)))
        if mbps != self.bitrate_mbps:
            self.bitrate_mbps = mbps
            self.bitrate_auto = mbps == default_mbps(self.encoder)

    def voice_exes(self) -> list[str]:
        """The program(s) whose sound goes on track 2 (none when "other" has no valid program yet)."""
        if self.voice_app == "other":
            exe = valid_exe(self.voice_exe)
            return [exe] if exe else []
        return list(VOICE_APPS.get(self.voice_app, VOICE_APPS["discord"])[1])

    def voice_name(self) -> str:
        """The voice app's name as the player reads it: "Discord", "TeamSpeak", "Mumble"…"""
        if self.voice_app == "other":
            exe = valid_exe(self.voice_exe)
            return exe[:-4] if exe else "Voice app"
        return VOICE_APPS.get(self.voice_app, VOICE_APPS["discord"])[0]

    def tracks(self) -> list[str]:
        """Audio tracks recorded, in file order (track 1, 2, 3). "discord" = the voice app's track (key kept so
        saved recordings and settings stay readable). The voice app's track needs the player's own yes to the call
        being recorded (`record_call`), apart from sharing his mic (coach's decision 2, 15 Dec 2026: "split")."""
        t = ["game"] if self.game_audio else []
        if self.comms_consent:
            voice = self.record_call and self.discord_audio and bool(self.voice_exes())
            t += [n for n, on in (("discord", voice), ("mic", self.mic_audio)) if on]
        return t

    @property
    def gb_per_hour(self) -> float:
        return (self.video_mbps() * 1000 + 160 * len(self.tracks())) * 3600 / 8 / 1e6   # video + audio tracks

    @property
    def folder_path(self) -> Path:
        p = Path(self.folder)
        p.mkdir(parents=True, exist_ok=True)
        return p


def hub_address(text) -> str:
    """The hub address as typed or pasted → `scheme://host[:port]`. Without a scheme: `https://` for a public name
    (`hub.example.com`: the public hub is https only), `http://` for the home network and Tailscale (an IP address,
    a port given, a one-word name, `.local` / `.lan` / `.home` / `.ts.net` names). A pasted page address
    (`https://hub.x/coach/`) keeps only the hub's address. Anything unreadable is kept as typed (the Test says so)."""
    import ipaddress
    from urllib.parse import urlsplit
    t = str(text or "").strip().rstrip("/")
    if not t:
        return ""
    if "://" not in t:
        host = t.split("/", 1)[0]
        name, _, port = host.rpartition(":") if host.count(":") == 1 else (host, "", "")
        name = name.strip("[]").lower()
        try:
            ipaddress.ip_address(name)
            local = True
        except ValueError:
            local = bool(port) or "." not in name or name.endswith((".local", ".lan", ".home", ".internal", ".ts.net"))
        t = ("http://" if local else "https://") + t
    try:
        u = urlsplit(t)
        if u.scheme in ("http", "https") and u.netloc and "@" not in u.netloc:
            return f"{u.scheme}://{u.netloc}"
    except ValueError:
        pass
    return t


# ------------------------------------------------------------------ the team hub's one address
#
# The team hub moves to another machine: its home network and Tailscale addresses stop working then, its public name
# goes on. So an app that still has another address of THIS hub saved changes it by itself, while the old one answers.
# Which addresses those are doesn't stand here (this code is public): the saved address is asked for /api/ping, without
# the key, and the hub answers with its `hub_id`, a random number. Only the SHA-256 of the team hub's number stands
# here. Another team's hub has another number and is left alone. No answer = nothing changes, asked again later.
# The number is public: every hub tells it to whoever asks at its home address, so neither it nor the hash is a secret.
# It tells our hub from an honest other one and proves nothing against a hostile hub, which could simply repeat it. All
# that one could reach is that the app goes to TEAM_HUB, which proves itself with its certificate.
TEAM_HUB = "https://hub.godspot.cc"
TEAM_HUB_ID = "751899cf277364df26ef051c97167185b49458b942d0d3a72f70cf9cf025b596"
_HOME_NAMES = (".local", ".lan", ".home", ".internal", ".ts.net")


def _host(url: str) -> str:
    from urllib.parse import urlsplit
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _own_address(address: str) -> bool:
    """Is it one of this PC's own addresses (home network, Tailscale, localhost)? Windows would send to it from the same
    address. Nothing is sent: connecting a datagram socket only picks the way. Can't be told = yes."""
    import ipaddress
    import socket
    bare, _, zone = address.partition("%")
    ip = ipaddress.ip_address(bare)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip.is_loopback or ip.is_unspecified:
        return True
    to = (str(ip), 9) if ip.version == 4 else (str(ip), 9, 0, int(zone) if zone.isdigit() else 0)
    with socket.socket(socket.AF_INET if ip.version == 4 else socket.AF_INET6, socket.SOCK_DGRAM) as s:
        s.connect(to)
        return ipaddress.ip_address(s.getsockname()[0].partition("%")[0]) == ip


def _this_pc(host: str) -> bool:
    """This PC itself: localhost, its own name, or a name / number that leads to one of its own addresses. A test copy of
    the hub has the team hub's id too, and an app that uses one on this PC must never go to the live hub. Can't be
    told (the name isn't found, no network) = yes: such an address stays as it is, it couldn't answer either."""
    import socket
    if host == "localhost" or host.endswith(".localhost") or host.split(".")[0] == socket.gethostname().lower():
        return True
    try:
        found = {str(a[4][0]) for a in socket.getaddrinfo(host, None)}
        return any(_own_address(a) for a in found)
    except (OSError, ValueError):                            # a UnicodeError is a ValueError
        return True


def home_address(url: str) -> bool:
    """An address of the home network or Tailscale: a private IP address, a one-word name, `.local` / `.ts.net`...
    Never a public name, never this PC itself (a coach's or a test hub here), under whatever name or address."""
    import ipaddress
    host = _host(url)
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
        ip = getattr(ip, "ipv4_mapped", None) or ip
        home = ip.is_private or (ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10"))
    except ValueError:
        home = "." not in host or host.endswith(_HOME_NAMES)
    return home and not _this_pc(host)


def ask_ping(url: str) -> dict:
    """The hub's /api/ping, asked WITHOUT the key. An https address has to prove itself with its certificate, and
    nothing is followed anywhere else. {} = no usable answer."""
    import requests
    try:
        with requests.get(url + "/api/ping", timeout=5, allow_redirects=False, stream=True) as r:
            d = json.loads(next(r.iter_content(4096), b"")) if r.status_code == 200 else {}
    except (requests.RequestException, ValueError):
        return {}
    return d if isinstance(d, dict) and d.get("ok") is True else {}


def move_hub(s: Settings, keep=lambda: False, asked: bool = False) -> bool:
    """The saved address is another one of the team hub's: it becomes TEAM_HUB and is saved; the old one is kept
    (`hub_url_old`). The key is not touched, and not sent anywhere here. True = changed.
    - the public name without https, or with a port: always;
    - a home network / Tailscale address: only when the hub there says it is the team hub (TEAM_HUB_ID);
    - everything else, and an address the player went back to: never.
    TEAM_HUB must answer first, with a valid certificate. Then `keep()` may still say no: the address stays.
    `asked`: the player pressed the button for an address held back before (`hub_url_held`, so it is proved already).
    That mark is a plain field in the settings file: no protection against somebody who edits that file."""
    import hashlib
    old = s.hub_url
    if not old or old in (TEAM_HUB, s.hub_url_stay):
        return False
    if _host(old) != _host(TEAM_HUB) and not (asked and old == s.hub_url_held):
        if not home_address(old):
            return False
        hub_id = ask_ping(old).get("hub_id")
        if not isinstance(hub_id, str) or hashlib.sha256(hub_id.encode("utf-8", "replace")).hexdigest() != TEAM_HUB_ID:
            return False
    if not ask_ping(TEAM_HUB) or keep() or s.hub_url != old:     # or changed by the player meanwhile
        return False
    before = s.hub_url_old, s.hub_url_held
    s.hub_url, s.hub_url_old, s.hub_url_held = TEAM_HUB, old, ""
    try:
        save(s)
    except OSError:
        s.hub_url, (s.hub_url_old, s.hub_url_held) = old, before
        return False
    return True


def hub_way_back(s: Settings) -> str:
    """The address from before move_hub, while the app is still on TEAM_HUB; "" = none. The public name without https
    is none: the key would cross the internet unprotected."""
    old = s.hub_url_old
    return old if old and s.hub_url == TEAM_HUB and _host(old) != _host(TEAM_HUB) else ""


def saved_highlight_rules() -> str:
    """The highlight rules saved in recorder.json (read only: the scan process never writes the settings)."""
    s = Settings()
    try:
        saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        for k in ("hl_chain_s", "hl_multi_min", "hl_double_s"):
            if k in saved:
                setattr(s, k, saved[k])
        s.repair_numbers()
        s.clamp_highlights()
    except (OSError, ValueError, TypeError, AttributeError):
        s = Settings()
    return s.highlight_rules()


def load() -> Settings:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    s = Settings()
    if not SETTINGS_FILE.exists():
        s.enabled = True                               # new install: auto-record on (coach, 18 Nov 2026); setup step can turn it off
    else:
        try:
            saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            for k, v in saved.items():
                if hasattr(s, k):
                    setattr(s, k, v)
            if "voice_asked" not in saved and not s.comms_consent:   # consent already off before this version:
                s.voice_asked = True                       # the hub is told no once (decision 4 applies to old tracks too)
            if "record_call_asked" not in saved:          # saved before the call question: keep recording the voice
                s.record_call = bool(s.comms_consent and s.discord_audio)   # app as before, until he answers it
            if "bitrate_auto" not in saved:                # saved before the per-encoder default:
                s.bitrate_auto = saved.get("bitrate_mbps", OLD_DEFAULT_MBPS) == OLD_DEFAULT_MBPS   # keep a hand-set value
        except (json.JSONDecodeError, OSError, TypeError, ValueError):
            pass
    save(s)
    return s


def save(s: Settings) -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(asdict(s.clamp()), indent=2), encoding="utf-8")


MODS = {"ctrl": 0x2, "alt": 0x1, "shift": 0x4, "win": 0x8}


SPECIAL_KEYS = {"pause": 0x13, "scrolllock": 0x91, "insert": 0x2D, "home": 0x24, "end": 0x23,
                "pageup": 0x21, "pagedown": 0x22, "numlock": 0x90, "numadd": 0x6B, "numsub": 0x6D,
                "nummul": 0x6A, "numdiv": 0x6F, "numdot": 0x6E}


def parse_hotkey(text: str) -> tuple[int, int] | None:
    """'ctrl+alt+1', 'f5', 'shift+f8', 'num7' -> (modifier flags, virtual-key code) for Windows RegisterHotKey;
    None if invalid.
    - Letters and digits need Ctrl, Alt or Win, so a hotkey never takes a key used to play or to type.
    - F1-F24, numpad keys, Pause, Scroll Lock, Insert, Home, End, Page Up/Down may be used alone or with one
      modifier (handy for controller players: a key they never touch while playing)."""
    parts = [p for p in (text or "").lower().replace(" ", "").split("+") if p]
    if not parts or len(parts) > 3:
        return None
    mods, key = 0, parts[-1]
    for p in parts[:-1]:
        if p not in MODS:
            return None
        mods |= MODS[p]
    if len(key) == 1 and (key.isdigit() or "a" <= key <= "z"):
        if not mods & (MODS["ctrl"] | MODS["alt"] | MODS["win"]):
            return None
        vk = ord(key.upper())
    elif key.startswith("f") and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        vk = 0x70 + int(key[1:]) - 1
    elif key.startswith("num") and key[3:].isdigit() and len(key) == 4:
        vk = 0x60 + int(key[3:])
    elif key in SPECIAL_KEYS:
        vk = SPECIAL_KEYS[key]
    else:
        return None
    return mods | 0x4000, vk                              # 0x4000 = MOD_NOREPEAT
