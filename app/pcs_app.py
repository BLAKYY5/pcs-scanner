"""PCS Scanner app: records Apex, scans recordings, sends the results to the team, and plays them back.

Since 1.9 the window is a web interface (app/web/) shown in a native window (Edge WebView2 through pywebview),
backed by a local server (pcs_server.py). The corner messages and the scan prompt are small Tk windows that run
in their own thread, so they work while the main window is hidden. The app lives in the tray: closing the window
hides it; "Quit" in the tray menu ends it.

Command line:  PCS-Scanner.exe                 the window (+ tray)
               PCS-Scanner.exe --background    tray only (used at Windows start-up, and after an update with --updated)
               PCS-Scanner.exe --scan FILE... [--out DIR]   scan without a window (used for every scan)
               PCS-Scanner.exe --selftest OUT  used by the build to check the .exe

Results (.scan.json + .feed.json) go to the team hub. Without a hub address they stay on this PC until the player
joins the hub (Google Drive results were removed: leaving-Drive plan, 2026). Google sign-in is for YouTube uploads.
"""
import os, sys, time, threading, traceback, logging, multiprocessing, subprocess, webbrowser

import pcs_core as core
from pcs_core import APP, OUT, BUILD, SETTINGS


def selftest(out):
    """Used by the build: proves the libraries, the scanner and the interface files are inside the exe."""
    try:
        import numpy, scipy.ndimage, scipy.signal, PIL.Image, pcs_scan, pcs_hud, pcs_audio, pcs_ring, pcs_respawn, pcs_bars, pcs_mapicons, pcs_fights, pcs_usage, pcs_ammo, pcs_inventory, pcs_minimap, pcs_ranked, pcs_highlights, pcs_recap, scipy.fft, tkinter   # noqa: F401
        import psutil, obsws_python, pystray, requests, pcs_recorder.runtime, pcs_server, webview   # noqa: F401
        import pcs_bans   # noqa: F401
        import pcs_recorder.hub   # noqa: F401
        import pcs_recorder.notes   # noqa: F401
        import pcs_recorder.watch, pcs_recorder.talk, websocket   # noqa: F401
        import pcs_recorder.tracks   # noqa: F401
        import pcs_recorder.games   # noqa: F401
        import pcs_recorder.minimaps, pcs_recorder.squadpaths, pcs_recorder.weaponicons, pcs_recorder.ringcalls   # noqa: F401
        import pcs_recorder.crash, pcs_recorder.redaction   # noqa: F401
        import pcs_recorder.hubbackup   # noqa: F401
        import pcs_recorder.teamtracks   # noqa: F401
        import pcs_recorder.serverscan   # noqa: F401
        import pcs_recorder.stitch   # noqa: F401
        import pcs_recorder.precheck   # noqa: F401
        import pcs_recorder.comms, pcs_transcribe   # noqa: F401
        import pcs_recorder.clips   # noqa: F401
        import pcs_recorder.rangeclips   # noqa: F401
        import pcs_recorder.hublabels   # noqa: F401
        import pcs_recorder.chimes   # noqa: F401
        import pcs_i18n   # noqa: F401
        numpy.zeros((4, 4)).sum(); scipy.ndimage.label(numpy.ones((3, 3)))
        r = tkinter.Tk(); r.withdraw(); r.destroy()
        ff = os.path.join(getattr(sys, '_MEIPASS', ''), 'ffmpeg', 'ffmpeg.exe')
        web = all(os.path.exists(os.path.join(pcs_server.WEB, f)) for f in ('index.html', 'app.css', 'app.js', 'i18n.js', 'i18n/en.json'))
        langs = [l['code'] for l in pcs_i18n.languages()]                # the string tables are in the exe
        web = web and 'fr' in langs and pcs_i18n.tables('fr')['tr'].get('Settings') not in (None, 'Settings')
        s = pcs_server.Server(pcs_server.Backend()); s.start()            # the local server answers
        import urllib.request
        with urllib.request.urlopen(f'http://127.0.0.1:{s.port}/api/state?t={s.token}', timeout=5) as resp:
            api = resp.status == 200
        s.stop()
        msg = (f'OK numpy {numpy.__version__} scipy {scipy.__version__} scanner {pcs_scan.VERSION} '
               f'ffmpeg {os.path.exists(ff)} upload {os.path.exists(os.path.join(core.HERE, "client.json"))} '
               f'ui {web and api} languages {",".join(langs)} autorecord ok')
        if not (web and api):
            msg = 'FAIL interface files or local server missing: ' + msg
    except Exception:
        msg = 'FAIL ' + traceback.format_exc()
    open(out, 'w').write(msg)


