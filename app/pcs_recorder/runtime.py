"""Runs the auto-recorder inside PCS Scanner: tray icon, scan prompt, settings window,
first-time setup, start with Windows, and uploads (team hub)."""
from __future__ import annotations

import ctypes
import logging
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk

from . import chimes, crash
from . import hub as hubmod
from . import obs as obsmod
from . import settings as st
from .core import NoHub, Recorder

try:                                    # the player's language for what the corner messages and tray say (logs stay English)
    import pcs_i18n as _i18n
except ImportError:                     # a tool that runs without the app folder on its path
    _i18n = None


def tx(text: str) -> str:
    return _i18n.tx(text) if _i18n else text

log = logging.getLogger("recorder")
PANEL, INK, MUTED, RED = "#1b1a18", "#f1efea", "#a39f96", "#ba1c14"
GUARD_PORT = 4467          # localhost only: one background recorder per PC, and "show window" requests


class _DevMode(ctypes.Structure):
    """Windows' DEVMODEW (display fields only matter here)."""
    _fields_ = [("dmDeviceName", ctypes.c_wchar * 32), ("dmSpecVersion", ctypes.c_ushort),
                ("dmDriverVersion", ctypes.c_ushort), ("dmSize", ctypes.c_ushort), ("dmDriverExtra", ctypes.c_ushort),
                ("dmFields", ctypes.c_ulong), ("dmPositionX", ctypes.c_long), ("dmPositionY", ctypes.c_long),
                ("dmDisplayOrientation", ctypes.c_ulong), ("dmDisplayFixedOutput", ctypes.c_ulong),
                ("dmColor", ctypes.c_short), ("dmDuplex", ctypes.c_short), ("dmYResolution", ctypes.c_short),
                ("dmTTOption", ctypes.c_short), ("dmCollate", ctypes.c_short), ("dmFormName", ctypes.c_wchar * 32),
                ("dmLogPixels", ctypes.c_ushort), ("dmBitsPerPel", ctypes.c_ulong), ("dmPelsWidth", ctypes.c_ulong),
                ("dmPelsHeight", ctypes.c_ulong), ("dmDisplayFlags", ctypes.c_ulong),
                ("dmDisplayFrequency", ctypes.c_ulong), ("dmICMMethod", ctypes.c_ulong), ("dmICMIntent", ctypes.c_ulong),
                ("dmMediaType", ctypes.c_ulong), ("dmDitherType", ctypes.c_ulong), ("dmReserved1", ctypes.c_ulong),
                ("dmReserved2", ctypes.c_ulong), ("dmPanningWidth", ctypes.c_ulong), ("dmPanningHeight", ctypes.c_ulong)]


_USER32 = None


def _u32():
    """A private user32 handle: its argtypes / restype are set here without touching ctypes.windll (shared by every
    module of the app)."""
    global _USER32
    if _USER32 is None:
        from ctypes import wintypes
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.EnumDisplaySettingsW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
        u.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        u.MonitorFromWindow.restype = wintypes.HMONITOR
        u.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.c_void_p]
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.c_void_p]
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.GetWindow.argtypes = [wintypes.HWND, ctypes.c_uint]
        u.GetWindow.restype = wintypes.HWND
        _USER32 = u
    return _USER32


def desktop_mode(device: str | None = None, which: int = -2) -> tuple[int, int] | None:
    """A screen's size as saved in Windows' display settings (ENUM_REGISTRY_SETTINGS, -2; -1 = the mode right now).
    A game in exclusive fullscreen changes the screen's mode only for as long as it runs (Apex 4:3 stretched:
    1440 x 1080 on a 2560 x 1440 screen) and never this saved size. device: a screen's name ('\\\\.\\DISPLAY2'),
    None = the primary screen. None if Windows doesn't say: a screen unplugged since, or the saved size given as
    0 x 0 (seen on the coach's PC, even for the primary screen: the canvas then fell back to the size right now
    without a word, so a fullscreen game's mode could become the canvas again, as before #156)."""
    try:
        dm = _DevMode()
        dm.dmSize = ctypes.sizeof(_DevMode)
        if _u32().EnumDisplaySettingsW(device, which & 0xFFFFFFFF, ctypes.byref(dm)):
            w, h = int(dm.dmPelsWidth), int(dm.dmPelsHeight)
            return (w, h) if w > 0 and h > 0 else None
    except Exception:
        pass
    return None


def display_modes(device: str | None = None) -> list[tuple[int, int]]:
    """Every size a screen offers (EnumDisplaySettings; None = the primary screen), [] if Windows doesn't say."""
    out = set()
    try:
        dm = _DevMode()
        dm.dmSize = ctypes.sizeof(_DevMode)
        i = 0
        while i < 2000 and _u32().EnumDisplaySettingsW(device, i, ctypes.byref(dm)):
            out.add((int(dm.dmPelsWidth), int(dm.dmPelsHeight)))
            i += 1
    except Exception:
        pass
    return sorted(out)


def canvas_size(saved: tuple[int, int] | None, current: tuple[int, int],
                modes: list[tuple[int, int]] | None = None) -> tuple[int, int]:
    """OBS's canvas: the screen's saved desktop size (what the player's screen shows, a 4:3 stretched game included),
    else the size right now. 16:9 players: both are the same, so nothing changes for them.
    A desktop itself set to 4:3 or 5:4 (the graphics driver stretches it to a 16:9 screen) on a 16:9 screen: the 16:9
    size of the same height (else the smallest taller one), so the recording looks like the screen.
    A 16:9 screen = its largest size is 16:9 (odd-resolution audit fix 8, 17 Dec 2026): a real 4:3 or 5:4 monitor
    often lists 16:9 sizes too (GPU scaling), and its picture was then stretched to 16:9 although the player sees it
    unstretched. Its largest size (the panel's own; DSR / VSR add larger ones of the same shape) is not 16:9: the
    desktop is kept (4:3: read as 4:3 stretched, 5:4: "screen shape not supported")."""
    w, h = saved if saved and saved[0] >= 640 and saved[1] >= 360 else current
    native = max(modes, key=lambda m: (m[0] * m[1], m[0])) if modes else None
    if h > 0 and w / h < 1.55 and native and 1.7 <= native[0] / native[1] <= 1.8:
        wide = [m for m in modes if 1.7 <= m[0] / m[1] <= 1.8]
        same = [m for m in wide if m[1] == h]
        taller = sorted((m for m in wide if m[1] > h), key=lambda m: m[1])
        if same or taller:
            return max(same) if same else taller[0]
    return w, h