def headless_scan(args):
    """Scan without a window (started by the recorder and by the Scan button). Exit 0 = results written."""
    out = OUT
    if '--out' in args:
        i = args.index('--out'); out = args[i + 1]; args = args[:i] + args[i + 2:]
    mode = None
    if '--mode' in args:                         # a label set by hand: this PC scans it (the team server can't be told)
        i = args.index('--mode'); mode = args[i + 1]; args = args[:i] + args[i + 2:]
    os.makedirs(out, exist_ok=True)
    sys.stdout = sys.stderr = open(os.path.join(out, 'scan.log'), 'a', encoding='utf-8')
    try:
        res = None
        if len(args) == 1 and not mode:          # opt-in: the team server scans it, this PC only if that fails
            from pcs_recorder import serverscan
            res = serverscan.scan(args[0], out, say=lambda m: print(m, flush=True))
        if not res:
            res = core.run_scan(args, print, out, mode=mode)
        print(f'done: {len(res)} result file(s)')
        return 0 if res else 2
    except Exception:
        traceback.print_exc()
        return 1


# ------------------------------------------------------------------------------------------- window

def edge_exe():
    for base in (os.environ.get('ProgramFiles(x86)', ''), os.environ.get('ProgramFiles', ''), os.environ.get('LOCALAPPDATA', '')):
        p = os.path.join(base, 'Microsoft', 'Edge', 'Application', 'msedge.exe')
        if base and os.path.exists(p):
            return p
    return None


class Window:
    """The main window. Normally a native window (pywebview + Edge WebView2); if that can't start, the same
    interface opens as an Edge app window (no tabs, no address bar)."""

    def __init__(self, url, hidden):
        self.url, self.hidden = url, hidden
        self.visible = not hidden                          # the player can see the window (not tray, not minimized)
        self.w = None
        self.quitting = False
        self.done = threading.Event()
        self.on_drop = lambda paths: None
        self._lock = threading.Lock()
        self._started = False                              # run() has made (or is making) the window

    def show(self, page=None):
        """Show the window, restored if minimized, in front, with the web view awake: the tray icon's click and a
        second start of the app (taskbar, Start menu, shortcut, the exe) both come here."""
        with self._lock:
            if not self._started:                          # asked before the window exists: it opens visible
                self.hidden, self.visible = False, True
                if page:
                    self.url = self.url.split('#')[0] + f'#{page}'
                return
        if self.w is not None:
            try:
                self.w.show()
                if not self._to_front():                   # no native form (tests, other back ends)
                    self.w.restore()
                self._seen(True)
                if page:
                    self.w.evaluate_js(f"location.hash = '#{page}'")
                return
            except Exception:
                logging.exception('show failed')
        url = self.url + (f'#{page}' if page else '')
        e = edge_exe()
        if e:
            subprocess.Popen([e, f'--app={url}', f'--user-data-dir={os.path.join(core.DATA, "edge")}',
                              '--window-size=1320,860'])
        else:
            webbrowser.open(url)

    def run(self):
        """Blocks (on the main thread) until the app quits."""
        with self._lock:
            self._started = True                           # a show request from now on waits for the window
        try:
            import webview
            self.w = webview.create_window(f'{APP} {BUILD.get("version", "")}', self.url, width=1320, height=860,
                                           min_size=(980, 640), hidden=self.hidden, background_color='#121211')
            self.w.events.closing += self._closing
            self.w.events.loaded += self._hook_drop
            self.w.events.loaded += self._loaded
            self.w.events.minimized += lambda: self._seen(False)
            self.w.events.restored += lambda: self._seen(True)
            self.w.events.maximized += lambda: self._seen(True)
            webview.start(private_mode=False, storage_path=os.path.join(core.DATA, 'webview'))
            return
        except Exception:
            logging.exception('native window unavailable; using an Edge app window')
            self.w = None
        if not self.hidden:
            self.show()
        self.done.wait()

    def open_extra(self, url, title):
        """A second app window (the team hub's pages). It shares the main window's browser storage, so the hub's
        sign-in cookie stays for the next time. False when there is no app window (Edge fallback)."""
        if self.w is None:
            return False
        try:
            import webview
            w = getattr(self, 'extra', None)
            if w is not None:
                try:
                    w.load_url(url)
                    w.show()
                    w.restore()
                    return True
                except Exception:
                    self.extra = None                        # closed in the meantime: open a new one
            w = webview.create_window(title, url, width=1320, height=860, min_size=(800, 600),
                                      background_color='#121110')
            self.extra = w

            def closed():
                if getattr(self, 'extra', None) is w:
                    self.extra = None
            w.events.closed += closed
            return True
        except Exception as e:
            logging.warning('hub window failed: %s', e.__class__.__name__)    # never the address: it has the key
            return False

    def _closing(self):
        if self.quitting:
            return True
        threading.Thread(target=self.hide, daemon=True).start()     # closing = back to the tray
        return False

    # WebView2 doesn't notice by itself that its window went to the tray: a hidden window kept drawing at the
    # screen's refresh rate (measured 17 Nov 2026: 360 frames a second on a 360 Hz screen, a third of a CPU core,
    # for hours, next to the game). So the app tells it: hidden or minimized = the web view is set invisible (the
    # page stops drawing, document.hidden is true and its timers stop), then suspended (no work at all); shown
    # again = visible, which also resumes it at once.
    def _native(self):
        form = getattr(self.w, 'native', None) if self.w is not None else None
        return form, getattr(getattr(form, 'browser', None), 'webview', None)

    def _on_gui(self, fn):
        form, _ = self._native()
        if form is None:
            return False
        from System import Func, Type
        form.Invoke(Func[Type](fn))
        return True

    def _seen(self, seen, hide_form=False):
        """seen=False: invisible + suspended (hide_form: and the window goes to the tray). seen=True: visible."""
        self.visible = seen
        form, ctl = self._native()
        if ctl is None:
            if hide_form and self.w is not None:
                self.w.hide()
            return

        def go():
            ctl.Visible = seen                         # passed on to WebView2 (CoreWebView2Controller.IsVisible)
            if hide_form:
                form.Hide()
        try:
            self._on_gui(go)
        except Exception:
            logging.exception('web view visibility')
            if hide_form:
                self.w.hide()
        if not seen:
            threading.Timer(1.0, self._suspend).start()   # a moment for the page to see it is hidden

    def _suspend(self):
        _, ctl = self._native()
        if ctl is None or getattr(self, 'visible', True):
            return

        def go():
            if not ctl.Visible and ctl.CoreWebView2 is not None:
                ctl.CoreWebView2.TrySuspendAsync()     # refused (no harm) e.g. while the page plays sound
        try:
            self._on_gui(go)
        except Exception:
            logging.exception('web view suspend')

    def _to_front(self):
        """Restore from minimized (a maximized window stays maximized) and bring the window in front. False when
        there is no native form to act on."""
        form, _ = self._native()
        if form is None:
            return False

        def go():
            from System.Windows.Forms import FormWindowState
            if form.WindowState == FormWindowState.Minimized:
                form.WindowState = FormWindowState.Normal
            bring_to_front(int(form.Handle.ToInt64()))
        try:
            return self._on_gui(go)
        except Exception:
            logging.exception('window to front')
            return False

    def hide(self):
        self._seen(False, hide_form=True)

    def _loaded(self):
        """Started in the tray (start with Windows, after an update): pywebview shows and hides the form once, which
        leaves the web view thinking it is seen: it kept working all day until the window was opened and closed once
        (measured 17 Nov 2026: about 2 % of a CPU core, a few hundred wake-ups a second in WebView2's browser and
        GPU processes; 0.2 % with this). The web view is told it is hidden as soon as the page has loaded."""
        if not self.visible:
            self._seen(False)

    def _hook_drop(self):
        """Dropped files: the page doesn't get their location, pywebview does."""
        try:
            from webview.dom import DOMEventHandler

            def dropped(e):
                files = (e.get('dataTransfer') or {}).get('files') or []
                paths = [f.get('pywebviewFullPath') for f in files if f.get('pywebviewFullPath')]
                if paths:
                    self.on_drop(paths)
            self.w.dom.document.events.drop += DOMEventHandler(dropped, True, True)
        except Exception:
            logging.exception('drag and drop unavailable')

    def pick_files(self, kind='video'):
        if self.w is not None:
            try:
                import webview
                types = (('EEC lobby export (*.json)', 'All files (*.*)') if kind == 'eec' else
                         ('Recordings (*.mp4;*.mkv;*.mov)', 'All files (*.*)'))
                r = self.w.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=True, file_types=types)
                return list(r or [])
            except Exception:
                logging.exception('file dialog failed')
        return None                                        # caller falls back to the Tk dialog

    def quit(self):
        self.quitting = True
        if getattr(self, 'extra', None) is not None:
            try:
                self.extra.destroy()
            except Exception:
                pass
        if self.w is not None:
            try:
                self.w.destroy()
            except Exception:
                pass
        self.done.set()