class _Rect(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _MonitorInfoEx(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_ulong), ("rcMonitor", _Rect), ("rcWork", _Rect), ("dwFlags", ctypes.c_ulong),
                ("szDevice", ctypes.c_wchar * 32)]


def _monitor_info(mon) -> tuple[str, bool] | None:
    mi = _MonitorInfoEx()
    mi.cbSize = ctypes.sizeof(_MonitorInfoEx)
    if not mon or not _u32().GetMonitorInfoW(mon, ctypes.byref(mi)):
        return None
    return mi.szDevice, bool(mi.dwFlags & 1)                                   # MONITORINFOF_PRIMARY


def attached_screens() -> dict[str, bool]:
    """{screen name: primary?} of the screens in use now (EnumDisplayMonitors), {} if Windows doesn't say."""
    if os.name != "nt":
        return {}
    out: dict[str, bool] = {}
    try:
        from ctypes import wintypes

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.c_void_p, wintypes.LPARAM)
        def each(mon, _dc, _rect, _):
            info = _monitor_info(mon)
            if info:
                out[info[0]] = info[1]
            return True
        _u32().EnumDisplayMonitors(None, None, each, 0)
    except Exception:
        log.debug("screens not listed", exc_info=True)
    return out


def apex_monitor(names=None) -> tuple[str, bool] | None:
    """(screen name, primary?) of the screen holding Apex's biggest visible window, None when Apex shows no window yet
    or Windows doesn't say (odd-resolution audit fix 7, 17 Dec 2026: the canvas followed the primary screen even with
    Apex on another one). Only window handles and the process names snapshot (games.DETECTOR: no process is opened)
    are read; nothing touches the game."""
    if os.name != "nt":
        return None
    try:
        from ctypes import wintypes
        from . import games
        pids = {pid for pid, n in (names if names is not None else games.DETECTOR.names()).items() if n in games.APEX_EXES}
        if not pids:
            return None
        u = _u32()
        best = [0, None]

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def each(hwnd, _):
            if u.IsWindowVisible(hwnd) and not u.GetWindow(hwnd, 4):          # top-level windows only
                pid = wintypes.DWORD()
                u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                r = _Rect()
                if pid.value in pids and u.GetWindowRect(hwnd, ctypes.byref(r)):
                    area = max(0, r.right - r.left) * max(0, r.bottom - r.top)
                    if area > best[0]:
                        best[0], best[1] = area, hwnd
            return True
        u.EnumWindows(each, 0)
        if not best[1]:
            return None
        return _monitor_info(u.MonitorFromWindow(best[1], 2))                 # MONITOR_DEFAULTTONEAREST
    except Exception:
        log.debug("Apex's screen not found", exc_info=True)
        return None


# screen.json in the data folder: {"device": the screen Apex was last seen on (None = the primary one), "size": that
# screen's canvas then, "desktops": {"primary" | screen name: its desktop size, seen while Apex was closed}}
SCREEN_FILE = st.APP_DIR / "screen.json"
LAST_SCREEN: dict = {}                         # the screen the last screen_size() call used: {"device", "size"}


def _screen_state() -> dict:
    import json
    try:
        d = json.loads(SCREEN_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_screen_state(d: dict) -> None:
    import json
    try:
        SCREEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        SCREEN_FILE.write_text(json.dumps(d), encoding="utf-8")
    except OSError:
        pass


def remember_screen(found: tuple[str, bool] | None, size: tuple[int, int] | None = None) -> None:
    """Keeps the screen Apex is on (seen during a recording) and its canvas size, for the next start (when Apex has no
    window yet)."""
    if found is None:
        return
    device = None if found[1] else found[0]
    d = _screen_state()
    new = {"device": device, "size": list(size) if size else None}
    if {k: d.get(k) for k in new} != new:
        d.update(new)
        _save_screen_state(d)
        log.info("Apex runs on %s", device or "the primary screen")


def target_screen(found=None, remembered=None, exists=None) -> str | None:
    """The screen to record (None = the primary one): the one Apex's window is on now, else the one it was last seen
    on while recording (screen.json; Apex shows its window a few seconds after it starts, when OBS is set up), if that
    screen is still in use (EnumDisplayMonitors)."""
    found = apex_monitor() if found is None else found
    if found:
        return None if found[1] else found[0]
    if remembered is None:
        remembered = _screen_state().get("device")
    if remembered and (exists or (lambda dev: dev in attached_screens()))(remembered):
        return remembered
    return None


def known_desktop(device: str | None, now: tuple[int, int], apex_running) -> tuple[int, int] | None:
    """The desktop size when Windows gives no saved size (0 x 0): while Apex is closed the mode right now is the desktop
    (kept in screen.json per screen); while it runs, the size kept then (a fullscreen game may have changed the mode)."""
    key = device or "primary"
    d = _screen_state()
    desk = d.get("desktops") if isinstance(d.get("desktops"), dict) else {}
    if not apex_running():
        if desk.get(key) != list(now):
            desk[key] = list(now)
            d["desktops"] = desk
            _save_screen_state(d)
        return now
    kept = desk.get(key)
    return (int(kept[0]), int(kept[1])) if isinstance(kept, list) and len(kept) == 2 else None


def screen_size(device: str | None = "", apex_running=None) -> tuple[int, int]:
    """The size OBS records at (its canvas): see canvas_size. device: '' = the screen Apex is on (target_screen),
    None = the primary screen, or a screen's name. The screen used is kept in LAST_SCREEN."""
    if device == "":
        device = target_screen()
    try:
        u = ctypes.windll.user32
        u.SetProcessDPIAware()
        current = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    except Exception:
        return 2560, 1440
    if device:
        now = desktop_mode(device, -1)                    # ENUM_CURRENT_SETTINGS of that screen
        if now is None:
            device = None                                 # gone: the primary screen, as before
        else:
            current = now
    saved = desktop_mode(device)
    if saved is None:                                     # Windows gives no saved size: what we know of the desktop
        if apex_running is None:
            from . import games
            apex_running = games.apex_running
        saved = known_desktop(device, current, apex_running)
        if saved is None:
            log.info("no saved desktop size for %s: the size right now is used", device or "the primary screen")
    w, h = saved if saved and saved[0] >= 640 and saved[1] >= 360 else current
    size = canvas_size(saved, current, display_modes(device) if h > 0 and w / h < 1.55 else None)
    if size != current:
        log.info("screen is at %dx%d now (a game in fullscreen?): OBS canvas %dx%d", *current, *size)
    if device:
        log.info("Apex's screen is not the primary one: OBS canvas %dx%d from %s", *size, device)
    LAST_SCREEN.clear()
    LAST_SCREEN.update(device=device, size=list(size))
    return size


# ------------------------------------------------------------------ single instance

def ask_running_instance_to_show() -> bool:
    """True if a background PCS Scanner is already running (it is asked to show its window)."""
    try:
        with socket.create_connection(("127.0.0.1", GUARD_PORT), timeout=1) as c:
            c.sendall(b"show")
        return True
    except OSError:
        return False


def hold_guard(on_show) -> socket.socket | None:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", GUARD_PORT))
    except OSError:
        return None
    s.listen(2)

    def serve():
        while True:
            try:
                c, _ = s.accept()
            except OSError:
                return
            try:
                c.settimeout(2)                       # a client that never sends can't block the next "show"
                if c.recv(16) == b"show":
                    on_show()
            except OSError:
                pass
            finally:
                c.close()
    threading.Thread(target=serve, daemon=True).start()
    return s


# ------------------------------------------------------------------ start with Windows

def startup_link() -> Path:
    return Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "PCS Scanner.lnk"


def set_start_with_windows(on: bool) -> None:
    lnk = startup_link()
    if not on:
        lnk.unlink(missing_ok=True)
        return
    if getattr(sys, "frozen", False):
        target, args, wd = sys.executable, "--background", str(Path(sys.executable).parent)
    else:
        target = str(Path(sys.executable).with_name("pythonw.exe"))
        script = str(Path(__file__).resolve().parent.parent / "pcs_app.py")
        args, wd = f'"{script}" --background', str(Path(script).parent)
    ps = (f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut('{lnk}'); $s.TargetPath='{target}'; "
          f"$s.Arguments='{args}'; $s.WorkingDirectory='{wd}'; $s.Save()")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], creationflags=0x08000000, timeout=30)