class TkThread:
    """Tk in its own thread: corner messages, the scan prompt, the fallback file dialog."""

    def __init__(self, setup):
        self.root = None
        ready = threading.Event()

        def run():
            import tkinter as tk
            self.root = tk.Tk()
            self.root.withdraw()
            try:                                           # the app's icon on its small windows too
                self.root.iconbitmap(default=os.path.join(core.HERE, 'assets', 'pcs.ico'))
            except Exception:
                pass
            try:
                setup(self.root)
            except Exception:
                logging.exception('tray/recorder setup failed')
            ready.set()
            self.root.mainloop()
        threading.Thread(target=run, daemon=True, name='tk').start()
        ready.wait(20)

    def call(self, fn, timeout=600):
        """Run fn in the Tk thread and return its result."""
        box, done = [], threading.Event()

        def go():
            try:
                box.append(fn())
            finally:
                done.set()
        self.root.after(0, go)
        done.wait(timeout)
        return box[0] if box else None

    def pick_files(self, kind='video'):
        from tkinter import filedialog
        types = ([('EEC lobby export', '*.json'), ('All files', '*.*')] if kind == 'eec' else
                 [('Recordings', '*.mp4 *.mkv *.mov'), ('All files', '*.*')])
        return list(self.call(lambda: filedialog.askopenfilenames(title='Pick files', filetypes=types)) or [])


_MUTEX = None


def first_instance():
    """One PCS Scanner per Windows session: a named mutex, held as long as this process runs (released by
    Windows even if the app crashes)."""
    global _MUTEX
    if os.name != 'nt':
        return True
    import ctypes
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    _MUTEX = k32.CreateMutexW(None, False, 'Local\\PCS-Scanner-app')
    return ctypes.get_last_error() != 183                  # ERROR_ALREADY_EXISTS


GUARD_PORT = 4467                                          # = pcs_recorder.runtime.GUARD_PORT (kept importable alone)


def bring_to_front(hwnd):
    """Put a window in front and give it the keyboard. Windows lets a program that isn't in front do that only in
    some cases: the tray icon's click counts (the click went to this app), a request from a second start does not
    (the click went to the taskbar, then to the new process), so the window came up behind the others or not at all.
    The second start passes its right on (AllowSetForegroundWindow); if Windows still refuses, the window's thread
    briefly shares input with the one in front, which Windows accepts. True when the window ends up in front."""
    if os.name != 'nt' or not hwnd:
        return False
    import ctypes
    from ctypes import wintypes
    u = ctypes.WinDLL('user32', use_last_error=True)
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    u.GetForegroundWindow.restype = wintypes.HWND
    u.IsWindow.argtypes = u.IsIconic.argtypes = u.SetForegroundWindow.argtypes = u.BringWindowToTop.argtypes = \
        [wintypes.HWND]
    u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
    u.GetWindowThreadProcessId.restype = wintypes.DWORD
    u.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    if not u.IsWindow(hwnd):
        return False
    same = lambda: (u.GetForegroundWindow() or 0) == hwnd      # noqa: E731
    if u.IsIconic(hwnd):
        u.ShowWindow(hwnd, 9)                              # SW_RESTORE
    if u.SetForegroundWindow(hwnd) and same():
        return True
    fg = u.GetForegroundWindow()
    theirs = u.GetWindowThreadProcessId(fg, None) if fg else 0
    mine = k.GetCurrentThreadId()
    if theirs and theirs != mine and u.AttachThreadInput(mine, theirs, True):
        try:
            u.BringWindowToTop(hwnd)
            u.SetForegroundWindow(hwnd)
        finally:
            u.AttachThreadInput(mine, theirs, False)
    return same()