# ------------------------------------------------------------------ OBS, hub, uploads

class ObsAdapter:
    def __init__(self, s: st.Settings):
        self.s = s
        self.obs = obsmod.OBS(s)
        self.ready = False

    def ensure_ready(self) -> None:
        if not obsmod.installed():
            raise RuntimeError("OBS isn't set up yet: open PCS Scanner and turn on Auto-record")
        LAST_SCREEN.clear()
        w, h = screen_size()
        self.canvas_screen = LAST_SCREEN.get("device")      # the screen the canvas was taken from (None = primary)
        try:                                # no HEVC playback on this PC: the same card's H.264 (before the signature)
            obsmod.hevc_switch(self.s)
        except Exception:                   # never keeps OBS from starting
            log.warning("HEVC check before OBS start failed", exc_info=True)
        # the canvas size is part of what OBS was started with: a canvas made while a game had the screen in another
        # mode (1.15.0 and older: 1440 x 1080 under Apex 4:3 stretched, the right part of the picture cut off) is
        # replaced by a restart before the next recording, and basic.ini is written again with the right size
        sig = f"{obsmod.config_signature(self.s)}|{w}x{h}"
        if obsmod.is_running() and getattr(self, "sig", None) != sig:
            # settings changed, or OBS was left running by an older start: restart it with the current
            # settings (this happens as Apex starts, before recording, and takes a few seconds)
            obsmod.close()
            self.ready = False
        if not obsmod.is_running():
            self.ready = False
            obsmod.renew_password(self.s)                 # once (closed OBS only), before OBS reads its config
            obsmod.write_config(self.s, self.s.encoder or "av1_texture_amf", w, h)
            obsmod.launch()
            self.sig = sig
        if not self.ready:
            self.obs.connect()
            self.obs.prepare(w, h, self.s.encoder or None)
            self.ready = True

    @property
    def tracks(self) -> list[str] | None:
        """The audio tracks OBS was set up with (obs.OBS.prepare), in file order; None before it was. The Recorder
        writes this layout for the recording, never the settings at that moment (they may change during the start)."""
        return getattr(self.obs, "tracks", None)

    def screen(self) -> tuple[int, int]:
        """The screen size OBS's canvas follows now (the recording check's Screen item)."""
        return screen_size()

    def note_screen(self) -> dict | None:
        """While recording (Apex's window is up by then): keeps the screen Apex is on for the next start. -> None, or
        {apex, canvas} (screen names, "primary") when Apex is on another screen than the one the canvas was taken from:
        this recording has the other screen's shape (OBS can't change its canvas while it records; the next session
        records Apex's screen)."""
        found = apex_monitor()
        if found is None:
            return None
        apex_dev = None if found[1] else found[0]
        size = screen_size(apex_dev) if apex_dev != getattr(self, "canvas_screen", apex_dev) else \
            tuple((getattr(self.obs, "video", None) or {}).get("screen") or ()) or None
        remember_screen(found, size)
        canvas = getattr(self, "canvas_screen", apex_dev)
        if canvas == apex_dev:
            return None
        return {"apex": apex_dev or "primary", "canvas": canvas or "primary"}

    def source_size(self) -> tuple[int, int] | None:
        """The game picture's own size in OBS (obs.OBS.source_size), None before OBS is ready or when it doesn't say."""
        fn = getattr(self.obs, "source_size", None)
        return fn() if fn and self.ready else None

    @property
    def video(self) -> dict | None:
        """The screen, canvas and recorded sizes OBS was set up with (obs.OBS.prepare); None before it was."""
        return getattr(self.obs, "video", None)

    START_WAIT_S = 8

    def start(self):
        """Start recording. When OBS's log says it couldn't open the file (Controlled folder access, a folder it may
        not write in), OBS is closed at once: that also closes the error box OBS puts on the screen, in the game."""
        at = obsmod.newest_log()
        mark = obsmod.log_size(at)
        err = None
        fit = getattr(self.obs, "fit_capture", None)
        if fit:                                      # every start: the picture fills the canvas (4:3 stretched)
            fit()
        try:
            self.obs.start()
        except Exception as e:                       # OBS's error box can hold the answer until it times out
            err = e
        end = time.time() + self.START_WAIT_S
        while True:
            try:
                if err is None and self.obs.recording():
                    return
            except Exception:
                pass
            if at is not None and obsmod.unable_to_open(obsmod.read_log(at, mark)):
                obsmod.close()
                self.ready = False
                raise obsmod.FolderError("Can't write to the recordings folder")
            if time.time() >= end or err is not None:
                break
            time.sleep(0.25)
        if err is not None:
            raise err                                # else: the recorder's own check 30 s later

    def test_write(self) -> bool:
        """Check again: OBS records a 2-second test file in the recordings folder (named "PCS write test …", deleted
        at once). False = OBS can't write there; OBS is then closed (its error box with it)."""
        c = self.obs.c
        test_name = "PCS write test %CCYY-%MM-%DD %hh-%mm-%ss"
        ok = False
        try:
            c.set_profile_parameter("Output", "FilenameFormatting", test_name)
            try:
                c.start_record()
            except Exception as e:
                log.info("write test: start refused: %s", e)
            for _ in range(16):
                time.sleep(0.25)
                if self.obs.recording():
                    ok = True
                    break
            if ok:
                time.sleep(1.5)
                path = self.obs.stop()
                time.sleep(1.5)
                if path:
                    p = Path(path)
                    for f in p.parent.glob(p.stem + "*"):
                        if f.name.startswith("PCS write test "):
                            f.unlink(missing_ok=True)
        finally:
            try:
                c.set_profile_parameter("Output", "FilenameFormatting", obsmod.FILENAME)
            except Exception:
                pass
            if not ok:
                obsmod.close()
                self.ready = False
        return ok

    def stop(self):
        return self.obs.stop()

    def mute(self, track: str, muted: bool) -> bool:
        return self.obs.mute(track, muted)

    def elapsed(self):
        return self.obs.elapsed()


class Hotkeys:
    """Global hotkeys, registered only while a recording runs (so they never take a key away otherwise).
    Uses Windows RegisterHotKey, the same mechanism as Discord's keybinds: no keyboard hook, nothing
    injected into the game."""

    ACTIONS = (("hk_mute_game", "mute_game"), ("hk_mute_discord", "mute_discord"), ("hk_mute_mic", "mute_mic"),
               ("hk_mark", "mark"))

    def __init__(self, s: st.Settings, rec: Recorder):
        self.s, self.rec = s, rec
        self.thread = None

    def start(self) -> None:
        if os.name != "nt" or self.thread:
            return
        self.thread = threading.Thread(target=self._loop, daemon=True, name="hotkeys")
        self.thread.start()

    def _loop(self) -> None:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        msg = wintypes.MSG()
        active: dict[int, str] = {}          # hotkey id -> action
        signature = None
        while True:
            want = None
            if self.s.enabled and self.rec.current is not None:
                want = tuple((getattr(self.s, k), a) for k, a in self.ACTIONS if getattr(self.s, k))
            if want != signature:
                for i in active:
                    user32.UnregisterHotKey(None, i)
                active = {}
                for n, (combo, action) in enumerate(want or (), 1):
                    parsed = st.parse_hotkey(combo)
                    if parsed and user32.RegisterHotKey(None, n, parsed[0], parsed[1]):
                        active[n] = action
                    elif parsed:
                        log.info("hotkey %s is used by another program", combo)
                signature = want
            while user32.PeekMessageW(ctypes.byref(msg), None, 0x0312, 0x0312, 1):   # WM_HOTKEY
                action = active.get(msg.wParam)
                if action:
                    threading.Thread(target=self._fire, args=(action,), daemon=True).start()
            time.sleep(self.delay(bool(active)))

    ACTIVE_S, IDLE_S = 0.05, 1.0

    @classmethod
    def delay(cls, active: bool) -> float:
        """Key presses are looked for 20 times a second while hotkeys are registered (a recording runs); otherwise
        the thread only checks once a second whether a recording started (it used to wake 20 times a second all
        day for nothing)."""
        return cls.ACTIVE_S if active else cls.IDLE_S

    def _fire(self, action: str) -> None:
        try:
            what = self.rec.hotkey(action)
        except Exception:
            log.exception("hotkey failed")
            return
        if what and self.s.hk_sounds:                         # after the action: the sound never delays it
            chimes.play(what, self.s.hk_sound_volume)


class Sent(list):
    """Where the results went (["the team hub"]), plus the hub's answer in one line.
    hub_ok: True (took the files), False (tried, failed), None (not tried: no hub);
    hub_why: why the hub didn't take them, in a few words ("Hub not reachable", "Key refused")."""
    hub_note = ""
    hub_ok = None
    hub_why = ""


hub_reason = hubmod.reason


class NotTaken(ConnectionError):
    """The hub didn't take the results: its HubError's `kind`, `reach`, `status`, `code` kept for the recorder."""

    def __init__(self, text: str, e: "hubmod.HubError"):
        super().__init__(text)
        self.kind, self.reach, self.status = e.kind, e.reach, e.status
        self.code = getattr(e, "code", "")


class Sender:
    """Results go to the team hub. Without a hub address they stay on this PC until the player joins one (Google
    Drive results were removed: leaving-Drive plan, coach's decision 18 Nov 2026). If the hub didn't take the files,
    the recorder retries later.
    Hub requests carry the player's key (pcs_recorder.hub); a refused key stops hub uploads until it changes."""

    def __init__(self, s: st.Settings, stop=None):
        self.s = s
        self.stop = stop                    # () -> True while Apex runs: uploads in parts pause between parts

    def report(self, data: dict) -> None:
        if not self.s.hub_url:
            return
        try:
            hubmod.report(self.s.hub_url, data)
        except Exception as e:
            log.info("hub report not sent: %s", e)

    def upload(self, files: list[Path]) -> "Sent":
        if not files:
            return Sent()
        sent, errors, where = False, [], Sent()
        hub_error = None
        if not self.s.hub_url:
            raise NoHub()
        where.hub_ok = False
        try:
            answer = hubmod.upload(self.s.hub_url, files, self.s.player, stop=self.stop)
            sent = True
            where.append("the team hub")
            where.hub_note, where.hub_ok = hubmod.summary(answer), True
        except hubmod.HubError as e:
            hub_error = e
            errors.append(str(e))
            where.hub_note = "Not sent to hub: " + ("key refused" if e.kind == "refused" else str(e))
            where.hub_why = hub_reason(e)
        except Exception as e:
            errors.append(f"the team hub didn't answer ({e.__class__.__name__})")
            where.hub_why = "Hub not reachable"
        if not sent:
            if hub_error is not None:        # its reason (reach, paused) goes up to the recorder
                raise NotTaken(str(hub_error), hub_error)
            raise ConnectionError("; ".join(errors))
        return where

    def hub_blocked(self) -> str:
        """The hub must not be asked now: "Key refused" (until the key or address changes), "Hub asks to wait"
        (429, until Retry-After), "No hub address"; "" = free to try."""
        if not self.s.hub_url:
            return "No hub address"
        st_ = hubmod.public_state(self.s.hub_url)
        if st_["refused"]:
            return "Key refused"
        if st_["wait"] > 0:
            return "Hub asks to wait"
        return ""

    def upload_hub(self, files: list[Path]) -> str:
        """Send one recording's results to the hub only (a later try after the hub didn't take them). A short
        ping first, so a hub that is off (or Tailscale off) fails in seconds, not after the upload timeout.
        Returns the hub's answer in one line; raises HubError (kind network | refused | wait | http)."""
        url = self.s.hub_url
        if not url:
            raise hubmod.HubError("No team hub address set", "network")
        hubmod.request(url, "GET", "/api/ping", timeout=5)          # any answer (even 404: older hub) = reachable
        return hubmod.summary(hubmod.upload(url, files, self.s.player, stop=self.stop))