def show_running_instance(port=None, wait=15.0):
    """A second start (taskbar, Start menu, shortcut, the exe): ask the running app to show its window. The running
    app may still be starting (its port opens a few seconds after its start): asked again until `wait` seconds.
    True when the request was delivered."""
    import socket
    port = port or GUARD_PORT
    if os.name == 'nt':
        try:                                               # this start came from the player's click: pass the right to
            import ctypes                                  # come in front on to the running app (ASFW_ANY)
            ctypes.WinDLL('user32').AllowSetForegroundWindow(ctypes.c_uint(0xFFFFFFFF))
        except Exception:
            pass
    end = time.monotonic() + wait
    while True:
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=2) as c:
                c.sendall(b'show')
            logging.info('second start: the running app was asked to show its window')
            return True
        except OSError:
            if time.monotonic() >= end:
                logging.warning('second start: the running app did not answer')
                return False
            time.sleep(0.25)


def main():
    background = '--background' in sys.argv
    updated = '--updated' in sys.argv                      # restarted by the updater, in the tray (core.relaunch_args)
    if not first_instance():
        if not background:
            show_running_instance()                        # the running one shows its window instead
        return
    core.cleanup_staged()
    try: core.remove_old_drive_signin()                    # the old Drive sign-in file of 1.10.x: not used any more
    except Exception: logging.exception('old Drive sign-in')
    if getattr(sys, 'frozen', False):                      # unpacked copies left on C: by earlier runs (crash, shutdown)
        threading.Thread(target=core.clean_old_unpacked, daemon=True, name='clean-temp').start()
    try:
        from pcs_recorder import runtime as autorec
    except Exception:
        autorec = None
        logging.exception('auto-record unavailable')
    try:
        from pcs_recorder import crash                     # crash reports to the team hub (Settings, on the hub only)
        crash.install_hooks()
    except Exception:
        crash = None
        logging.exception('crash reports unavailable')

    import pcs_server
    b = pcs_server.Backend()
    server = pcs_server.Server(b)
    server.start()
    win = Window(server.url, hidden=background)
    if autorec:                                            # a second start shows this window (taskbar, shortcut, exe)
        def show_request():
            logging.info('show request from a second start')
            win.show()
        autorec.hold_guard(show_request)
    b.say(f'{APP} {BUILD.get("version")} started. Scan results are saved in {OUT}')

    def setup(root):
        if not autorec:
            return
        b.auto = autorec.AutoRecorder(root, b.say,
                                      youtube_service=lambda: core.youtube_service(interactive=False),
                                      yt_signin=lambda: (win.show('settings'), b.yt_signin()))
        if not b.auto.s.player:
            b.auto.s.player = SETTINGS.get('player', '')
        if crash:
            crash.attach(b.auto.s, BUILD.get('version', 'dev'), str(BUILD.get('base') or ''), core.LOG_F)
        b.auto.ui.actions["eeclink"] = ("Paste the link", lambda: win.show('recordings'))

        def update_now():                                  # the corner message's button: the app stays in the tray
            def go():
                why = b.install_update(show=bool(getattr(win, 'visible', False)))
                if why:
                    b.say(why)
                    b.auto.ui.notify('Update not installed', why)
            threading.Thread(target=go, daemon=True).start()
        b.auto.ui.actions["update"] = ("Update", update_now)
        # the tray menu's Update item: greyed "Updating…" while an update runs (one download at a time)
        tray_update = (lambda: 'Updating…' if b.updating() else f'Update to {b.update[0]}' if b.update else 'Update',
                       update_now, lambda: not b.updating(), lambda: bool(b.update) or b.updating())
        b.auto.tray(lambda: win.show(), lambda: b.quit(), open_settings=lambda: win.show('settings'),
                    update=tray_update)

        def tray_redraw():
            try:
                b.auto.ui.icon.update_menu()
            except Exception:
                pass
        b.on_update_change = tray_redraw
        if updated:                                        # tell the player: the window doesn't open after an update
            v = BUILD.get('version', '')
            try:
                b.auto.ui.icon.title = f'{APP} {v}: updated'
            except Exception:
                pass
            b.auto.ui.notify('PCS Scanner updated', f'Version {v} is installed and running in the tray. '
                             'Click the tray icon to open it.')
        if b.auto.s.enabled and not b.auto.s.encoder:
            b.auto.enable()                                # new install (auto-record on by default): OBS + encoder test
        elif b.auto.s.enabled:
            b.auto.run_loop()
    tk_thread = TkThread(setup)

    def quit_app():
        try:
            if b.auto and b.auto.ui.icon:
                b.auto.ui.icon.stop()
        except Exception:
            pass
        win.quit()
        try:
            tk_thread.root.after(0, tk_thread.root.quit)
        except Exception:
            pass
        threading.Timer(3, lambda: os._exit(0)).start()   # never leave a hidden process behind

    b.quit = quit_app

    def pick(kind='video'):
        r = win.pick_files(kind)
        return tk_thread.pick_files(kind) if r is None else r
    b.pick_files = pick
    b.open_window = win.open_extra

    def dropped(paths):
        jsons = [p for p in paths if p.lower().endswith('.json')]
        if jsons:                                          # EEC lobby export files
            try:
                b.add_eec_files(jsons)
            except Exception as e:
                b.say(f'EEC results not added: {e}')
        others = [p for p in paths if p not in jsons]
        if others:
            if getattr(b, 'coach', False):
                b.say(f'Added {b.add_paths(others)} recording(s).')
            else:
                b.say('Adding recordings by hand is for the coach. Your own games are added by auto-record.')
    win.on_drop = dropped

    if autorec and os.name == 'nt':
        def apply_start_with_windows(on):
            try:
                autorec.set_start_with_windows(on)
            except Exception:
                logging.exception('start with Windows')
        b.set_start_with_windows = lambda on: threading.Thread(target=apply_start_with_windows, args=(on,), daemon=True).start()
        b.set_start_with_windows(b.auto.s.start_with_windows if b.auto else True)   # keeps the shortcut on this exe

    def background_checks():
        b.check_coach()
        b.check_youtube()
        told = None
        while True:                                        # at start, then every 6 hours (the app lives in the tray)
            b.check_update(pcs_server.UPDATE_EVERY_S - 60)
            try: b.sync_icons(pcs_server.UPDATE_EVERY_S - 60)    # weapon icons from the hub or team link, same rhythm
            except Exception: logging.exception('team link')
            try: b.hub_backup_tick()                       # coach's hub key: the hub's nightly zip, once a day
            except Exception: logging.exception('hub backup copy')
            try: b.team_tracks_tick()                      # teammates' mic tracks, when the player agreed
            except Exception: logging.exception('team tracks')
            try: b.comms_tick()                            # own mic track to text, when the player said yes
            except Exception: logging.exception('transcripts')
            try: b.minimaps_tick()                         # map pictures for the minimap position track
            except Exception: logging.exception('minimap pictures')
            # tell the player once per new version with a corner message (not during a game: it waits)
            if b.update and told != b.update[0] and b.auto and not b.updating() and not b.update_blocked():
                told = b.update[0]
                b.auto.ui.notify(f"Update available: {b.update[0]}", "A new version of PCS Scanner is out. Press Update "
                                 "(about a minute; the app restarts by itself).", sticky=True, action="update")
            time.sleep(60)
    threading.Thread(target=background_checks, daemon=True).start()

    if background and not updated and not (b.auto and (b.auto.s.enabled or b.auto.s.start_with_windows)):
        quit_app(); return                                 # start-up shortcut left over: nothing to do
    win.run()
    quit_app()