def scan_process(video: str, out: str) -> subprocess.Popen:
    """Run this same app in headless scan mode, at low priority, without a window."""
    BELOW_NORMAL, NO_WINDOW = 0x00004000, 0x08000000
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--scan", video, "--out", out]
    else:
        cmd = [sys.executable, str(Path(__file__).resolve().parent.parent / "pcs_app.py"), "--scan", video, "--out", out]
    try:                                    # a label set by hand wins over what the scan reads (Wildcard is not scanned)
        from . import labels
        mode = labels.scan_mode(video)
    except Exception:
        mode = None
    if mode:
        cmd += ["--mode", mode]
    return subprocess.Popen(cmd, creationflags=BELOW_NORMAL | NO_WINDOW if os.name == "nt" else 0)


# ------------------------------------------------------------------ UI bits

def work_area(root) -> tuple[int, int, int, int]:
    """The screen minus the taskbar (Windows), or the whole screen."""
    if os.name == "nt":
        try:
            from ctypes import wintypes
            r = wintypes.RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(r), 0):      # SPI_GETWORKAREA
                return r.left, r.top, r.right, r.bottom
        except Exception:
            pass
    return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight() - 60


class UI:
    """Tray icon + small dialogs. Tk calls are passed to the main thread through a queue."""

    def __init__(self, root: tk.Tk, log_line=None):
        self.root = root
        self.calls: queue.Queue = queue.Queue()
        self.icon = None
        self.log_line = log_line        # the app window's log, when it exists
        self.toast_win = None
        self.busy_until = 0.0
        root.after(self.PUMP_BUSY_MS, self._pump)

    # Messages from other threads are picked up 5 times a second while something is happening (a message shown,
    # a prompt), and once a second when nothing happened for a while: the app waits in the tray all day.
    PUMP_BUSY_MS, PUMP_IDLE_MS, BUSY_S = 200, 1000, 10

    def _pump_ms(self) -> int:
        return self.PUMP_BUSY_MS if time.time() < self.busy_until else self.PUMP_IDLE_MS

    def _pump(self):
        while not self.calls.empty():
            self.busy_until = time.time() + self.BUSY_S
            try:
                self.calls.get()()
            except Exception:
                log.exception("ui call failed")
        self.root.after(self._pump_ms(), self._pump)

    def on_main(self, fn):
        self.calls.put(fn)

    def notify(self, title: str, text: str, sticky: bool = False, action: str | None = None) -> None:
        """Tell the player what's happening: a small window in the corner (Windows notifications are
        often hidden during and after games), plus the app's log. Errors stay until closed."""
        log.info("%s: %s", title, text)
        if self.log_line:
            try:
                self.log_line(f"[Auto-record] {title}: {text}")
            except Exception:
                pass
        from . import games
        if games.gaming_now():                  # another game runs: nothing on the screen (Activity only)
            return
        self.on_main(lambda: self._toast(title, text, sticky, action))

    def activity(self, text: str) -> None:
        """One line in Home → Activity (and the app's log), no corner message: for things that sort themselves out."""
        log.info("%s", text)
        if self.log_line:
            try:
                self.log_line(f"[Auto-record] {text}")
            except Exception:
                pass

    actions: dict = {}          # name -> (button label, callback), e.g. "ytsignin" -> ("Sign in to YouTube", fn)

    # ------------------------------------------------------------------ corner messages
    TOAST_W = 380
    TOAST_S = 7            # seconds a message stays (10 with a button); hovering it pauses the countdown
    TOAST_ACTION_S = 10
    MAX_TOASTS = 3

    @staticmethod
    def _kind(title: str, sticky: bool) -> str:
        t = title.lower()
        if any(w in t for w in ("failed", "not sent", "didn't", "error", "no hardware")):
            return "error"
        if sticky or any(w in t for w in ("waiting", "turning off", "update available", "eec", "silent")):
            return "attention"
        if any(w in t for w in ("sent", "finished", "on youtube", "is on", "stays on")):
            return "done"
        return "info"

    def _toast(self, title: str, text: str, sticky: bool, action: str | None = None) -> None:
        """A card in the app's style, bottom right: accent bar by kind, title, text, optional button, a thin
        bar that runs out, then it fades away. Several messages stack (newest at the bottom, max 3)."""
        accent = {"error": "#e5392d", "attention": "#e6ad45", "done": "#5fd08f", "info": "#6aa0ff"}[self._kind(title, sticky)]
        border, panel, panel2 = "#3a3833", PANEL, "#23221f"
        title_font = ("Bahnschrift SemiCondensed", 12, "bold")
        body_font = ("Segoe UI", 10)

        self.toasts = [t for t in getattr(self, "toasts", []) if t.winfo_exists()]
        while len([t for t in self.toasts if not getattr(t, "_prompt", False)]) >= self.MAX_TOASTS:
            oldest = next(t for t in self.toasts if not getattr(t, "_prompt", False))
            self.toasts.remove(oldest)
            self._close_toast(oldest, fade=False)

        w = tk.Toplevel(self.root)
        self.toast_win = w
        w.overrideredirect(True)
        w.configure(bg=border)
        w.attributes("-topmost", True)
        try:
            w.attributes("-alpha", 0.0)
        except tk.TclError:
            pass
        w.withdraw()
        card = tk.Frame(w, bg=panel)
        card.pack(fill="both", expand=True, padx=1, pady=1)
        tk.Frame(card, bg=accent, width=3).pack(side="left", fill="y")
        main = tk.Frame(card, bg=panel)
        main.pack(side="left", fill="both", expand=True)

        head = tk.Frame(main, bg=panel)
        head.pack(fill="x", padx=(12, 8), pady=(10, 0))
        mark = tk.Canvas(head, width=16, height=16, bg=panel, highlightthickness=0)
        mark.create_rectangle(1, 1, 15, 15, fill=RED, outline=RED)
        mark.create_oval(4, 4, 12, 12, outline="white", width=1.6)
        mark.create_oval(7, 7, 9, 9, fill="white", outline="white")
        mark.pack(side="left", padx=(0, 7))
        tk.Label(head, text=tx(title).upper(), bg=panel, fg=INK, font=title_font, anchor="w").pack(side="left")
        close = tk.Label(head, text="✕", bg=panel, fg=MUTED, font=("Segoe UI", 10), cursor="hand2", padx=4)
        close.pack(side="right")
        close.bind("<Button-1>", lambda _e: self._close_toast(w))
        close.bind("<Enter>", lambda _e: close.config(fg=INK))
        close.bind("<Leave>", lambda _e: close.config(fg=MUTED))

        body = tk.Label(main, text=tx(text), bg=panel, fg="#d9d6cf", font=body_font, wraplength=self.TOAST_W - 50,
                        justify="left", anchor="w")
        body.pack(fill="x", padx=(12, 12), pady=(4, 10))
        if action in self.actions:
            label, fn = self.actions[action]
            row = tk.Frame(main, bg=panel)
            row.pack(fill="x", padx=12, pady=(0, 10))
            btn = tk.Label(row, text=tx(label).upper(), bg=RED, fg="white", font=("Bahnschrift SemiCondensed", 10, "bold"),
                           padx=12, pady=4, cursor="hand2")
            btn.pack(side="right")
            btn.bind("<Button-1>", lambda _e: (self._close_toast(w, fade=False), fn()))
            btn.bind("<Enter>", lambda _e: btn.config(bg="#e5392d"))
            btn.bind("<Leave>", lambda _e: btn.config(bg=RED))
        else:
            for wid in (body, main, head):
                wid.bind("<Button-1>", lambda _e: self._close_toast(w))      # click the message to close it
        bar = tk.Canvas(main, height=2, bg=panel2, highlightthickness=0)
        bar.pack(fill="x", side="bottom")
        line = bar.create_rectangle(0, 0, self.TOAST_W, 2, fill=accent, outline=accent)

        w.update_idletasks()
        w.geometry(f"{self.TOAST_W}x{w.winfo_reqheight()}+0+0")
        self.toasts.append(w)
        self._layout_toasts()
        w.deiconify()
        self._round_corners(w)
        self._fade(w, 0.0, 0.97)

        total = (self.TOAST_ACTION_S if action in self.actions else self.TOAST_S) * 1000
        state = {"left": total, "hover": False}

        def enter(_e):
            state["hover"] = True

        def leave(_e):
            # only when the pointer really left the card (not just moved onto a child widget)
            x, y = w.winfo_pointerx() - w.winfo_rootx(), w.winfo_pointery() - w.winfo_rooty()
            if not (0 <= x < w.winfo_width() and 0 <= y < w.winfo_height()):
                state["hover"] = False
        w.bind("<Enter>", enter)
        w.bind("<Leave>", leave)

        def tick():
            if not w.winfo_exists():
                return
            if not state["hover"]:
                state["left"] -= 50
            frac = max(0.0, state["left"] / total)
            bar.coords(line, 0, 0, bar.winfo_width() * frac, 2)
            if state["left"] <= 0:
                return self._close_toast(w)
            w.after(50, tick)
        w.after(50, tick)

    def _close_toast(self, w, fade: bool = True) -> None:
        if not w.winfo_exists() or getattr(w, "_closing", False):
            return
        w._closing = True

        def gone():
            try:
                w.destroy()
            except tk.TclError:
                pass
            self.toasts = [t for t in getattr(self, "toasts", []) if t is not w and t.winfo_exists()]
            self._layout_toasts()
        if fade:
            self._fade(w, 0.97, 0.0, done=gone)
        else:
            gone()

    def _fade(self, w, a: float, b: float, done=None, steps: int = 8) -> None:
        def step(i):
            if not w.winfo_exists():
                return
            try:
                w.attributes("-alpha", a + (b - a) * i / steps)
            except tk.TclError:
                pass
            if i < steps:
                w.after(18, step, i + 1)
            elif done:
                done()
        step(1)

    def _layout_toasts(self) -> None:
        """Bottom right of the work area (above the taskbar), newest at the bottom."""
        left, top, right, bottom = work_area(self.root)
        y = bottom - 16
        for t in reversed([t for t in getattr(self, "toasts", []) if t.winfo_exists()]):
            h = t.winfo_reqheight()
            y -= h
            t.geometry(f"{self.TOAST_W}x{h}+{right - self.TOAST_W - 16}+{y}")
            y -= 10

    @staticmethod
    def _round_corners(w) -> None:
        """Windows 11 rounds the corners like its own pop-ups (no effect elsewhere)."""
        if os.name != "nt":
            return
        try:
            hwnd = ctypes.windll.user32.GetParent(w.winfo_id()) or w.winfo_id()
            pref = ctypes.c_int(2)                              # DWMWCP_ROUND
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
        except Exception:
            pass

    def ask_scan(self, minutes: float, gb: float, auto: bool, delay: int) -> bool:
        done = threading.Event()
        answer = {"scan": auto}

        def build():
            panel = PANEL
            w = tk.Toplevel(self.root)
            w.title("PCS Scanner")
            w.overrideredirect(True)
            w.configure(bg="#3a3833")
            w.attributes("-topmost", True)
            card = tk.Frame(w, bg=panel)
            card.pack(fill="both", expand=True, padx=1, pady=1)
            tk.Frame(card, bg=RED, width=3).pack(side="left", fill="y")
            main = tk.Frame(card, bg=panel)
            main.pack(side="left", fill="both", expand=True)
            head = tk.Frame(main, bg=panel)
            head.pack(fill="x", padx=12, pady=(10, 0))
            mark = tk.Canvas(head, width=16, height=16, bg=panel, highlightthickness=0)
            mark.create_rectangle(1, 1, 15, 15, fill=RED, outline=RED)
            mark.create_oval(4, 4, 12, 12, outline="white", width=1.6)
            mark.create_oval(7, 7, 9, 9, fill="white", outline="white")
            mark.pack(side="left", padx=(0, 7))
            tk.Label(head, text=tx("Session recorded").upper(), bg=panel, fg=INK,
                     font=("Bahnschrift SemiCondensed", 12, "bold")).pack(side="left")
            tk.Label(main, text=f"{int(minutes // 60)} h {int(minutes % 60):02d} min  ·  {gb:.1f} GB", bg=panel, fg=INK,
                     font=("Bahnschrift SemiCondensed", 18, "bold")).pack(anchor="w", padx=12, pady=(2, 0))
            msg = tk.Label(main, bg=panel, fg="#d9d6cf", font=("Segoe UI", 10), anchor="w", justify="left")
            msg.pack(fill="x", padx=12, pady=(0, 10))
            row = tk.Frame(main, bg=panel)
            row.pack(fill="x", padx=12, pady=(0, 12))
            left = [delay]

            def finish(v):
                if done.is_set():
                    return
                answer["scan"] = v
                w.destroy()
                self.toasts = [t for t in getattr(self, "toasts", []) if t is not w and t.winfo_exists()]
                self._layout_toasts()
                done.set()

            def button(text, cmd, primary):
                bg = RED if primary else "#2b2a26"
                b = tk.Label(row, text=tx(text).upper(), bg=bg, fg="white" if primary else INK, padx=14, pady=5,
                             font=("Bahnschrift SemiCondensed", 10, "bold"), cursor="hand2")
                b.bind("<Button-1>", lambda _e: cmd())
                b.bind("<Enter>", lambda _e: b.config(bg="#e5392d" if primary else "#3a3833"))
                b.bind("<Leave>", lambda _e: b.config(bg=bg))
                return b
            button("Scan now" if auto else "Scan", lambda: finish(True), True).pack(side="right")
            button("Skip" if auto else "Not now", lambda: finish(False), False).pack(side="right", padx=(0, 8))
            bar = tk.Canvas(main, height=2, bg="#23221f", highlightthickness=0)
            bar.pack(fill="x", side="bottom")
            line = bar.create_rectangle(0, 0, 400, 2, fill=RED, outline=RED)
            w.update_idletasks()
            w._prompt = True                                  # stacks with the messages, never trimmed
            self.toasts = [t for t in getattr(self, "toasts", []) if t.winfo_exists()] + [w]
            self._layout_toasts()
            self._round_corners(w)

            def count():
                if done.is_set():
                    return
                if auto:
                    msg.config(text=tx(f"The scan starts in {left[0]} s, then the results are sent."))
                    bar.coords(line, 0, 0, bar.winfo_width() * max(0, left[0]) / max(1, delay), 2)
                    if left[0] <= 0:
                        return finish(True)
                    left[0] -= 1
                else:
                    msg.config(text=tx("Scan it now and send the results?"))
                w.after(1000, count)
            count()
        self.on_main(build)
        done.wait(timeout=delay + 3600)
        return answer["scan"]


def settings_window(root: tk.Tk, s: st.Settings, usage: tuple[int, int], on_save) -> None:
    w = tk.Toplevel(root)
    w.title("Auto-record settings")
    w.resizable(False, False)
    f = ttk.Frame(w, padding=14)
    f.pack(fill="both")
    used, n = usage
    ttk.Label(f, text=f"{n} recording(s) · {used / 1e9:.1f} GB of {s.max_gb} GB used", font=("Segoe UI", 10, "bold")).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
    r = [1]

    def row(label, widget, hint=""):
        ttk.Label(f, text=label).grid(row=r[0], column=0, sticky="w", pady=3)
        widget.grid(row=r[0], column=1, sticky="we", pady=3)
        if hint:
            ttk.Label(f, text=hint, foreground="#888").grid(row=r[0], column=2, sticky="w", padx=8)
        r[0] += 1

    en = tk.BooleanVar(value=s.enabled)
    row("Auto-record Apex", ttk.Checkbutton(f, variable=en), "records while Apex runs")
    hub = tk.StringVar(value=s.hub_url)
    row("Team hub address", ttk.Entry(f, textvariable=hub, width=34), "from your coach; empty = results stay on this PC")
    folder = tk.StringVar(value=s.folder)
    fr = ttk.Frame(f)
    ttk.Entry(fr, textvariable=folder, width=28).pack(side="left")
    ttk.Button(fr, text="…", width=3, command=lambda: folder.set(filedialog.askdirectory() or folder.get())).pack(side="left", padx=4)
    row("Recordings folder", fr)
    kd = ttk.Spinbox(f, from_=1, to=st.MAX_KEEP_DAYS, width=6)
    kd.set(s.keep_days)
    row("Keep recordings for (days)", kd, "older ones are deleted")
    mg = ttk.Spinbox(f, from_=st.MIN_MAX_GB, to=4000, increment=10, width=6)
    mg.set(s.max_gb)
    row("Maximum folder size (GB)", mg, "oldest deleted first")
    br = ttk.Spinbox(f, from_=st.MIN_MBPS, to=st.MAX_MBPS, increment=1, width=6)
    br.set(s.bitrate_mbps)
    hint = ttk.Label(f, foreground="#888")
    row("Video quality (Mbit/s)", br)
    hint.grid(row=r[0] - 1, column=2, sticky="w", padx=8)

    def update_hint(*_):
        try:
            mbps = max(st.MIN_MBPS, min(st.MAX_MBPS, int(br.get())))
            gb_h = mbps * 3600 / 8 / 1000 * 1.02
            hint.config(text=f"~{gb_h:.1f} GB per hour · ~{int(mg.get()) / gb_h:.0f} h fit in the folder")
        except (ValueError, ZeroDivisionError):
            hint.config(text="")
    for wdg in (br, mg):
        wdg.config(command=update_hint)
        wdg.bind("<KeyRelease>", update_hint)
    update_hint()
    ga = tk.BooleanVar(value=s.game_audio)
    row("Record game sound", ttk.Checkbutton(f, variable=ga), "never the microphone")
    au = tk.BooleanVar(value=s.auto_scan)
    row("Scan automatically", ttk.Checkbutton(f, variable=au), "after Apex closes, with Skip")
    cap = ttk.Combobox(f, values=["window", "game", "display"], state="readonly", width=10)
    cap.set(s.capture)
    row("Capture method", cap, "change only if the video is black")

    def save():
        s.enabled, s.hub_url, s.folder = en.get(), hub.get(), folder.get()
        s.keep_days, s.max_gb = int(kd.get() or 7), int(mg.get() or 100)
        s.set_bitrate(int(br.get() or s.bitrate_mbps))
        s.game_audio, s.auto_scan, s.capture = ga.get(), au.get(), cap.get()
        st.save(s)
        w.destroy()
        on_save()
    ttk.Button(f, text="Save", command=save).grid(row=r[0], column=1, sticky="e", pady=(10, 0))