def fill_missing_streams():
    """The windowed exe has no console: sys.stdout / sys.stderr are None in it and in every process it starts (the
    scanner's worker processes, --scan, --finish-update). Anything printing an error there then fails, and that second
    error made the exe show an error box on the player's screen (6 Dec 2026: a scan worker found its parent gone after
    the scan was stopped for a game). Only missing streams get os.devnull: a real one (the --scan process's pipe the
    app reads progress from) is kept."""
    for name in ('stdout', 'stderr'):
        if getattr(sys, name, None) is None:
            try:
                setattr(sys, name, open(os.devnull, 'w', encoding='utf-8'))
            except OSError:
                pass


if __name__ == '__main__':
    fill_missing_streams()             # before freeze_support: worker processes start from here and never return
    multiprocessing.freeze_support()   # the scanner splits recordings into parallel chunks
    if '--selftest' in sys.argv:
        selftest(sys.argv[sys.argv.index('--selftest') + 1]); sys.exit(0)
    if '--scan' in sys.argv:
        sys.exit(headless_scan(sys.argv[sys.argv.index('--scan') + 1:]))
    if '--finish-update' in sys.argv:
        i = sys.argv.index('--finish-update')
        core.finish_update(sys.argv[i + 1], sys.argv[i + 2], show='--show' in sys.argv); sys.exit(0)
    main()