# ------------------------------------------------------------------ setup and start

def first_time_setup(s: st.Settings, say) -> None:
    """Private OBS, its settings, encoder test, start with Windows. Runs in a worker thread."""
    if not obsmod.installed():
        obsmod.install(say)
    w, h = screen_size()
    obsmod.renew_password(s)                               # once, while our OBS is closed (obs.renew_password)
    if not s.encoder:
        say("Testing your graphics card's encoders (a few seconds)…")
        s.encoder = obsmod.pick_encoder(s, w, h, say)       # leaves OBS running with that encoder
    else:
        obsmod.write_config(s, s.encoder, w, h)
        obsmod.launch()
    st.save(s)
    set_start_with_windows(s.start_with_windows)
    say(f"Auto-record is on. Recordings go to {s.folder_path} (kept {s.keep_days} days, max {s.max_gb} GB).")


class AutoRecorder:
    """Owns the Recorder and its loop; created once per app process."""

    def __init__(self, root: tk.Tk, say=print, youtube_service=None, yt_signin=None):
        self.root, self.say = root, say
        self.s = st.load()
        self.ui = UI(root, say)
        self.sender = Sender(self.s)
        self.rec = Recorder(self.s, ObsAdapter(self.s), self.sender, self.ui, scan_process)
        from .precheck import RecCheck
        self.check = self.rec.check = RecCheck(self.s, self.rec.obs, self.rec, self.ui,
                                               setting_up=lambda: bool(getattr(self, "_setting_up", False)))
        self.sender.stop = lambda: bool(self.rec.holding())       # same rule as every upload: never during a game
        from .talk import Talk
        self.rec.talk = Talk(self.rec)           # review talk (Watch together, coach's app; consent only)
        self.thread = None
        self.hotkeys = Hotkeys(self.s, self.rec)
        if youtube_service:
            from .youtube import Uploader
            from .core import game_running
            from .night import Night
            self.rec.youtube = Uploader(self.s, self.rec, self.ui, youtube_service, game_running)
            self.rec.night = self.rec.youtube.night = Night(self.s, self.rec, self.ui)
            self.ui.actions["cancelshutdown"] = ("Cancel", lambda: self.rec.night.cancel("Cancelled: the PC stays on."))
        if yt_signin:
            self.ui.actions["ytsignin"] = ("Sign in to YouTube", yt_signin)

    CHECK_DELAY_S = 20         # after the app starts (or the setup ends): the recording check runs once by itself

    def run_loop(self) -> None:
        if self.thread:
            return
        self.rec.cleanup()
        try:
            self.rec.resume_tracks()
        except Exception:
            log.exception("audio tracks not resumed")
        try:
            self.rec.resume_range_clips()
        except Exception:
            log.exception("Firing Range clips not resumed")
        self.hotkeys.start()

        def first_check():                           # the recording check on Home, once Auto-record runs
            time.sleep(self.CHECK_DELAY_S)
            if self.s.enabled and self.s.encoder and not getattr(self, "_setting_up", False) and self.check.at is None:
                self.check.start()                   # automatic: never starts OBS
        threading.Thread(target=first_check, daemon=True, name="rec-check-start").start()

        def loop():
            while True:
                if self.s.enabled:
                    try:
                        self.rec.tick()
                    except Exception as e:
                        log.exception("tick failed")
                        crash.report_exception("unhandled", e)
                    if not self.rec.hold:
                        crash.tick()                 # crash reports not delivered yet, new OBS crash files
                time.sleep(3)
        self.thread = threading.Thread(target=loop, daemon=True)
        self.thread.start()

    def tray(self, show_window, quit_app, open_settings=None, update=None) -> None:
        """update: (text(), run(), can_run(), shown()) for the menu's Update item ("Update to vX" / "Updating…",
        greyed out while an update runs); call self.ui.icon.update_menu() when they change."""
        try:
            import pystray
            from PIL import Image, ImageDraw
        except Exception:
            log.exception("tray icon unavailable")
            return
        icon = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent)) / "assets" / "pcs.png"
        try:
            img = Image.open(icon)                       # the app's icon (same as the window's logo)
        except OSError:
            img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            d.ellipse((6, 6, 58, 58), fill=(186, 28, 20))
            d.ellipse((24, 24, 40, 40), fill=(255, 255, 255))
        extra = []
        if update:
            text, run, can_run, shown = update
            extra.append(pystray.MenuItem(lambda _: tx(text()), lambda: run(), enabled=lambda _: can_run(),
                                          visible=lambda _: shown()))
        menu = pystray.Menu(
            pystray.MenuItem(lambda _: ("● " if self.s.enabled else "○ ") + tx(self.rec.status), None, enabled=False),
            pystray.MenuItem(lambda _: tx("Open PCS Scanner"), lambda: self.ui.on_main(show_window), default=True),
            *extra,
            pystray.MenuItem(lambda _: tx("Settings…"), lambda: self.ui.on_main(open_settings or self.open_settings)),
            pystray.MenuItem(lambda _: tx("Open recordings folder"), lambda: os.startfile(self.s.folder_path) if os.name == "nt" else None),
            pystray.MenuItem(lambda _: tx("Quit"), lambda: (self.ui.icon.stop(), self.ui.on_main(quit_app))),
        )
        self.ui.icon = pystray.Icon("PCS Scanner", img, "PCS Scanner", menu)
        self.ui.icon.run_detached()

    def open_settings(self) -> None:
        was = self.s.enabled

        def saved():
            removed = self.rec.cleanup()
            if removed:
                self.ui.notify("PCS Scanner", f"{len(removed)} old recording(s) removed to stay within your limits.")
            if self.s.enabled and not was:
                self.enable()
            elif was and not self.s.enabled:
                self.say("Auto-record is off.")
        settings_window(self.root, self.s, self.rec.usage(), saved)

    def enable(self) -> None:
        if getattr(self, "_setting_up", False):       # pressed twice: one setup at a time (two would fight)
            return
        self._setting_up = True

        def go():
            ok = False
            try:
                first_time_setup(self.s, self.say)
                self.run_loop()
                ok = True
            except Exception as e:
                self.s.enabled = False
                st.save(self.s)
                self.say(f"Auto-record setup failed: {e}")
            finally:
                self._setting_up = False
            if ok:
                self.check.start(manual=True)            # the setup's result on Home (OBS left as it was)
        threading.Thread(target=go, daemon=True).start()
