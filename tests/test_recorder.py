"""Tests for the recorder's logic with a fake OBS, fake Apex process and fake scanner.
Run:  python tests/test_recorder.py
"""
import itertools
import json
import os
import sys
import tempfile
import time
from pathlib import Path

TMP = Path(tempfile.mkdtemp())
_UNIQ = itertools.count(1)


def _uniq():
    """A name part no other test file or folder uses: time_ns alone can repeat within one Windows clock tick."""
    return f"{time.time_ns()}-{next(_UNIQ)}"


os.environ["PCS_DATA_DIR"] = str(TMP / "appdata")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

from pcs_recorder import retention, settings  # noqa: E402
from pcs_recorder.core import Recorder  # noqa: E402

from pcs_recorder import games as _games  # noqa: E402
# Tests never read this PC's programs or Windows' game list: no game runs unless a test says so (a game the
# developer plays while the tests run must not change their results).
_games.DETECTOR.procs, _games.DETECTOR.registry, _games.DETECTOR.foreground = (lambda: {}), (lambda: {}), (lambda: None)
# Tests never ask this PC's Media Foundation whether HEVC plays (a CI runner has no HEVC Video Extensions): HEVC
# plays unless a test says otherwise (test_hevc_needs_the_video_extensions).
from pcs_recorder import obs as _obs  # noqa: E402
_obs.HEVC_PROBE = lambda: True

# Nothing the tests remove may land in the real Recycle Bin of the PC (or CI runner) running them: retention and the
# Recorder (`Recorder.recycle`) use retention.to_recycle_bin, swapped here for a plain delete that keeps a list.
REAL_RECYCLE = retention.to_recycle_bin
RECYCLED: list[str] = []


def _test_recycle(path: str) -> None:
    RECYCLED.append(path)
    os.remove(path)


retention.to_recycle_bin = _test_recycle

GB = 1024 ** 3
UNIT = 1024 ** 2      # tests use MB-sized files (Windows has no sparse files) and scale the limit to match


def make_file(folder: Path, name: str, size: int, age_days: float = 0) -> Path:
    p = folder / name
    with open(p, "wb") as f:
        f.truncate(size)
    t = time.time() - age_days * 86400
    os.utime(p, (t, t))
    return p


def test_retention_rules():
    folder = TMP / "ret"
    folder.mkdir()
    idx = {}
    for i, (age, status, size) in enumerate([(10, "uploaded", 1), (5, "uploaded", 30), (4, "recorded", 30),
                                              (2, "uploaded", 30), (1, "recorded", 30), (0, "recording", 30)]):
        p = make_file(folder, f"rec{i}.mp4", size * UNIT)
        idx[f"k{i}"] = retention.Entry(path=str(p), started=time.time() - age * 86400, status=status)
    other = make_file(folder, "my own clip.mp4", 50 * UNIT)        # not ours: must survive
    removed = retention.enforce(idx, keep_days=7, max_gb=100 * UNIT / GB, protect={"k5"})
    names = [n for n, _ in removed]
    assert names[0] == "rec0.mp4", removed                          # older than 7 days
    # 150 units left > 100: oldest *uploaded* goes before older unscanned ones
    assert "rec1.mp4" in names and "rec3.mp4" in names and "rec2.mp4" not in names, removed
    assert "k5" in idx and other.exists()
    assert retention.folder_usage(idx) <= 100 * UNIT


def _recording_with_everything(folder: Path, name: str, age_days: float, status: str = "uploaded"):
    v = make_file(folder, f"{name}.mp4", UNIT)
    side = [make_file(folder, f"{name}.track1.m4a", 10), make_file(folder, f"{name}.events.json", 10)]
    scan = v.with_suffix(".scan")
    scan.mkdir()
    (scan / f"{name}.scan.json").write_text("{}")
    return v, side, scan, retention.Entry(path=str(v), started=time.time() - age_days * 86400, status=status)


def test_retention_moves_to_recycle_bin():
    """Retention (coach, 29 Nov: "Yes, Recycle Bin") moves a recording to the Recycle Bin, not deleted for good:
    the video first, then its side files. The .scan results folder stays on disk (coach, 29 Nov: "Keep scans on
    disk"), and so do the Clips folder and files the player put there by hand."""
    folder = TMP / f"bin-{_uniq()}"
    folder.mkdir()
    v, side, scan, e = _recording_with_everything(folder, "Apex Legends_old", 30)
    clips = folder / "Clips"
    clips.mkdir()
    clip = make_file(clips, "Apex Legends_old clip.mp4", 10, age_days=30)
    own = make_file(folder, "my own clip.mp4", 10, age_days=30)
    moved = []

    def fake(path):
        moved.append(Path(path))
        _test_recycle(path)
    idx = {"k": e}
    removed = retention.enforce(idx, keep_days=7, max_gb=100, delete=fake)
    assert removed == [("Apex Legends_old.mp4", "older than 7 days")] and idx == {}, removed
    assert moved[0] == v and set(moved[1:]) == set(side), moved
    assert not v.exists() and not any(f.exists() for f in side)
    assert clip.exists() and clips.is_dir() and own.exists()
    # the size cap counts only the recordings in the folder (what's in the Recycle Bin isn't in it)
    idx = {f"k{i}": _recording_with_everything(folder, f"rec{i}", 1 - i * 0.1)[3] for i in range(3)}
    moved.clear()
    removed = retention.enforce(idx, keep_days=7, max_gb=2.5 * UNIT / GB, delete=fake)
    assert [n for n, _ in removed] == ["rec0.mp4"] and set(idx) == {"k1", "k2"}, removed
    assert clip.exists() and own.exists()


def test_retention_recycle_bin_file_in_use():
    """A file that can't be moved (open in a player): nothing more of that recording is touched, it stays listed and
    goes next time; the other recordings still go."""
    folder = TMP / f"bin-busy-{_uniq()}"
    folder.mkdir()
    v, side, scan, e = _recording_with_everything(folder, "busy", 30)
    v2, side2, scan2, e2 = _recording_with_everything(folder, "free", 29)
    locked = {str(v)}
    moved = []

    def fake(path):
        if path in locked:
            raise OSError("in use")
        moved.append(Path(path).name)
        _test_recycle(path)
    idx = {"busy": e, "free": e2}
    removed = retention.enforce(idx, keep_days=7, max_gb=100, delete=fake)
    assert [n for n, _ in removed] == ["free.mp4"] and set(idx) == {"busy"}, removed
    assert v.exists() and all(f.exists() for f in side)                              # untouched
    assert "busy.track1.m4a" not in moved and not v2.exists() and scan2.is_dir()
    locked = {str(side[0])}                                                         # a side file in use
    assert retention.enforce(idx, keep_days=7, max_gb=100, delete=fake) == [] and "busy" in idx
    locked = set()                                                                  # free again: goes next time
    assert [n for n, _ in retention.enforce(idx, keep_days=7, max_gb=100, delete=fake)] == ["busy.mp4"]
    assert idx == {} and not side[0].exists() and scan.is_dir()


def test_retention_keeps_scan_folder():
    """Coach, 29 Nov: "Keep scans on disk". Every rule (keep days, no game, size cap) moves the video and its side
    files only; the <recording>.scan results folder and what's in it stay, and nothing inside it is handed to the
    Recycle Bin."""
    folder = TMP / f"bin-keepscan-{_uniq()}"
    folder.mkdir()
    old = _recording_with_everything(folder, "old", 30)
    nogame = _recording_with_everything(folder, "nogame", 2)
    nogame[3].nogame = True
    big = _recording_with_everything(folder, "big", 1)
    moved = []

    def fake(path):
        moved.append(Path(path))
        _test_recycle(path)
    idx = {"old": old[3], "nogame": nogame[3], "big": big[3]}
    removed = retention.enforce(idx, keep_days=7, max_gb=0.0, nogame_keep_h=1, delete=fake)
    assert sorted(n for n, _ in removed) == ["big.mp4", "nogame.mp4", "old.mp4"] and idx == {}, removed
    for v, side, scan, _ in (old, nogame, big):
        assert not v.exists() and not any(f.exists() for f in side)
        assert scan.is_dir() and (scan / f"{v.stem}.scan.json").exists(), scan
    assert not any(p.suffix == ".scan" or ".scan" in p.parent.name for p in moved), moved
    assert {p.suffix for p in moved} == {".mp4", ".m4a", ".json"} and len(moved) == 9, moved


def test_retention_default_is_recycle_bin():
    """Without a `delete`, retention uses retention.to_recycle_bin (the Windows Recycle Bin), and so does the
    Recorder's cleanup. In these tests that name holds a plain delete (see the top of the file); the real one is
    still the Recycle Bin function."""
    import inspect
    src = inspect.getsource(REAL_RECYCLE)
    assert REAL_RECYCLE.__module__ == "pcs_recorder.retention" and REAL_RECYCLE.__name__ == "to_recycle_bin"
    assert "SHFileOperationW" in src and "FOF_ALLOWUNDO" in src
    assert inspect.signature(retention.enforce).parameters["delete"].default is None
    folder = TMP / f"bin-default-{_uniq()}"
    folder.mkdir()
    v, side, scan, e = _recording_with_everything(folder, "dflt", 30)
    RECYCLED.clear()
    idx = {"k": e}
    assert [n for n, _ in retention.enforce(idx, keep_days=7, max_gb=100)] == ["dflt.mp4"]
    assert RECYCLED[0] == str(v) and len(RECYCLED) == 3 and scan.is_dir(), RECYCLED
    # the Recorder: its recycle starts as retention.to_recycle_bin and its cleanup hands it to retention
    retention.INDEX_FILE.unlink(missing_ok=True)
    s = settings.load()
    s.folder, s.keep_days = str(TMP / f"bin-rec-{_uniq()}"), 7
    r = Recorder(s, FakeOBS(s.folder_path), FakeHub(), FakeUI(), fake_scan, is_apex_running=lambda: False)
    assert r.recycle is retention.to_recycle_bin
    v, side, scan, e = _recording_with_everything(s.folder_path, "Apex Legends_rec", 30)
    r.idx = {"k": e}
    seen = []
    r.recycle = lambda p: (seen.append(Path(p).name), _test_recycle(p))
    assert [n for n, _ in r.cleanup()] == ["Apex Legends_rec.mp4"] and r.idx == {}
    assert seen[0] == "Apex Legends_rec.mp4" and len(seen) == 3 and scan.is_dir(), seen


def test_retention_moves_only_the_apps_own_side_files():
    """CLAUDE.md rule 6 (5 Dec 2026): a recording's side files are the exact names the app writes for it, not "every
    file whose name starts with the recording's name". A player's own edit or clip with a name like the recording's,
    and OBS's next recording of the same minute, stay where they are; the .scan folder and Clips stay too."""
    folder = TMP / f"bin-own-{_uniq()}"
    folder.mkdir()
    name = "Apex Legends_2026.12.04-11.02"
    v = make_file(folder, f"{name}.mp4", UNIT)
    ours = [make_file(folder, f"{name}{s}", 10) for s in
            (".mkv", ".events.json", ".track1.m4a", ".track2.m4a", ".track3.m4a", ".track12.m4a",
             ".track2.part.m4a", ".levels.json", ".rangeclips.json")]
    theirs = [make_file(folder, f"{name}{s}", 10) for s in
              (" edit.mp4", "_clip.mp4", ".mp4.txt", " (2).mp4", "-1.mp4", ".final.mp4", ".track1.m4a.bak",
               ".trackA.m4a", ".events.json.old", ".txt", ".srt", ".levels.json~", "2.mp4")]
    other = make_file(folder, "Apex Legends_2026.12.04-11.03.mp4", 10)       # the next recording: not listed
    scan = v.with_suffix(".scan")
    scan.mkdir()
    (scan / f"{name}.scan.json").write_text("{}")
    clips = folder / "Clips"
    clips.mkdir()
    clip = make_file(clips, f"{name} clip 1m00s-1m30s.mp4", 10)
    e = retention.Entry(path=str(v), started=time.time() - 30 * 86400, status="uploaded")
    assert set(retention.files_of(e)) == {v, *ours}, sorted(f.name for f in retention.files_of(e))
    moved = []

    def fake(path):
        moved.append(Path(path))
        _test_recycle(path)
    idx = {"k": e}
    assert retention.enforce(idx, keep_days=7, max_gb=100, delete=fake) == [(v.name, "older than 7 days")]
    assert moved[0] == v and set(moved[1:]) == set(ours) and len(moved) == len(ours) + 1, moved
    assert all(f.exists() for f in theirs), [f.name for f in theirs if not f.exists()]
    assert other.exists() and clip.exists() and scan.is_dir() and (scan / f"{name}.scan.json").exists()
    # the size cap and the Delete button use the same list: a player's lookalikes never count as the recording's size
    v2 = make_file(folder, "rec [b].mp4", UNIT)                       # glob characters in a name are plain text
    side2 = make_file(folder, "rec [b].track1.m4a", 10)
    mine2 = make_file(folder, "rec [b] edit.mp4", 5 * UNIT)
    e2 = retention.Entry(path=str(v2), started=time.time(), status="uploaded")
    assert set(retention.files_of(e2)) == {v2, side2} and retention.size_of(e2) == UNIT + 10
    # an .mkv recording: its remux .mp4 is the app's (OBS made it for us), a hand-made copy isn't
    mkv = make_file(folder, "old obs.mkv", 10)
    remux = make_file(folder, "old obs.mp4", 10)
    copy = make_file(folder, "old obs copy.mp4", 10)
    e3 = retention.Entry(path=str(mkv), started=time.time(), status="uploaded")
    assert set(retention.files_of(e3)) == {mkv, remux} and copy.exists()


class FakeOBS:
    def __init__(self, folder):
        self.folder, self.rec, self.n = folder, False, 0

    def ensure_ready(self):
        pass

    def start(self):
        self.rec = True

    def stop(self):
        self.rec = False
        self.n += 1
        return str(make_file(self.folder, f"Apex Legends_{self.n}.mp4", 3 * UNIT))


class FakeHub:
    def __init__(self):
        self.reports, self.uploads, self.down = [], [], False

    def report(self, d):
        self.reports.append(d["status"])

    def upload(self, files):
        if self.down:
            raise ConnectionError("the team hub didn't answer")
        self.uploads.append([f.name for f in files])
        return ["the team hub"]


class FakeUI:
    def __init__(self, answer=True):
        self.answer, self.asked, self.notes = answer, 0, []

    def ask_scan(self, *a):
        self.asked += 1
        return self.answer

    def notify(self, t, m, sticky=False, action=None):
        self.notes.append((t, m, sticky, action))


def fake_scan(video, out):
    """Stands in for PCS-Scanner.exe --scan: a process with a worker child, writes two result files."""
    import subprocess
    p = TMP / "fake_scanner.py"
    p.write_text("import sys,time,pathlib,subprocess\nout=pathlib.Path(sys.argv[2])\n"
                 "w=subprocess.Popen([sys.executable,'-c','import time;time.sleep(1.5)']);w.wait()\n"
                 "(out/'game1.feed.json').write_text('{}');(out/'session.scan.json').write_text('{}')\n")
    return subprocess.Popen([sys.executable, str(p), video, out])


def run_session(scan_answer=True, hub_down=False):
    retention.INDEX_FILE.unlink(missing_ok=True)      # each test starts with an empty recordings list
    s = settings.load()
    s.folder = str(TMP / f"vids-{_uniq()}")
    s.enabled = True
    apex = {"on": False}
    hub, ui = FakeHub(), FakeUI(scan_answer)
    hub.down = hub_down
    obs = FakeOBS(s.folder_path)
    r = Recorder(s, obs, hub, ui, fake_scan, is_apex_running=lambda: apex["on"])
    r._final_file = lambda p, wait_s=0: p
    r.tick()
    assert not obs.rec
    apex["on"] = True; r.tick()
    assert obs.rec and r.status == "Recording Apex"
    apex["on"] = False; r.tick()                      # game closed: stop + prompt + scan starts
    assert not obs.rec and ui.asked == 1
    return r, apex, hub, ui


def test_full_session_scan_and_upload():
    r, apex, hub, ui = run_session()
    assert r.scan_proc is not None
    time.sleep(0.8)                                   # let the scanner start its worker process
    import psutil
    root = psutil.Process(r.scan_proc.pid)
    tree = [root] + root.children(recursive=True)
    assert len(tree) >= 2, tree
    first = r.scan_key
    starts = []
    r.start_scan = lambda v, out: (starts.append(v), fake_scan(v, out))[1]
    apex["on"] = True; r.tick()                      # player relaunches: scan stops (memory freed), no upload
    assert "paused" in r.status
    assert r.scan_proc is None and r.queue == [first] and r.idx[first].status == "waiting", (r.queue, r.scan_proc)
    assert not any(p.is_running() and p.status() != psutil.STATUS_ZOMBIE for p in tree), tree   # nothing left
    time.sleep(2.5); r.tick()
    assert r.scan_proc is None and hub.uploads == [] and "paused" in r.status   # nothing runs or is sent mid-game
    apex["on"] = False                                # closes again: 2nd session recorded, its scan waits in line
    for _ in range(120):                              # up to 60 s: process start-up is slow on Windows
        r.tick(); time.sleep(0.5)
        if len(hub.uploads) == 2:
            break
    def core_files(u):
        return sorted(x for x in u if not x.endswith(".events.json"))
    assert len(hub.uploads) == 2 and all(core_files(u) == ["game1.feed.json", "scan.log", "session.scan.json"] or
                                         core_files(u) == ["game1.feed.json", "session.scan.json"] for u in hub.uploads), (
        hub.uploads, {k: vars(v) for k, v in r.idx.items()}, r.queue, r.scan_proc and r.scan_proc.poll(), r.paused,
        r.status)
    assert [e.status for e in r.idx.values()] == ["uploaded", "uploaded"], {k: vars(v) for k, v in r.idx.items()}
    titles = [n[0] for n in ui.notes]
    for t in ("Scanning your session", "Scan finished", "Results sent"):
        assert any(x.startswith(t) for x in titles), titles      # the player is told at every step
    # the stopped scan went on first (no second "Scanning" message for it), then the second session's
    assert sum(x.startswith("Scanning your session") for x in titles) == 2, titles
    assert starts[0] == r.idx[first].path and len(starts) == 2, (starts, r.idx[first].path)
    assert hub.reports[:3] == ["recording", "recorded", "uploaded"] or "uploaded" in hub.reports


def test_hotkeys_marks_and_mutes():
    """Marks and mutes during a recording are saved with exact times; mutes reach OBS; nothing outside a recording."""
    import json
    retention.INDEX_FILE.unlink(missing_ok=True)
    s = settings.load()
    s.folder = str(TMP / f"vids-{_uniq()}")
    s.enabled, s.comms_consent, s.record_call = True, True, True
    assert s.tracks() == ["game", "discord", "mic"]
    apex = {"on": False}
    obs = FakeOBS(s.folder_path)
    calls = []
    obs.mute = lambda track, m: (calls.append((track, m)), track in s.tracks())[1]
    clock = {"t": 0.0}
    obs.elapsed = lambda: clock["t"]
    r = Recorder(s, obs, FakeHub(), FakeUI(False), fake_scan, is_apex_running=lambda: apex["on"])
    r._final_file = lambda p, wait_s=0: p
    assert r.hotkey("mark") is None                    # not recording: hotkeys do nothing
    apex["on"] = True; r.tick()
    clock["t"] = 61.5; assert r.hotkey("mark") == "mark"
    clock["t"] = 70.0; assert r.hotkey("mute_mic") == "muted"
    clock["t"] = 75.25; assert r.hotkey("mute_mic") == "unmuted"
    assert r.hotkey("mute_nothing") is None
    apex["on"] = False; r.tick()
    e = list(r.idx.values())[0]
    data = json.loads(Path(e.path).with_suffix(".events.json").read_text())
    assert data["tracks"] == ["game", "discord", "mic"]
    assert data["events"] == [{"t": 61.5, "kind": "mark"}, {"t": 70.0, "kind": "mute", "track": "mic", "muted": True},
                              {"t": 75.25, "kind": "mute", "track": "mic", "muted": False}], data
    assert calls[:2] == [("mic", True), ("mic", False)]
    apex["on"] = True; r.tick()                        # next recording starts clean
    assert r.events == [] and r.muted == {}
    # without the team's agreement only the game is recorded
    s.comms_consent = False
    assert s.tracks() == ["game"]
    assert settings.parse_hotkey("ctrl+alt+m") and settings.parse_hotkey("m") is None
    assert settings.parse_hotkey("shift+1") is None   # needs ctrl, alt or win
    assert settings.parse_hotkey("f5") and settings.parse_hotkey("shift+f8") and settings.parse_hotkey("num7")
    assert settings.parse_hotkey("pause") and settings.Settings(hk_mark="F5").clamp().hk_mark == "f5"
    assert settings.Settings(hk_mark="shift+x").clamp().hk_mark == ""


def test_hotkey_sounds_are_soft():
    """Hotkey sounds (coach, 6 Dec 2026: "less aggressive on the ears"): short, quiet, no click at either end, nothing
    sharp, each sound different; Quiet by default; the sound plays after the hotkey's action, never before it."""
    import io
    import math
    import wave
    from pcs_recorder import chimes, runtime
    assert settings.Settings().hk_sound_volume == "quiet" and settings.Settings().hk_sounds
    assert settings.Settings(hk_sound_volume="LOUD").clamp().hk_sound_volume == "quiet"
    assert settings.Settings(hk_sound_volume="normal").clamp().hk_sound_volume == "normal"
    assert set(chimes.NOTES) == {"mark", "muted", "unmuted"}
    assert len({tuple(f for f, _, _ in n) for n in chimes.NOTES.values()}) == 3      # three different sounds
    peaks = {}
    for what in chimes.NOTES:
        for vol in chimes.VOLUMES:
            pcm = chimes.samples(what, vol)
            peak = max(abs(v) for v in pcm)
            peaks[what, vol] = 20 * math.log10(peak / 32767)
            assert peak < 32767 and peaks[what, vol] <= -17.5, (what, vol, peaks[what, vol])   # no clipping, quiet
            sound = [i for i, v in enumerate(pcm) if abs(v) > 3]
            length = (sound[-1] - sound[0]) / chimes.RATE
            assert 0.08 <= length <= 0.2, (what, vol, length)
            assert len(pcm) / chimes.RATE <= 0.25
            assert abs(pcm[0]) <= 3 and abs(pcm[-1]) <= 3                         # soft start and end: no click
            assert max(abs(pcm[i + 1] - pcm[i]) for i in range(len(pcm) - 1)) < 0.25 * peak   # no step anywhere
            assert all(f * 2 < 3000 for f, _, _ in chimes.NOTES[what])           # mid-high, not piercing
            with wave.open(io.BytesIO(chimes.wav(what, vol))) as w:              # what PlaySound gets
                assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, chimes.RATE)
                assert w.getnframes() == len(pcm)
        assert abs(peaks[what, "quiet"] - -26) < 0.1 and abs(peaks[what, "normal"] - -18) < 0.1
    # the hotkey thread: action first, then the sound at the chosen volume; Off = no sound
    order = []
    s = settings.Settings(hk_sound_volume="normal")
    rec = type("R", (), {"hotkey": lambda self, a: order.append(("action", a)) or "mark"})()
    saved = chimes.play
    try:
        chimes.play = lambda what, vol="quiet": order.append(("sound", what, vol))
        hk = runtime.Hotkeys(s, rec)
        hk._fire("mark")
        assert order == [("action", "mark"), ("sound", "mark", "normal")], order
        order.clear(); s.hk_sounds = False
        hk._fire("mark")
        assert order == [("action", "mark")], order
    finally:
        chimes.play = saved
    chimes.play("nothing")                                                        # unknown sound: nothing, no error


def test_youtube_blocks():
    """Recordings close together form one block -> one video with chapters; uploads wait for Apex to close."""
    import json
    import shutil
    import subprocess
    from pcs_recorder import youtube
    youtube.STATE_FILE.unlink(missing_ok=True)
    folder = TMP / f"yt-{_uniq()}"
    folder.mkdir()
    base = time.time() - 4 * 3600
    have_ffmpeg = shutil.which("ffmpeg") is not None
    idx = {}
    # block 1: two recordings (Apex restarted after 10 min), block 2: one recording 2 h later
    for key, start, length, mode in (("a", 0, 40, "scrim"), ("b", 30 * 60, 40, "scrim"), ("c", 2 * 3600, 40, "ranked")):
        v = folder / f"Apex Legends_{key}.mp4"
        if have_ffmpeg:
            subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc=s=160x90:d={length}",
                            "-f", "lavfi", "-i", f"sine=440:d={length}", "-f", "lavfi", "-i", f"sine=880:d={length}",
                            "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "mpeg4", "-g", "30", "-c:a", "aac",
                            "-shortest", str(v)], check=True)
        else:
            v.write_bytes(b"x")
        end = base + start + 10 * 60
        os.utime(v, (end, end))
        scan = v.with_suffix(".scan")
        scan.mkdir()
        drop = {"spots": [{"poi": "x", "kind": "enemy"}] * 20}
        (scan / (v.stem + ".scan.json")).write_text(json.dumps({"games": [{"map": "BM", "mode": mode, "tStart": 2.0, "drop": drop},
                                                                          {"map": "WE", "mode": mode, "tStart": 20.0, "drop": drop}]}))
        v.with_suffix(".events.json").write_text(json.dumps({"tracks": ["game", "mic"],
                                                             "events": [{"t": 5.0, "kind": "mark"}]}))
        idx[key] = retention.Entry(path=str(v), started=base + start, status="scanned")
    assert youtube.blocks(idx, 45) == [["a", "b"], ["c"]]
    assert youtube.blocks(idx, 10) == [["a"], ["b"], ["c"]]

    # the rules from before the EEC check (test_youtube_needs_scan_and_eec covers the check)
    s = settings.Settings(player="Blakey", folder=str(folder), yt_enabled=True, yt_wait_eec=False, yt_eec_verified=False)
    title, desc, n = youtube.describe(s, idx, ["a", "b"], [0.0, 40.0], links=["https://eternalesports.club/lobbies/4/e9483b"])
    assert "EEC lobby: https://eternalesports.club/lobbies/4/e9483b" in desc and "Sound: game only." in desc
    assert youtube.normalize_eec("eternalesports.club/lobbies/4/e9483b") == "https://eternalesports.club/lobbies/4/e9483b"
    assert youtube.normalize_eec("https://evil.example/eternalesports.club") is None
    g = {"drop": {"spots": [{"poi": "bm-stasis-array", "kind": "ours"}, {"poi": "bm-the-foundry", "kind": "enemy"}]}}
    assert youtube.our_drop(g) == "Stasis Array"
    assert n == 4 and title.startswith("Scrims ") and "Blakey POV" in title and "Broken Moon, World's Edge" in title, title
    assert "0:00 Game 1 · Broken Moon\n0:20 Game 2 · World's Edge\n0:42 Game 3 · Broken Moon\n1:00 Game 4" in desc, desc
    assert "Marked moments: 0:05, 0:45" in desc

    class Rec:
        current = None
    rec = Rec()
    rec.idx = idx
    ui = FakeUI()
    apex = {"on": True}
    sent = []

    class Req:
        def __init__(self, body, media):
            self.body, self.media, self.n = body, media, 0

        def next_chunk(self, num_retries=0):
            self.n += 1
            if self.n < 2:
                class P:
                    def progress(self):
                        return 0.5
                return P(), None
            sent.append((self.body, Path(self.media._filename).stat().st_size))
            return None, {"id": f"vid{len(sent)}"}

    class YT:
        def videos(self):
            return self

        def insert(self, part, body, media_body):
            return Req(body, media_body)
    service = {"yt": None}
    up = youtube.Uploader(s, rec, ui, lambda: service["yt"], lambda: apex["on"])
    up.tick()
    assert up.thread is None                                   # Apex running: nothing happens
    apex["on"] = False
    s.yt_since = base + 3 * 3600                               # turned on after these blocks: not uploaded
    assert up.ready_blocks() == []
    s.yt_since = 0
    up.tick()                                                  # not signed in: told once, with a button
    assert ui.notes[-1][0] == "YouTube upload waiting" and ui.notes[-1][3] == "ytsignin"
    up.tick()
    assert len([x for x in ui.notes if x[0] == "YouTube upload waiting"]) == 1
    assert up.state["c"]["status"] == "skipped"                # ranked only: skipped
    service["yt"] = YT()
    up.tick()
    assert up.protected() == {"a", "b"}                        # kept until uploaded
    up.thread.join(120)
    if not have_ffmpeg:
        print("  (no ffmpeg: video building not tested)")
        return
    assert up.state["a"]["status"] == "done" and up.state["a"]["url"] == "https://youtu.be/vid1", up.state
    body, size = sent[0]
    assert body["status"]["privacyStatus"] == "unlisted" and body["snippet"]["categoryId"] == "20"
    assert size > 0 and not list(folder.glob("youtube-*"))     # the joined file is deleted after the upload
    assert ui.notes[-1][0] == "Scrim block on YouTube"
    up.tick()
    assert len(sent) == 1                                      # never twice
    # the joined video: both recordings, one sound track (game only)
    out = folder / "check.mp4"
    youtube.build_video([idx["a"].path, idx["b"].path], [["game", "mic"]] * 2, "game", out)
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type:format=duration", "-of",
                            "json", str(out)], capture_output=True, text=True).stdout
    info = json.loads(probe)
    assert [x["codec_type"] for x in info["streams"]] == ["video", "audio"], info
    assert 79 < float(info["format"]["duration"]) < 81.5, info
    youtube.build_video([idx["a"].path], [["game", "mic"]], "mix", out)
    assert json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json",
                                      str(out)], capture_output=True, text=True).stdout)["streams"][1]["codec_type"] == "audio"
    # EEC link: the upload waits for it (asks once), then the link is in the description
    s.yt_wait_eec, s.yt_wait_eec_h = True, 12
    d = folder / "Apex Legends_d.mp4"
    shutil.copy(idx["a"].path, d)
    (d.with_suffix(".scan")).mkdir()
    shutil.copy(Path(idx["a"].path).with_suffix(".scan") / "Apex Legends_a.scan.json", d.with_suffix(".scan") / "Apex Legends_d.scan.json")
    shutil.copy(Path(idx["a"].path).with_suffix(".events.json"), d.with_suffix(".events.json"))
    os.utime(d, (time.time() - 3000, time.time() - 3000))
    idx["d"] = retention.Entry(path=str(d), started=time.time() - 3600, status="scanned")
    up.tick()
    assert up.thread is None or not up.thread.is_alive() or up.state.get("d", {}).get("status") != "waiting"
    asks = [x for x in ui.notes if x[0] == "EEC lobby link for YouTube"]
    assert len(asks) == 1 and asks[0][3] == "eeclink"
    up.tick()
    assert len([x for x in ui.notes if x[0] == "EEC lobby link for YouTube"]) == 1   # asked once
    try:
        up.set_links("d", ["not a link"])
    except Exception:
        pass
    assert up.set_links("d", ["https://eternalesports.club/lobbies/7/abc123"]) == ["https://eternalesports.club/lobbies/7/abc123"]
    up.tick(); up.thread.join(120)
    assert up.state["d"]["status"] == "done" and up.state["d"]["eec"], up.state["d"]
    assert "EEC lobby: https://eternalesports.club/lobbies/7/abc123" in sent[-1][0]["snippet"]["description"]
    assert "EEC" in sent[-1][0]["snippet"]["tags"] and "Blakey" in sent[-1][0]["snippet"]["tags"]
    # by hand: the ranked block can still be uploaded
    # an upload cut by quitting the app is judged again at the next start, not left "uploading" forever
    youtube.save_state({"zz": {"keys": ["zz"], "status": "uploading"}})
    assert youtube.Uploader(s, rec, ui, lambda: None, lambda: False).state["zz"]["status"] is None
    youtube.save_state(up.state)
    assert up.request("c") == ["c"] and up.state["c"]["status"] == "requested"
    up.tick(); up.thread.join(120)
    assert up.state["c"]["status"] == "done"


def test_scrim_needs_proof():
    """Older scans called every game without a ranked badge 'scrim': a whole ranked session was uploaded as a
    scrim block. A scrim now needs the scrim drop screen to have been read."""
    from pcs_recorder.youtube import is_scrim
    assert is_scrim({"mode": "scrim", "drop": {"spots": [1] * 20}})
    assert not is_scrim({"mode": "scrim", "drop": None})          # old scan, no drop screen: not a scrim
    assert not is_scrim({"mode": "ranked", "drop": {"spots": [1]}})


def test_eec_results():
    """EEC lobby export -> standing, points (ALGS), kills; attached to the block played then; in the description."""
    import json
    from pcs_recorder import eec, youtube
    youtube.STATE_FILE.unlink(missing_ok=True)
    t0 = time.time() - 5 * 3600

    def row(team, player, place, kills):
        return {"team_name": team, "player_name": player, "team_placement": place, "kills": kills}
    export = {"matches": [
        {"map_name": "mp_rr_divided_moon_mu1", "match_start": t0 + 300, "data": [
            row("PCS", "a", 2, 3), row("PCS", "b", 2, 1), row("Other", "c", 1, 2), row("Third", "d", 3, 0)]},
        {"map_name": "mp_rr_desertlands_hu", "match_start": t0 + 2400, "data": [
            row("PCS", "a", 1, 5), row("Other", "c", 3, 0), row("Third", "d", 2, 4)]}]}
    f = TMP / "lobbies_4_e9483b_scores.json"
    f.write_text(json.dumps(export))
    lobby = eec.read_file(str(f))
    assert lobby["url"] == "https://eternalesports.club/lobbies/4/e9483b" and lobby["games"][0]["map"] == "BM"
    r = eec.results(lobby, "pcs")
    # game 1: 2nd = 9 + 4 kills = 13; game 2: 1st = 12 + 5 = 17 -> 30 pts, 9 kills, 1st of 3
    assert (r["standing"], r["teams"], r["pts"], r["kills"], r["tied"]) == (1, 3, 30, 9, False), r
    assert [(g["place"], g["pts"]) for g in r["games"]] == [(2, 13), (1, 17)]
    assert eec.results(lobby, "Nobody") is None
    try:
        eec.from_export({"nope": 1})
        raise AssertionError("bad file accepted")
    except ValueError:
        pass
    assert [eec.ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22)] == ["1st", "2nd", "3rd", "4th", "11th", "12th",
                                                                          "13th", "21st", "22nd"]
    # attach to the block recorded at that time
    folder = TMP / f"eec-{_uniq()}"
    folder.mkdir()
    v = folder / "Apex Legends_x.mp4"
    v.write_bytes(b"x")
    os.utime(v, (t0 + 3600, t0 + 3600))
    sc = v.with_suffix(".scan")
    sc.mkdir()
    (sc / "Apex Legends_x.scan.json").write_text(json.dumps({"games": [
        {"map": "BM", "mode": "scrim", "tStart": 290.0, "drop": {"spots": [{"poi": "bm-stasis-array", "kind": "ours"}]}},
        {"map": "WE", "mode": "scrim", "tStart": 2390.0}]}))

    class Rec:
        current = None
    rec = Rec()
    rec.idx = {"x": retention.Entry(path=str(v), started=t0, status="scanned")}
    s = settings.Settings(player="Blakey", yt_team="PCS")
    up = youtube.Uploader(s, rec, FakeUI(), lambda: None, lambda: False)
    got = up.add_results(lobby)
    assert got["block"] == ["x"] and up.results_of("x")["pts"] == 30
    assert up.links_of("x") == ["https://eternalesports.club/lobbies/4/e9483b"]      # the link comes with the file
    st = up.state["x"]
    title, desc, n = youtube.describe(s, rec.idx, ["x"], [0.0], links=st["eec"], results=st["eec_res"])
    assert "POV · 1st/3, 30 pts ·" in title, title
    assert "Result: 1st of 3 · 30 points · 9 kills · 2 games (ALGS scoring)" in desc, desc
    assert "4:50 Game 1 · Broken Moon · Stasis Array · 2nd, 13 pts" in desc and "39:50 Game 2 · World's Edge · 1st, 17 pts" in desc, desc
    assert "Games: G1 2nd (13 pts, 4 kills) · G2 1st (17 pts, 5 kills)" in desc
    # a lobby played at another time is refused
    late = json.loads(json.dumps(export))
    for g in late["matches"]:
        g["match_start"] += 3 * 86400
    try:
        up.add_results(eec.from_export(late))
        raise AssertionError("lobby from another day attached")
    except RuntimeError:
        pass


def _eec_rec(folder, name, started, end, games):
    """A recording with a scan, for the EEC drop tests."""
    import json
    v = folder / f"Apex Legends_{name}.mp4"
    v.write_bytes(b"x")
    os.utime(v, (end, end))
    v.with_suffix(".scan").mkdir()
    (v.with_suffix(".scan") / (v.stem + ".scan.json")).write_text(json.dumps({"games": games}))
    return retention.Entry(path=str(v), started=started, status="scanned")


def _eec_export(t0, pcs_pois, other_pois=("THERMAL STATION (8)", "CITY HALL (1)")):
    """A November-style export: one pick per team and map (WE then ED, two games each), map_pick_id on every row."""
    maps = ["mp_rr_desertlands_hu", "mp_rr_desertlands_hu", "mp_rr_district", "mp_rr_district"]
    matches = []
    for i, mn in enumerate(maps):
        def row(team, player, place, kills, pid):
            return {"team_name": team, "player_name": player, "team_placement": place, "kills": kills,
                    "map_pick_id": str(pid)}
        m = 0 if i < 2 else 1
        matches.append({"map_name": mn, "match_start": str(int(t0 + 1500 + i * 1800)), "data": [
            row("PCS", "a", 2, 3, 500 + m), row("PCS", "b", 2, 1, 500 + m), row("Other", "c", 1, 2, 600 + m)]})
    draft = [{"team": "PCS", "poi": pcs_pois[0], "pick_num": 4, "seed": 2},
             {"team": "PCS", "poi": pcs_pois[1], "pick_num": 25, "seed": 2},
             {"team": "Other", "poi": other_pois[0], "pick_num": 1, "seed": 1},
             {"team": "Other", "poi": other_pois[1], "pick_num": 22, "seed": 1}]
    return {"matches": matches[::-1], "draft": draft}       # file order isn't play order


def _scrim_game(t, mp, poi, jump=60.0):
    return {"map": mp, "mode": "scrim", "tStart": t, "drop": {"spots": [{"poi": poi, "kind": "ours"}]},
            "landing": {"poi": poi, "exitAtExact": t + jump}}


def test_eec_drops_confirm_scrims():
    """EEC drops (draft joined by map_pick_id): EEC wins for display, ours kept when it differs; a block whose games
    fit the lobby by map, time and drop is labelled scrims from EEC, with the reason kept."""
    from pcs_recorder import eec, labels, youtube
    youtube.STATE_FILE.unlink(missing_ok=True)
    labels.FILE.unlink(missing_ok=True)
    t0 = time.time() - 8 * 3600
    lobby = eec.from_export(_eec_export(t0, ("STAGING (3)", "CITY HALL (1)")), "lobbies_4_abc123_scores.json")
    assert [g["map"] for g in lobby["games"]] == ["WE", "WE", "ED", "ED"]          # sorted by start
    assert lobby["drops"] == "export, pick id"
    assert [g["drops"]["pcs"] for g in lobby["games"]] == ["Staging", "Staging", "City Hall", "City Hall"]
    assert lobby["games"][0]["drops"]["other"] == "Thermal Station"
    res = eec.results(lobby, "PCS")
    assert [g["drop"] for g in res["games"]] == ["Staging", "Staging", "City Hall", "City Hall"]
    assert eec.compare_drop("WE", "Staging", "we-staging")[0] == "same"
    assert eec.compare_drop("ED", "Canal", "ed-canal-plaza")[0] == "same"           # an alias in our map table
    assert eec.compare_drop("WE", "Staging", "we-thermal")[0] == "different"
    assert eec.compare_drop("WE", "Nowhere Plaza", "we-staging")[0] is None         # not in our map table: no verdict
    assert eec.compare_drop("WE", "", "we-staging")[0] is None

    folder = TMP / f"eecdrops-{_uniq()}"
    folder.mkdir()
    # 4 games 30 min apart; the third one landed somewhere else than EEC says (EEC wins, ours kept)
    # game 2 has no drop screen read (mode unknown): EEC still counts it
    games = [_scrim_game(1440, "WE", "we-staging"), _scrim_game(3240, "WE", "we-staging"),
             _scrim_game(5040, "ED", "ed-old-town"), _scrim_game(6840, "ED", "ed-city-hall")]
    games[1].update(mode="unknown", drop=None)
    idx = {"s": _eec_rec(folder, "s", t0, t0 + 8000, games)}

    class Rec:
        current = None
    rec = Rec()
    rec.idx = idx
    s = settings.Settings(player="Xno", yt_team="PCS", folder=str(folder), yt_enabled=True, yt_wait_eec=False)
    up = youtube.Uploader(s, rec, FakeUI(), lambda: None, lambda: False)
    got = up.add_results(lobby)
    assert got["block"] == ["s"] and got["check"]["verdict"] == "match", got["check"]
    chk = got["check"]
    assert [(x["eecGame"], x["check"]) for x in chk["games"]] == [(1, "same"), (2, "same"), (3, "different"), (4, "same")]
    assert chk["why"] == "EEC drops agree with where we landed in 3 of 4 game(s)"
    g3 = chk["games"][2]
    assert (g3["eecDrop"], g3["ourDrop"], g3["ourFrom"]) == ("City Hall", "Old Town", "landing")
    # label: scrims from EEC (even a block with no drop screen read would be)
    lab = labels.explain_block([idx["s"].path], [youtube.scan_of(idx["s"])], chk)
    assert lab == {"label": "scrims", "source": "eec", "why": chk["why"]}, lab
    q = up.queue()[0]
    assert q["label"] == "scrims" and q["label_source"] == "eec" and q["eec_check"]["verdict"] == "match"
    # description: EEC's drop, ours in brackets where it differs
    title, desc, n = youtube.describe(s, idx, ["s"], [0.0], results=res, kind="scrims", check=chk)
    assert "Game 1 · World's Edge · Staging · 2nd" in desc, desc
    assert "Game 3 · E-District · City Hall (scan: Old Town) · 2nd" in desc, desc
    # a block with no drop screen at all: the scan says nothing, EEC says scrims
    bare = [dict(g, mode="unknown", drop=None) for g in games]
    idx2 = {"b": _eec_rec(folder, "b", t0, t0 + 8000, bare)}
    chk2 = youtube.check_of(idx2, ["b"], res)
    assert chk2["verdict"] == "match"
    assert labels.of_block([idx2["b"].path], [youtube.scan_of(idx2["b"])]) == (None, False)
    assert labels.of_block([idx2["b"].path], [youtube.scan_of(idx2["b"])], chk2) == ("scrims", False)
    # a label set by hand still wins
    labels.set_label(idx2["b"].path, "ranked")
    assert labels.explain_block([idx2["b"].path], [youtube.scan_of(idx2["b"])], chk2)["source"] == "hand"
    labels.FILE.unlink(missing_ok=True)


def test_poi_names_and_aliases():
    """POI names: a name, an old name, an alias or EEC's 'NAME (6)' all resolve to the same POI id (scans keep ids,
    so a rename never splits history); a name two POIs share resolves to none; the EEC check compares ids. Fake map."""
    from pcs_recorder import eec
    keep = eec._POIS, eec._ALIASES
    try:
        eec._POIS = {"ZZ": {"zz-north": "Fake North", "zz-south": "The Fake Mill", "zz-east": "Glass Yard",
                            "zz-west": "Glass Yards East"}}
        eec._ALIASES = {"ZZ": {"zz-north": ["Old Fake North", "Fake Top"], "zz-south": [], "zz-east": ["Shared"],
                               "zz-west": ["Shared"]}}
        assert eec.resolve("ZZ", "zz-north") == "zz-north"
        assert eec.resolve("ZZ", "FAKE NORTH (6)") == "zz-north"
        assert eec.resolve("ZZ", "Old Fake North") == "zz-north"
        assert eec.resolve("ZZ", "fake top") == "zz-north"
        assert eec.resolve("ZZ", "Fake Mills") == "zz-south"                       # no 'The', plural s
        assert eec.resolve("ZZ", "Shared") is None                                  # two POIs: none
        assert eec.resolve("ZZ", "Somewhere") is None
        assert eec.resolve("QQ", "Fake North") is None                              # other map
        assert eec.compare_drop("ZZ", "OLD FAKE NORTH (3)", "zz-north")[0] == "same"
        assert eec.compare_drop("ZZ", "Fake Top", "zz-south")[0] == "different"
        assert eec.compare_drop("ZZ", "Glass", "zz-east")[0] == "near"              # unknown name: old rule
        assert eec.compare_drop("ZZ", "Somewhere", "zz-east")[0] is None
        # POI names are game words: English in every app language; the hub is never asked for FR / KO names, only for
        # the team's callouts (decision 76: shown on hover after the game's name)
        calls = []
        eec._CALLOUTS.update({"at": float("-inf"), "for": None, "map": {}})
        d = eec.app_poi_names("http://hub.test:8420", lambda url, path: calls.append(path) or {"lang": "fr"})
        assert d["lang"] == "en" and d["names"]["zz-north"] == "Fake North" and d["names"]["zz-south"] == "The Fake Mill"
        assert calls == ["/api/db/pois"] and d["callouts"] == {} and not hasattr(eec, "shown_names")
    finally:
        eec._POIS, eec._ALIASES = keep
        eec._CALLOUTS.update({"at": float("-inf"), "for": None, "map": {}})


def test_poi_callouts_from_the_hub():
    """Decision 76: the app's POI names stay the game's (ALGS) names; the team hub's `callout` of a Loot Book POI comes
    with them for the hover text. No hub, an older hub without the field, or a hub out of reach = no callouts; asked at
    most every 30 min (10 min after a failure); the page shows "Name (callout)" only on hover."""
    from pcs_recorder import eec
    eec._CALLOUTS.update({"at": float("-inf"), "for": None, "map": {}})
    calls = []
    docs = [{"id": "we-fragment-east", "data": {"map": "WE", "name": "Fragment East", "callout": " Frag "}},
            {"id": "we-lava-siphon", "data": {"map": "WE", "name": "Lava Siphon"}},             # older hub: no field
            {"id": "we-x", "data": {"callout": ""}}, {"id": "we-y", "data": {"callout": 7}}, "junk"]
    fetch = lambda url, path: calls.append(path) or docs
    try:
        assert eec.hub_callouts("", fetch, now=1000) == {} and calls == []                  # no hub: never asked
        got = eec.hub_callouts("http://hub.test:8420", fetch, now=1000)
        assert got == {"we-fragment-east": "Frag"} and calls == ["/api/db/pois"], got
        assert eec.hub_callouts("http://hub.test:8420", fetch, now=1000 + 1700) == got and len(calls) == 1
        assert eec.hub_callouts("http://hub.test:8420", fetch, now=1000 + 1900) == got and len(calls) == 2
        assert eec.hub_callouts("http://hub.test:8420", fetch, now=99999, ask=False) == got and len(calls) == 2   # game on
        assert eec.hub_callouts("http://other.test:8420", fetch, now=99999, ask=False) == {} and len(calls) == 2
        def down(url, path):
            calls.append(path)
            raise OSError("no answer")
        eec._CALLOUTS["at"] = float("-inf")
        assert eec.hub_callouts("http://hub.test:8420", down, now=5000) == {}                  # out of reach: nothing
        assert eec.hub_callouts("http://hub.test:8420", fetch, now=5000 + 300) == {}           # retried after 10 min
        assert eec.hub_callouts("http://hub.test:8420", fetch, now=5000 + 700) == got
        d = eec.app_poi_names("http://hub.test:8420", fetch)
        assert d["callouts"] == got and d["names"].get("we-fragment-east", "Fragment East") != "Frag"
        js = (Path(__file__).resolve().parent.parent / "app" / "web" / "app.js").read_text(encoding="utf-8")
        assert "POI_CALLOUTS = d.callouts || {}" in js and "const poiTitle" in js
        assert "localStorage.setItem('pcs-poi-names', JSON.stringify(d.names))" in js       # callouts never stored
    finally:
        eec._CALLOUTS.update({"at": float("-inf"), "for": None, "map": {}})


def test_maps_game_names():
    """pcs_maps.json: every POI has a name, aliases are a list of other names (never the name itself), no two POIs of
    a map share a name or alias, and the EEC names seen in our lobbies resolve to the right POI."""
    import json as _json
    from pcs_recorder import eec
    maps = _json.loads((Path(__file__).resolve().parent.parent / "scanner" / "pcs_maps.json").read_text(encoding="utf-8"))
    for mp, d in maps.items():
        seen = {}
        for p in d["pois"]:
            assert p["name"], p["id"]
            al = p.get("aliases", [])
            assert isinstance(al, list) and all(isinstance(a, str) and a for a in al), p["id"]
            assert p["name"] not in al, p["id"]
            for n in [p["name"], *al]:
                k = eec.norm(n)
                assert seen.get(k, p["id"]) == p["id"], f"{mp}: {n} on {seen.get(k)} and {p['id']}"
                seen[k] = p["id"]
    for mp, name, pid in [("WE", "SKYHOOK WEST (2)", "we-skyhook"), ("WE", "Skyhook East", "we-skyhook-east"),
                          ("WE", "MIRAGE A TROIS (6)", "we-mirage"), ("WE", "STACKS (14)", "we-stacks"),
                          ("ED", "Canal", "ed-canal-plaza"), ("ED", "Uptown", "ed-vibe-isle"),
                          ("SP", "Mills", "sp-the-mill"), ("SP", "Cascades", "sp-cascade-falls"),
                          ("SP", "Pylon", "sp-wattsons-pylon"), ("SP", "Zeus Station", "sp-zeus-station"),
                          ("KC", "Cage", "kc-cage"),
                          # the Ranked dropzone screen's "DROPPING AT FORBIDDEN ZONE" is our Jurassic (coach, 5 Dec 2026,
                          # question 109: another name for the same place, still shown as Jurassic)
                          ("SP", "FORBIDDEN ZONE", "sp-jurassic"), ("SP", "Forbidden Zone", "sp-jurassic")]:
        assert eec.resolve(mp, name) == pid, (mp, name)
    assert eec.pois()["SP"]["sp-jurassic"] == "Jurassic"                                    # the name shown stays Jurassic
    assert all(eec.resolve(mp, "Forbidden Zone") is None for mp in maps if mp != "SP")


def test_eec_drops_refuse_tournament():
    """A tournament the same evening, played while the lobby's games ran (times fit) but from other drops, is not
    that scrim: the lobby goes to the block whose drops agree; the tournament keeps its scan label and says why."""
    from pcs_recorder import eec, labels, youtube
    youtube.STATE_FILE.unlink(missing_ok=True)
    labels.FILE.unlink(missing_ok=True)
    t0 = time.time() - 10 * 3600
    lobby = eec.from_export(_eec_export(t0, ("STAGING (3)", "CITY HALL (1)")), "lobbies_4_abc123_scores.json")
    res = eec.results(lobby, "PCS")
    folder = TMP / f"eectour-{_uniq()}"
    folder.mkdir()
    # tournament block: 2 WE games, jumps 10 min before the EEC games 1 and 2, landed at Thermal Station
    tour = _eec_rec(folder, "t", t0, t0 + 1500, [_scrim_game(800, "WE", "we-thermal"), _scrim_game(1340, "WE", "we-thermal")])
    # the scrim block, 15 min later
    scrim = _eec_rec(folder, "s", t0 + 2400, t0 + 9000,
                     [_scrim_game(1440 - 2400 + 1800, "WE", "we-staging"), _scrim_game(5040 - 2400, "ED", "ed-city-hall")])
    idx = {"t": tour, "s": scrim}

    class Rec:
        current = None
    rec = Rec()
    rec.idx = idx
    s = settings.Settings(player="Xno", yt_team="PCS", folder=str(folder), yt_enabled=True, yt_wait_eec=False,
                          yt_gap_min=10)
    assert youtube.blocks(idx, 10) == [["t"], ["s"]]
    chk_t = youtube.check_of(idx, ["t"], res)
    assert chk_t["verdict"] == "mismatch" and "differ" in chk_t["why"], chk_t
    up = youtube.Uploader(s, rec, FakeUI(), lambda: None, lambda: False)
    got = up.add_results(lobby)
    assert got["block"] == ["s"] and got["check"]["verdict"] == "match", got     # the tournament block was passed over
    assert up.state["t"]["eec_rejected"][0]["url"] == res["url"]
    assert "eec_res" not in up.state["t"] and up.results_of("t") is None
    lab = labels.explain_block([tour.path], [youtube.scan_of(tour)], chk_t)
    assert lab["label"] == "scrims" and lab["source"] == "scan" and "not the EEC lobby" in lab["why"], lab
    # results attached to the tournament block by an older version: no longer used for it (title, scrims-only)
    up.state["t"]["eec_res"] = res
    assert up.usable(["t"]) == (None, chk_t) and up.results_of("t") is None
    q = {b["id"]: b for b in up.queue()}
    assert q["t"]["res"] is None and q["t"]["eec_check"]["verdict"] == "mismatch" and q["s"]["label_source"] == "eec"
    # only the tournament in the recordings: the lobby is refused, with the reason
    rec.idx = {"t": tour}
    up2 = youtube.Uploader(s, rec, FakeUI(), lambda: None, lambda: False)
    up2.state = {}
    try:
        up2.add_results(lobby)
        raise AssertionError("tournament got the scrim lobby")
    except RuntimeError as e:
        assert "doesn't match your games" in str(e), e
    # times that don't fit at all (a block in the lobby's window, games an hour off): not that lobby either
    off = _eec_rec(folder, "o", t0 - 1500, t0 + 1000, [_scrim_game(10, "WE", "we-staging")])
    assert youtube.check_of({"o": off}, ["o"], res)["verdict"] == "mismatch"


def test_eec_drops_missing_fallback():
    """No EEC drops (an export without a draft, an old Loot Book document) or nothing to compare: the old behaviour
    (lobby by time, label from the scan)."""
    from pcs_recorder import eec, labels, youtube
    youtube.STATE_FILE.unlink(missing_ok=True)
    labels.FILE.unlink(missing_ok=True)
    t0 = time.time() - 12 * 3600
    export = _eec_export(t0, ("STAGING (3)", "CITY HALL (1)"))
    export.pop("draft")
    lobby = eec.from_export(export, "lobbies_4_abc123_scores.json")
    assert lobby["drops"] == "" and all(not g["drops"] for g in lobby["games"])
    res = eec.results(lobby, "PCS")
    assert all(g["drop"] == "" for g in res["games"])
    folder = TMP / f"eecnone-{_uniq()}"
    folder.mkdir()
    # landed somewhere else than the (unknown) drop: no verdict without EEC drops
    games = [_scrim_game(1440, "WE", "we-thermal"), _scrim_game(5040, "ED", "ed-old-town")]
    idx = {"s": _eec_rec(folder, "s", t0, t0 + 8000, games)}
    chk = youtube.check_of(idx, ["s"], res)
    assert chk["verdict"] == "unknown" and chk["why"] == "the EEC results have no drops (game times fit)", chk
    assert labels.of_block([idx["s"].path], [youtube.scan_of(idx["s"])], chk) == ("scrims", False)
    lab = labels.explain_block([idx["s"].path], [youtube.scan_of(idx["s"])], chk)
    assert lab["source"] == "scan" and lab["why"].startswith("the scrim drop screen was read"), lab

    class Rec:
        current = None
    rec = Rec()
    rec.idx = idx
    s = settings.Settings(player="Xno", yt_team="PCS", folder=str(folder), yt_enabled=True, yt_wait_eec=False)
    up = youtube.Uploader(s, rec, FakeUI(), lambda: None, lambda: False)
    assert up.add_results(lobby)["block"] == ["s"] and up.results_of("s")["pts"] == res["pts"]
    title, desc, n = youtube.describe(s, idx, ["s"], [0.0], results=res, kind="scrims", check=chk)
    assert "Game 1 · World's Edge · Thermal · 2nd" in desc, desc            # our drop screen, as before
    # an old Loot Book document (no draft): its drops are not used
    doc = {"url": "u", "games": [{"start": t0 + 1500, "map": "WE",
                                  "rows": [["PCS", "a", "", 2, 3, 0, 0, 0, 0, 0, 0, 0, 0, "Thermal Station"]]}]}
    assert eec.from_hub_doc(doc)["games"][0]["drops"] == {}
    doc["draft"] = [{"team": "PCS"}]
    assert eec.from_hub_doc(doc)["games"][0]["drops"] == {"pcs": "Thermal Station"}
    # no EEC results at all: labels as before
    assert youtube.check_of(idx, ["s"], None) is None
    assert labels.explain_block([idx["s"].path], [youtube.scan_of(idx["s"])], None)["label"] == "scrims"
    assert labels.explain(idx["s"].path, youtube.scan_of(idx["s"]))["source"] == "scan"


def test_youtube_needs_scan_and_eec():
    """Coach, 15 Dec 2026: a block goes to YouTube by itself only when the scan saw a scrim game (drop screen, no ranked
    sign) AND its EEC lobby is attached and matches the recording (eec.check_block == match). No lobby or a lobby that
    doesn't match after the wait = not uploaded, with the reason in the queue; ranked never; Upload now always."""
    from pcs_recorder import eec, labels, youtube
    youtube.STATE_FILE.unlink(missing_ok=True)
    labels.FILE.unlink(missing_ok=True)
    t0 = time.time() - 20 * 3600
    lobby = eec.from_export(_eec_export(t0, ("STAGING (3)", "CITY HALL (1)")), "lobbies_4_abc123_scores.json")
    folder = TMP / f"ytproof-{_uniq()}"
    folder.mkdir()
    scrim = [_scrim_game(1440, "WE", "we-staging"), _scrim_game(5040, "ED", "ed-city-hall")]

    class Rec:
        current = None
    rec = Rec()
    clock = [time.time()]
    s = settings.Settings(player="Xno", yt_team="PCS", folder=str(folder), yt_enabled=True)
    assert s.yt_eec_verified and s.yt_wait_eec and s.yt_wait_eec_h == 12              # on by default

    def uploader(idx):
        rec.idx = idx
        youtube.STATE_FILE.unlink(missing_ok=True)
        return youtube.Uploader(s, rec, FakeUI(), lambda: None, lambda: False, clock=lambda: clock[0])

    # match: the scan saw scrims and the lobby agrees -> uploaded by itself
    up = uploader({"s": _eec_rec(folder, "s", t0, t0 + 8000, scrim)})
    assert up.add_results(lobby)["check"]["verdict"] == "match"
    assert up.ready_blocks() == [["s"]]

    # no EEC lobby: waits (asks once) up to yt_wait_eec_h, then not uploaded, with the reason
    up = uploader({"n": _eec_rec(folder, "n", t0, t0 + 8000, scrim)})
    clock[0] = t0 + 8000 + 3600
    assert up.ready_blocks() == [] and up.state["n"].get("status") is None
    assert [x[3] for x in up.ui.notes] == ["eeclink"]
    assert up.queue()[0]["why"] == "waiting for the EEC lobby to confirm it's a scrim (up to 12 h)", up.queue()[0]
    up.set_links("n", ["https://eternalesports.club/lobbies/4/abc123"])          # a link alone proves nothing
    assert up.ready_blocks() == []
    clock[0] = t0 + 8000 + 13 * 3600
    assert up.ready_blocks() == [] and up.state["n"]["status"] == "skipped"
    q = up.queue()[0]
    assert q["status"] == "skipped" and q["why"] == "Not uploaded: no EEC lobby to confirm it's a scrim", q
    assert len(up.ui.notes) == 1
    # the lobby's file dropped later: matched, judged again, uploaded
    up.add_results(lobby)
    assert up.state["n"]["status"] is None and up.ready_blocks() == [["n"]]

    # mismatch: the lobby's drops say another game (refused), after the wait: not uploaded, with the reason
    tour = [_scrim_game(1440, "WE", "we-thermal"), _scrim_game(5040, "ED", "ed-old-town")]
    up = uploader({"m": _eec_rec(folder, "m", t0, t0 + 8000, tour)})
    clock[0] = t0 + 8000 + 3600
    try:
        up.add_results(lobby)
        raise AssertionError("a lobby that doesn't match was attached")
    except RuntimeError as e:
        assert "doesn't match your games" in str(e)
    assert up.ready_blocks() == []
    assert up.queue()[0]["why"].startswith("EEC lobby doesn't match this recording: waiting"), up.queue()[0]
    clock[0] = t0 + 8000 + 13 * 3600
    assert up.ready_blocks() == []
    q = up.queue()[0]
    assert q["status"] == "skipped" and q["why"] == "Not uploaded: EEC lobby doesn't match this recording", q
    # results attached by an older version that no longer match: same
    up = uploader({"m": rec.idx["m"]})
    up.state["m"] = {"keys": ["m"], "eec_res": eec.results(lobby, "PCS")}
    assert up.ready_blocks() == [] and up.state["m"]["why"] == "Not uploaded: EEC lobby doesn't match this recording"
    # a lobby with no drops (game times fit, nothing to compare): not proof either
    export = _eec_export(t0, ("STAGING (3)", "CITY HALL (1)"))
    export.pop("draft")
    up = uploader({"u": _eec_rec(folder, "u", t0, t0 + 8000, scrim)})
    up.add_results(eec.from_export(export, "lobbies_4_abc123_scores.json"))
    assert up.ready_blocks() == [] and up.state["u"]["why"] == "Not uploaded: EEC lobby couldn't be checked against this recording"
    # without waiting (wait switch off): decided at once
    s.yt_wait_eec = False
    up = uploader({"w": _eec_rec(folder, "w", t0, t0 + 8000, scrim)})
    clock[0] = t0 + 8000 + 3600
    assert up.ready_blocks() == [] and up.state["w"]["why"] == "Not uploaded: no EEC lobby to confirm it's a scrim"
    s.yt_wait_eec = True

    # ranked (and pubs / Wildcard): never by itself, and no EEC question
    up = uploader({"r": _eec_rec(folder, "r", t0, t0 + 8000, [{"map": "WE", "mode": "ranked", "tStart": 1440}])})
    assert up.ready_blocks() == [] and up.state["r"]["why"] == "Not uploaded: the scan found no scrim game"
    assert up.ui.notes == [] and up.queue()[0]["why"] == "Not uploaded: the scan found no scrim game"
    # a drop screen with a ranked sign after it (Ranked's 20-team drop screen): not a scrim, even with a matching lobby
    rk = [dict(g, banner={"mode": None, "rankedFrames": 1}) for g in scrim]
    up = uploader({"k": _eec_rec(folder, "k", t0, t0 + 8000, rk)})
    up.add_results(lobby)
    assert up.ready_blocks() == [] and up.state["k"]["why"] == "Not uploaded: the scan found no scrim game"
    # labelled scrims by hand, but the scan saw no drop screen: the label alone is not proof
    bare = [dict(g, mode="unknown", drop=None) for g in scrim]
    up = uploader({"h": _eec_rec(folder, "h", t0, t0 + 8000, bare)})
    labels.set_label(rec.idx["h"].path, "scrims")
    up.add_results(lobby)
    assert up.ready_blocks() == [] and up.state["h"]["why"] == "Not uploaded: the scan found no scrim game"
    labels.FILE.unlink(missing_ok=True)

    # by hand (Upload now): uploads whatever the proofs, ranked and no EEC included
    up = uploader({"r": _eec_rec(folder, "r2", t0, t0 + 8000, [{"map": "WE", "mode": "ranked", "tStart": 1440}])})
    assert up.ready_blocks() == []
    up.act("r", "upload")
    assert up.ready_blocks() == [["r"]] and up.queue()[0]["why"] == "uploads in a moment"
    # the switch off: the rules from before (scrim label or EEC results, wait for the link)
    s.yt_eec_verified = False
    clock[0] = t0 + 8000 + 13 * 3600
    up = uploader({"n": _eec_rec(folder, "n2", t0, t0 + 8000, scrim)})
    assert up.ready_blocks() == [["n"]]


def test_scrim_needs_no_ranked_sign():
    """Coach, 15 Dec 2026: Ranked can show a 20-team drop screen too. A scrim = the drop screen and no ranked sign in
    that game: no RANKED on the loading banner (even one read), no RP panel at the top right (a few reads are enough
    next to a drop screen), no rank badges at legend select (2 frames), no Ranked drop-point screen. The scan's mode and
    the YouTube gate (youtube.scrim_proof, also for older scans) agree."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_scan as SCAN
    from pcs_recorder import youtube
    spots = [{"poi": "we-staging", "kind": "ours"}] + [{"poi": "x", "kind": "enemy"}] * 19

    def seen(R=(), **kw):
        g = {"tStart": 100.0, "drop": {"map": "WE", "spots": spots}, **kw}
        m = SCAN.mode_seen(g, list(R), [], [100.0], 0)
        g.update(mode=m["mode"] or "unknown", modeSeen=m, rankedShare=round(sum(R) / len(R), 2) if R else None)
        return g, m
    g, m = seen(R=[0] * 100)                                          # a plain scrim: no ranked sign
    assert m["mode"] == "scrim" and m["rpReads"] == 0 and youtube.scrim_proof(g), m
    g, m = seen(R=[0] * 98 + [1] * 2)                                 # 2 stray RP reads: still a scrim
    assert m["mode"] == "scrim" and youtube.scrim_proof(g), m
    for kw in ({"R": [0] * 90 + [1] * 10},                            # the RP panel read 10 times (10 %, under 20 %)
               {"banner": {"mode": None, "rankedFrames": 1}},        # one RANKED banner read (map word won the vote)
               {"banner": {"mode": "ranked"}},
               {"select": {"ranked": False, "rankedFrames": 2}},     # rank badges on 2 legend select frames
               {"select": {"ranked": True}},
               {"rankedDrop": {"map": "WE", "spots": spots}}):       # the Ranked drop-point screen before the game
        g, m = seen(**kw)
        assert m["mode"] == "ranked" and g["drop"]["ranked"] is True and not youtube.scrim_proof(g), (kw, m)
    g, m = seen(select={"ranked": False, "rankedFrames": 1})          # one select frame: noise, still a scrim
    assert m["mode"] == "scrim", m
    g, m = seen(R=[0] * 90 + [1] * 10, banner={"mode": "pubs"})       # ranked and pubs signs: unlabelled, never scrim
    assert m["mode"] is None and m["conflict"] and not youtube.scrim_proof(g), m
    g, m = seen(banner={"mode": "wildcard"})                          # Wildcard / pubs signs: as before
    assert m["mode"] == "scrim", m
    # scans made before this rule (mode scrim kept, no rpReads): the gate counts RP reads as rankedShare x hud.samples,
    # with the scanner's rule (3 reads and 5 %); without a sample count, the old 20 % share
    old = {"map": "WE", "mode": "scrim", "tStart": 100.0, "drop": {"spots": spots}, "rankedShare": 0.08,
           "hud": {"samples": 100}}
    assert not youtube.scrim_proof(old)                                        # 8 of 100 reads
    assert youtube.scrim_proof(dict(old, rankedShare=0.02))
    assert not youtube.scrim_proof(dict(old, mode="unknown"))
    short = dict(old, rankedShare=round(1 / 17, 2), hud={"samples": 17})       # a short scrim game, one stray RP read
    assert youtube.scrim_proof(short)
    assert not youtube.scrim_proof(dict(old, rankedShare=round(3 / 40, 2), hud={"samples": 40}))   # 3 of 40 reads
    bare = {k: v for k, v in old.items() if k != "hud"}                        # no sample count saved: 20 %
    assert youtube.scrim_proof(dict(bare, rankedShare=0.08))
    assert youtube.scrim_proof(dict(bare, rankedShare=0.19))
    assert not youtube.scrim_proof(dict(bare, rankedShare=0.2))


def test_night_uploads_and_shutdown():
    """Night mode: uploads only at night when idle; PC turned off only after a night upload with nothing left."""
    import datetime as dt
    from pcs_recorder.night import Night, in_window
    assert in_window(dt.datetime(2026, 11, 7, 2), 1, 7) and not in_window(dt.datetime(2026, 11, 7, 8), 1, 7)
    assert in_window(dt.datetime(2026, 11, 6, 23), 23, 7) and in_window(dt.datetime(2026, 11, 7, 3), 23, 7)
    s = settings.Settings(yt_enabled=True, yt_when="night", night_from=1, night_to=7, night_idle_min=20).clamp()

    class Rec:
        current, scan_proc, queue, idx, youtube = None, None, [], {}, None
    rec, ui = Rec(), FakeUI()
    clock = {"t": dt.datetime(2026, 11, 6, 23, 30).timestamp()}
    idle = {"s": 3600.0}
    cmds, awake = [], []
    n = Night(s, rec, ui, idle=lambda: idle["s"], clock=lambda: clock["t"], runner=cmds.append, awake=awake.append)
    assert not n.upload_allowed()                     # 23:30: not night yet
    clock["t"] = dt.datetime(2026, 11, 7, 2, 0).timestamp()
    idle["s"] = 5 * 60
    assert not n.upload_allowed()                     # someone used the PC 5 min ago
    idle["s"] = 30 * 60
    assert n.upload_allowed()
    s.night_shutdown = True
    n.tick(apex=False)
    assert cmds == []                                 # nothing uploaded tonight: the PC isn't turned off
    n.next_check = 1e12                               # (the once-a-minute check is tested below)
    n.uploading(True); assert awake == [True]         # kept awake during the upload
    rec.scan_proc = object()
    n.uploading(False); n.tick(apex=False)
    assert awake == [True, False] and cmds == []      # a scan still runs
    rec.scan_proc = None
    n.tick(apex=True)
    assert cmds == []                                 # Apex open
    n.tick(apex=False)
    assert cmds and cmds[0][:2] == ["shutdown", "/s"] and ui.notes[-1][3] == "cancelshutdown"
    idle["s"] = 2                                     # the player moves the mouse
    n.tick(apex=False)
    assert cmds[-1] == ["shutdown", "/a"] and n.shutdown_at is None
    idle["s"] = 3600
    n.tick(apex=False)
    assert len(cmds) == 2                             # not again that night
    s.yt_when = "after_block"
    assert n.upload_allowed()
    # a block waiting for the night keeps the PC awake in the evening, and lets it sleep once sent

    class YT:
        blocks = [["a"]]
        thread = None

        def ready_blocks(self):
            return self.blocks
    rec.youtube = YT()
    s.yt_when, s.night_shutdown = "night", False
    awake.clear(); n.awake_on = False; n.next_check = 0
    n.tick(apex=False)
    assert awake == [True]
    rec.youtube.blocks = []
    n.next_check = 0; n.tick(apex=False)
    assert awake == [True, False]


def test_encoder_candidates_skip_av1_on_older_cards():
    """AV1 is only tried on cards that can encode it, so OBS never shows "couldn't start recording" for it."""
    from pcs_recorder.obs import encoder_candidates, has_av1_encoder
    assert not has_av1_encoder("nvidia geforce rtx 3070") and has_av1_encoder("nvidia geforce rtx 4070 super")
    assert has_av1_encoder("amd radeon rx 9070 xt") and not has_av1_encoder("amd radeon rx 6700 xt")
    assert has_av1_encoder("intel(r) arc(tm) a770") and has_av1_encoder("nvidia geforce rtx 5080")
    c = encoder_candidates("nvidia", "nvidia geforce rtx 3060")
    assert c[0] == "obs_nvenc_hevc_tex" and not any("av1" in e for e in c)
    assert encoder_candidates("amd", "amd radeon rx 7800 xt")[0] == "av1_texture_amf"
    assert not any("qsv" in e or "amf" in e for e in c)                  # no other vendor's encoder: OBS would complain
    both = encoder_candidates("nvidia", "intel(r) uhd graphics 770\nnvidia geforce rtx 4060")
    assert both[0] == "obs_nvenc_av1_tex" and "obs_qsv11_v2" in both and not any("amf" in e for e in both)


def test_no_game_recordings():
    """A recording the scan is sure has no game (no game, no kill-feed line) is flagged, deleted after
    nogame_keep_h and first when space is needed; a recording with a single feed line is kept."""
    import json
    from pcs_recorder.core import no_game
    folder = TMP / f"nogame-{_uniq()}"
    folder.mkdir()
    now = time.time()

    def rec(name, games, feed, age_h, size=UNIT):
        v = folder / f"{name}.mp4"
        v.write_bytes(b"\0" * size)
        os.utime(v, (now - age_h * 3600, now - age_h * 3600))
        (v.with_suffix(".scan")).mkdir()
        (v.with_suffix(".scan") / f"{name}.scan.json").write_text(json.dumps({"games": games, "perf": {"feedLines": feed, "layoutVotes": {"16:9": 500}}}))
        e = retention.Entry(path=str(v), started=now - age_h * 3600 - 60, status="uploaded")
        e.nogame = no_game(e)
        return e
    idx = {"menus": rec("menus", [], 0, 30), "lobby": rec("lobby", [], 0, 2), "range": rec("range", [], 3, 30),
           "game": rec("game", [{"map": "WE"}], 40, 30)}
    assert [k for k, e in idx.items() if e.nogame] == ["menus", "lobby"]
    removed = retention.enforce(idx, keep_days=7, max_gb=100, nogame_keep_h=24, now=now)
    assert [r[0] for r in removed] == ["menus.mp4"] and set(idx) == {"lobby", "range", "game"}
    # space needed: the no-game recording goes first even though it's the newest
    removed = retention.enforce(idx, keep_days=7, max_gb=2.5 * UNIT / 1024 ** 3, nogame_keep_h=24, now=now)
    assert [r[0] for r in removed] == ["lobby.mp4"], removed
    # 0 h: right away
    idx["x"] = rec("x", [], 0, 0)
    assert [r[0] for r in retention.enforce(idx, 7, 100, nogame_keep_h=0, now=now + 1)] == ["x.mp4"]
    # a scan that can't be read is never treated as "no game"
    assert no_game(retention.Entry(path=str(folder / "missing.mp4"), started=now)) is False


def test_hybrid_mp4_recording():
    """OBS 30.2+ records straight into an .mp4 (hybrid MP4): no remux after the session, the file is used once OBS
    has finished writing it (size holding still). Older OBS keeps .mkv + remux. Both in OBS's config and when the
    running OBS is prepared."""
    import threading
    from pcs_recorder import obs as obsmod
    assert obsmod.rec_format((33, 0, 1)) == obsmod.rec_format((30, 2, 0)) == "hybrid_mp4"
    assert obsmod.rec_format((30, 1, 2)) == obsmod.rec_format((29, 1, 3)) == obsmod.rec_format(()) == "mkv"
    real = obsmod.exe_version
    try:
        for ver, fmt in (((33, 0, 1), "hybrid_mp4"), ((30, 0, 0), "mkv")):
            obsmod.exe_version = lambda path=None, v=ver: v
            obsmod.write_config(settings.Settings(folder=str(TMP / "hy")), "av1_texture_amf", 2560, 1440)
            ini = (obsmod.CONFIG / "basic" / "profiles" / "PCS" / "basic.ini").read_text()
            assert f"RecFormat2={fmt}\n" in ini and "AutoRemux=true" in ini, ini
    finally:
        obsmod.exe_version = real
    folder = TMP / f"hybrid-{_uniq()}"
    folder.mkdir()
    mp4 = folder / "Apex Legends_x.mp4"
    mp4.write_bytes(b"\0" * UNIT)
    r = Recorder(settings.load(), FakeOBS(folder), FakeHub(), FakeUI(), fake_scan, is_apex_running=lambda: False)

    def finish():                                           # OBS still writing the index for a moment
        time.sleep(0.1)
        with open(mp4, "ab") as f:
            f.write(b"\1" * UNIT)
    t = threading.Thread(target=finish)
    t.start()
    t0 = time.time()
    assert r._final_file(str(mp4), wait_s=5, poll=0.3) == str(mp4)
    t.join()
    assert mp4.stat().st_size == 2 * UNIT and time.time() - t0 < 2      # waited for the end, not for the limit
    assert not (folder / "Apex Legends_x.mkv").exists()


def test_half_written_mp4_is_never_scanned():
    """OBS copies the .mkv into an .mp4 after the session; a half-written .mp4 that stops growing for a moment
    must not be taken (a 2-hour session was once scanned as 'no game' that way). The .mkv is used instead."""
    import json
    folder = TMP / f"final-{_uniq()}"
    folder.mkdir()
    mkv, mp4 = folder / "Apex Legends_x.mkv", folder / "Apex Legends_x.mp4"
    mkv.write_bytes(b"\0" * 10 * UNIT)
    mp4.write_bytes(b"\0" * 4 * UNIT)                      # stuck at 40 %
    s = settings.load()
    r = Recorder(s, FakeOBS(folder), FakeHub(), FakeUI(), fake_scan, is_apex_running=lambda: False)
    assert r._final_file(str(mkv), wait_s=0.5, poll=0.1) == str(mkv) and mkv.exists()
    mp4.write_bytes(b"\0" * 10 * UNIT)                     # complete now
    assert r._final_file(str(mkv), wait_s=2, poll=0.1) == str(mp4) and not mkv.exists()
    # a scan that never looked at a frame is a failed scan, not "no game"
    from pcs_recorder.core import no_game, read_nothing
    e = retention.Entry(path=str(mp4), started=time.time(), status="scanned")
    sc = mp4.with_suffix(".scan")
    sc.mkdir()
    (sc / "Apex Legends_x.scan.json").write_text(json.dumps({"games": [], "perf": {"feedLines": 0, "layoutVotes": {"4:3": 0, "16:9": 0}}}))
    assert read_nothing(e) and not no_game(e)
    (sc / "Apex Legends_x.scan.json").write_text(json.dumps({"games": [], "perf": {"feedLines": 0, "layoutVotes": {"16:9": 900}}}))
    assert not read_nothing(e) and no_game(e)
    # scan again: queued, flags cleared
    key = "rec-x"
    r.idx[key] = e
    e.nogame = True
    assert r.rescan(key) and e.status == "waiting" and not e.nogame and r.queue[-1] == key
    assert not r.rescan(key)                               # already queued


def test_encoder_test_restarts_obs_per_candidate():
    """OBS only reads the encoder at start-up: each candidate is tried in a freshly started OBS."""
    from pcs_recorder import obs as obsmod
    calls = []

    class Fake:
        def __init__(self, s):
            self.s = s

        def connect(self):
            calls.append("connect")

        def prepare(self, w, h, enc):
            self.enc = enc

        @property
        def c(self):
            me = self

            class C:
                def start_record(self):
                    calls.append(("start", current["enc"]))
            return C()

        def recording(self):
            return current["enc"] == "obs_nvenc_h264_tex"

        def stop(self):
            return None
    current = {}
    saved = (obsmod.OBS, obsmod.close, obsmod.write_config, obsmod.launch, obsmod.gpu_names, obsmod.time.sleep)
    obsmod.OBS = Fake
    obsmod.close = lambda: calls.append("close")
    obsmod.write_config = lambda s, enc, w, h: (calls.append(("config", enc)), current.update(enc=enc))
    obsmod.launch = lambda: calls.append("launch")
    obsmod.gpu_names = lambda: "nvidia geforce rtx 3060"
    obsmod.time.sleep = lambda x: None
    try:
        enc = obsmod.pick_encoder(settings.Settings(), 1920, 1080, progress=lambda m: None)
    finally:
        obsmod.OBS, obsmod.close, obsmod.write_config, obsmod.launch, obsmod.gpu_names, obsmod.time.sleep = saved
    assert enc == "obs_nvenc_h264_tex"
    configs = [c[1] for c in calls if isinstance(c, tuple) and c[0] == "config"]
    starts = [c[1] for c in calls if isinstance(c, tuple) and c[0] == "start"]
    assert configs == starts == ["obs_nvenc_hevc_tex", "jim_hevc_nvenc", "obs_nvenc_h264_tex"], calls
    assert calls.count("close") == 3 and calls.count("launch") == 3
    s = obsmod.encoder_settings("obs_nvenc_hevc_tex", 12)
    assert s["preset2"] == "p5" and "preset" not in s and s["bitrate"] == 12000 and s["keyint_sec"] == 1


def test_hevc_needs_the_video_extensions():
    """Coach, 17 Dec 2026: HEVC only when this PC can play it (Microsoft's HEVC Video Extensions; the review player
    plays through Windows' decoder). Faked three ways (yes / no / couldn't tell): only a clear no, asked twice, skips
    HEVC or switches a chosen HEVC encoder to the same card's H.264 before OBS starts (saved, one Activity line, a
    hand-set bitrate scaled); a doubt changes nothing; the recording check says why only when that happened."""
    from pcs_recorder import obs as obsmod
    from pcs_recorder import precheck as pc
    saved_probe = obsmod.HEVC_PROBE
    kept = settings.SETTINGS_FILE.read_bytes() if settings.SETTINGS_FILE.exists() else None
    real = obsmod._hevc_check_now
    try:
        # the real check, same enumerate + load path: H.264 decodes on every Windows runner; HEVC answers any of three
        assert obsmod._mf_decoder(obsmod.SUBTYPE_H264) is True
        assert obsmod._mf_decoder(obsmod.SUBTYPE_HEVC) in (True, False, None)
        assert real() in (True, False, None) and obsmod._hevc_package() in (True, False, None)
        # cache: a clear answer is kept for a while, "couldn't tell" never
        obsmod.HEVC_PROBE = None
        asked, answer = [], {"v": False}
        obsmod._hevc_check_now = lambda: (asked.append(1), answer["v"])[1]
        obsmod._hevc_cache.clear()
        clock = {"t": 1000.0}
        tick = lambda: clock["t"]  # noqa: E731
        assert obsmod.hevc_state(clock=tick) is False
        assert obsmod.hevc_state(clock=tick) is False and len(asked) == 1        # cached
        clock["t"] += obsmod.HEVC_RECHECK_S + 1
        obsmod.hevc_state(clock=tick)
        obsmod.hevc_state(force=True, clock=tick)
        assert len(asked) == 3                                  # asked again after a while, and when forced
        answer["v"] = None
        assert obsmod.hevc_state(force=True, clock=tick) is None
        assert obsmod._hevc_cache[0][1] is False                # the doubt was not cached
        obsmod._hevc_cache.clear()
        assert obsmod.hevc_playable(clock=tick) and not obsmod._hevc_cache    # a doubt plays it safe: no change
        obsmod._hevc_check_now = lambda: 1 / 0
        assert obsmod.hevc_state(force=True, clock=tick) is None   # an error = couldn't tell
        obsmod._hevc_check_now = real
        obsmod._hevc_cache.clear()

        for state in (True, False, None):
            obsmod.HEVC_PROBE = lambda v=state: v
            for vendor, card in (("nvidia", "nvidia geforce rtx 3060"), ("amd", "amd radeon rx 6700 xt"),
                                 ("intel", "intel arc a380")):
                c = obsmod.encoder_candidates(vendor, card)
                hevc = [e for e in c if obsmod.is_hevc(e)]
                assert bool(hevc) == (state is not False), (vendor, state, c)
                assert any("h264" in e or e in ("jim_nvenc", "obs_qsv11_v2") for e in c)     # H.264 always there
            card = "nvidia geforce rtx 3060"
            hv = pc.encoder_item(_check_settings(encoder="obs_nvenc_hevc_tex"), card)
            plain = pc.encoder_item(_check_settings(encoder="obs_nvenc_h264_tex"), card)           # H.264 by itself
            why = pc.encoder_item(_check_settings(encoder="obs_nvenc_h264_tex", hevc_unplayable=True), card)
            assert plain["state"] == "ok" and plain["text"] == "H.264 on your NVIDIA card (tested)", plain
            if state is False:
                assert hv["state"] == "warn" and hv["text"] == obsmod.HEVC_NOTE and "Store" not in hv["fix"], hv
                assert why["state"] == "ok" and why["text"] == obsmod.HEVC_NOTE, why
            else:
                assert hv["state"] == "ok" and hv["text"] == "HEVC on your NVIDIA card (tested)", hv
                if state is True:                               # extensions installed since: back to "(tested)"
                    assert why["text"] == "H.264 on your NVIDIA card (tested)", why
            av1 = pc.encoder_item(_check_settings(encoder="av1_texture_amf"), "amd radeon rx 9070 xt")
            assert av1["text"] == "AV1 on your AMD card (tested)"                  # AV1 never concerned

        # the encoder test: without the extensions never a HEVC try, H.264 first, and it says why
        calls, current = [], {}

        class Fake:
            def __init__(self, s):
                pass

            def connect(self):
                pass

            def prepare(self, w, h, enc):
                pass

            @property
            def c(self):
                class C:
                    def start_record(self):
                        calls.append(current["enc"])
                return C()

            def recording(self):
                return True

            def stop(self):
                return None
        saved = (obsmod.OBS, obsmod.close, obsmod.write_config, obsmod.launch, obsmod.gpu_names, obsmod.time.sleep)
        obsmod.OBS, obsmod.close, obsmod.launch = Fake, (lambda: None), (lambda: None)
        obsmod.write_config = lambda s, enc, w, h: current.update(enc=enc)
        obsmod.gpu_names = lambda: "nvidia geforce rtx 3060"
        obsmod.time.sleep = lambda x: None
        try:
            obsmod.HEVC_PROBE = lambda: False
            st = settings.Settings()
            enc = obsmod.pick_encoder(st, 1920, 1080, progress=lambda m: None)
            assert enc == "obs_nvenc_h264_tex" and calls == ["obs_nvenc_h264_tex"] and st.hevc_unplayable, calls
            for state in (True, None):                          # can play / couldn't tell: HEVC as before
                obsmod.HEVC_PROBE = lambda v=state: v
                calls.clear()
                enc = obsmod.pick_encoder(st, 1920, 1080, progress=lambda m: None)
                assert enc == "obs_nvenc_hevc_tex" and not st.hevc_unplayable, (state, calls)
        finally:
            obsmod.OBS, obsmod.close, obsmod.write_config, obsmod.launch, obsmod.gpu_names, obsmod.time.sleep = saved

        # HEVC already chosen (an older version's test)
        for old, new in (("obs_nvenc_hevc_tex", "obs_nvenc_h264_tex"), ("jim_hevc_nvenc", "jim_nvenc"),
                         ("h265_texture_amf", "h264_texture_amf"), ("obs_qsv11_hevc", "obs_qsv11_v2")):
            assert obsmod.hevc_fallback(old) == new
        # couldn't tell, or a "no" the second (forced) look doesn't confirm: nothing changes
        seq = []
        for answers in ([None], [False, None], [False, True]):
            it = iter(answers)
            obsmod.HEVC_PROBE = lambda: next(it)
            s0 = _check_settings(encoder="obs_nvenc_hevc_tex")
            assert obsmod.hevc_switch(s0) == "" and s0.encoder == "obs_nvenc_hevc_tex" and not s0.hevc_unplayable
        # a clear no twice: switched, saved, told once in Activity; hand-set bitrate scaled for H.264
        obsmod.HEVC_PROBE = lambda: (seq.append(1), False)[1]
        lines = []

        class UI(FakeUI):
            def activity(self, text):
                lines.append(text)
        s = _check_settings(encoder="h265_texture_amf")
        s.bitrate_auto, s.bitrate_mbps = False, 20
        r = Recorder(s, FakeOBS(s.folder_path), FakeHub(), UI(), fake_scan, is_apex_running=lambda: False)
        obsmod._hevc_switched.clear()
        r._hevc_check()
        assert len(seq) == 2                                                   # asked, then asked afresh
        assert s.encoder == "h264_texture_amf" and lines == [obsmod.HEVC_NOTE + "."], (s.encoder, lines)
        assert s.hevc_unplayable and s.bitrate_mbps == round(20 * obsmod.H264_PER_HEVC) == 28
        on_disk = settings.load()
        assert on_disk.encoder == "h264_texture_amf" and on_disk.hevc_unplayable and on_disk.bitrate_mbps == 28
        r._hevc_check()
        assert len(lines) == 1                                                 # told once
        auto = _check_settings(encoder="obs_nvenc_hevc_tex")                   # the encoder's default bitrate: kept
        before = auto.bitrate_mbps
        assert obsmod.hevc_switch(auto) == "obs_nvenc_hevc_tex" and auto.bitrate_mbps == before
        r._hevc_check()                                                        # a switch made at another OBS start
        assert len(lines) == 2
        # the check failing never stops a recording from starting
        obsmod.HEVC_PROBE = lambda: 1 / 0
        s.encoder = "obs_qsv11_hevc"
        r._hevc_check()
        assert s.encoder == "obs_qsv11_hevc" and len(lines) == 2
        assert obsmod.HEVC_NOTE == ("HEVC not available on this PC (needs Microsoft's HEVC Video Extensions): "
                                    "recording in H.264")
    finally:
        obsmod.HEVC_PROBE, obsmod._hevc_check_now = saved_probe, real
        obsmod._hevc_switched.clear()
        obsmod._hevc_cache.clear()
        if kept is None:
            settings.SETTINGS_FILE.unlink(missing_ok=True)
        else:
            settings.SETTINGS_FILE.write_bytes(kept)


def test_hevc_switch_runs_before_obs_starts():
    """ObsAdapter.ensure_ready: the HEVC switch comes before the restart signature and the config OBS reads, so OBS
    starts with H.264 on a PC that can't play HEVC (and a failing check never keeps OBS from starting)."""
    from pcs_recorder import obs as obsmod
    from pcs_recorder import runtime
    order, written = [], []

    class FakeObsConn:
        def __init__(self, st):
            pass

        def connect(self, wait_s=40):
            pass

        def prepare(self, w, h, enc=None):
            pass
    saved = (obsmod.OBS, obsmod.installed, obsmod.is_running, obsmod.launch, obsmod.close, obsmod.renew_password,
             obsmod.write_config, obsmod.config_signature, obsmod.hevc_switch, obsmod.HEVC_PROBE, runtime.screen_size)
    real_sig, real_switch = obsmod.config_signature, obsmod.hevc_switch
    kept = settings.SETTINGS_FILE.read_bytes() if settings.SETTINGS_FILE.exists() else None
    try:
        obsmod.OBS, obsmod.installed, obsmod.is_running = FakeObsConn, (lambda: True), (lambda: False)
        obsmod.launch, obsmod.close, obsmod.renew_password = (lambda: None), (lambda: None), (lambda s: False)
        obsmod.write_config = lambda s, enc, w, h: written.append(enc)
        obsmod.config_signature = lambda s: (order.append(("sig", s.encoder)), real_sig(s))[1]
        obsmod.hevc_switch = lambda s: (order.append("switch"), real_switch(s))[1]
        runtime.screen_size = lambda: (2560, 1440)
        obsmod.HEVC_PROBE = lambda: False
        s = _check_settings(encoder="obs_nvenc_hevc_tex")
        a = runtime.ObsAdapter(s)
        a.ensure_ready()
        assert order[0] == "switch" and order[1] == ("sig", "obs_nvenc_h264_tex"), order
        assert written == ["obs_nvenc_h264_tex"] and a.sig.startswith("obs_nvenc_h264_tex|"), (written, a.sig)
        # the check failing: OBS starts anyway, with what was chosen
        obsmod.HEVC_PROBE = lambda: 1 / 0
        s2 = _check_settings(encoder="jim_hevc_nvenc")
        b = runtime.ObsAdapter(s2)
        b.ensure_ready()
        assert written[-1] == "jim_hevc_nvenc" and b.ready
    finally:
        (obsmod.OBS, obsmod.installed, obsmod.is_running, obsmod.launch, obsmod.close, obsmod.renew_password,
         obsmod.write_config, obsmod.config_signature, obsmod.hevc_switch, obsmod.HEVC_PROBE, runtime.screen_size) = saved
        obsmod._hevc_switched.clear()
        if kept is None:
            settings.SETTINGS_FILE.unlink(missing_ok=True)
        else:
            settings.SETTINGS_FILE.write_bytes(kept)


def test_encoder_test_deletes_only_its_own_file():
    """The encoder test removes its 3-second recording (and the mp4 OBS remuxed an mkv to), never a neighbouring
    file whose name only starts the same (a player's edit, another recording of that minute)."""
    from pcs_recorder import obs as obsmod
    folder = TMP / "enctest-clean"
    folder.mkdir(parents=True, exist_ok=True)
    stem = "Apex Legends_2026.12.05-20.15"
    test_file = folder / f"{stem}.mkv"
    remuxed = folder / f"{stem}.mp4"
    keep = [folder / f"{stem} edit.mp4", folder / f"{stem} (2).mp4", folder / f"{stem}_clip.mkv",
            folder / f"{stem}.mp4.txt", folder / f"{stem}.events.json", folder / "other.mp4"]
    for f in [test_file, remuxed, *keep]:
        f.write_bytes(b"x")

    class Fake:
        def __init__(self, s):
            pass

        def connect(self):
            pass

        def prepare(self, w, h, enc):
            pass

        @property
        def c(self):
            class C:
                def start_record(self):
                    pass
            return C()

        def recording(self):
            return True

        def stop(self):
            return str(test_file)
    saved = (obsmod.OBS, obsmod.close, obsmod.write_config, obsmod.launch, obsmod.gpu_names, obsmod.time.sleep)
    obsmod.OBS = Fake
    obsmod.close = lambda: None
    obsmod.write_config = lambda s, enc, w, h: None
    obsmod.launch = lambda: None
    obsmod.gpu_names = lambda: "nvidia geforce rtx 3060"
    obsmod.time.sleep = lambda x: None
    try:
        obsmod.pick_encoder(settings.Settings(), 1920, 1080, progress=lambda m: None)
    finally:
        obsmod.OBS, obsmod.close, obsmod.write_config, obsmod.launch, obsmod.gpu_names, obsmod.time.sleep = saved
    assert not test_file.exists() and not remuxed.exists()
    assert all(f.exists() for f in keep), [f.name for f in keep if not f.exists()]
    # an mp4 test file (hybrid MP4): only that file goes, not an mkv of the same name
    other_mkv = folder / "Apex Legends_2026.12.05-20.16.mkv"
    mp4 = folder / "Apex Legends_2026.12.05-20.16.mp4"
    other_mkv.write_bytes(b"x")
    mp4.write_bytes(b"x")
    obsmod.remove_test_recording(str(mp4))
    assert not mp4.exists() and other_mkv.exists()
    obsmod.remove_test_recording(None)
    obsmod.remove_test_recording("")
    assert all(f.exists() for f in keep)
    assert obsmod.encoder_settings("av1_texture_amf", 12)["preset"] == "quality"


def test_skip_and_offline_hub():
    r, apex, hub, ui = run_session(scan_answer=False)
    assert r.scan_proc is None and list(r.idx.values())[0].status == "skipped"
    r2, apex2, hub2, ui2 = run_session(hub_down=True)
    for _ in range(8):
        r2.tick(); time.sleep(0.5)
    assert list(r2.idx.values())[0].status == "scanned" and not hub2.uploads   # kept for retry
    fails = [n for n in ui2.notes if n[0] == "Results not sent yet"]
    assert len(fails) == 1 and fails[0][2] is True, ui2.notes                # said once, stays on screen
    assert fails[0][3] is None and "didn't answer" in fails[0][1]
    hub2.down = False; r2.next_upload = 0; r2.tick(); r2.wait_uploads()
    assert list(r2.idx.values())[0].status == "uploaded"


def test_pause_never_stacks():
    """Ticks while Apex runs stop the scan once (no second stop, no new scan started mid-game); when Apex closes
    the scan starts again once and finishes."""
    import psutil
    from pcs_recorder import core as rcore
    retention.INDEX_FILE.unlink(missing_ok=True)
    s = settings.load(); s.folder = str(TMP / "stack"); s.enabled = True
    apex = {"on": False}
    hub, ui = FakeHub(), FakeUI(True)
    starts = []
    r = Recorder(s, FakeOBS(s.folder_path), hub, ui, lambda v, o: (starts.append(v), fake_scan(v, o))[1],
                 is_apex_running=lambda: apex["on"])
    r._final_file = lambda p, wait_s=0: p
    apex["on"] = True; r.tick(); apex["on"] = False; r.tick()          # one session, scan starts
    time.sleep(0.8)
    stops = []
    real = rcore.stop_tree
    rcore.stop_tree = lambda p, **k: (stops.append(p.pid), real(p, **k))[1]
    try:
        apex["on"] = True
        for _ in range(5):
            r.tick()                                                     # five checks while Apex runs
        assert len(stops) == 1 and r.scan_proc is None and r.paused and len(starts) == 1, (stops, starts)
        assert not psutil.pid_exists(stops[0]) or psutil.Process(stops[0]).status() == psutil.STATUS_ZOMBIE
        apex["on"] = False; r.tick()
        assert not r.paused and r.scan_proc is not None and len(starts) == 2, starts
    finally:
        rcore.stop_tree = real
    for _ in range(60):
        r.tick(); time.sleep(0.5)
        if hub.uploads:
            break
    assert hub.uploads, "scan never finished after resume"


def test_upload_part_never_delays_a_recording():
    """A big file going to the hub in parts on a slow line: Apex starting starts the recording in the same tick
    (the upload runs in its own thread), the part in flight stops at once, and once Apex closes the upload goes on
    from what the hub already has, until the hub has the whole file."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlsplit, parse_qs
    from pcs_recorder import hub as hubmod
    from pcs_recorder.runtime import Sender
    key = "pcs_" + "A" * 43
    hubmod.set_key(key)
    hubmod.reset()
    old = (hubmod.PART_FILE, hubmod.PART_MAX)
    hubmod.PART_FILE, hubmod.PART_MAX = 1024 * 1024, 16 * 1024 * 1024
    PART = 16 * 1024 * 1024
    st = {"data": b"", "size": 0, "reading": threading.Event(), "offsets": [], "cut": 0, "active": 0}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            raw = __import__("json").dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _view(self):
            return {"id": "up-" + "0" * 32, "received": len(st["data"]), "size": st["size"],
                    "part_max": PART, "complete": len(st["data"]) == st["size"]}

        def _go(self):
            u = urlsplit(self.path)
            n = int(self.headers.get("Content-Length") or 0)
            if self.command == "PUT":                 # a slow line: 128 KB every 20 ms; a part kept when whole
                off = int(parse_qs(u.query)["offset"][0])
                st["offsets"].append(off)
                if off != len(st["data"]):
                    self.rfile.read(n)
                    return self._send(409, dict(self._view(), error="offset_mismatch"))
                got, left = b"", n
                st["active"] += 1
                while left:
                    if len(st["data"]) >= PART and len(got) >= 1024 * 1024:
                        st["reading"].set()               # the second part is on its way
                    try:
                        chunk = self.rfile.read(min(131072, left))
                    except OSError:
                        chunk = b""
                    if not chunk:
                        st["cut"] += 1
                        st["active"] -= 1
                        return                        # the app stopped the part: nothing of it kept
                    got += chunk
                    left -= len(chunk)
                    time.sleep(0.02)
                st["data"] += got
                st["active"] -= 1
                try:
                    return self._send(200, self._view())
                except OSError:
                    return
            body = self.rfile.read(n) if n else b""
            if u.path == "/api/uploads" and self.command == "POST":
                st["size"] = __import__("json").loads(body)["size"]
                return self._send(200, self._view())
            if u.path.startswith("/api/uploads/") and u.path.endswith("/finish"):
                return self._send(200, {"scan_ids": [5], "imports": []})
            if u.path.startswith("/api/uploads/"):
                return self._send(200, self._view())
            if u.path == "/api/scans":
                return self._send(200, {"scan_ids": [4], "imports": [{"status": "imported", "games": 2}]})
            return self._send(200, {"ok": True})

        do_GET = do_POST = do_PUT = _go

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        retention.INDEX_FILE.unlink(missing_ok=True)
        s = settings.load()
        s.folder, s.enabled = str(TMP / f"vids-{_uniq()}"), True
        s.comms_consent = s.send_mic = True                      # the mic track goes only with the yes at send time
        s.hub_url = f"http://127.0.0.1:{srv.server_address[1]}"
        v = make_file(s.folder_path, "Apex Legends_slow.mp4", UNIT)
        out = v.with_suffix(".scan")
        out.mkdir()
        (out / (v.stem + ".scan.json")).write_text('{"games": [{"map": "SP"}]}')
        (out / (v.stem + ".feed.json")).write_text("{}")
        mic = out / (v.stem + ".mic.m4a")
        mic.write_bytes(os.urandom(36 * 1024 * 1024))           # 16 + 16 + 4 MB parts, ~2.5 s per 16 MB here
        apex = {"on": False}
        obs, ui = FakeOBS(s.folder_path), FakeUI()
        sender = Sender(s, stop=lambda: apex["on"])
        r = Recorder(s, obs, sender, ui, fake_scan, is_apex_running=lambda: apex["on"])
        r.idx = {"k": retention.Entry(path=str(v), started=time.time() - 3600, status="scanned")}
        r.tick()                                                 # the upload starts in its own thread
        assert st["reading"].wait(10), "the part never started"
        apex["on"] = True
        t0 = time.monotonic()
        r.tick()                                                 # Apex starts while the part is on its way
        took = time.monotonic() - t0
        assert obs.rec and r.current is not None, "recording not started"
        assert took < 1.0, f"the tick waited {took:.1f} s for the upload"
        r.wait_uploads(1.0 - took)                               # the part in flight needs ~2 s more
        assert not r.upload_thread.is_alive(), "the part in flight did not stop"
        for _ in range(200):                                     # the hub reads what was already on the line
            if not st["active"]:
                break
            time.sleep(0.05)
        had = len(st["data"])
        assert 0 < had < mic.stat().st_size and r.idx["k"].status == "scanned", (had, st)
        apex["on"] = False
        r._final_file = lambda p, wait_s=0: p
        r.ui.answer = False                                      # no scan of the new recording in this test
        r.tick()                                                 # game over: recording stops
        r.next_upload = 0
        for _ in range(40):
            r.tick()
            r.wait_uploads(30)
            if r.idx["k"].status == "uploaded":
                break
        assert r.idx["k"].status == "uploaded", r.idx["k"].note
        assert st["data"] == mic.read_bytes(), "the hub's copy differs"
        assert st["offsets"].count(0) == 1, st["offsets"]                    # part 1 never sent again
    finally:
        hubmod.PART_FILE, hubmod.PART_MAX = old
        hubmod.set_key(None)
        hubmod.reset()
        srv.shutdown()
        srv.server_close()


def test_mkv_duplicate_removed():
    from pcs_recorder.core import drop_original
    d = TMP / "remux"; d.mkdir()
    mkv = make_file(d, "Apex Legends_x.mkv", 10 * UNIT)
    part = make_file(d, "Apex Legends_x.mp4", 4 * UNIT)            # remux still running: keep the original
    assert not drop_original(part) and mkv.exists()
    make_file(d, "Apex Legends_x.mp4", 10 * UNIT + 1000)           # remux done: the .mkv is a duplicate
    assert drop_original(d / "Apex Legends_x.mp4") and not mkv.exists()


def test_settings_limits():
    s = settings.Settings(keep_days=0, max_gb=5, capture="weird").clamp()
    assert (s.keep_days, s.max_gb, s.capture) == (1, settings.MIN_MAX_GB, "window")


def test_settings_file_with_null_numbers_repaired():
    """Review 20 Nov 2026 (L2): an empty number box once saved null in recorder.json (and the 3 highlight rules of #97
    the same). Loading such a file gives the defaults and writes them back; other numbers and settings stay."""
    import json
    nums = ("keep_days", "max_gb", "bitrate_mbps", "scan_delay_s", "yt_gap_min", "night_from", "night_to",
            "night_idle_min", "yt_wait_eec_h", "nogame_keep_h", "min_record_min", "hl_chain_s", "hl_multi_min",
            "hl_double_s")
    d = settings.Settings()
    saved_file = settings.SETTINGS_FILE
    try:
        settings.SETTINGS_FILE = TMP / "nulls" / "recorder.json"
        settings.SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        for bad in (None, "", "x", True):
            raw = {k: bad for k in nums}
            raw.update(player="Tester", yt_team="ABC", obs_port=None)
            settings.SETTINGS_FILE.write_text(json.dumps(raw), encoding="utf-8")
            s = settings.load()
            for k in nums + ("obs_port",):
                want = d.bitrate_mbps if k == "bitrate_mbps" else getattr(d, k)
                assert getattr(s, k) == want, (bad, k, getattr(s, k))
            on_disk = json.loads(settings.SETTINGS_FILE.read_text(encoding="utf-8"))
            assert all(isinstance(on_disk[k], int) and not isinstance(on_disk[k], bool) for k in nums), on_disk
            assert on_disk["player"] == "Tester" and on_disk["yt_team"] == "ABC"
            assert settings.saved_highlight_rules() == d.highlight_rules()
            settings.save(s)                                 # later saves work
        settings.SETTINGS_FILE.write_text(json.dumps({"keep_days": 30, "hl_chain_s": None, "hl_multi_min": 4}),
                                          encoding="utf-8")
        assert settings.saved_highlight_rules() == f"{d.hl_chain_s},4,{d.hl_double_s}"   # one null: the others kept
        s = settings.load()
        assert (s.keep_days, s.hl_chain_s, s.hl_multi_min) == (30, d.hl_chain_s, 4)
    finally:
        settings.SETTINGS_FILE = saved_file


def test_quality_setting():
    import json
    from pcs_recorder import obs as obsmod
    assert settings.Settings(bitrate_mbps=4, bitrate_auto=False).clamp().bitrate_mbps == settings.MIN_MBPS == 8
    assert settings.Settings(bitrate_mbps=500, bitrate_auto=False).clamp().bitrate_mbps == settings.MAX_MBPS
    s = settings.Settings(folder=str(TMP / "q"))
    assert s.bitrate_mbps == 12 and 5 < s.gb_per_hour < 6
    obsmod.write_config(s, "av1_texture_amf", 2560, 1440)
    enc = json.loads((obsmod.CONFIG / "basic" / "profiles" / "PCS" / "recordEncoder.json").read_text())
    assert enc["rate_control"] == "CBR" and enc["bitrate"] == 10000 and enc["keyint_sec"] == 1, enc   # AV1: 10
    ini = (obsmod.CONFIG / "basic" / "profiles" / "PCS" / "basic.ini").read_text()
    assert "RecEncoder=av1_texture_amf" in ini and "FPSInt=60" in ini and "BaseCX=2560" in ini
    s.set_bitrate(16)
    assert obsmod.config_signature(s) != obsmod.config_signature(settings.Settings(folder=s.folder))


def test_bitrate_per_encoder():
    """Coach's decision (18 Nov 2026): AV1 records at 10 Mbit/s, HEVC and H.264 at 12. Players who never changed
    the bitrate get it (a saved 12, the old default, follows the encoder); a value set by hand is kept."""
    import json
    from pcs_recorder import obs as obsmod
    for enc in ("av1_texture_amf", "obs_nvenc_av1_tex", "jim_av1_nvenc", "obs_qsv11_av1"):
        assert settings.default_mbps(enc) == 10, enc
    for enc in ("h265_texture_amf", "h264_texture_amf", "obs_nvenc_hevc_tex", "jim_hevc_nvenc", "obs_nvenc_h264_tex",
                "jim_nvenc", "obs_qsv11_hevc", "obs_qsv11_v2", ""):
        assert settings.default_mbps(enc) == 12, enc
    prof = obsmod.CONFIG / "basic" / "profiles" / "PCS" / "recordEncoder.json"
    # a new player: the encoder test tries each candidate at its own bitrate, the setting follows the one picked
    s = settings.Settings(folder=str(TMP / "br"))
    for enc, mbps in (("av1_texture_amf", 10), ("h265_texture_amf", 12), ("obs_nvenc_h264_tex", 12)):
        obsmod.write_config(s, enc, 1920, 1080)
        assert json.loads(prof.read_text())["bitrate"] == mbps * 1000, enc
        s.encoder = enc
        assert s.clamp().bitrate_mbps == mbps and s.bitrate_auto, enc
        assert obsmod.config_signature(s).startswith(f"{enc}|{mbps}|")
    s.encoder = "av1_texture_amf"
    assert s.clamp().bitrate_mbps == 10 and 4 < s.gb_per_hour < 5
    # Settings page: the shown value comes back with every save (unchanged = still automatic)
    s.set_bitrate(10)
    assert s.bitrate_auto and s.bitrate_mbps == 10
    s.set_bitrate(14)                                       # the player's own value: kept on any encoder
    assert not s.bitrate_auto and s.clamp().bitrate_mbps == 14
    s.encoder = "h264_texture_amf"
    assert s.clamp().bitrate_mbps == 14 and s.mbps_for("av1_texture_amf") == 14
    s.encoder = "av1_texture_amf"
    s.set_bitrate(12)                                       # 12 on AV1 is a choice too
    assert not s.bitrate_auto and s.clamp().bitrate_mbps == 12
    s.set_bitrate(10)                                       # back to the recommendation: follows the encoder again
    assert s.bitrate_auto
    # existing recorder.json files (saved before this setting): only the old default moves
    saved_file = settings.SETTINGS_FILE
    try:
        settings.SETTINGS_FILE = TMP / "br" / "recorder.json"
        for enc, old, want, auto in (("av1_texture_amf", 12, 10, True), ("obs_nvenc_hevc_tex", 12, 12, True),
                                     ("h264_texture_amf", 12, 12, True), ("av1_texture_amf", 16, 16, False),
                                     ("av1_texture_amf", 8, 8, False), ("h264_texture_amf", 10, 10, False)):
            settings.SETTINGS_FILE.write_text(json.dumps({"encoder": enc, "bitrate_mbps": old}), encoding="utf-8")
            s = settings.load()
            assert (s.bitrate_mbps, s.bitrate_auto) == (want, auto), (enc, old, s.bitrate_mbps, s.bitrate_auto)
            on_disk = json.loads(settings.SETTINGS_FILE.read_text(encoding="utf-8"))
            assert on_disk["bitrate_mbps"] == want and on_disk["bitrate_auto"] is auto
            s2 = settings.load()                            # loaded again: unchanged (the migration runs once)
            assert (s2.bitrate_mbps, s2.bitrate_auto) == (want, auto)
        # an AV1 player who moved to 12 by hand after this version keeps 12
        settings.SETTINGS_FILE.write_text(json.dumps({"encoder": "av1_texture_amf", "bitrate_mbps": 12,
                                                      "bitrate_auto": False}), encoding="utf-8")
        assert settings.load().bitrate_mbps == 12
    finally:
        settings.SETTINGS_FILE = saved_file


def test_nvidia_constant_quality():
    """Coach's decision (16 Dec 2026, NVENC bitrate ladder): NVIDIA HEVC records in constant quality 32 capped at
    24 Mbit/s, H.264 at 29 with the same cap, while the bitrate is automatic. A bitrate picked by hand stays a fixed
    bitrate; AMD, Intel and AV1 are unchanged (CBR)."""
    import json
    from pcs_recorder import obs as obsmod
    prof = obsmod.CONFIG / "basic" / "profiles" / "PCS" / "recordEncoder.json"
    for enc, cq in (("obs_nvenc_hevc_tex", 32), ("jim_hevc_nvenc", 32), ("obs_nvenc_h264_tex", 29), ("jim_nvenc", 29)):
        s = settings.Settings(folder=str(TMP / "cq"), encoder=enc).clamp()
        assert s.bitrate_auto and s.cq_for(enc) == cq, enc
        obsmod.write_config(s, enc, 2560, 1440)
        e = json.loads(prof.read_text())
        assert e["rate_control"] == "CQVBR" and e["target_quality"] == cq and e["max_bitrate"] == 24000, (enc, e)
        assert e["bitrate"] == 12000 and e["keyint_sec"] == 1 and e["preset2"] == "p5" and e["bf"] == 0, (enc, e)
        assert obsmod.config_signature(s).endswith(f"|cq={cq}"), enc
    s = settings.Settings(folder=str(TMP / "cq"), encoder="obs_nvenc_hevc_tex").clamp()
    assert 7 < s.gb_per_hour < 8                            # ~17 Mbit/s average + one audio track (5.4 at CBR 12)
    s.encoder = "obs_nvenc_h264_tex"
    assert 9.5 < s.gb_per_hour < 10.5
    # the player's own bitrate: a fixed bitrate as before, no constant quality, signature without cq
    s.encoder = "obs_nvenc_hevc_tex"
    s.set_bitrate(16)
    assert not s.bitrate_auto and s.cq_for(s.encoder) is None and "cq=" not in obsmod.config_signature(s)
    obsmod.write_config(s, s.encoder, 2560, 1440)
    e = json.loads(prof.read_text())
    assert e["rate_control"] == "CBR" and e["bitrate"] == 16000 and "target_quality" not in e, e
    assert 7 < s.gb_per_hour < 7.5
    s.set_bitrate(12)                                       # back to the recommendation: constant quality again
    assert s.bitrate_auto and s.cq_for(s.encoder) == 32
    # untested here (coach: leave as they are): AV1 on any card, AMD, Intel
    for enc in ("obs_nvenc_av1_tex", "jim_av1_nvenc", "av1_texture_amf", "h265_texture_amf", "h264_texture_amf",
                "obs_qsv11_av1", "obs_qsv11_hevc", "obs_qsv11_v2", ""):
        s = settings.Settings(folder=str(TMP / "cq"), encoder=enc).clamp()
        assert s.cq_for(enc) is None and "cq=" not in obsmod.config_signature(s), enc
        if enc:
            e = obsmod.encoder_settings(enc, s.mbps_for(enc), s.cq_for(enc))
            assert e["rate_control"] == "CBR" and "target_quality" not in e, (enc, e)
    # a capped constant-quality request never reaches a non-NVIDIA encoder
    assert obsmod.encoder_settings("h265_texture_amf", 12, 32)["rate_control"] == "CBR"


def test_obs_password_renewed_once_while_obs_closed():
    """Versions up to 1.10.10 had the remote-control password written in app.log: it is replaced once by a new
    random one, only while our OBS is closed, written to OBS's config before OBS starts, saved in recorder.json,
    and the recorder connects with it."""
    import json
    from pcs_recorder import obs as obsmod
    from pcs_recorder import runtime
    s = settings.Settings(folder=str(TMP / "pw"))
    s.obs_password, s.obs_password_new = "old-logged-one", False
    running, events = [True], []

    class FakeOBS:
        def __init__(self, st):
            self.s = st

        def connect(self, wait_s=40):
            written = json.loads((obsmod.CONFIG / "plugin_config" / "obs-websocket" / "config.json").read_text())
            events.append(("connect", self.s.obs_password, written["server_password"]))

        def prepare(self, w, h, enc=None):
            pass
    saved = (obsmod.OBS, obsmod.installed, obsmod.is_running, obsmod.launch, obsmod.close, runtime.screen_size)
    obsmod.OBS, obsmod.installed = FakeOBS, lambda: True
    obsmod.is_running = lambda: running[0]
    obsmod.launch = lambda: (events.append("launch"), running.__setitem__(0, True))
    obsmod.close = lambda: (events.append("close"), running.__setitem__(0, False))
    runtime.screen_size = lambda: (1920, 1080)
    try:
        # OBS already running (it may be recording): not now
        assert obsmod.renew_password(s) is False and s.obs_password == "old-logged-one"
        a = runtime.ObsAdapter(s)
        a.ensure_ready()                     # left running by an older start: restarted, renewed while closed
        assert events[:2] == ["close", "launch"], events
        new = s.obs_password
        assert new != "old-logged-one" and len(new) >= 20 and s.obs_password_new
        assert events[2] == ("connect", new, new)                 # OBS got it, the recorder uses it
        on_disk = json.loads(settings.SETTINGS_FILE.read_text(encoding="utf-8"))
        assert on_disk["obs_password"] == new and on_disk["obs_password_new"] is True
        # next OBS start: same password (once only)
        running[0], a.ready = False, False
        a.ensure_ready()
        assert s.obs_password == new and events[-1] == ("connect", new, new)
        assert settings.load().obs_password == new
    finally:
        obsmod.OBS, obsmod.installed, obsmod.is_running, obsmod.launch, obsmod.close, runtime.screen_size = saved


def test_message_window_placement():
    """Runs where a screen exists (the Windows build machine); skipped elsewhere."""
    try:
        import tkinter as tk
        root = tk.Tk()
    except Exception:
        print("  (no display: message window test skipped)")
        return
    root.withdraw()
    from pcs_recorder.runtime import UI
    ui = UI(root)
    ui.actions["signin"] = ("Sign in with Google", lambda: None)
    for sticky, action in ((False, None), (True, "signin")):
        ui._toast("Results not sent yet", "Your Google sign-in has expired. They are kept and sent later.", sticky, action)
        w = ui.toast_win
        root.update()
        sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
        x, y, ww, wh = w.winfo_rootx(), w.winfo_rooty(), w.winfo_width(), w.winfo_height()
        assert ww >= 360 and wh >= 60, (ww, wh)                        # a real window, not an empty box
        assert x > sw / 2 and y > sh / 2, (x, y, sw, sh)                # bottom-right corner, not top-left
        assert x + ww <= sw and y + wh <= sh, (x, y, ww, wh, sw, sh)    # fully on screen
        def walk(x):
            for c in x.winfo_children():
                yield c
                yield from walk(c)
        texts = [c.cget("text") for c in walk(w) if isinstance(c, (tk.Label, tk.Button))]
        assert any("expired" in t for t in texts), texts
        assert (action is None) or any(t == "SIGN IN WITH GOOGLE" for t in texts), texts
    assert len([t for t in ui.toasts if t.winfo_exists()]) == 2          # stacked, not replaced
    a, b = [t for t in ui.toasts if t.winfo_exists()]
    root.update()
    assert a.winfo_rooty() + a.winfo_height() <= b.winfo_rooty(), "messages overlap"
    for i in range(4):
        ui._toast(f"Message {i}", "x", False)
    assert len([t for t in ui.toasts if t.winfo_exists()]) <= 3
    ui.TOAST_S = 0.3                                                   # disappears on its own
    ui._toast("Short", "bye", False)
    short = ui.toasts[-1]
    end = time.time() + 5
    while short.winfo_exists() and time.time() < end:
        root.update()
        time.sleep(0.02)
    assert not short.winfo_exists()
    root.destroy()


def test_idle_threads_sleep_longer():
    """Waiting in the tray all day: the hotkey thread looks for key presses 20 times a second only while hotkeys are
    registered (a recording), else once a second; the message pump runs 5 times a second only for a while after
    something was shown, else once a second."""
    from pcs_recorder.runtime import Hotkeys, UI
    assert Hotkeys.delay(True) == 0.05 and Hotkeys.delay(False) >= 1.0
    try:
        import tkinter as tk
        root = tk.Tk()
    except Exception:
        print("  (no display: message pump test skipped)")
        return
    root.withdraw()
    try:
        ui = UI(root)
        assert ui._pump_ms() == UI.PUMP_IDLE_MS                        # nothing happened yet
        done = []
        ui.on_main(lambda: done.append(1))
        end = time.time() + 3
        while not done and time.time() < end:
            root.update()
            time.sleep(0.02)
        assert done and ui._pump_ms() == UI.PUMP_BUSY_MS              # something shown: quick for a while
        ui.busy_until = time.time() - 1
        assert ui._pump_ms() == UI.PUMP_IDLE_MS
    finally:
        root.destroy()


def test_labels_and_youtube_queue():
    """Session labels (scrims / ranked / pubs / wildcard) decide what goes to YouTube; the queue page can upload
    now, skip, put back and set a title and privacy per block."""
    import json
    from pcs_recorder import labels, youtube
    youtube.STATE_FILE.unlink(missing_ok=True)
    labels.FILE.unlink(missing_ok=True)
    folder = TMP / f"ytq-{_uniq()}"
    folder.mkdir()
    base = time.time() - 6 * 3600
    idx = {}
    drop = {"spots": [{"poi": "x", "kind": "enemy"}]}
    for key, start, games in (("p", 0, [{"map": "SP", "mode": "unknown", "tStart": 5}]),          # pubs: no proof
                              ("s", 2 * 3600, [{"map": "WE", "mode": "scrim", "tStart": 5, "drop": drop}]),
                              ("r", 4 * 3600, [{"map": "SP", "mode": "ranked", "tStart": 5}])):
        v = folder / f"Apex Legends_{key}.mp4"
        v.write_bytes(b"x")
        end = base + start + 600
        os.utime(v, (end, end))
        v.with_suffix(".scan").mkdir()
        (v.with_suffix(".scan") / (v.stem + ".scan.json")).write_text(json.dumps({"games": games}))
        idx[key] = retention.Entry(path=str(v), started=base + start, status="scanned")
    # automatic labels from the scan
    assert labels.of(idx["s"].path, youtube.scan_of(idx["s"])) == ("scrims", False)
    assert labels.of(idx["r"].path, youtube.scan_of(idx["r"])) == ("ranked", False)
    assert labels.of(idx["p"].path, youtube.scan_of(idx["p"])) == (None, False)
    labels.set_label(idx["p"].path, "pubs")
    assert labels.of(idx["p"].path, {}) == ("pubs", True)
    try:
        labels.set_label(idx["p"].path, "casual")
        assert False, "unknown label accepted"
    except ValueError:
        pass

    class Rec:
        current = None
    rec = Rec()
    rec.idx = idx
    s = settings.Settings(player="Xno", folder=str(folder), yt_enabled=True, yt_wait_eec=False, yt_eec_verified=False)
    up = youtube.Uploader(s, rec, FakeUI(), lambda: None, lambda: False)
    assert up.ready_blocks() == [["s"]]
    assert up.state["p"]["why"] == "labelled pubs" and up.state["r"]["why"] == "no scrim game"
    q = {b["id"]: b for b in up.queue()}
    assert [b["id"] for b in up.queue()] == ["r", "s", "p"]                  # newest first
    assert q["p"]["status"] == "skipped" and q["p"]["label"] == "pubs" and q["p"]["label_by_hand"]
    assert q["s"]["status"] == "pending" and q["s"]["why"] == "ready" and q["s"]["maps"] == ["World's Edge"]
    # the ranked block was really scrims (no drop screen read): labelled by hand, it's judged again
    labels.set_label(idx["r"].path, "scrims")
    up.relabelled("r")
    assert up.state["r"]["status"] is None and ["r"] in up.ready_blocks()
    # a scrim labelled wildcard by hand isn't uploaded
    labels.set_label(idx["s"].path, "wildcard")
    up.relabelled("s")
    assert ["s"] not in up.ready_blocks() and up.state["s"]["why"] == "labelled wildcard"
    # queue actions
    up.act("p", "upload")
    assert up.state["p"]["status"] == "requested" and up.ready_blocks()[0] == ["p"]   # asked for by hand: first
    up.act("r", "skip")
    assert up.state["r"]["status"] == "skipped" and up.state["r"]["by_hand"]
    assert ["r"] not in up.ready_blocks()
    up.act("r", "edit", title="  Scrims night 2 · Xno POV ", privacy="private")
    assert up.state["r"]["custom_title"] == "Scrims night 2 · Xno POV" and up.state["r"]["privacy"] == "private"
    up.act("r", "unskip")
    assert up.state["r"]["status"] is None and up.state["r"]["custom_title"] == "Scrims night 2 · Xno POV"
    assert ["r"] in up.ready_blocks()
    try:
        up.act("r", "edit", privacy="everyone")
        assert False
    except RuntimeError:
        pass
    up.state["r"]["status"] = "done"
    for action in ("upload", "skip"):
        try:
            up.act("r", action)
            assert False, action
        except RuntimeError:
            pass
    # the title word follows the label
    title, desc, _ = youtube.describe(s, idx, ["p"], [0.0], kind="pubs")
    assert title.startswith("Pubs ") and "Pubs session" in desc, title
    title, _, _ = youtube.describe(s, idx, ["s"], [0.0])
    assert title.startswith("Scrims "), title
    assert "EEC" not in youtube.tags_for(s, desc, "pubs") and "pubs" in youtube.tags_for(s, desc, "pubs")


def test_microphone_choice():
    """The picked microphone goes to OBS's mic source, and changing it restarts OBS before the next recording."""
    from pcs_recorder import obs as obsmod
    s = settings.Settings()
    assert s.mic_device == "default"
    sig = obsmod.config_signature(s)
    s.mic_device = "{0.0.1.00000000}.{8d5c2f9a-1111-2222-3333-444455556666}"
    assert obsmod.config_signature(s) != sig
    devs = obsmod.mic_devices()
    assert isinstance(devs, list) and all({"id", "name"} <= set(d) for d in devs)
    if os.name == "nt":
        assert all(d["id"].startswith("{0.0.1.00000000}.{") for d in devs), devs
    # prepare() creates the mic source with that device
    created = {}

    class C:
        def __getattr__(self, name):
            def f(*a, **k):
                if name == "create_input":
                    created[a[1]] = a[3]
                if name == "get_scene_list":
                    return type("x", (), {"scenes": []})()
                if name == "get_input_list":
                    return type("x", (), {"inputs": []})()
                if name == "get_special_inputs":
                    return type("x", (), {})()
            return f
    s.comms_consent = True
    o = obsmod.OBS(s)
    o.c = C()
    o.prepare(1920, 1080)
    assert created["PCS Mic"]["device_id"] == s.mic_device, created


def test_voice_app_choice():
    """Track 2 records the voice app the player picked: Discord (default, unchanged), TeamSpeak (classic and new
    client both listened to), or another program given by its name only. Changing it restarts OBS."""
    import json
    from pcs_recorder import obs as obsmod
    v = settings.valid_exe
    assert v("Mumble.exe") == "Mumble.exe" and v(" TeamSpeak.exe ") == "TeamSpeak.exe" and v("ts3client_win64.exe")
    for bad in ("", "mumble", "C:\\x\\Mumble.exe", "..\\Mumble.exe", "a/b.exe", "x.exe & calc", "x.exe\"", "a:b.exe",
                "#x.exe", "r5apex_dx12.exe", "OBS64.EXE", "x" * 70 + ".exe", None, 5):
        assert v(bad) is None, bad
    # defaults: Discord, same OBS source text as before, same signature as before this setting existed
    s = settings.Settings(comms_consent=True, record_call=True)
    assert s.voice_app == "discord" and s.voice_exes() == ["Discord.exe"] and s.voice_name() == "Discord"
    assert obsmod.voice_sources(s) == [("PCS Discord", {"window": obsmod.DISCORD_WINDOW, "priority": 2})]
    sig = obsmod.config_signature(s)
    assert sig == f"{s.encoder}|{s.bitrate_mbps}|{s.folder}|game,discord,mic|{s.mic_device}"

    def prepared(s):
        created, tracks, mutes = {}, {}, []

        class C:
            def __getattr__(self, name):
                def f(*a, **k):
                    if name == "create_input":
                        created[a[1]] = (a[2], a[3])
                    if name == "set_input_audio_tracks":
                        tracks[a[0]] = [n for n, on in a[1].items() if on]
                    if name == "set_input_mute":
                        mutes.append(a)
                    if name == "get_scene_list":
                        return type("x", (), {"scenes": []})()
                    if name == "get_input_list":
                        return type("x", (), {"inputs": []})()
                    if name == "get_special_inputs":
                        return type("x", (), {})()
                return f
        o = obsmod.OBS(s)
        o.c = C()
        o.prepare(1920, 1080)
        return o, created, tracks, mutes
    o, created, tracks, _ = prepared(s)
    assert created["PCS Discord"] == ("wasapi_process_output_capture",
                                      {"window": "Discord:Chrome_WidgetWin_1:Discord.exe", "priority": 2})
    assert "PCS Voice 2" not in created and tracks["PCS Discord"] == ["2"] and tracks["PCS Mic"] == ["3"]
    # TeamSpeak: both clients on track 2, matched by program (title and class unknown: left empty)
    s.voice_app = "teamspeak"
    assert s.clamp().voice_name() == "TeamSpeak" and obsmod.config_signature(s) != sig
    o, created, tracks, mutes = prepared(s)
    assert created["PCS Discord"] == ("wasapi_process_output_capture", {"window": "::ts3client_win64.exe", "priority": 2})
    assert created["PCS Voice 2"] == ("wasapi_process_output_capture", {"window": "::TeamSpeak.exe", "priority": 2})
    assert tracks["PCS Discord"] == tracks["PCS Voice 2"] == ["2"] and tracks["PCS Mic"] == ["3"]
    mutes.clear()
    assert o.mute("discord", True) and mutes == [("PCS Discord", True), ("PCS Voice 2", True)]
    # another program
    s.voice_app, s.voice_exe = "other", "Mumble.exe"
    sig_ts = obsmod.config_signature(s)
    assert s.clamp().voice_name() == "Mumble" and s.voice_exes() == ["Mumble.exe"]
    o, created, tracks, _ = prepared(s)
    assert created["PCS Discord"] == ("wasapi_process_output_capture", {"window": "::Mumble.exe", "priority": 2})
    assert "PCS Voice 2" not in created
    s.voice_exe = "Vesktop.exe"
    assert obsmod.config_signature(s) not in (sig, sig_ts)
    # "other" without a valid program: no voice track (the mic moves up), never something else recorded
    s.voice_exe = "C:\\evil\\x.exe"
    s.clamp()
    assert s.voice_exe == "" and s.voice_exes() == [] and s.tracks() == ["game", "mic"]
    _, created, tracks, _ = prepared(s)
    assert "PCS Discord" not in created and tracks["PCS Mic"] == ["2"]
    # unknown app falls back to Discord; the voice track needs the team's consent, whatever the app
    assert settings.Settings(voice_app="skype").clamp().voice_app == "discord"
    assert settings.Settings(voice_app="teamspeak", comms_consent=False).tracks() == ["game"]
    # saved and loaded like the other settings
    settings.save(settings.Settings(voice_app="other", voice_exe="Mumble.exe"))
    saved = json.loads(settings.SETTINGS_FILE.read_text(encoding="utf-8"))
    assert saved["voice_app"] == "other" and saved["voice_exe"] == "Mumble.exe" and "discord_audio" in saved
    s2 = settings.load()
    assert (s2.voice_app, s2.voice_exe) == ("other", "Mumble.exe")
    # running programs with a window: names only, valid ones
    apps = obsmod.window_apps()
    assert isinstance(apps, list) and all(settings.valid_exe(a["exe"]) for a in apps), apps
    print("  programs with a window:", [a["exe"] for a in apps][:12])
    settings.save(settings.Settings())


def test_voice_call_needs_its_own_yes():
    """Coach's decision 2 (15 Dec 2026, "split"): the voice app's track (track 2) is recorded only with the player's
    own yes to the call being recorded (`record_call`), apart from his mic. A player who recorded the voice app before
    this question keeps doing so until he answers it; a new install or a player without comms consent doesn't."""
    import json
    real = settings.SETTINGS_FILE
    try:
        settings.SETTINGS_FILE = TMP / f"callmig-{_uniq()}" / "recorder.json"
        settings.SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        # the switches alone: mic consent without the call = game + mic
        s = settings.Settings(comms_consent=True)
        assert not s.record_call and s.tracks() == ["game", "mic"]
        s.record_call = True
        assert s.tracks() == ["game", "discord", "mic"]
        s.discord_audio = False
        assert s.tracks() == ["game", "mic"]
        assert settings.Settings(comms_consent=False, record_call=True).tracks() == ["game"]   # team consent first
        # new install: never answered = not recorded, nothing said to the hub about his voice
        s = settings.load()
        assert not s.record_call and not s.record_call_asked and not s.voice_asked
        # saved by an older version, voice app recorded: kept until he answers; the question is still asked
        old = {"comms_consent": True, "discord_audio": True, "mic_audio": True, "player": "x"}
        settings.SETTINGS_FILE.write_text(json.dumps(old), encoding="utf-8")
        s = settings.load()
        assert s.record_call and not s.record_call_asked and s.tracks() == ["game", "discord", "mic"]
        from pcs_recorder import teamtracks
        assert not s.voice_asked and teamtracks.voice_answer(s) is True        # consent on: never a no by updating
        # migrated once: his answer (no) stays after the next start
        s.record_call, s.record_call_asked = False, True
        settings.save(s)
        assert not settings.load().record_call
        # older version, voice app off or no consent: not recorded
        for o in ({**old, "discord_audio": False}, {**old, "comms_consent": False}):
            settings.SETTINGS_FILE.write_text(json.dumps(o), encoding="utf-8")
            s = settings.load()
            assert not s.record_call and "discord" not in s.tracks(), o
        # consent already off before this version: the hub is told no once (decision 4, retroactive); after the
        # first start the flag is saved, a later yes / no works as usual
        assert s.voice_asked and teamtracks.voice_answer(s) is False
        assert settings.load().voice_asked
        settings.SETTINGS_FILE.write_text(json.dumps({**old, "discord_audio": False}), encoding="utf-8")
        assert not settings.load().voice_asked                                  # consent on, voice app off: no
    finally:
        settings.SETTINGS_FILE = real


def _mm_picture(size=2048, seed=3):
    """A made-up map picture (the game's are EA's files: never in the repo): smooth blobs and a few roads."""
    import numpy as np
    from scipy import ndimage
    rng = np.random.default_rng(seed)
    g = ndimage.gaussian_filter(rng.normal(0, 1, (size, size)), 9)
    g = (g - g.min()) / (g.max() - g.min()) * 170 + 40
    for _ in range(40):                                        # roads: thin bright lines
        if rng.random() < 0.5:
            g[rng.integers(0, size), :] = 230
        else:
            g[:, rng.integers(0, size)] = 230
    return np.repeat(g.astype(np.uint8)[..., None], 3, 2)


def _mm_frame(pic, M, code, x, y, zoom, icon=True, brackets=True):
    """A 1440p frame whose HUD minimap shows the picture around world (x, y) at a zoom, like the game draws it."""
    import numpy as np
    from scipy import ndimage
    _, px, py, sc = M.MAPS[code]
    S = pic.shape[0]; k = zoom / sc * S / 4096
    fx, fy = (x - px) / sc / 4096, (py - y) / sc / 4096
    rr, cc = np.mgrid[66:386, 66:388].astype(np.float32)
    ys = fy * S + (rr + 0.5 - (M.CY + 0.5)) * k - 0.5; xs = fx * S + (cc + 0.5 - (M.CX + 0.5)) * k - 0.5
    img = np.zeros((1440, 2560, 3), np.uint8); img[:] = (60, 70, 80)
    v = ndimage.map_coordinates(pic[..., 0].astype(np.float32), [ys, xs], order=1, cval=35)
    img[66:386, 66:388] = np.clip(v, 0, 255).astype(np.uint8)[..., None]
    if icon:                                                   # the player's arrow and a ping: coloured, masked
        img[216:236, 216:236] = (40, 220, 230); img[120:150, 300:330] = (230, 200, 30)
    if brackets:
        img[64:66, 300:392] = 255; img[387:389, 300:392] = 255
    return img


def test_minimap_track():
    """The HUD minimap gives the player's position on the map's picture (players without the debug overlay): every
    read at the right place within a fraction of a percent, the zoom found when it changes, frames without the
    minimap (no corner brackets: menus, map open, spectating) skipped, a lone read with nothing to confirm it dropped,
    and no picture = an empty track that says so."""
    import json
    import numpy as np
    from PIL import Image
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_minimap as M
    pic = _mm_picture()
    d = TMP / "minimaps-rsx"; d.mkdir(exist_ok=True)
    Image.fromarray(pic).save(d / "mp_rr_district_mu1.png")    # the 2048 px copy, as on the hub
    os.environ["PCS_MINIMAPS"] = str(d); M._REFS.clear()
    assert set(M.pictures()) == {"ED"}
    assert M.grab(_mm_frame(pic, M, "ED", 0, 0, 78.0, brackets=False)) is None
    path = [(100.0 + 3 * i, -8000 + 600 * i, 5000 - 250 * i, 78.0 if i < 8 else 62.5) for i in range(14)]
    reads = [(t, M.grab(_mm_frame(pic, M, "ED", x, y, z))) for t, x, y, z in path]
    assert all(r is not None for _, r in reads)
    reads += [(140.5, reads[0][1]), (170.0, reads[0][1])]      # a read far from where the player was 1.5 s before; a lone read
    games = [{"tStart": 90.0, "tEndGame": 200.0, "map": "ED"}, {"tStart": 300.0, "map": "SP"}]
    M.attach(games, reads + [(320.0, reads[0][1])])
    tr = games[0]["minimapTrack"]
    assert tr["v"] == 1 and tr["every"] == M.EVERY and tr["reads"] == 16, tr
    ref = M.load_ref("ED")
    pts = {p[0]: p for p in tr["pts"]}
    assert 140.5 not in pts and 170.0 not in pts, tr
    for t, x, y, z in path:
        fx, fy = ref.frac(x, y)
        p = pts[round(t, 1)]
        assert abs(p[1] - 100 * fx) < 0.15 and abs(p[2] - 100 * fy) < 0.15, (t, p, 100 * fx, 100 * fy)
        assert 0 < p[3] <= 100
    assert games[1]["minimapTrack"] == {"v": 1, "every": M.EVERY, "pts": [], "reads": 1, "noPicture": True}
    json.dumps(games)                                          # plain JSON for the scan file
    # the app's data folder: pictures downloaded from the hub, used only when the hub's transform is this one
    os.environ.pop("PCS_MINIMAPS"); M._REFS.clear()
    data = TMP / "mm-data"; (data / "minimaps").mkdir(parents=True, exist_ok=True)
    Image.fromarray(pic).save(data / "minimaps" / ("BM-" + "a" * 32 + ".img"), "JPEG")
    Image.fromarray(pic).save(data / "minimaps" / ("KC-" + "b" * 32 + ".img"), "JPEG")
    (data / "minimaps" / "index.json").write_text(json.dumps({"maps": {
        "BM": {"asset": "a" * 32, "pos_x": -45000, "pos_y": 43500, "scale": 21, "size": 4096},
        "KC": {"asset": "b" * 32, "pos_x": -1, "pos_y": 43886, "scale": 20, "size": 4096}}}))
    old = os.environ.get("PCS_DATA_DIR"); os.environ["PCS_DATA_DIR"] = str(data)
    try:
        assert set(M.pictures()) == {"BM"}
    finally:
        if old is None: os.environ.pop("PCS_DATA_DIR")
        else: os.environ["PCS_DATA_DIR"] = old


def test_minimap_every_second():
    """Minimap reads every second (coach, 19 Dec 2026: "a lot can happen in 3 seconds"): a fast run (the dropship's
    free fall at the fastest move) read once a second is followed point by point, a read lost on the way (menu) leaves
    a 2 s step that is still followed, and a whole-map search (kept transforms of the picture) gives exactly the
    numbers of a search that makes them afresh."""
    import numpy as np
    from PIL import Image
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_minimap as M
    assert M.EVERY == 1.0
    pic = _mm_picture(seed=5)
    d = TMP / "minimaps-rsx-1s"; d.mkdir(exist_ok=True)
    Image.fromarray(pic).save(d / "mp_rr_district_mu1.png")
    old = os.environ.get("PCS_MINIMAPS"); os.environ["PCS_MINIMAPS"] = str(d); M._REFS.clear()
    try:
        path = [(500.0 + i, 6000 - 1400 * i, -3000 + 300 * i, 56.5) for i in range(12) if i != 6]
        reads = [(t, M.grab(_mm_frame(pic, M, "ED", x, y, z))) for t, x, y, z in path]
        games = [{"tStart": 480.0, "tEndGame": 520.0, "map": "ED"}]
        M.attach(games, reads)
        tr = games[0]["minimapTrack"]
        assert tr["every"] == 1.0 and tr["reads"] == 11 and len(tr["pts"]) == 11, tr
        ref = M.load_ref("ED")
        for (t, x, y, _z), p in zip(path, tr["pts"]):
            fx, fy = ref.frac(x, y)
            assert p[0] == t and abs(p[1] - 100 * fx) < 0.15 and abs(p[2] - 100 * fy) < 0.15, (t, p, 100 * fx, 100 * fy)
        # the kept transforms: the same numbers as a fresh picture's first search, for every zoom
        fresh = M.Ref("ED", Image.open(d / "mp_rr_district_mu1.png"))
        p = M.Prepared(reads[3][1])
        for u in M.LEVELS:
            assert ref.match(p, u) == fresh.match(p, u) == fresh.match(p, u), u
        assert all(fresh._spec[u] for u in M.LEVELS)
    finally:
        if old is None: os.environ.pop("PCS_MINIMAPS", None)
        else: os.environ["PCS_MINIMAPS"] = old
        M._REFS.clear()


def test_screen_opens():
    """Full map and inventory opens per game (coach, 19 Dec 2026: a map flashed for a moment must not be missed):
    keyframes of one open are joined, a map seen on a single keyframe is an open of its own (t0 = t1), opens after the
    game's end + 2 s or in the next game go there, skipped (Wildcard) games get nothing, and the inventory opens come
    from the inventory reader's entries."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_scan
    games = [{"tStart": 100.0, "tEndGame": 300.0, "inventory": [{"t": 150.0, "tEnd": 153.0}, {"t": 200.0, "tEnd": 200.0}]},
             {"tStart": 400.0, "tEndGame": 500.0, "skipped": "wildcard"},
             {"tStart": 600.0}]
    seen = [120.0, 121.0, 122.0, 130.0, 131.4, 250.0, 301.0, 303.0, 420.0, 610.0, 611.0]
    pcs_scan.screen_opens(games, seen)
    assert games[0]["mapOpens"] == [[120.0, 122.0], [130.0, 131.4], [250.0, 250.0], [301.0, 301.0]], games[0]
    assert games[0]["inventoryOpens"] == [[150.0, 153.0, "inventory"], [200.0, 200.0, "inventory"]]
    assert "mapOpens" not in games[1] and "inventoryOpens" not in games[1]
    assert games[2]["mapOpens"] == [[610.0, 611.0]] and games[2]["inventoryOpens"] == []
    assert pcs_scan._spans([1.0, 2.0, 4.0]) == [[1.0, 2.0], [4.0, 4.0]]


def test_map_open_needs_the_map():
    """mapOpens counts real full maps only (1.16.2 counted any screen with a key hint at the bottom left: inventory,
    menus, death and spectate screens, 40-50 % of its opens). A screen with the map's key-hint bar but no map square
    passes the cheap gate and is not a map; the same screen with the map square (its straight left / right edges) is,
    on 16:9 and 4:3 stretched; a frame the map reader read is a map whatever its edges."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import numpy as np
    import pcs_scan
    M = pcs_scan.MapReader
    rng = np.random.default_rng(5)
    yy, xx = np.mgrid[0:1440, 0:2560]
    world = np.stack([(60 + xx / 25) % 256, (90 + yy / 18) % 256, 120 + 40 * np.sin(xx / 300.0)], -1)
    world = np.clip(world + rng.normal(0, 2, world.shape), 0, 255).astype(np.uint8)    # smooth game world
    world[1362:1430] = 10; world[1375:1420, 80:120] = 230                              # key-hint bar + a white keycap
    assert M.is_map(world) and not M.is_big_map(world)                                 # menu / death / spectate screen
    edge = world.copy(); edge[:1340, 603:1400] = (30, 40, 70)                            # one straight edge only
    assert not M.is_big_map(edge)
    assert M.is_big_map(world, read={"map": "ED"})                                     # read as a map: a map
    for st, (x0, x1) in ((False, M.EDGES), (True, M.EDGES_43)):
        mp = world.copy()
        mp[:1340, x0:x1] = np.clip(rng.normal((40, 50, 90), 12, (1340, x1 - x0, 3)), 0, 255).astype(np.uint8)
        assert M.is_big_map(mp, st) and M.is_big_map(mp.astype(np.int16), st), st      # the map square
        assert not M.is_big_map(mp, not st), st                                        # the other layout's columns
        bare = mp.copy(); bare[1362:1430] = 120                                        # no key-hint bar: no map
        assert not M.is_big_map(bare, st)
    # a busy, textured world (blocky patches + noise), and straight vertical edges on the map's two columns over part
    # of the rows: the share of rows decides (other screens on our recordings reached 0.12, maps 0.51 or more)
    tex = rng.integers(0, 256, (1440 // 16 + 1, 2560 // 16 + 1, 3)).repeat(16, 0).repeat(16, 1)[:1440, :2560]
    tex = np.clip(tex + rng.normal(0, 25, tex.shape), 0, 255).astype(np.uint8)
    tex[1362:1430] = 10; tex[1375:1420, 80:120] = 230
    assert M.is_map(tex) and not M.is_big_map(tex) and not M.is_big_map(tex, True)
    for rows, want in ((156, False), (520, True)):                                   # 12 % / 40 % of the rows
        p = tex.copy(); r = slice(40, 40 + rows)
        p[r, 580:603] = (15, 15, 20); p[r, 603:630] = (120, 120, 130)
        p[r, 1930:1957] = (120, 120, 130); p[r, 1957:1980] = (15, 15, 20)
        assert abs(M.edge_share(p, M.EDGES[0]) - rows / 1300) < 0.02, (rows, M.edge_share(p, M.EDGES[0]))
        assert M.is_big_map(p) is want, rows


def test_map_flash_pass():
    """Developer / server tool (tools/map_flash_pass.py, coach 19 Dec 2026): every frame through the scanner's own map
    and inventory gates finds a map shown for a fraction of a second between two keyframes, and the opens the scan
    missed are ADDED to it, marked "flash"; the scan's own entries never change, an overlapping open is not added
    twice, a second run replaces only its own entries, a scan without the field gets none."""
    import subprocess
    root = Path(__file__).resolve().parent.parent
    for p in (root / "scanner", root / "tools"):
        if str(p) not in sys.path: sys.path.insert(0, str(p))
    import map_flash_pass as F
    import numpy as np
    import pcs_scan
    import pcs_hud
    saved = (pcs_scan.DECODER, pcs_hud.DEC)
    try:
        _map_flash_pass_checks(F, np, pcs_scan, subprocess)
    finally:
        pcs_scan.DECODER, pcs_hud.DEC = saved          # run() sets the decoder: later tests pick their own


def _map_flash_pass_checks(F, np, pcs_scan, subprocess):
    # outputs: never over the --scan file, never on E: outside the Training footage folder; written in one step
    d = TMP / f"fp-{_uniq()}"
    d.mkdir()
    sp = d / "rec.flash.scan.json"
    sp.write_text("{}", encoding="utf-8")
    for bad in ((str(d / "rec.mp4"), str(sp), str(d)), ("rec.mp4", "s.json", "E:\\other"), ("rec.mp4", "s.json", "e:/")):
        try:
            F.out_paths(*bad)
        except ValueError:
            continue
        raise AssertionError(f"not refused: {bad}")
    ok = F.out_paths("x/rec.mp4", str(d / "rec.scan.json"), str(d))      # the scanner's own name is never written
    assert ok["scan"].endswith("rec.flash.scan.json") and ok["flashes"].endswith("rec.flashes.json"), ok
    F.out_paths("rec.mp4", "s.json", F.TRAINING + "\\passes")           # inside the Training footage folder: fine
    F.write_json(ok["scan"], {"a": "é"})
    assert json.loads(Path(ok["scan"]).read_text(encoding="utf-8")) == {"a": "é"} and not Path(ok["scan"] + ".part").exists()
    # the open logic
    rows = [(0.0, 0), (0.1, 1), (0.2, 1), (0.3, 0), (0.5, 1), (2.0, 1), (2.1, 0), (3.0, 1), (3.1, 1)]
    assert F.runs(rows, join=0.5, min_frames=2) == [[0.1, 0.5], [3.0, 3.1]]     # 2.0 alone: one frame, not a look
    games = [{"tStart": 100.0, "tEndGame": 300.0}, {"tStart": 400.0, "skipped": "wildcard"}, {"tStart": 600.0, "tEndGame": 700.0}]
    assert F.windows(games) == [(100.0, 302.0), None, (600.0, 702.0)]
    scan = {"games": [{"tStart": 100.0, "tEndGame": 300.0, "mapOpens": [[120.0, 122.0], [150.0, 150.0]],
                       "inventoryOpens": [[200.0, 203.0, "inventory"]]},
                      {"tStart": 400.0, "skipped": "wildcard"}]}
    fine = {0: {"map": [[119.9, 122.3], [130.2, 130.6], [149.6, 150.1]], "inventory": [[201.0, 201.5], [250.0, 250.4]]}}
    F.merge(scan, fine, {"decoder": "test"})
    g = scan["games"][0]
    assert g["mapOpens"] == [[120.0, 122.0], [130.2, 130.6, "map", "flash"], [150.0, 150.0]], g["mapOpens"]
    assert g["inventoryOpens"] == [[200.0, 203.0, "inventory"], [250.0, 250.4, "inventory", "flash"]], g["inventoryOpens"]
    assert "mapOpens" not in scan["games"][1]
    assert scan["flashPass"]["added"] == {"map": 1, "inventory": 1} and scan["flashPass"]["v"] == F.V
    F.merge(scan, {0: {"map": [[130.2, 130.7]], "inventory": []}}, {})      # again: only its own entries replaced
    assert g["mapOpens"] == [[120.0, 122.0], [130.2, 130.7, "map", "flash"], [150.0, 150.0]], g["mapOpens"]
    assert g["inventoryOpens"] == [[200.0, 203.0, "inventory"]]
    # a real video (CPU decoding): 2 s at 60 fps, keyframes at 0 and 1 s; the full map (key-hint bar, M keycap and
    # the map square at x 603..1957) shows from 0.35 to 0.55 s only, between the keyframes; from 1.2 to 1.4 s the same
    # dark bar and a keycap with no map square (the inventory's "ESC Back", the death / spectate screens): the
    # scanner's cheap gate passes it, the map check (MapReader.is_big_map, as the scan's mapOpens) does not
    vid = TMP / f"flash-{_uniq()}.mp4"
    on = "enable='between(t,0.35,0.55)'"
    esc = "enable='between(t,1.2,1.4)'"
    vf = (f"drawbox=x=0:y=1356:w=2560:h=80:color=black:t=fill:{on},"
          f"drawbox=x=84:y=1372:w=30:h=50:color=white:t=fill:{on},"
          f"drawbox=x=603:y=0:w=1354:h=1340:color=0x283c64:t=fill:{on},"
          f"drawbox=x=0:y=1356:w=2560:h=80:color=black:t=fill:{esc},"
          f"drawbox=x=76:y=1372:w=60:h=50:color=white:t=fill:{esc}")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0x808080:s=2560x1440:r=60:d=2",
                    "-vf", vf, "-c:v", "libx264", "-preset", "ultrafast", "-g", "60", "-pix_fmt", "yuv420p", str(vid)],
                   check=True, stdin=subprocess.DEVNULL, creationflags=0x08000000 if os.name == "nt" else 0)
    scan = {"games": [{"tStart": 0.0, "tEndGame": 1.9, "mapOpens": [], "inventoryOpens": []}]}
    fine, info = F.run(str(vid), scan, want="cpu", quiet=True)
    m = fine[0]["map"]
    assert len(m) == 1 and abs(m[0][0] - 0.35) < 0.02 and abs(m[0][1] - 0.55) < 0.02, m
    assert fine[0]["inventory"] == [] and fine[0]["frames"] >= 115 and info["decoder"] == "CPU", (fine, info)
    a = np.full((1440, 2560, 3), 128, np.uint8); a[1356:1436] = 0; a[1372:1422, 84:114] = 255
    assert pcs_scan.MapReader.is_map(a) and not F.map_gate(a)    # the key hint alone: not a map
    a[:1340, 603:1957] = (40, 60, 100)
    assert F.map_gate(a) == pcs_scan.MapReader.is_big_map(a) is True    # with the map square: a map
    F.merge(scan, fine, info)
    assert scan["games"][0]["mapOpens"] == [m[0] + ["map", "flash"]]
    # the scan's own entries keep their order and place, even out of order; new ones go in between
    own = [[0.4, 0.4], [0.2, 0.3], [0.9, 0.9]]
    scan = {"games": [{"tStart": 0.0, "mapOpens": [list(e) for e in own]}]}
    F.merge(scan, {0: {"map": [[0.6, 0.7]]}}, {})
    mo = scan["games"][0]["mapOpens"]
    assert [e for e in mo if len(e) < 4] == own and [0.6, 0.7, "map", "flash"] in mo, mo
    # the bands and the edge strips piped crop-first give the same RGB bytes as the scanner's own keyframes() (whole
    # frame, scaled); the strips travel transposed and come back in place
    vid2 = TMP / f"bands-{_uniq()}.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=2560x1440:r=60:d=1",
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "60", "-pix_fmt", "yuv420p", str(vid2)],
                   check=True, stdin=subprocess.DEVNULL, creationflags=0x08000000 if os.name == "nt" else 0)
    pcs_scan.DECODER = ("CPU", []); pcs_scan.HUD.DEC = []
    kf = pcs_scan.keyframes(str(vid2)); bf = F.band_frames(str(vid2), 0.0, 0.5, ("CPU", [], ""))
    try:
        t_key, whole = next(kf)
        t_band, bands = next(bf)
        assert abs(t_key - t_band) < 0.001, (t_key, t_band)
        for y0, y1 in F.BANDS:
            assert np.array_equal(whole[y0:y1], bands[y0:y1]), (y0, y1)
        sy0, sy1 = F.STRIP_ROWS
        for x0, x1 in F.STRIPS:
            assert np.array_equal(whole[sy0:sy1, x0:x1], bands[sy0:sy1, x0:x1]), (x0, x1)
        for x in pcs_scan.MapReader.EDGES + pcs_scan.MapReader.EDGES_43:      # the edge test sees the scan's pixels
            assert pcs_scan.MapReader.edge_share(whole, x) == pcs_scan.MapReader.edge_share(bands, x), x
    finally:
        kf.close(); bf.close()


def test_sound_ring_moving():
    """The ring alarm (steady 374 + 533 Hz tones, pulsing) is found in noisy game sound, and matched to the rings
    read on screen; other tones and plain noise don't trigger it."""
    import subprocess
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_audio as A
    sr = A.SR
    rng = np.random.default_rng(1)
    a = rng.normal(0, 0.05, sr * 120).astype(np.float32)            # 2 min of noise
    t = np.arange(int(sr * 1.2)) / sr
    pulse = 0.04 * (np.sin(2 * np.pi * 374.1 * t) + np.sin(2 * np.pi * 532.9 * t))
    for start in (30.0, 80.0):                                       # two alarms, three pulses each
        for k in range(3):
            i = int((start + 1.75 * k) * sr)
            a[i:i + len(pulse)] += pulse
    other = 0.05 * np.sin(2 * np.pi * 440 * np.arange(sr * 3) / sr)   # a different tone
    a[int(55 * sr):int(58 * sr)] += other
    found = A.cues(a)["ring_moving"]
    assert [round(c["t"]) for c in found] == [30, 80], found
    assert all(c["pulses"] == 3 for c in found), found
    games = [{"tStart": 0, "ring": [{"kind": "wait", "endsAt": 29.5}, {"kind": "closing", "endsAt": 50}]}]
    A.attach(games, {"cues": {"ring_moving": found}})
    assert abs(games[0]["ring"][0]["soundAt"] - 30) < 0.5 and "soundAt" not in games[0]["ring"][1]
    assert [round(x) for x in games[0]["ringSound"]] == [80]
    # read from a real file through ffmpeg
    wav = TMP / "alarm.wav"
    import wave
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes((np.clip(a, -1, 1) * 32767).astype("<i2").tobytes())
    try:
        r = A.scan(str(wav))
    except FileNotFoundError:
        return                                                       # no ffmpeg here
    if "error" not in r:
        assert [round(c["t"]) for c in r["cues"]["ring_moving"]] == [30, 80], r


def test_sound_ring_cross_check():
    """Screen and sound check each other: a weak alarm right after a countdown read on screen confirms it (only
    there: the same weak alarm elsewhere is ignored), and an alarm while the screen shows the ring closing is not a
    ring start (kept apart with the reason)."""
    import json
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_audio as A
    # the alarm level per 64 ms frame (what tone_level gives): loud alarms at 30 and 120 s, weak ones (8 dB, under
    # the normal 9 dB bar) at 70 and 160 s, background 2 dB
    T = np.arange(0, 200, A.HOP / A.SR)
    level = np.full(len(T), 2.0)
    for start, db in ((30.0, 25.0), (70.0, 8.0), (120.0, 25.0), (160.0, 8.0)):
        for k in range(3):
            level[(T >= start + 1.75 * k) & (T < start + 1.75 * k + 1.0)] = db
    c = A.TONE_CUES["ring_moving"]
    found = {"seconds": 200.0, "cues": {"ring_moving": A.runs(T, level, c["min_db"], c["min_len"], c["merge"])},
             "_ring": (T, level)}
    assert [round(c["t"]) for c in found["cues"]["ring_moving"]] == [30, 120], found["cues"]
    games = [{"tStart": 0, "ring": [
        {"kind": "wait", "firstSeen": 10, "endsAt": 29.6},
        {"kind": "wait", "firstSeen": 50, "endsAt": 69.8},         # weak alarm at 70: confirmed by the screen
        {"kind": "closing", "firstSeen": 100, "endsAt": 140},      # alarm at 120 while closing: not a ring start
    ]}]
    A.attach(games, found)
    r = games[0]["ring"]
    assert abs(r[0]["soundAt"] - 30) < 0.5 and "soundWeak" not in r[0], r
    assert abs(r[1]["soundAt"] - 70) < 0.6 and r[1]["soundWeak"] is True and r[1]["soundDb"] > 7, r
    assert "soundAt" not in r[2], r
    assert games[0]["ringSound"] == [], games[0]
    assert [(round(x["t"]), x["why"]) for x in games[0]["ringSoundOther"]] == [(120, "closing")], games[0]
    assert found["ringWeak"] == 1 and "_ring" not in found
    json.dumps(found)                                         # what the scan saves stays plain JSON
    # a countdown still running far from its end also rejects an alarm; no countdown: the alarm is kept
    assert A.screen_says_not_ring([{"kind": "wait", "firstSeen": 0, "endsAt": 100}], 50) == "countdown"
    assert A.screen_says_not_ring([{"kind": "wait", "firstSeen": 0, "endsAt": 100}], 99) is None
    assert A.screen_says_not_ring([], 50) is None


def test_sound_damage_single_read():
    """A damage total that rests on one read is kept when the game was loud between the read before it and that
    read (hits), and refused when it was quiet; totals read twice are never touched."""
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_audio as A
    sr = A.SR
    rng = np.random.default_rng(3)
    a = rng.normal(0, 0.003, sr * 300).astype(np.float32)          # quiet game sound
    a[int(98.5 * sr):int(99.5 * sr)] += rng.normal(0, 0.2, sr).astype(np.float32)   # gunfire before the read at 100
    loud = A.loudness(a)
    assert len(loud) == 300 / A.LOUD_STEP

    def game(t, prev, single=True):
        return {"tStart": 0, "tEndGame": 290, "own": {"kills": 1, "damage": 400, "damageAt": t, "damageLastRead": t,
                                                      "damageSingleRead": single, "damagePrevReadAt": prev}}
    games = [game(100, 98), game(200, 198), game(200, 198, single=False), game(100, 99.8)]
    assert A.check_damage(games, loud) == 1
    kept, refused, twice, close = (g["own"] for g in games)
    assert kept["damage"] == 400 and kept["damageSoundDb"] > A.DAMAGE_QUIET_DB, kept
    assert "damage" not in refused and refused["damageRefused"] == "quiet" and refused["kills"] == 1, refused
    assert twice["damage"] == 400 and "damageSoundDb" not in twice, twice
    assert close["damage"] == 400, close                     # the window starts 1 s before the previous read
    # through attach (as the scan calls it)
    found = {"cues": {"ring_moving": []}, "_loud": loud}
    gs = [game(200, 198)]
    A.attach(gs, found)
    assert found["damageRefused"] == 1 and "_loud" not in found and "damage" not in gs[0]["own"]
    # the developer tool that scores these checks on a scan
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
    import audio_cross
    before = [{"tStart": 0, "tEndGame": 300, "ring": [{"kind": "wait", "endsAt": 100, "soundAt": 100.4},
                                                       {"kind": "wait", "endsAt": 200}, {"kind": "wait", "endsAt": 400}],
               "ringSound": [150.0], "own": {"damage": 400, "damageAt": 200, "damageSingleRead": True}}]
    after = [{"tStart": 0, "tEndGame": 300, "ring": [{"kind": "wait", "endsAt": 100, "soundAt": 100.4},
                                                      {"kind": "wait", "endsAt": 200, "soundAt": 200.5, "soundWeak": True},
                                                      {"kind": "wait", "endsAt": 400}],
              "ringSound": [], "ringSoundOther": [{"t": 150.0, "why": "closing"}], "own": {"damageRefused": "quiet"}}]
    rows, tot = audio_cross.score(before, after)
    assert tot == {"rings": 2, "heardBefore": 1, "heardAfter": 2, "weak": 1, "unexplainedBefore": 1, "unexplainedAfter": 0,
                   "other": 1, "singleDamage": 1, "damageRefused": 1}, tot


def test_scanner_no_function_defined_twice():
    """A second function with the same name silently replaces the first one (the scanner's files are long): a new
    helper once took the name of the pre-ring clock's helper and every scan failed. Caught here instead."""
    import ast
    import collections
    for f in sorted((Path(__file__).resolve().parent.parent / "scanner").glob("*.py")):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        names = collections.Counter(n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef)))
        twice = [k for k, v in names.items() if v > 1]
        assert not twice, f"{f.name}: defined twice: {twice}"


def test_maps_broken_moon_places():
    """Broken Moon's named places from the game's full map (Season 31) are in the map data, so landings in the
    middle of the map get a name: centres only, ids as on the hub, unique, inside the map (0..100 %).
    Storm Point's "Lift" carries the game's name "Mountain Lift" (id kept: the hub uses sp-lift)."""
    import json as _json
    maps = _json.loads((Path(__file__).resolve().parent.parent / "scanner" / "pcs_maps.json").read_text(encoding="utf-8"))
    bm = {p["id"]: p for p in maps["BM"]["pois"]}
    new = {"bm-quarantine-zone": "Quarantine Zone", "bm-hazmat-tunnel": "Hazmat Tunnel", "bm-cliff-side": "Cliff Side",
           "bm-underpass": "Underpass", "bm-space-port": "Space Port", "bm-experimental-labs": "Experimental Labs",
           "bm-solar-pods": "Solar Pods"}
    for i, name in new.items():
        assert i in bm and bm[i]["name"] == name, i
        assert 0 <= bm[i]["x"] <= 100 and 0 <= bm[i]["y"] <= 100, i
        assert "poly" not in bm[i], i
    for mp, d in maps.items():
        ids = [p["id"] for p in d["pois"]]
        assert len(ids) == len(set(ids)), f"{mp}: duplicate POI ids"
    assert len({p["id"] for d in maps.values() for p in d["pois"]}) == sum(len(d["pois"]) for d in maps.values())
    sp = {p["id"]: p for p in maps["SP"]["pois"]}
    assert sp["sp-lift"]["name"] == "Mountain Lift"
    assert not [p for p in maps["SP"]["pois"] if p["name"] == "Lift"]
    # the middle of Broken Moon now has a name nearby (it used to fall 17-25 % from any named place)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_scan
    assert pcs_scan.poi_at("BM", 46.48, 47.56)[0] == "bm-quarantine-zone"
    assert pcs_scan.poi_at("BM", 57.0, 59.0)[0] == "bm-hazmat-tunnel"


def test_feed_weapon_icon():
    """A kill line gets the name of its weapon icon (and whether the red arrow follows it); a line without an icon
    gets none; without the private icons file the feed is captured exactly as before."""
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD
    rng = np.random.default_rng(3)

    def shape(h, w):                                                 # a made-up icon: blocky white picture
        s = (rng.random((h // 2, w // 3)) > 0.45).repeat(2, 0).repeat(3, 1)[:h, :w]
        return np.pad((s * 255).astype(np.uint8), ((2, 2), (3, 3)))
    icons = {"alpha_gun": shape(20, 54), "beta_gun": shape(24, 36)}
    f = TMP / "weapons.npz"
    np.savez_compressed(f, **icons)

    def letters(img, x, y, n):                                       # stands in for a name: short white strokes
        for k in range(n):
            img[y + (0 if k % 2 else 9):y + (11 if k % 2 else 20), x + 7 * k:x + 7 * k + 3] = 255
        return x + 7 * n

    def frame(icon=None, arrow=False, y=300):
        img = np.zeros((1440, 2560, 3), np.uint8)
        x = letters(img, 2000, y, 14) + 18
        if icon is not None:
            t = icons[icon]; img[y - 2:y - 2 + t.shape[0], x:x + t.shape[1]] = t[..., None]; x += t.shape[1] + 12
        if arrow: img[y + 2:y + 18, x:x + 12] = (230, 40, 30); x += 24
        letters(img, 2470 - 7 * 16, y, 16)
        return img

    feed = HUD.Feed(HUD.Weapons(str(f)))
    feed.read(frame("alpha_gun", arrow=True, y=300), 10.0)
    feed.read(frame("beta_gun", y=360), 40.0)
    feed.read(frame(None, y=420), 70.0)
    assert len(feed.lines) == 3, feed.lines
    a, b, c = feed.lines
    assert a["weapon"] == "alpha_gun" and a["arrow"] is True and a["weaponScore"] >= 0.8, a
    assert a["event"] == "knock", a                                  # red arrow = knock
    assert b["weapon"] == "beta_gun" and b["arrow"] is False and b["weaponName"] == "Beta Gun", b
    assert b["event"] == "kill", b                                   # a weapon without the arrow = kill
    assert "weapon" not in c and set(c) == {"t", "y", "jpg"}, c
    assert a["marker"] == "arrow" and a["killer"] == {"side": "other"}, a

    # who is on each side: our squad's names are coloured, everyone else's are white; gold skull = headshot kill
    ORANGE, GREEN, WHITE = (255, 165, 40), (150, 215, 60), (255, 255, 255)

    def kill_line(killer, victim, marker=None, icon="alpha_gun", y=300, shift=0):
        img = np.zeros((1440, 2560, 3), np.uint8)

        def name(x, n, colour):
            for k in range(n):
                img[y + (0 if k % 2 else 9):y + (11 if k % 2 else 20), x + 7 * k:x + 7 * k + 3] = colour
            return x + 7 * n
        x = name(1960 + shift, 14, killer) + 18
        t = icons[icon]; img[y - 2:y - 2 + t.shape[0], x:x + t.shape[1]] = t[..., None]; x += t.shape[1] + 22
        if marker == "arrow": img[y + 1:y + 19, x:x + 12] = (230, 40, 30)
        if marker == "skull": img[y - 6:y + 28, x - 6:x + 24] = (240, 180, 60)
        name(x + (34 if marker else 4), 16 if marker else 19, victim)  # without a marker the name starts right after the icon
        img[y + 9:y + 20, 2440:2468:7] = 255                          # something at the right edge, as on the real HUD
        img[y + 9:y + 20, 2441:2469:7] = 255
        return img
    feed = HUD.Feed(HUD.Weapons(str(f)))
    feed.read(kill_line(ORANGE, WHITE, "arrow", y=300), 100.0)                 # we knock someone
    feed.read(kill_line(ORANGE, WHITE, None, y=380), 130.0)                    # then the kill
    feed.read(kill_line(WHITE, GREEN, "arrow", icon="beta_gun", y=420), 150.0) # one of us goes down
    feed.read(kill_line(GREEN, WHITE, "skull", icon="beta_gun", y=460), 190.0) # headshot kill by another of us
    feed.read(kill_line(WHITE, WHITE, None, y=500), 230.0)                     # nothing to do with us
    L = [{k: v for k, v in l.items() if k != "jpg"} for l in feed.lines if "event" in l]
    assert [l["event"] for l in L] == ["knock", "kill", "knock", "kill", "kill"], L
    assert [(l["killer"]["side"], l["victim"]["side"]) for l in L] == [("squad", "other")] * 2 + [("other", "squad"), ("squad", "other"), ("other", "other")], L
    assert L[0]["killer"]["color"] == "orange" and L[2]["victim"]["color"] == "green" and L[3]["killer"]["color"] == "green", L
    assert L[3].get("headshot") is True and L[3]["marker"] == "skull" and "headshot" not in L[1], L
    want = {"squadKnocks": 1, "squadKills": 2, "squadKnocked": 1, "squadKilled": 0, "headshotKills": 1}
    assert HUD.feed_stats(L, 0, 1000) == want, HUD.feed_stats(L, 0, 1000)
    again = sorted(L + [dict(L[0], t=104.0, y=340), dict(L[2], t=158.0)], key=lambda l: l["t"])   # the feed scrolls: the
    assert HUD.feed_stats(again, 0, 1000) == want                    # same line caught twice is counted once
    assert HUD.feed_stats(L, 0, 140)["squadKills"] == 1              # only the lines of that game's time window
    # with the legend select read, each slot's colour is the colour of that player's name in the feed
    squad = [{"slot": 1, "legend": "alpha", "self": True, "hue": L[0]["killer"]["hue"] + 4},
             {"slot": 2, "legend": "bravo", "self": False, "hue": L[2]["victim"]["hue"] - 3},
             {"slot": 3, "legend": "charlie", "self": False, "hue": 180}]
    pl = HUD.feed_stats(L, 0, 1000, squad)["players"]
    assert [(q["legend"], q["knocks"], q["kills"], q["knocked"], q["headshotKills"]) for q in pl] == \
        [("alpha", 1, 1, 0, 0), ("bravo", 0, 1, 1, 1), ("charlie", 0, 0, 0, 0)], pl
    assert "players" not in HUD.feed_stats(L, 0, 1000) and pl[0]["self"] is True
    old = {k: os.environ.pop(k, None) for k in ("PCS_WEAPON_ICONS", "PCS_DATA_DIR")}
    try:                                                             # the app's data folder is where the app puts the file
        d = TMP / "data-icons"; d.mkdir(exist_ok=True)
        os.environ["PCS_DATA_DIR"] = str(d)
        assert HUD.weapon_file() in (None, str(Path(HUD.HERE) / "pcs_weapons.npz"))
        np.savez_compressed(d / "pcs_weapons.npz", **icons)
        assert HUD.weapon_file() == str(d / "pcs_weapons.npz") and len(HUD.Weapons().T) == 2
    finally:
        for k, v in old.items():
            os.environ.pop(k, None)
            if v is not None: os.environ[k] = v
    assert HUD.WEAPON_NAMES["r97"] == "R-99"
    # a dual-wield icon is the single one drawn twice: the single icon fits it too, the bigger one must win
    one = icons["beta_gun"]; two = np.concatenate([one, one[:, 3:]], 1)
    f2 = TMP / "weapons-dual.npz"
    np.savez_compressed(f2, beta_gun=one, beta_gun_akimbo_active=two)
    W2 = HUD.Weapons(str(f2))
    line = np.zeros((40, 400, 3), np.uint8); line[6:6 + two.shape[0], 150:150 + two.shape[1]] = two[..., None]
    assert W2.match(line)["weapon"] == "beta_gun_akimbo_active", W2.match(line)
    line = np.zeros((40, 400, 3), np.uint8); line[6:6 + one.shape[0], 150:150 + one.shape[1]] = one[..., None]
    assert W2.match(line)["weapon"] == "beta_gun", W2.match(line)
    plain = HUD.Feed(HUD.Weapons(str(TMP / "missing.npz")))          # no icons file: same lines, no weapon
    plain.read(frame("alpha_gun", arrow=True), 10.0)
    assert len(plain.lines) == 1 and set(plain.lines[0]) == {"t", "y", "jpg"}


def test_legend_select_starts_a_game():
    """The legend select screen starts a game and gives each squad member's legend: the last read of a slot whose
    frame is coloured (picking or locked in) wins, the recording player is the slot whose name is not white, rank
    badges mean ranked. One odd frame, or a look-alike drawn at another height, starts nothing."""
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD
    import pcs_scan as SCAN
    rng = np.random.default_rng(11)
    names = ["alpha", "bravo", "charlie", "delta"]
    tiles = {n: np.clip(rng.integers(1, 255, (16, 25)).repeat(4, 0).repeat(4, 1), 1, 255).astype(np.uint8) for n in names}
    f = TMP / "legends.npz"
    np.savez_compressed(f, some_gun=np.full((20, 40), 200, np.uint8), **{"legend_" + n: t for n, t in tiles.items()})
    assert [t[0] for t in HUD.Weapons(str(f)).T] == ["some_gun"]              # portraits are not weapons
    L = HUD.Legends(str(f))
    assert sorted(t[0] for t in L.T) == names
    COL = [(240, 160, 40), (40, 180, 190), (140, 200, 50)]

    def screen(picks, locked=(True, True, True), own=1, ranked=True, dy=0, dx=0, bg=(60, 60, 60)):
        img = np.full((1440, 2560, 3), bg, np.uint8)
        for k, n in enumerate(picks):
            y0 = int(round(172 + 106.5 * k)) + dy
            img[y0 + 9:y0 + 73, 215 + dx:315 + dx] = tiles[n][..., None]                 # the portrait
            img[y0 + 60:y0 + 80, 300 + dx:328 + dx] = COL[k]                             # numbered badge, always coloured
            img[y0 + 64:y0 + 76, 312 + dx:316 + dx] = 255                                # its white digit
            img[y0 + 30:y0 + 46, 196 + dx:204 + dx] = COL[k] if locked[k] else (200, 200, 200)   # left edge of the frame
            for x in range(330 + dx, 520 + dx, 6): img[y0 + 10:y0 + 30, x:x + 3] = COL[k] if k == own else (255, 255, 255)
        if ranked: img[170:254:6, 72:156] = 230
        return img
    d = L.read(screen(["alpha", "bravo", "charlie"]).astype(np.int16))
    assert d and [s["legend"] for s in d["squad"]] == ["alpha", "bravo", "charlie"], d
    assert [s["self"] for s in d["squad"]] == [False, True, False] and d["ranked"] is True, d
    assert all(s["locked"] for s in d["squad"]) and d["squad"][0]["hue"] != d["squad"][1]["hue"], d
    assert L.read(screen(["alpha", "bravo", "charlie"], dy=40).astype(np.int16)) is None     # the lobby's party list
    d = L.read(screen(["delta", "alpha"], ranked=False, dx=-114, own=0).astype(np.int16))    # not ranked: no rank badges,
    assert d and [s["legend"] for s in d["squad"]] == ["delta", "alpha"] and d["ranked"] is False, d   # roster further left
    assert [s["self"] for s in d["squad"]] == [True, False], d
    assert L.read(np.full((1440, 2560, 3), 60, np.int16)) is None
    assert HUD.Legends(str(TMP / "missing.npz")).read(screen(["alpha", "bravo"]).astype(np.int16)) is None

    # a whole screen: slot 3 looks at "delta" first, locks "charlie", then the screen fades (slot read without lock)
    old = os.environ.get("PCS_WEAPON_ICONS"); os.environ["PCS_WEAPON_ICONS"] = str(f)
    try:
        frames = [(50.0, screen(["delta", "delta", "delta"]))]                # one odd frame long before: ignored
        frames += [(100.0 + k, screen(["alpha", "bravo", "delta"], locked=(True, k > 3, False), ranked=False)) for k in range(8)]
        frames += [(108.0 + k, screen(["alpha", "bravo", "charlie"], ranked=False)) for k in range(6)]
        frames += [(114.0, screen(["alpha", "bravo", "delta"], locked=(True, True, False), ranked=False))]
        events, samples, _ = SCAN.scan_frames(frames, quiet=True)
    finally:
        os.environ.pop("PCS_WEAPON_ICONS", None)
        if old is not None: os.environ["PCS_WEAPON_ICONS"] = old
    assert [e["kind"] for e in events] == ["select"] * 16, [e["kind"] for e in events]
    games = SCAN.assemble(events)
    assert len(games) == 1, games
    g = games[0]; sel = g["select"]
    assert g["tStart"] == 114.0 and g["map"] == "?" and g["drop"] is None, g
    assert (sel["tFirst"], sel["tLast"], sel["frames"]) == (100.0, 114.0, 15), sel
    assert [s["legend"] for s in sel["squad"]] == ["alpha", "bravo", "charlie"], sel
    assert [s["self"] for s in sel["squad"]] == [False, True, False] and sel["ranked"] is False, sel
    assert not any(k.startswith("_") for k in sel), sel
    SCAN.timeline(games, samples)
    assert g["mode"] == "unknown", g["mode"]

    # the select screen's background is often a saturated orange, right behind the frames and the names. The frame
    # and the own name are recognised by the badge's colour, not by a median hue over a window that is mostly
    # background (7 Nov, t 4206: slot 3 locked octane over orange read as "not coloured" on every frame with the GPU
    # decoder and on one frame with the CPU decoder, so the scan said pathfinder or octane depending on the decoder)
    ORANGE = (176, 98, 55)
    for bg_dx in (0, -114):                      # ranked, and other modes (roster further left, no rank badges)
        d = L.read(screen(["alpha", "bravo", "charlie"], bg=ORANGE, dx=bg_dx, ranked=bg_dx == 0))
        assert d and [s["legend"] for s in d["squad"]] == ["alpha", "bravo", "charlie"], (bg_dx, d)
        assert [s["locked"] for s in d["squad"]] == [True, True, True], (bg_dx, d)
        assert [s["self"] for s in d["squad"]] == [False, True, False], (bg_dx, d)
        d = L.read(screen(["alpha", "bravo", "charlie"], locked=(True, False, False), bg=ORANGE, dx=bg_dx, ranked=bg_dx == 0))
        assert d and [s["locked"] for s in d["squad"]] == [True, False, False], (bg_dx, d)    # orange player, grey frame
    def jitter(img, seed):                       # the other decoder: same picture, each pixel a few levels off
        r = np.random.default_rng(seed)
        return np.clip(img.astype(np.int16) + r.integers(-6, 7, img.shape), 0, 255).astype(np.uint8)
    seq = [(4181.0 + k, screen(["alpha", "bravo", "delta"], locked=(k > 6, k > 14, False), bg=ORANGE)) for k in range(18)]
    seq += [(4199.0 + k, screen(["alpha", "bravo", "charlie"], bg=ORANGE)) for k in range(8)]
    for seed in (None, 1, 2):
        evs = [{"t": t, "kind": "select", "data": L.read(img if seed is None else jitter(img, seed * 100 + int(t)))} for t, img in seq]
        assert all(e["data"] for e in evs), seed
        sel = None
        for e in HUD.select_runs(evs):
            sel = HUD.new_select(e["data"], e["t"]) if sel is None else HUD.merge_select(sel, e["data"], e["t"])
        assert [s["legend"] for s in sel["squad"]] == ["alpha", "bravo", "charlie"], (seed, sel)
        assert [s["self"] for s in sel["squad"]] == [False, True, False] and sel["frames"] == 26, (seed, sel)

    # the loading banner just before the legend select names the mode and the map in big white letters
    def word(img, y0, y1, seed, n):                                  # made-up block letters starting at x = 194
        r = np.random.default_rng(seed); h = y1 - y0
        for k in range(n):
            x = 194 + k * (h + 8)
            img[y0:y1, x:x + h] = 255
            for _ in range(2):
                yy, xx = int(r.integers(0, h - h // 3)), int(r.integers(h // 4, h - h // 3))
                img[y0 + yy:y0 + yy + h // 3, x + xx:x + h] = 60
    def banner(mode_seed, mode_n, map_seed, map_n):
        img = np.full((1440, 2560, 3), 60, np.uint8)
        word(img, 138, 198, mode_seed, mode_n); word(img, 273, 298, map_seed, map_n)
        return img
    b = HUD.Banner.read(banner(1, 6, 2, 9))
    assert b and b["mode"] is None and b["map"] is None and len(b["modeSig"][0]) == 150, b    # unknown words: their shapes
    assert HUD.Banner.read(np.full((1440, 2560, 3), 60, np.uint8)) is None
    assert HUD.Banner.read(screen(["alpha", "bravo", "charlie"])) is None
    keep = HUD.BANNER_T
    try:
        # the table's mode keys are the scanner's modes: the same word gives wildcard or pubs (pubs trios says TRIOS)
        for name in ("wildcard", "pubs"):
            HUD.BANNER_T = {"mode": {name: [b["modeSig"]]}, "map": {"SP": [b["mapSig"]]}}
            b2 = HUD.Banner.read(banner(1, 6, 2, 9)); other = HUD.Banner.read(banner(5, 8, 2, 9))
            assert (b2["mode"], b2["map"]) == (name, "SP") and (other["mode"], other["map"]) == (None, "SP"), (b2, other)
            frames = [(80.0 + k, banner(1, 6, 2, 9)) for k in range(6)]
            frames += [(100.0 + k, screen(["alpha", "bravo", "charlie"], ranked=False, dx=-114)) for k in range(12)]
            os.environ["PCS_WEAPON_ICONS"] = str(f)
            try: events, samples, _ = SCAN.scan_frames(frames, quiet=True)
            finally:
                os.environ.pop("PCS_WEAPON_ICONS", None)
                if old is not None: os.environ["PCS_WEAPON_ICONS"] = old
            assert [e["kind"] for e in events] == ["banner"] * 6 + ["select"] * 12, [e["kind"] for e in events]
            games = SCAN.assemble(events); SCAN.timeline(games, samples)
            g = games[0]
            assert len(games) == 1 and g["map"] == "SP" and g["mode"] == name and not g.get("mapGuessed"), g
            assert g["banner"]["mode"] == name and g["banner"]["frames"] == 6 and "modeSig" not in g["banner"], g["banner"]
            from pcs_recorder import labels
            assert labels.auto({"games": games}) == name
        # priority: scrims, ranked, wildcard, then pubs
        assert labels.auto({"games": [{"mode": "pubs"}, {"mode": "wildcard"}]}) == "wildcard"
        assert labels.auto({"games": [{"mode": "pubs"}, {"mode": "ranked"}]}) == "ranked"
        assert labels.auto({"games": [{"mode": "pubs"}, {"mode": "unknown"}]}) == "pubs"
    finally:
        HUD.BANNER_T = keep
    import json as _json
    real = _json.loads((Path(__file__).resolve().parent.parent / "scanner" / "pcs_banner.json").read_text())
    assert {"ranked", "wildcard", "pubs"} <= set(real["mode"]) and set(real["map"]) <= set(SCAN.MAPS), real.keys()
    pubs = real["mode"]["pubs"]
    assert pubs and all(len(s[0]) == 150 and int(s[0], 16) >= 0 for s in pubs), pubs
    cells = lambda a, b: bin(int(a, 16) ^ int(b, 16)).count("1")                # 150 hex = 600 cells
    for other_mode in ("ranked", "wildcard"):
        for s in pubs:
            for o in real["mode"][other_mode]:
                assert cells(s[0], o[0]) > 150, (other_mode, cells(s[0], o[0]))


def test_scrim_drop_screen_read_under_a_banner():
    """The scrim drop screen shows the map's name at the top left (custom lobbies: "WORLD'S EDGE (SEASON 17)"), which
    the loading-banner reader reads as a banner with unknown words. The drop screen must still be read there: from
    1.10.8 to 1.10.14 a banner read ended the keyframe, every scrim lost its drop screen and its scrim mode."""
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD
    import pcs_scan as SCAN

    def word(img, y0, y1, seed, n):                                  # made-up block letters starting at x = 194
        r = np.random.default_rng(seed); h = y1 - y0
        for k in range(n):
            x = 194 + k * (h + 8)
            img[y0:y1, x:x + h] = 255
            for _ in range(2):
                yy, xx = int(r.integers(0, h - h // 3)), int(r.integers(h // 4, h - h // 3))
                img[y0 + yy:y0 + yy + h // 3, x + xx:x + h] = 60
    img = np.full((1440, 2560, 3), 60, np.uint8)
    word(img, 138, 198, 1, 6); word(img, 273, 298, 2, 9)
    assert HUD.Banner.read(img), "the test frame must read as a banner"
    banner_only = img.copy()
    img[200:1000, 1600:2400] = (90, 40, 40)                          # marks the frame as "drop screen" for the stub below
    spots = [{"poi": f"we-{k}", "inside": True, "x": 10.0 + k, "y": 20.0, "kind": "enemy"} for k in range(20)]
    real = SCAN.read_dropscreen
    SCAN.read_dropscreen = lambda a, loose=False: ({"map": "WE", "err": 0.02, "spots": spots}
                                                   if (a[600, 2000] == (90, 40, 40)).all() else None)
    try:
        frames = [(100.0 + k, img) for k in range(4)] + [(104.0 + k, banner_only) for k in range(3)]
        events, samples, _ = SCAN.scan_frames(frames, quiet=True)
    finally:
        SCAN.read_dropscreen = real
    kinds = [e["kind"] for e in events]
    assert kinds == ["banner", "drop"] * 4 + ["banner"] * 3, kinds              # a banner alone stays a banner
    games = SCAN.assemble(events); SCAN.timeline(games, samples)
    assert len(games) == 1 and games[0]["drop"] and games[0]["map"] == "WE", games
    assert games[0]["mode"] == "scrim" and games[0]["modeSeen"]["from"] == ["drop"], games[0].get("modeSeen")

    # Ranked's drop-point screen (17 Nov 2026 update) looks the same, titled "RANKED - DROPZONE": the banner reads
    # mode ranked on it. It is kept as data (rankedDrop) and never starts a game or proves a scrim.
    keep = HUD.BANNER_T
    HUD.BANNER_T = {"mode": {"ranked": [HUD.Banner.read(banner_only)["modeSig"]]}, "map": {}}
    SCAN.read_dropscreen = lambda a, loose=False: ({"map": "SP", "err": 0.02, "spots": spots}
                                                   if (a[600, 2000] == (90, 40, 40)).all() else None)
    try:
        events, samples, _ = SCAN.scan_frames([(600.0 + k, img) for k in range(3)], quiet=True)
    finally:
        SCAN.read_dropscreen = real; HUD.BANNER_T = keep
    assert [e["kind"] for e in events] == ["banner", "rankedDrop"] * 3, [e["kind"] for e in events]
    assert all(e["data"]["ranked"] for e in events if e["kind"] == "rankedDrop")
    sq = [{"slot": 1, "legend": "alpha", "self": True, "locked": True, "hue": 40}]
    events += [{"t": 638.0 + 2 * k, "kind": "select", "data": {"squad": sq, "ranked": True}} for k in range(14)]
    games = SCAN.assemble(events); SCAN.timeline(games, [])
    assert len(games) == 1 and games[0]["drop"] is None and games[0]["tStart"] == 664.0, games
    rd = games[0]["rankedDrop"]
    assert (rd["tFirst"], rd["tLast"], rd["frames"], len(rd["spots"]), rd["ranked"]) == (600.0, 602.0, 3, 20, True), rd
    assert games[0]["mode"] == "ranked" and games[0]["banner"]["mode"] == "ranked", games[0]["modeSeen"]

    # with the screen's markers read (the real read_dropscreen keeps them in DROP_MARKS): every squad's drop point
    marks = [{"x": 20.35, "y": 69.68, "kind": "ours", "area": 400, "n": 1, "px": 0, "py": 0},
             {"x": 58.0, "y": 69.0, "kind": "enemy", "area": 400, "n": 1, "px": 0, "py": 0}]
    def stub(a, loose=False):
        SCAN.DROP_MARKS = None
        if not (a[600, 2000] == (90, 40, 40)).all(): return None
        SCAN.DROP_MARKS = marks
        return {"map": "SP", "err": 0.02, "spots": spots}
    HUD.BANNER_T = {"mode": {"ranked": [HUD.Banner.read(banner_only)["modeSig"]]}, "map": {}}
    SCAN.read_dropscreen = stub
    try:
        events, samples, _ = SCAN.scan_frames([(600.0 + k, img) for k in range(3)], quiet=True)
    finally:
        SCAN.read_dropscreen = real; HUD.BANNER_T = keep; SCAN.DROP_MARKS = None
    events += [{"t": 638.0 + 2 * k, "kind": "select", "data": {"squad": sq, "ranked": True}} for k in range(14)]
    games = SCAN.assemble(events); SCAN.timeline(games, [])
    assert "marks" not in games[0]["rankedDrop"], games[0]["rankedDrop"].keys()       # rankedDrop as before
    assert [(d["poi"], d["poiName"], d["ours"], d["reads"]) for d in games[0]["rankedDrops"]] == \
        [("sp-cenote-cave", "Cenote Cave", True, 3), ("sp-wattsons-pylon", "The Pylon", False, 3)], games[0]["rankedDrops"]

    # any ranked sign beats a drop screen read without the RANKED title; Wildcard / pubs signs don't (as before)
    def seen(**kw):
        g = {"tStart": 100.0, "drop": {"map": "WE", "spots": spots}, **kw}
        return g, SCAN.mode_seen(g, kw.pop("R", []), [], [100.0], 0)
    g, m = seen()
    assert m["mode"] == "scrim" and m["from"] == ["drop"] and "ranked" not in g["drop"], m
    for kw in ({"select": {"ranked": True}}, {"banner": {"mode": "ranked"}}):
        g, m = seen(**kw)
        assert m["mode"] == "ranked" and "drop" not in m["from"] and g["drop"]["ranked"] is True, (kw, m)
    g, m = seen(R=[1, 1, 1, 0])
    assert m["mode"] == "ranked" and g["drop"]["ranked"] is True, m
    g, m = seen(banner={"mode": "wildcard"})
    assert m["mode"] == "scrim" and "ranked" not in g["drop"], m


def test_ranked_drops_from_dropzone_markers():
    # Ranked's dropzone screen: one marker per squad (~400 px). A grid line cuts a marker in pieces (joined), the map's
    # small red dots are not markers, two touching markers read as one blob of twice the size.
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_scan as SCAN
    M = np.array([[0.1, 0], [0, 0.1], [0, 0]])          # panel px -> map %: 1000 px = 100 %
    red = [(200.0, 300.0, 400), (500.0, 500.0, 240), (500.0, 515.0, 90), (700.0, 700.0, 16), (800.0, 200.0, 820),
           (900.0, 900.0, 5000)]
    grn = [(150.0, 650.0, 410)]
    m = SCAN.drop_marks(M, "SP", red, grn)
    got = sorted((d["kind"], round(d["x"]), round(d["y"]), d["n"]) for d in m)
    assert got == [("enemy", 20, 30, 1), ("enemy", 50, 50, 1), ("enemy", 80, 20, 2), ("ours", 15, 65, 1)], got

    # across keyframes: a marker counts when read twice at the same place; a single read is dropped
    one = lambda x, y, kind="enemy", n=1: {"x": x, "y": y, "kind": kind, "area": 400, "n": n}
    frames = [(10.0, [one(20.35, 69.68, "ours"), one(58.0, 69.0), one(80.0, 23.0, n=2), one(40.0, 10.0)]),
              (11.0, [one(20.4, 69.7, "ours"), one(58.3, 69.2), one(80.1, 23.1, n=2)])]
    d = SCAN.ranked_drops("SP", frames)
    assert [(x["poi"], x["poiName"], x["ours"], x["reads"], x.get("squads")) for x in d] == [
        ("sp-cenote-cave", "Cenote Cave", True, 2, None), ("sp-lightning-rod", "Lightning Rod", False, 2, 2),
        ("sp-wattsons-pylon", "The Pylon", False, 2, None)], d
    assert abs(d[0]["x"] - 20.375) < 0.01 and abs(d[0]["y"] - 69.69) < 0.01, d[0]
    assert SCAN.ranked_drops("SP", []) is None
    # Broken Moon has POI centres only: a drop far from every centre gets no name (as landings)
    far = SCAN.ranked_drops("BM", [(1.0, [one(99.0, 99.0)]), (2.0, [one(99.0, 99.0)])])
    assert far[0]["poi"] is None and far[0]["poiName"] is None, far


def test_mode_from_playlist_emblem():
    """The playlist emblem at the top right (pubs: red "unranked" emblem, Wildcard: teal) gives a game its mode when
    nothing else does (games[].modeSeen); signs that disagree, or another playlist's emblem, leave it unlabelled.
    Ranked (RP panel) and scrims (drop screen) keep their old rules; a label set by hand still wins."""
    import numpy as np
    from PIL import Image
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD
    import pcs_scan as SCAN
    from pcs_recorder import labels
    E = HUD.ModeEmblem
    modes = {m: k for k, m, _, _ in E.T if m}
    assert set(modes) == {"pubs", "wildcard"} and len(E.T) >= 5, [(k, m) for k, m, _, _ in E.T]
    rng = np.random.default_rng(3)

    def scene():
        img = np.full((1440, 2560, 3), 90, np.uint8)
        img[:300, 2160:] = rng.integers(60, 200, (300, 400, 3), dtype=np.uint8)
        return img

    def emblem(img, key, y, x):
        _, _, rgb, mask = next(e for e in E.T if e[0] == key)
        h, w = E.SIZE
        big = np.asarray(Image.fromarray(rgb.astype(np.uint8)).resize((w, h), Image.NEAREST))
        m = np.asarray(Image.fromarray(mask.astype(np.uint8) * 255).resize((w, h), Image.NEAREST)) > 0
        box = img[y:y + h, x:x + w]; box[m] = big[m]
        return img
    for mode, key in modes.items():
        for (y, x) in ((8, 2422), (10, 2420), (142, 2420)):          # in game, a few px off, waiting screen
            r = E.read(emblem(scene(), key, y, x))
            assert r and r[0] == key and r[1] == mode, (mode, y, x, r)
    other = next(k for k, m, _, _ in E.T if not m)
    r = E.read(emblem(scene(), other, 8, 2422))
    assert r and r[0] == other and r[1] is None, r
    for _ in range(5):
        assert E.read(scene()) is None
    assert E.read(np.zeros((1440, 2560, 3), np.uint8)) is None

    # per game: a vote of the reads in the game's window (from 150 s before its start to 150 s before the next)
    P, W = modes["pubs"], modes["wildcard"]
    reads = [(t, P, "pubs", 10.0) for t in (520, 600, 700, 900)] + [(t, W, "wildcard", 12.0) for t in (1500, 1600, 1700)]
    assert HUD.emblem_vote(reads, 500, 1350)[:2] == (P, "pubs")
    assert HUD.emblem_vote(reads, 1350, 9e9)[:2] == (W, "wildcard")
    assert HUD.emblem_vote(reads[:2], 0, 9e9)[:2] == (None, None)                       # two reads: not enough
    assert HUD.emblem_vote(reads, 0, 9e9)[:2] == (None, None)                           # 4 against 3: no majority

    def game(t, **kw):
        g = SCAN.new_game(t, "SP"); g.update(kw); return g
    games = [game(650, select={"tFirst": 650, "tLast": 680, "ranked": False, "squad": []}),
             game(1550), game(3000, banner={"mode": "pubs", "map": "SP"}),
             game(4000, banner={"mode": "pubs", "map": "SP"}),
             game(5000), game(6000, drop={"spots": [], "tLast": 6000}),
             game(7000, select={"tFirst": 7000, "tLast": 7030, "ranked": True, "squad": []})]
    reads += [(t, W, "wildcard", 12.0) for t in (3900, 3950, 4100, 4200)]              # banner pubs vs emblem wildcard
    reads += [(t, other, None, 15.0) for t in (4900, 5000, 5100)]                      # another playlist
    reads += [(t, P, "pubs", 9.0) for t in (5900, 6000, 6100, 7000, 7100, 7200)]      # scrim drop / ranked select
    rank = [(t, True) for t in range(7000, 7100, 10)]
    SCAN.timeline(games, [], rank=rank, emblem=reads)
    got = [(g["mode"], g["modeSeen"]["mode"], g["modeSeen"]["conflict"]) for g in games]
    assert got == [("pubs", "pubs", False), ("wildcard", "wildcard", False), ("pubs", "pubs", False),
                   ("unknown", None, True), ("unknown", None, False), ("scrim", "scrim", False),
                   ("unknown", None, True)], got
    assert games[0]["modeSeen"]["from"] == ["emblem"] and games[0]["modeSeen"]["emblemReads"] == {P: 4}
    assert games[2]["modeSeen"]["from"] == ["banner"] and games[4]["modeSeen"]["emblem"] == other
    assert games[6]["modeSeen"]["from"] == ["badge", "emblem", "select"], games[6]["modeSeen"]
    # the RP panel alone keeps ranked; the banner's RANKED word now counts too
    g1, g2 = game(100), game(900, banner={"mode": "ranked", "map": "ED"})
    SCAN.timeline([g1, g2], [], rank=[(t, True) for t in range(100, 400, 10)])
    assert (g1["mode"], g2["mode"]) == ("ranked", "ranked") and g1["modeSeen"]["from"] == ["badge"], (g1["modeSeen"], g2["modeSeen"])
    g4 = game(4950, select={"tFirst": 4950, "tLast": 4980, "ranked": True, "squad": []})
    SCAN.timeline([g4], [], emblem=[r for r in reads if r[1] == other])                # rank badge read as another emblem
    assert g4["mode"] == "ranked" and not g4["modeSeen"]["conflict"], g4["modeSeen"]
    g3 = game(100)
    SCAN.timeline([g3], [], mode="scrim", emblem=reads)                                 # --mode still wins
    assert g3["mode"] == "scrim"

    # labels: pubs / wildcard reach the block label, with the sign that told it; by hand wins
    labels.FILE.unlink(missing_ok=True)
    folder = TMP / f"emb-{_uniq()}"
    folder.mkdir()
    pa, pb = str(folder / "a.mp4"), str(folder / "b.mp4")
    sa = {"games": [{"mode": "pubs", "modeSeen": {"mode": "pubs", "from": ["emblem"]}}]}
    sb = {"games": [{"mode": "unknown", "modeSeen": {"mode": None, "from": ["banner", "emblem"], "conflict": True}}]}
    r = labels.explain_block([pa, pb], [sa, sb])
    assert r["label"] == "pubs" and r["source"] == "scan" and "playlist emblem" in r["why"], r
    sw = {"games": [{"mode": "wildcard", "modeSeen": {"mode": "wildcard", "from": ["banner", "emblem"]}}]}
    assert labels.explain_block([pa, pb], [sa, sw])["label"] == "wildcard"
    assert labels.explain(pb, sb)["label"] is None
    labels.set_label(pa, "ranked")
    assert labels.explain_block([pa, pb], [sa, sw]) == {"label": "ranked", "source": "hand", "why": "set by hand"}
    labels.FILE.unlink(missing_ok=True)
    # the ranked banner since 17 Nov 2026 says "RANKED - DROPZONE" (one wide word): taught from 18 Nov
    dz = "e4aaee077777f57a4aa8a055553954acea8a055552954aeecca655552956eaecca657552976eeee8a057574934eeaa8a056574934aaaa8a055544934aaaaee075747f17b2aaee065747617"
    assert HUD.Banner.near(dz, 14.05, HUD.BANNER_T["mode"]) == "ranked"

def _own_put(HUD, img, font, text, x_end=None, x_start=None, gap=2):
    """Draws a number of the own-stats strip with the reader's own digit shapes ('S' small white, 'B' big white,
    'K' dark knocks digits), ending at x_end or starting at x_start. -> (first x, last x)."""
    import numpy as np
    from PIL import Image
    y0, h = {"S": (135, 17), "B": (133, 22), "K": (136, 16)}[font]
    labels, shapes, widths = HUD.OwnStats.T[font]
    gs = []
    for ch in text:
        i = list(labels).index(ch); g = shapes[i].reshape(18, 12)
        gs.append(np.asarray(Image.fromarray((g * 255).astype(np.uint8)).resize((int(round(widths[i])), h), Image.BILINEAR), np.float32) / 255)
    x = x_start if x_start is not None else x_end - sum(g.shape[1] for g in gs) - gap * (len(gs) - 1); x0 = x
    for g in gs:
        box = img[y0:y0 + h, x:x + g.shape[1]].astype(np.float32); ink = g[..., None]
        img[y0:y0 + h, x:x + g.shape[1]] = (box * (1 - ink) + (20 if font == "K" else 255) * ink).astype(np.uint8)
        x += g.shape[1] + gap
    return x0, x - gap


def test_squads_left_counter():
    """The number in front of "SQUADS LEFT" is read digit by digit; per game it only goes down, and a value
    counts once it was read twice, so one bad read never moves it."""
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD
    assert set("0123456789") <= {d for d, _ in HUD.SquadsLeft.T}

    def cells(digit):                                                # a table shape back to a 22 x 14 picture
        bits = next(t for d, t in HUD.SquadsLeft.T if d == digit)
        g = np.array([(bits >> (191 - i)) & 1 for i in range(192)], np.uint8).reshape(16, 12)
        from PIL import Image
        return np.asarray(Image.fromarray(g * 255).resize((14, 22), Image.NEAREST)) > 127

    def hud(number, words=True):
        img = np.full((1440, 2560, 3), 40, np.uint8)
        if words:
            for x in range(2140, 2286, 16): img[77:99, x:x + 4] = 255        # stands in for the words: right place, right density
            img[77:99, 2288:2292] = 255
        x = 2130
        for ch in reversed(str(number)):
            img[77:99, x - 14:x][cells(ch)] = 255; x -= 18
        return img
    for n in (20, 17, 13, 9, 4, 1, 58, 36):
        assert HUD.SquadsLeft.read(hud(n)) == n, (n, HUD.SquadsLeft.read(hud(n)))
    assert HUD.SquadsLeft.read(hud(14, words=False)) is None             # no "SQUADS LEFT" next to it: not the counter
    assert HUD.SquadsLeft.read(np.full((1440, 2560, 3), 250, np.uint8)) is None
    reads = [(10, 20), (11, 20), (30, 19), (31, 19), (40, 7), (50, 18), (52, 18), (60, 19), (70, 17), (300, 16), (310, 17), (311, 17),
             (500, 20), (501, 20)]
    assert HUD.squads_timeline(reads, 0, 400) == [[10, 20], [30, 19], [50, 18], [310, 17]], HUD.squads_timeline(reads, 0, 400)
    assert HUD.squads_timeline(reads, 400, 900) == [[500, 20]]

    # The player's own strip under it: kills (skull), assists (handshake), knocks (dark digits on a white plate,
    # ranked) and damage (its own plate, digits ending at x = 2336). Nothing is at a fixed place: each number is found
    # next to its icon. Synthetic strips: icons as plain blocks, digits drawn from the 'strip' shapes of the table.
    O = HUD.OwnStats
    assert set("0123456789") <= set(O.T["S"][0]) and set("0123456789") <= set(O.T["B"][0]), "digit shapes missing"
    put = lambda *a, **k: _own_put(HUD, *a, **k)

    def strip(kills=None, assists=None, knocks=None, damage=None, font="B", plate=40):
        img = np.full((1440, 2560, 3), plate, np.uint8)
        if damage is None: return img
        d0, _ = put(img, "S", str(damage), x_end=2336)
        img[132:156, d0 - 40:d0 - 3] = 255                                      # damage icon, 37 x 24
        left = d0 - 70
        if knocks is not None:                                                    # white plate, dark icon, dark digits
            img[126:162, left - 105:left] = 250
            img[131:157, left - 80:left - 44] = 20
            put(img, "K", str(knocks), x_start=left - 41)
            left -= 125
        if kills is not None:
            a0 = left - 20 - 15 * len(str(assists))                              # assists digits end 20 px before
            put(img, font, str(assists), x_start=a0)
            img[132:157, a0 - 41:a0 - 3] = 255                                   # handshake, 38 x 25
            k0, _ = put(img, font, str(kills), x_end=a0 - 41 - 24)              # kills end 24 px before the handshake
            img[132:157, k0 - 34:k0 - 9] = 255                                   # skull, 25 x 25, 9 px before
        return img

    assert O.read(strip()) == {}
    assert O.read(np.full((1440, 2560, 3), 250, np.uint8)) == {}
    assert O.read(strip(damage=54)) == {"damage": 54}                                         # damage only
    assert O.read(strip(knocks=2, damage=160)) == {"knocks": 2, "damage": 160}                # knocks plate alone
    ranked = O.read(strip(kills=3, assists=1, knocks=2, damage=716))                          # ranked: all four
    assert ranked == {"kills": 3, "assists": 1, "knocks": 2, "damage": 716}, ranked
    wide = O.read(strip(kills=12, assists=10, knocks=6, damage=2051))                         # the group shifts left
    assert wide == {"kills": 12, "assists": 10, "knocks": 6, "damage": 2051}, wide
    pubs = O.read(strip(kills=2, assists=0, damage=589, font="S"))                            # pubs: no knocks, small digits
    assert pubs == {"kills": 2, "assists": 0, "damage": 589}, pubs
    bright = O.read(strip(kills=4, assists=3, knocks=4, damage=1154, plate=150))              # bright scene behind the plates
    assert bright == {"kills": 4, "assists": 3, "knocks": 4, "damage": 1154}, bright
    img = strip(kills=3, assists=1, knocks=2, damage=716)
    img[135:152, 2310:2318] = 255                                                             # a damage digit smudged
    assert "damage" not in O.read(img) and O.read(img)["kills"] == 3                          # doubtful = no number
    img = strip(kills=3, assists=1, knocks=2, damage=716)
    sk = np.where((img[140, :2100] == 255).all(1))[0]
    img[132:157, sk[0]:sk[0] + 25] = 40                                                       # no skull: no kills
    assert "kills" not in O.read(img) and O.read(img)["assists"] == 1

    # About 2 s after a number changes the strip flashes red: plates dark red (the knocks plate bright red), icons
    # saturated red or pink instead of white, digits still white. Read again with the icons taken on the red channel.
    def flash(kills=None, assists=None, knocks=None, damage=None, icon=(245, 5, 15), plate=(130, 0, 0), font="B"):
        img = np.zeros((1440, 2560, 3), np.uint8); img[:] = plate
        d0, _ = put(img, "S", str(damage), x_end=2336)
        img[132:156, d0 - 40:d0 - 3] = icon                                     # damage icon, red
        left = d0 - 70
        if knocks is not None:
            img[126:162, left - 105:left] = (250, 0, 0)                           # bright red plate, dark icon and digits
            img[131:157, left - 80:left - 44] = 20
            put(img, "K", str(knocks), x_start=left - 41)
            left -= 125
        if kills is not None:
            a0 = left - 20 - 15 * len(str(assists))
            put(img, font, str(assists), x_start=a0)
            img[132:157, a0 - 41:a0 - 3] = icon                                  # handshake
            k0, _ = put(img, font, str(kills), x_end=a0 - 41 - 24)
            img[132:157, k0 - 34:k0 - 9] = icon                                  # skull
        return img
    assert HUD.OwnStatsRed.flash(flash(kills=3, assists=1, knocks=2, damage=716))
    assert O._read(flash(kills=3, assists=1, knocks=2, damage=716)) == {}                                # the old reader: nothing
    red = O.read(flash(kills=3, assists=1, knocks=2, damage=716))
    assert red == {"kills": 3, "assists": 1, "knocks": 2, "damage": 716}, red
    pink = O.read(flash(kills=12, assists=10, knocks=6, damage=2051, icon=(250, 120, 130), plate=(90, 10, 10)))   # fading out
    assert pink == {"kills": 12, "assists": 10, "knocks": 6, "damage": 2051}, pink
    assert O.read(flash(damage=164)) == {"damage": 164}
    img = flash(kills=3, assists=1, knocks=2, damage=716)
    img[135:152, 2310:2318] = 255                                                                        # a digit smudged
    assert "damage" not in O.read(img)                                                                   # still no guess
    img = flash(damage=716); img[132:156, 2230:2296] = (130, 0, 0)                                       # no red icon
    assert O.read(img) == {} and not HUD.OwnStatsRed.flash(img)
    assert O.read(np.full((1440, 2560, 3), (200, 0, 0), np.uint8)) == {}                                # red screen, no strip
    assert (HUD.OwnStatsRed.FLASH_X, O.ALIGN, O.TRIM) == ((2235, 2291), 1, 0)                         # 16:9: unchanged

    # the final value of a game: the value of the last two reads, which must agree; values read twice never go down
    R = [(t, 1) for t in range(10, 20)] + [(20, 7)] + [(t, 2) for t in range(30, 50)] + [(50, 9), (51, 9), (52, 9)]
    assert HUD.stat_final(R, 0, 100) == (9, 50, 52, False), HUD.stat_final(R, 0, 100)
    assert HUD.stat_final(R + [(53, 12)], 0, 100) is None                    # grew in the last second, read once: unknown
    assert HUD.stat_final(R + [(53, 5), (54, 5)], 0, 100) is None            # went down: something was misread
    assert HUD.stat_final(R[:-2], 0, 100) is None and HUD.stat_final(R, 60, 100) is None
    assert HUD.stat_final(R, 0, 100, end=53) == (9, 50, 52, False)
    assert HUD.stat_final(R, 0, 100, end=80) is None                         # stopped being read long before the strip did
    # damage (coach's decision): a last value read once counts when it is above every earlier read and at most
    # SINGLE_JUMP above the read before it; the result says it rests on a single read
    D = [(t, 300) for t in range(10, 20)] + [(20, 340), (21, 340), (22, 375)]
    J = HUD.SINGLE_JUMP
    assert HUD.stat_final(D, 0, 100, None, J) == (375, 22, 22, True), HUD.stat_final(D, 0, 100, None, J)
    assert HUD.stat_final(D, 0, 100) is None                                 # without the rule (kills, assists, knocks)
    assert HUD.stat_final(D[:-1] + [(22, 335)], 0, 100, None, J) is None     # lower than earlier reads: a misread
    assert HUD.stat_final(D[:-1] + [(22, 340 + J + 1)], 0, 100, None, J) is None   # implausible jump: a misread
    assert HUD.stat_final(D[:-3] + [(20, 900), (21, 340), (22, 375)], 0, 100, None, J) is None   # an earlier read was higher
    assert HUD.stat_final([(10, 50), (11, 80)], 0, 100, None, J) is None     # nothing confirmed before it
    assert HUD.stat_final(D, 0, 100, 40, J) is None                          # still refused: last read long before the strip's
    # in the scan: games[].own with kills / assists / knocks / damage (+ At, LastRead, damageSingleRead)
    import pcs_scan as SCAN
    own = [(t, {"kills": 1, "damage": 100 + t}) for t in range(10, 20)] + [(t, {"kills": 2, "assists": 1, "damage": 400}) for t in (40, 41, 42)]
    games = [{"tStart": 0.0, "drop": None, "map": "?", "select": {"tFirst": 0.0}}]
    SCAN.timeline(games, [], own=own)
    dr = games[0]["own"].pop("damageReads")                # change points of the damage reads + the last read (decision 35)
    assert dr == [[float(t), 100 + t] for t in range(10, 20)] + [[40, 400], [42, 400]], dr
    assert games[0]["own"] == {"kills": 2, "killsAt": 40, "killsLastRead": 42, "assists": 1, "assistsAt": 40, "assistsLastRead": 42,
                               "damage": 400, "damageAt": 40, "damageLastRead": 42, "damageSingleRead": False}, games[0]["own"]
    own += [(43, {"kills": 3, "assists": 1, "damage": 455})]                  # last second: damage and kills read once
    games = [{"tStart": 0.0, "drop": None, "map": "?", "select": {"tFirst": 0.0}}]
    SCAN.timeline(games, [], own=own)
    o = games[0]["own"]
    assert (o["damage"], o["damageAt"], o["damageSingleRead"]) == (455, 43, True) and "kills" not in o, o
    assert o["damagePrevReadAt"] == 42, o                   # where the sound check looks for the hits
    assert o["damageReads"][-2:] == [[40, 400], [43, 455]], o["damageReads"]
    # change points: one entry per new value, the last read added when the value didn't change
    assert SCAN.change_reads([(1, {"damage": 0}), (2, {"damage": 0}), (3, {}), (4, {"damage": 50}), (5, {"damage": 50}),
                              (6, {"damage": 50}), (9, {"damage": 80})], "damage", 0, 100) == [[1, 0], [4, 50], [9, 80]]
    assert SCAN.change_reads([(1, {"damage": 7}), (2, {"damage": 7})], "damage", 0, 100) == [[1, 7], [2, 7]]
    assert SCAN.change_reads([(1, {"damage": 7})], "damage", 5, 100) == [] and SCAN.change_reads(None, "damage", 0, 9) == []
    # the strip's third number (read as 'knocks') is Ranked "participation": the scan keeps 'knocks' (contract) and adds
    # the same value under its right name
    own = [(t, {"kills": 1, "knocks": 2, "damage": 300}) for t in (50, 51)]
    games = [{"tStart": 0.0, "drop": None, "map": "?", "select": {"tFirst": 0.0}}]
    SCAN.timeline(games, [], own=own)
    o = games[0]["own"]
    assert (o["knocks"], o["knocksAt"], o["knocksLastRead"]) == (2, 50, 51), o
    assert (o["participation"], o["participationAt"], o["participationLastRead"]) == (2, 50, 51), o
    # coach, 15 Dec 2026: the number is "team assists" (squad kills without the player); 'knocks' and 'participation'
    # stay as legacy names with the same value
    assert (o["teamAssists"], o["teamAssistsAt"], o["teamAssistsLastRead"]) == (2, 50, 51), o
    games = [{"tStart": 0.0, "drop": None, "map": "?", "select": {"tFirst": 0.0}}]
    SCAN.timeline(games, [], own=[(t, {"kills": 1, "damage": 300}) for t in (50, 51)])
    assert "participation" not in games[0]["own"] and "knocks" not in games[0]["own"]        # pubs: no third plate
    assert "teamAssists" not in games[0]["own"]


def test_game_end_time():
    """games[].tEndGame = the last in-game HUD read (ring clock, squads counter, own strip, full map) before the next
    game starts; the debug overlay alone does not count (it also shows in the firing range). tEnd is unchanged.
    Ring phases first seen after the next game started are dropped; a countdown ending after the game ended for
    this recording is marked endsAfterGame."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_scan as SCAN

    def s(t, ring=None, pos=True):          # [t, label, ring value, spectating, x, y, z, vel, fine, pre]
        return [t, 0, ring, False] + ([1.0, 2.0, 3.0] if pos else [None, None, None]) + [0.0, False, False]
    samples = [s(100, 300), s(400, 50), s(460, None), s(900, None)]           # game 1: ring read last at 400, then overlay only
    samples += [s(1000, 200), s(1100, 10)]                                       # game 2
    games = [{"tStart": 90.0, "tEnd": 90.0, "ring": [{"firstSeen": 100.0, "endsAt": 400.0}, {"firstSeen": 400.0, "endsAt": 450.0},
                                                      {"firstSeen": 960.0, "endsAt": 1100.0}]},
             {"tStart": 950.0, "tEnd": 950.0, "ring": []}]
    SCAN.game_ends(games, samples, squads=[(420, 5), (990, 20)], own=[(430, {"damage": 5}), (1150, {"kills": 1})])
    g1, g2 = games
    assert g1["tEnd"] == 90.0 and g1["tEndGame"] == 430.0, g1               # own strip at 430; overlay at 460 / 900 not
    assert g2["tEndGame"] == 1150.0, g2                                       # last game: no cap
    assert [r["firstSeen"] for r in g1["ring"]] == [100.0, 400.0]             # the phase at 960 is the next game's
    assert "endsAfterGame" not in g1["ring"][0] and g1["ring"][1]["endsAfterGame"] is True
    lone = [{"tStart": 5.0, "tEnd": 5.0}]
    assert SCAN.game_ends(lone, [], None, None)[0]["tEndGame"] == 5.0         # nothing read: ends where it starts


def _ring_frame(cur, nxt, decoy=None, seed=3):
    """A synthetic full-map frame (2560 x 1440): blotchy map art in the map square, red tint outside the current ring
    with a dark line on it, a see-through white disc for the next ring, optionally a purple disc (another map
    feature). Circles in screen px (x, y, r). No game picture: numbers only."""
    import numpy as np
    from scipy import ndimage
    rng = np.random.default_rng(seed)
    a = np.full((1440, 2560, 3), 30, np.float32)
    h, w = 1340, 1353
    blot = ndimage.gaussian_filter(rng.random((h, w)), 20)
    blot = (blot - blot.min()) / (np.ptp(blot) + 1e-9)
    navy, tan = np.array([25, 45, 60], np.float32), np.array([190, 150, 85], np.float32)
    m = (blot > 0.55)[..., None]
    art = np.where(m, tan, navy) + rng.normal(0, 6, (h, w, 3))
    for k in range(40):                        # white labels / icons
        y, x = rng.integers(20, h - 30), rng.integers(20, w - 120)
        art[y:y + 14, x:x + 90:6] = 235
    a[0:h, 604:604 + w] = art
    Y, X = np.mgrid[0:1440, 0:2560]
    if nxt:
        d = np.hypot(X - nxt[0], Y - nxt[1]) < nxt[2]
        a[d] = a[d] * 0.85 + 255 * 0.15
    if decoy:
        d = np.hypot(X - decoy[0], Y - decoy[1]) < decoy[2]
        a[d] = a[d] * 0.7 + np.array([150, 60, 230]) * 0.3
    if cur:
        dist = np.hypot(X - cur[0], Y - cur[1])
        out = (dist > cur[2])[..., None] & (X < 604 + w)[..., None] & (X >= 604)[..., None] & (Y < h)[..., None]
        a = np.where(out, a * 0.55 + np.array([200, 70, 50], np.float32) * 0.45, a)
        line = (np.abs(dist - cur[2]) < 2.5) & (X >= 604) & (X < 604 + w) & (Y < h)
        a[line] *= 0.3
    return np.clip(a, 0, 255).astype(np.uint8)


def test_ring_circles_on_full_map():
    """The ring reader finds the current ring (red tint outside) and the next ring (white see-through disc) on the
    full map, in map % through the map transform, and refuses a coloured disc of another map feature."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import numpy as np
    import pcs_ring
    M = pcs_ring.M_DEFAULT
    pct = lambda x, y, r: (x * M[0, 0] + M[2, 0], y * M[1, 1] + M[2, 1], r * M[0, 0])
    cur, nxt = (1500, 740, 410), (1580, 900, 200)
    r = pcs_ring.read(_ring_frame(cur, nxt, decoy=(1000, 400, 130)))
    for key, want in (("cur", cur), ("next", nxt)):
        got, exp = r[key], pct(*want)
        assert got, (key, r)
        assert abs(got["cx"] - exp[0]) < 0.5 and abs(got["cy"] - exp[1]) < 0.5 and abs(got["r"] - exp[2]) < 0.5, (key, got, exp)
    # first ring stage: no current ring on the map yet, the next ring alone (bigger than half the map, partly off it)
    r = pcs_ring.read(_ring_frame(None, (1350, 650, 560), decoy=(800, 1100, 150), seed=5))
    exp = pct(1350, 650, 560)
    assert r["cur"] is None and r["next"], r
    assert abs(r["next"]["cx"] - exp[0]) < 0.5 and abs(r["next"]["r"] - exp[2]) < 0.5, (r, exp)
    # nothing drawn: nothing read (the purple disc is not a ring)
    r = pcs_ring.read(_ring_frame(None, None, decoy=(1300, 700, 200), seed=7))
    assert r == {"cur": None, "next": None, "reveal": None}, r
    # a zoomed map is skipped
    assert pcs_ring.read(_ring_frame(cur, nxt), np.array([[0.05, 0], [0, 0.05], [-20, 0]])) is None
    # 4:3 stretched: the unzoomed map has the stretched layout's scale (scanner ST_MAP_M0); it is read, not skipped
    M43 = np.array([[100 / 1264, 0], [0, 100 / 1264], [-648 * 100 / 1264, -40 * 100 / 1264]])
    r = pcs_ring.read(_ring_frame(cur, nxt, decoy=(1000, 400, 130)), M43)
    assert r and r["cur"] and r["next"], r
    assert abs(r["cur"]["r"] - cur[2] * M43[0, 0]) < 0.5 and abs(r["next"]["r"] - nxt[2] * M43[0, 0]) < 0.5, r


def _green_disc(a, c, colour=(110, 255, 80), edge=0.22, fade=50):
    """A ring console reveal drawn on a frame: a see-through disc in `colour`, strongest at its edge and fading inwards
    over `fade` px (as the game draws the revealed ring; teal = another map feature). Numbers only."""
    import numpy as np
    Y, X = np.mgrid[0:1440, 0:2560]
    d = np.hypot(X - c[0], Y - c[1])
    al = np.where(d < c[2], 0.04 + (edge - 0.04) * np.clip(1 - (c[2] - d) / fade, 0, 1), 0)[..., None]
    return np.clip(a * (1 - al) + np.array(colour, np.float32) * al, 0, 255).astype(np.uint8)


def test_ring_console_disc_on_full_map():
    """The ring console's revealed ring: a green disc with a fade inwards, inside the next ring, read in map % with the
    current and next rings unchanged; a teal disc (another map feature) is not a reveal; a green disc as big as the next
    ring is not one either."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import numpy as np
    import pcs_ring
    M = pcs_ring.M_DEFAULT
    pct = lambda x, y, r: (x * M[0, 0] + M[2, 0], y * M[1, 1] + M[2, 1], r * M[0, 0])
    cur, nxt, rv = (1300, 700, 560), (1250, 760, 360), (1150, 820, 170)
    a = _green_disc(_ring_frame(cur, nxt, seed=3), rv)
    r = pcs_ring.read(a)
    assert r["cur"] and r["next"] and r["reveal"], r
    exp = pct(*rv)
    assert abs(r["reveal"]["cx"] - exp[0]) < 0.6 and abs(r["reveal"]["cy"] - exp[1]) < 0.6 and abs(r["reveal"]["r"] - exp[2]) < 0.6, (r["reveal"], exp)
    assert abs(r["next"]["r"] - pct(*nxt)[2]) < 0.5, r["next"]
    # a teal disc of the same look (team colour): no reveal
    r = pcs_ring.read(_green_disc(_ring_frame(cur, nxt, seed=3), rv, colour=(60, 230, 230)))
    assert r["next"] and r["reveal"] is None, r
    # no disc at all: no reveal
    assert pcs_ring.read(_ring_frame(cur, nxt, seed=4))["reveal"] is None


def test_ring_console_reveals_per_game():
    """games[].ringReveals: reads of one green disc grouped (first and last read, median circle, world units, the ring
    it shows = the round after the one running), a disc read once needs the feed's reveal line, other games' reads and
    games without reveals left alone."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_ring
    ring = [{'round': 1, 'kind': 'wait', 'endsAt': 175.0}, {'round': 1, 'kind': 'closing', 'endsAt': 440.0},
            {'round': 2, 'kind': 'wait', 'endsAt': 565.0}]
    c = lambda cx, cy, r: {'cx': cx, 'cy': cy, 'r': r}
    reads = [(300.0, 'ED', {'cur': None, 'next': c(50, 50, 30), 'reveal': c(40.0, 55.0, 15.0)}),
             (303.0, 'ED', {'cur': None, 'next': c(50, 50, 30), 'reveal': c(40.2, 55.1, 15.1)}),
             (330.0, 'ED', {'cur': None, 'next': c(50, 50, 30), 'reveal': None}),
             (500.0, 'ED', {'cur': c(50, 50, 30), 'next': c(40, 55, 15), 'reveal': c(45.0, 52.0, 8.0)}),   # once, with a feed line
             (520.0, 'ED', {'cur': c(50, 50, 30), 'next': c(40, 55, 15), 'reveal': c(20.0, 20.0, 6.0)}),   # once, no line: dropped
             (2500.0, 'ED', {'cur': None, 'next': None, 'reveal': c(1, 1, 1)})]
    games = [{'map': 'ED', 'tStart': 100.0, 'ring': ring, 'ringIntel': [{'t': 280.0}, {'t': 490.0}]},
             {'map': 'ED', 'tStart': 2000.0, 'ring': []}]
    pcs_ring.attach_reveals(games, reads)
    rv = games[0]['ringReveals']
    assert [(e['t'], e['tLast'], e['reads'], e['stage'], e['ring'], e.get('feedAt')) for e in rv] ==         [(300.0, 303.0, 2, 1, 2, 280.0), (500.0, 500.0, 1, 2, 3, 490.0)], rv      # ring by size: 15 % = 2, 8 % = 3
    assert (rv[0]['cx'], rv[0]['cy'], rv[0]['r']) == (40.1, 55.05, 15.05) and rv[0]['mapR'] == rv[0]['r'], rv[0]
    assert rv[0]['rUnits'] == round(15.05 * pcs_ring.units_per_pct('ED')), rv[0]
    assert 'ringReveals' not in games[1]          # one read, no feed line in that game: not a reveal


def test_ring_ends_and_speed():
    """Per game: map-frame reads grouped by ring stage, the end circle of each ring (next ring shown during the round,
    or the current circle during the next round's wait), and the closing speed = radius drop / closing time."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_ring, pcs_hud
    ring = [{'round': 1, 'kind': 'wait', 'endsAt': 175.0, 'firstSeen': 100.0, 'firstV': 75},
            {'round': 1, 'kind': 'closing', 'endsAt': 440.0, 'firstSeen': 184.0, 'firstV': 256},
            {'round': 2, 'kind': 'wait', 'endsAt': 565.0, 'firstSeen': 445.0, 'firstV': 120},
            {'round': 2, 'kind': 'closing', 'endsAt': 665.0, 'firstSeen': 570.0, 'firstV': 95}]
    c = lambda cx, cy, r: {'cx': cx, 'cy': cy, 'r': r}
    reads = [(150.0, 'ED', {'cur': None, 'next': c(50.0, 50.0, 30.0)}),
             (151.0, 'ED', {'cur': None, 'next': c(50.1, 49.9, 30.1)}),
             (152.0, 'ED', {'cur': None, 'next': c(70.0, 20.0, 5.0)}),            # a misread: outvoted
             (500.0, 'ED', {'cur': c(50.05, 50.0, 30.05), 'next': c(55.0, 52.0, 15.0)}),
             (501.0, 'ED', {'cur': c(50.0, 50.05, 30.0), 'next': c(55.1, 52.0, 15.1)}),
             (600.0, 'ED', {'cur': c(52.0, 51.0, 22.0), 'next': c(55.0, 52.05, 15.0)}),
             (605.0, 'ED', {'cur': c(52.4, 51.2, 21.0), 'next': None}),          # closing: 0.2 % a second
             (610.0, 'ED', {'cur': c(52.8, 51.4, 20.0), 'next': None}),
             (2500.0, 'ED', {'cur': c(1, 1, 1), 'next': None})]                    # the next game's: left out
    games = [{'map': 'ED', 'tStart': 100.0, 'ring': ring}, {'map': 'ED', 'tStart': 2000.0, 'ring': []}]
    pcs_ring.attach(games, reads)
    g = games[0]
    st = [(e['stage'], e['phase']) for e in g['ringCircles']]
    assert st == [(1, 'wait'), (2, 'wait'), (2, 'closing')], st
    w1 = g['ringCircles'][0]
    assert 'r' not in w1 and 'mapR' not in w1 and w1['next']['r'] == 30.05 and abs(w1['conf'] - 2 / 3) < 0.01, w1
    w2 = g['ringCircles'][1]          # the review player's map reads {t, mapX, mapY, mapR}
    assert (w2['t'], w2['mapX'], w2['mapY'], w2['mapR'], w2['round']) == (500.0, w2['cx'], w2['cy'], w2['r'], 2), w2
    ends = {e['ring']: e for e in g['ringEnds']}
    assert ends[1]['from'] == ['current', 'next'] and ends[1]['agree'] and abs(ends[1]['r'] - 30.0) < 0.1, ends[1]
    assert abs(ends[2]['r'] - 15.0) < 0.1 and ends[2]['from'] == ['next'], ends[2]
    u = pcs_ring.units_per_pct('ED')
    assert u == pcs_hud.CAL['ED'][0] and ends[2]['rUnits'] == round(ends[2]['r'] * u), (u, ends[2])
    sp = {s['method']: s for s in g['ringSpeed']}
    assert abs(sp['closing']['unitsPerS'] - 0.2 * u) < 0.5 and sp['closing']['ring'] == 2, sp
    sp = [sp['ends']]
    assert len(sp) == 1 and sp[0]['ring'] == 2 and sp[0]['seconds'] == 100.0, sp
    assert abs(sp[0]['unitsPerS'] - (ends[1]['rUnits'] - ends[2]['rUnits']) / 100.0) < 0.2, sp
    assert [e['t'] for e in games[1]['ringCircles']] == [2500.0], games[1]


def test_ring_ends_checked_by_radius():
    """A ring end numbered one off (a ring phase the player never saw) is renumbered by its radius on that map, refused
    when it fits no ring or when that ring is already read; maps without radii, estimated rings (ring 4 on SP / BM)
    and rings past the table (5 and later) are left as numbered; the closing speed never pairs a renumbered end with
    the round-numbered countdowns."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_ring
    E = lambda k, r, reads=2: {'ring': k, 'cx': 50.0, 'cy': 50.0, 'r': r, 'reads': reads}
    assert pcs_ring.ring_by_end_radius(14.76, 'SP') == 2 and pcs_ring.ring_by_end_radius(7.97, 'SP') == 3
    assert pcs_ring.ring_by_end_radius(9.45, 'BM') == 3 and pcs_ring.ring_by_end_radius(30.88 * 1.07, 'ED') == 1
    assert pcs_ring.ring_by_end_radius(25.17, 'SP') == 0 and pcs_ring.ring_by_end_radius(30.88 * 1.09, 'ED') == 0
    assert pcs_ring.ring_by_end_radius(14.0, 'KC') is None and pcs_ring.ring_by_end_radius(14.0, None) is None
    assert pcs_ring.ring_by_end_radius(4.79, 'ED') == 4 and pcs_ring.ring_by_end_radius(4.06, 'SP') == 0   # SP ring 4: estimate
    assert pcs_ring.ring_end_checked(4, 'ED') and not pcs_ring.ring_end_checked(4, 'SP') and not pcs_ring.ring_end_checked(4, 'BM')
    assert not pcs_ring.ring_end_checked(5, 'ED') and not pcs_ring.ring_end_checked(1, 'KC')
    # 13 Dec 22.24 g1 (SP): "ring 2" 25.17 % fits no ring, "ring 3" 14.76 % is ring 2
    ends, bad = pcs_ring.check_ring_ends([E(1, 30.3), E(2, 25.17), E(3, 14.76)], 'SP')
    assert [(e['ring'], e['r'], e.get('renumberedFrom')) for e in ends] == [(1, 30.3, None), (2, 14.76, 3)], ends
    assert [(b['ring'], b['r'], b['why']) for b in bad] == [(2, 25.17, 'noRing')], bad
    # ED: "ring 3" with ring 2's radius while ring 2 is read too = refused; "ring 4" with ring 3's radius = ring 3
    ends, bad = pcs_ring.check_ring_ends([E(2, 15.2), E(3, 15.16), E(4, 9.37)], 'ED')
    assert [(e['ring'], e.get('renumberedFrom')) for e in ends] == [(2, None), (3, 4)], ends
    assert [(b['ring'], b['why'], b['fits']) for b in bad] == [(3, 'duplicate', 2)], bad
    # two entries moved to one ring: the one with more reads is kept
    ends, bad = pcs_ring.check_ring_ends([E(3, 15.1, 1), E(4, 15.2, 5)], 'ED')
    assert [(e['ring'], e['renumberedFrom']) for e in ends] == [(2, 4)] and bad[0]['ring'] == 3, (ends, bad)
    L = [E(2, 25.0), E(3, 14.0)]
    assert pcs_ring.check_ring_ends(L, 'KC') == (L, [])          # no radii for that map: as numbered
    # an estimated slot is never refused against: SP / BM "ring 4" fitting no ring kept as numbered; with ring 3's
    # radius it is ring 3 (one off like any other end)
    ends, bad = pcs_ring.check_ring_ends([E(1, 30.3), E(4, 3.0)], 'SP')
    assert ends == [E(1, 30.3), E(4, 3.0)] and bad == [] and pcs_ring.check_ring_ends([E(4, 2.0)], 'BM') == ([E(4, 2.0)], [])
    ends, bad = pcs_ring.check_ring_ends([E(1, 30.3), E(4, 7.97)], 'SP')
    assert [(e['ring'], e['r'], e.get('renumberedFrom')) for e in ends] == [(1, 30.3, None), (3, 7.97, 4)] and bad == [], ends
    ends, bad = pcs_ring.check_ring_ends([E(3, 7.97), E(4, 7.9)], 'SP')          # ring 3 already read: duplicate
    assert [e['ring'] for e in ends] == [3] and [(b['ring'], b['why'], b['fits']) for b in bad] == [(4, 'duplicate', 3)], bad
    # rings 5 and later (past the table): kept as numbered when they fit no ring; with ring 4's radius they are ring 4
    ends, bad = pcs_ring.check_ring_ends([E(3, 9.4), E(5, 2.4), E(6, 4.79)], 'ED')
    assert [(e['ring'], e['r'], e.get('renumberedFrom')) for e in ends] == [(3, 9.4, None), (4, 4.79, 6), (5, 2.4, None)], ends
    assert bad == [], bad
    # through attach: the rounds are numbered one too high (round 1 read as 2), so ring 1's end is "ring 2" and
    # ring 2's is "ring 3": renumbered; "ring 4" on SP is an estimated slot: kept as numbered. The 'ends' speed would
    # pair the renumbered ends with round 2's countdowns (440 - 175 = 265 s, really ring 1's): none
    ring = [{'round': 2, 'kind': 'wait', 'endsAt': 175.0}, {'round': 2, 'kind': 'closing', 'endsAt': 440.0},
            {'round': 3, 'kind': 'wait', 'endsAt': 565.0}, {'round': 4, 'kind': 'wait', 'endsAt': 900.0}]
    c = lambda cx, cy, r: {'cx': cx, 'cy': cy, 'r': r}
    reads = [(150.0, 'SP', {'cur': None, 'next': c(50.0, 50.0, 30.3)}),
             (160.0, 'SP', {'cur': None, 'next': c(50.0, 50.0, 30.3)}),
             (450.0, 'SP', {'cur': c(50.0, 50.0, 30.3), 'next': c(53.0, 49.0, 14.76)}),
             (455.0, 'SP', {'cur': c(50.0, 50.0, 30.3), 'next': c(53.0, 49.0, 14.76)}),
             (800.0, 'SP', {'cur': None, 'next': c(40.0, 40.0, 3.5)})]            # "ring 4": not checked on SP
    games = [{'map': 'SP', 'tStart': 100.0, 'ring': ring}]
    pcs_ring.attach(games, reads)
    E = [(e['ring'], e['r'], e.get('renumberedFrom')) for e in games[0]['ringEnds']]
    assert E == [(1, 30.3, 2), (2, 14.76, 3), (4, 3.5, None)], games[0]['ringEnds']
    assert 'ringEndsRefused' not in games[0] and 'ringSpeed' not in games[0], games[0]
    sp = pcs_ring.closing_speed([{k: v for k, v in e.items() if k != 'renumberedFrom'} for e in games[0]['ringEnds']], ring)
    assert [x['seconds'] for x in sp] == [265.0], sp        # what the renumbered ends would give if paired


def test_care_packages_use_revealed_rings():
    """The care-package ring check uses ringReveals (ring console discs) for the rings ringEnds lacks, numbered by
    radius on the map; a disc that fits no ring is not used; run again it replaces the earlier result."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_mapicons as I
    P = lambda n, x, y: {'n': n, 'mapX': x, 'mapY': y}
    g = {'map': 'SP', 'ringEnds': [{'ring': 1, 'cx': 50.0, 'cy': 50.0, 'r': 30.3}, {'ring': 2, 'cx': 40.0, 'cy': 50.0, 'r': 14.76}],
         'carePackages': [P(1, 38.0, 50.0), P(2, 70.0, 50.0), P(3, 36.0, 51.0)]}
    I.ring_check(g)
    a, b, c = g['carePackages']
    assert a['inRings'] == {'1': True, '2': True} and a['inNextRing'] and b['inNextRing'] is False, (a, b)
    assert c['nextRing'] == 3 and 'inNextRing' not in c, c
    assert g['carePackageRingCheck'] == {'checked': 2, 'inside': 1, 'checkedClosing': 3, 'insideClosing': 3}, g
    g['ringReveals'] = [{'ring': 3, 'cx': 37.0, 'cy': 51.0, 'r': 7.97, 'reads': 2},
                        {'ring': 2, 'cx': 10.0, 'cy': 10.0, 'r': 14.7, 'reads': 3},     # ring 2 is in ringEnds: not used
                        {'ring': 3, 'cx': 37.0, 'cy': 51.0, 'r': 5.6, 'reads': 1}]      # fits no ring on SP: not used
    I.ring_checks([g])
    a, b, c = g['carePackages']
    assert a['inRings'] == {'1': True, '2': True, '3': True} and b['inRings']['3'] is False, (a, b)
    assert c['inNextRing'] and c['nextRingDist'] == round(((36 - 37) ** 2 + (51 - 51) ** 2) ** 0.5 / 7.97, 2), c
    assert g['carePackageRingCheck'] == {'checked': 3, 'inside': 2, 'checkedClosing': 3, 'insideClosing': 3,
                                         'fromReveals': [3]}, g['carePackageRingCheck']
    assert 'carePackageRingCheck' not in I.ring_check({'carePackages': []})
    # a revealed ring 4 on SP (estimated radius, not checked): used by its own ring
    g = {'map': 'SP', 'ringEnds': [], 'carePackages': [P(4, 37.0, 51.0)],
         'ringReveals': [{'ring': 4, 'cx': 37.5, 'cy': 51.0, 'r': 4.2, 'reads': 2}]}
    I.ring_check(g)
    assert g['carePackages'][0]['inNextRing'] and g['carePackageRingCheck']['fromReveals'] == [4], g


def _icons_frame(care=(), other=(), red=(), dark=(), seed=4):
    """A synthetic full-map frame with map icons (numbers only, no game picture): care packages (a light diamond outline
    around the helmet drawn from pcs_mapicons.CARE_SIGNS), other diamonds (another glyph), red octagons (strongholds that
    can be taken) and dark octagons with a light outline (taken). Centres in screen px."""
    import numpy as np
    import pcs_mapicons as I
    rng = np.random.default_rng(seed)
    a = np.clip(rng.normal(70, 12, (1440, 2560, 3)), 0, 255).astype(np.float32)
    a[0:1340, 604:1957] = np.clip(a[0:1340, 604:1957] * [1.6, 0.8, 0.7], 0, 255)          # red-tinted map outside the ring
    for k in range(30):                                                                   # white labels
        y, x = rng.integers(40, 1300), rng.integers(620, 1800)
        a[y:y + 14, x:x + 90:6] = 235
    Y, X = np.mgrid[-30:31, -30:31]
    D = np.abs(X) + np.abs(Y)
    O = np.maximum(np.maximum(np.abs(X), np.abs(Y)), (np.abs(X) + np.abs(Y)) / np.sqrt(2))
    S = np.array([c == '#' for c in I.CARE_SIGNS]).reshape(I.G, I.G)
    k = 0.62 * 22
    gi = np.clip(((X + k) / (2 * k) * I.G).astype(int), 0, I.G - 1)
    gj = np.clip(((Y + k) / (2 * k) * I.G).astype(int), 0, I.G - 1)
    inside_sq = (np.abs(X) < k) & (np.abs(Y) < k)

    def put(cx, cy, mask, col):
        a[cy - 30:cy + 31, cx - 30:cx + 31][mask] = col
    for cx, cy, glyph in [(x, y, S) for x, y in care] + [(x, y, ~S[:, ::-1].T) for x, y in other]:
        put(cx, cy, D < 26, (40, 40, 40))
        put(cx, cy, (D >= 22) & (D < 25.5), (230, 230, 230))
        put(cx, cy, inside_sq & (D < 17) & glyph[gj, gi], (235, 235, 235))
    door = np.array([c == '#' for c in I.DOOR_SIGNS]).reshape(I.G, I.G)       # True = the red fill
    kd = 12.4
    di = np.clip(((X + kd) / (2 * kd) * I.G).astype(int), 0, I.G - 1); dj = np.clip(((Y + kd) / (2 * kd) * I.G).astype(int), 0, I.G - 1)
    in_door = (np.abs(X) < kd) & (np.abs(Y) < kd)
    for cx, cy in red:
        put(cx, cy, O < 21, (20, 20, 20)); put(cx, cy, O < 18, (233, 50, 85)); put(cx, cy, in_door & ~door[dj, di], (20, 20, 20))
    for cx, cy in dark:
        put(cx, cy, O < 22, (25, 25, 25)); put(cx, cy, (O >= 18) & (O < 19.5), (225, 225, 225))
        put(cx, cy, in_door & ~door[dj, di], (190, 190, 190))
    return a.astype(np.uint8)


def test_map_icons_care_packages_and_strongholds():
    """Care packages (diamond with the helmet) and strongholds (red or dark octagon) are found on the full map, in map %
    through the map transform; another diamond icon (a survey beacon) and labels are not care packages."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_mapicons as I, pcs_ring
    M = pcs_ring.M_DEFAULT
    pct = lambda x, y: (x * M[0, 0] + M[2, 0], y * M[1, 1] + M[2, 1])
    care, other, red, dark = [(1000, 500), (1500, 900)], [(1200, 300), (800, 1000)], [(1300, 600)], [(900, 700)]
    r = I.read(_icons_frame(care, other, red, dark), M)
    got = sorted((round(c['px']), round(c['py'])) for c in r['care'])
    assert len(got) == 2 and all(abs(g[0] - w[0]) <= 2 and abs(g[1] - w[1]) <= 2 for g, w in zip(got, sorted(care))), r['care']
    c0 = min(r['care'], key=lambda c: c['px']); e = pct(1000, 500)
    assert abs(c0['x'] - e[0]) < 0.3 and abs(c0['y'] - e[1]) < 0.3 and c0['style'] == 'white' and c0['score'] >= I.CARE_MIN, c0
    st = sorted((s['state'], round(s['px']), round(s['py'])) for s in r['strongholds'])
    assert [s[0] for s in st] == ['available', 'unavailable'], st
    assert abs(st[0][1] - 1300) <= 2 and abs(st[0][2] - 600) <= 2 and abs(st[1][1] - 900) <= 3 and abs(st[1][2] - 700) <= 3, st
    # nothing there: nothing read
    assert I.read(_icons_frame(), M) == {'care': [], 'strongholds': []}


def test_map_icons_per_game():
    """Per game: reads of one place make one care package (seen count, first seen), numbered by the ring phases
    (1-2 after ring 1 starts closing, 3 in round 2, 4 in round 3), checked against the next ring's circle; reads before
    ring 1 starts closing are dropped; strongholds keep their last state; a taken one seen once only (never red) is not kept."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_mapicons as I
    ring = [{'round': 1, 'kind': 'wait', 'endsAt': 300.0}, {'round': 1, 'kind': 'closing', 'endsAt': 560.0},
            {'round': 2, 'kind': 'wait', 'endsAt': 690.0}, {'round': 2, 'kind': 'closing', 'endsAt': 790.0},
            {'round': 3, 'kind': 'wait', 'endsAt': 885.0}, {'round': 3, 'kind': 'closing', 'endsAt': 935.0}]
    ends = [{'ring': 2, 'cx': 50.0, 'cy': 50.0, 'r': 15.0}, {'ring': 3, 'cx': 52.0, 'cy': 48.0, 'r': 8.0}]
    cp = lambda x, y, st='white': {'care': [{'x': x, 'y': y, 'score': 0.8, 'style': st}], 'strongholds': []}
    sh = lambda x, y, st: {'care': [], 'strongholds': [{'x': x, 'y': y, 'state': st}]}
    reads = [(200.0, 'ED', cp(10.0, 10.0)),                            # before ring 1 starts closing: not a package
             (320.0, 'ED', {'care': [{'x': 45.0, 'y': 52.0, 'score': 0.8, 'style': 'white'},
                                     {'x': 70.0, 'y': 30.0, 'score': 0.8, 'style': 'white'}], 'strongholds': []}),
             (330.0, 'ED', cp(45.3, 51.8)), (600.0, 'ED', cp(45.1, 52.1, 'opened')),
             (650.0, 'ED', cp(53.0, 47.0)), (700.0, 'ED', cp(53.1, 47.2)),
             (400.0, 'ED', sh(30.0, 60.0, 'available')), (800.0, 'ED', sh(30.5, 60.2, 'unavailable')),
             (810.0, 'ED', sh(80.0, 80.0, 'unavailable')),             # taken, seen once, never red: dropped
             (820.0, 'ED', sh(10.0, 90.0, 'unavailable')), (830.0, 'ED', sh(10.1, 90.0, 'unavailable')),   # seen twice: kept
             (5000.0, 'ED', cp(20.0, 20.0))]                            # the next game's
    games = [{'map': 'ED', 'tStart': 100.0, 'ring': ring, 'ringEnds': ends}, {'map': 'ED', 'tStart': 4000.0, 'ring': []}]
    I.attach(games, reads)
    P = games[0]['carePackages']
    assert [(p['n'], p['seenCount'], p['t']) for p in P] == [(1, 3, 320.0), (2, 1, 320.0), (3, 2, 650.0)], P
    a, b, c = P
    assert a['openedAt'] == 600.0 and a['styles'] == ['white', 'opened'] and a['nSure'], a
    assert a['nextRing'] == 2 and a['inNextRing'] and abs(a['mapX'] - 45.1) < 0.01, a
    assert b['inNextRing'] is False and c['nextRing'] == 3 and c['inNextRing'] and c['nSure'], (b, c)
    assert a['inRings'] == {'2': True, '3': True} and b['inRings'] == {'2': False, '3': False}, (a, b)
    assert games[0]['carePackageRingCheck'] == {'checked': 3, 'inside': 2, 'checkedClosing': 1, 'insideClosing': 1}, games[0]['carePackageRingCheck']
    S = games[0]['strongholds']
    assert len(S) == 2 and S[0]['state'] == 'unavailable' and S[0]['availableLast'] == 400.0 and S[0]['seenCount'] == 2, S
    assert S[1]['mapX'] == 10.05 and S[1]['state'] == 'unavailable' and 'availableLast' not in S[1], S
    assert [p['t'] for p in games[1]['carePackages']] == [5000.0] and games[1]['carePackages'][0]['nSure'] is False


def _card_frame(cards, dy=0):
    """Bottom-left squad cards (synthetic, rows as measured at 1440p): per card a white name at x 184, then a white
    health bar (alive) or a lime status line (dead). cards: list of (name row, 'alive' | 'dead', frame RGB, letters)."""
    import numpy as np
    a = np.full((1440, 2560, 3), 40, np.uint8)
    for y, state, col, n in cards:
        y += dy
        a[y - 12:y + 50, 70:110] = col                         # coloured frame next to the portrait
        for k in range(n):                                     # name: letters 3 px wide, 6 px apart
            a[y:y + 18, 184 + 9 * k:187 + 9 * k] = 235
        if state == 'alive':
            a[y + 27:y + 31, 186:330] = (150, 60, 230)         # shield
            a[y + 33:y + 43, 185:300] = 240                    # health
        elif state == 'dead':
            for k in range(22):
                a[y + 27:y + 44, 186 + 9 * k:190 + 9 * k] = (160, 196, 64)
    return a


def test_respawn_cards_and_events():
    """Squad cards: alive (bar) and dead (lime status line) are told apart; a teammate dead for a while and then alive
    again in the same game is a respawn; the player's own death = spectating, back in his own view = respawned."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_respawn as P
    teal, orange = (40, 200, 200), (240, 150, 30)
    cs = P.read_cards(_card_frame([(1058, 'alive', teal, 1), (1146, 'dead', orange, 10)]))    # a one-letter name too
    assert [c['state'] for c in cs] == ['alive', 'dead'] and abs(cs[0]['y'] - 1058) <= 3 and abs(cs[1]['y'] - 1146) <= 3, cs
    assert P.hue_name(cs[0]['hue']) == 'teal'
    rows = P.slot_rows([1058, 1059, 1146, 1147, 1146, 1058, 1240])          # the two rows read most (Wildcard: 1035 / 1149)
    assert rows == [1058.0, 1146.0] and P.slot_of(1150, rows) == 1 and P.slot_of(1100, rows) is None, rows
    assert P.read_cards(_card_frame([])) == []
    # the spectator layout puts the cards 85 px higher: read too, but such frames are dropped by own_view
    assert [c['state'] for c in P.read_cards(_card_frame([(1058, 'dead', teal, 4)], dy=-85))] == ['dead']
    A = lambda: {'y': 1146, 'state': 'alive', 'hue': 35}
    D = lambda: {'y': 1146, 'state': 'dead', 'hue': 80}
    T0 = {'y': 1058, 'state': 'alive', 'hue': 180}
    reads = [(t, [dict(T0), D()], False) for t in range(100, 130)]
    reads += [(130, [dict(T0), A()], False)]                     # one odd read: not a respawn yet
    reads += [(t, [dict(T0), D()], False) for t in range(131, 140)]
    reads += [(t, [dict(T0), A()], None) for t in range(140, 150)]   # no ring read on these frames: nearest sample
    reads += [(t, [dict(T0), D()], True) for t in range(150, 160)]   # spectating: someone else's cards
    reads += [(t, [dict(T0), A()], True) for t in range(160, 170)]
    samples = [[float(t), 0, 60.0, t >= 150, 0, 0, 0, 0.0, False, False] for t in range(100, 170, 2)]
    games = [{'tStart': 90.0}, {'tStart': 1000.0}]
    P.attach(games, reads, samples)
    r = games[0]['respawns']
    assert len(r) == 1 and r[0]['t'] == 140 and r[0]['who'] == 'teammate' and r[0]['slot'] == 2, r
    assert r[0]['color'] == 'orange' and r[0]['deadSince'] == 100 and r[0]['lastDeadRead'] == 139, r
    # own death and respawn: spectator layout from 200 to 230, own view again at 236, then a fall from the dropship
    S = [[float(t), 0, 60.0, False, 0, 0, 3000, 0.0] for t in range(150, 200, 2)]
    S += [[float(t), 0, 60.0, True, None, None, None, None] for t in range(200, 232, 2)]
    S += [[float(t), 0, 60.0, False, 0, 0, 9000 - t, 1200.0 if t < 250 else 300.0] for t in range(236, 300, 2)]
    S += [[float(t), 0, 60.0, True, None, None, None, None] for t in range(300, 320, 2)]   # dies again: game over
    deaths, own = P.own_deaths(S, 100, 1000)
    assert deaths == [200.0, 300.0], deaths
    assert own == [{'t': 236.0, 'who': 'self', 'how': 'dropship', 'deadSince': 200.0}], own


def test_banner_pickup_and_beacon_from_status_lines():
    """A dead card's status line says where the banner is (shapes in pcs_banner.json 'status'): DEATHBOX RECOVERY,
    DELIVER TO BEACON (picked up), AWAITING RESPAWN (beacon used), RESPAWNING IN ss.cc (the mode's own respawn); a
    respawn gets bannerAt / banner / beaconAt from 2 reads in a row of each."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import numpy as np
    import pcs_respawn as P
    assert set(P.STATUS) >= {'box', 'held', 'awaiting', 'craft', 'respawning', 'timer'}
    for k in ('box', 'held', 'awaiting', 'craft'):
        m = np.zeros((17, 250), bool); m[:, 6:6 + P.SW] = P.STATUS[k]
        assert P.status_of(m) == k, k
    m = np.zeros((17, 250), bool); m[:, 6:6 + P.SW] = P.STATUS['respawning']; m[3:14, 190:200] = True
    assert P.status_of(m) == 'timer'                                          # the line runs on: a timer
    assert P.status_of(np.zeros((17, 250), bool)) is None
    noise = np.random.default_rng(1).random((17, 250)) > 0.5
    assert P.status_of(noise) is None                                         # grass, not words
    D = lambda t, st: (float(t), st)
    steps = P.banner_steps([D(100, 'box'), D(101, 'box'), D(105, 'held'), D(106, None), D(107, 'held'),
                            D(120, 'awaiting'), D(121, 'awaiting'), D(125, 'respawning')])
    assert steps == {'bannerAt': 105.0, 'banner': 'picked', 'beaconAt': 120.0}, steps
    steps = P.banner_steps([D(100, 'craft'), D(101, 'craft'), D(110, 'held'), D(111, 'held'), D(112, 'awaiting')])
    assert steps == {'bannerAt': 110.0, 'banner': 'crafted'}, steps                 # one awaiting read: not trusted
    assert P.banner_steps([D(1, 'timer'), D(2, 'timer')]) == {'modeRespawn': True}
    assert P.banner_steps([D(1, None), D(2, None)]) == {}


def _own_card_frame(state, tier=(40, 140, 240), shield=0, health=100, dx=0):
    """A 1440p frame with the player's own card bottom left: shield segments (25 points each, 63 px apart from x 236)
    over a white health bar (rows 1344..1359), or the knocked look (red name, thin yellow bleed-out bar)."""
    import numpy as np
    a = np.full((1440, 2560, 3), 40, np.uint8)
    a[1300:1370, 200:600] = (60, 52, 58)                                      # the card's dark plate
    x0 = 236 + dx
    if state == 'alive':
        for k in range(4):                                                    # 4 segments: dark when empty
            a[1328:1340, x0 + 63 * k:x0 + 63 * k + 58] = (70, 70, 75)
        full, part = divmod(shield, 25)
        for k in range(full): a[1328:1340, x0 + 63 * k:x0 + 63 * k + 58] = tier
        if part: a[1328:1340, x0 + 63 * full:x0 + 63 * full + round(58 * part / 25)] = tier
        a[1344:1360, x0:x0 + round(317 * health / 100)] = (250, 250, 250)
    else:
        a[1290:1316, x0:x0 + 160:3] = (230, 30, 30)                            # red name strokes
        a[1348:1356, x0:x0 + 300] = (200, 157, 0)
    return a


def test_own_bars_and_knocks():
    """The player's own card: tier, shield points and health are read from the bars; a knocked card (yellow bleed-out
    bar, red name) is told apart; per game, a knock needs 2 reads, menus inside it are fine, an alive card soon after =
    revived; bar values enter the timeline only when two reads agree."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_bars as B
    r = B.read_own(_own_card_frame('alive', (40, 140, 240), 50, 60))
    assert r['state'] == 'alive' and r['tier'] == 'blue' and abs(r['shield'] - 50) <= 1 and abs(r['health'] - 60) <= 1, r
    r = B.read_own(_own_card_frame('alive', (175, 45, 235), 88, 100, dx=3))   # the card shakes a few px when hit
    assert r['tier'] == 'purple' and abs(r['shield'] - 88) <= 2 and r['health'] == 100, r
    r = B.read_own(_own_card_frame('alive', (198, 196, 200), 50, 100))        # the white tier is a light grey
    assert r['tier'] == 'white' and r['shield'] == 50, r
    r = B.read_own(_own_card_frame('alive', None, 0, 30))
    assert r['tier'] is None and r['shield'] == 0 and abs(r['health'] - 30) <= 1, r
    pink = _own_card_frame('alive', None, 0, 100); pink[1344:1360, 236 + 100:236 + 317] = (249, 207, 208)
    assert B.read_own(pink)['health'] == 100                                  # pink health after a revive counts
    assert B.read_own(_own_card_frame('knocked')) == {'state': 'knocked', 'y': 1348}
    import numpy as np
    assert B.read_own(np.zeros((1440, 2560, 3), np.uint8)) is None
    # teammates: the bars under an alive card found by pcs_respawn.read_cards
    f = _card_frame([(1146, 'alive', (240, 150, 30), 8)])
    f[1146 + 24:1146 + 32, 185:420] = 40
    f[1146 + 24:1146 + 32, 185:185 + 42 + 39] = (40, 140, 240)                # 2 segments blue
    f[1146 + 33:1146 + 43, 185:420] = 40; f[1146 + 33:1146 + 43, 185:185 + 108] = 240    # health half full
    m = B.read_mates(f, [{'y': 1146, 'state': 'alive', 'hue': 35}])
    assert m[0]['tier'] == 'blue' and abs(m[0]['shield'] - 50) <= 1 and abs(m[0]['health'] - 50) <= 1, m
    # knocks per game
    K, A = {'state': 'knocked'}, {'state': 'alive', 'tier': 'blue', 'shield': 75, 'health': 100}
    reads = [(10, A), (11, K), (12, K), (13, None), (20, K), (22, A),        # knocked, a menu, revived
             (40, K), (41, A),                                               # one knocked read: not trusted
             (60, K), (61, K), (62, None)]                                   # never up again: died
    ks = B.own_knocks(reads, 0, 100)
    assert ks == [{'t': 11.0, 'end': 20.0, 'reads': 3, 'outcome': 'revived'},
                  {'t': 60.0, 'end': 61.0, 'reads': 2, 'outcome': 'died'}], ks
    tl = B.timeline([(1, A), (2, dict(A, shield=74)), (3, dict(A, shield=30)), (4, dict(A, shield=40)), (5, dict(A, shield=41)),
                     (6, K), (7, K), (8, dict(A, shield=0)), (9, dict(A, shield=0))])
    assert tl == [[1.0, 'blue', 75, 100], [4.0, 'blue', 40, 100], [6.0, 'knocked'], [8.0, 'blue', 0, 100]], tl
    games = [{'tStart': 0.0}, {'tStart': 50.0}]
    bar_reads = [(float(t), K if 11 <= t <= 13 else A, [{'y': 1058, 'tier': 'blue', 'shield': 75, 'health': 100}], False)
                 for t in range(5, 60)]
    B.attach(games, bar_reads, [])
    assert games[0]['ownKnocks'][0]['t'] == 11.0 and games[0]['ownKnocks'][0]['outcome'] == 'revived', games[0]
    st = games[0]['shieldTimeline']
    assert st['cols'] == ['t', 'tier', 'shield', 'health'] and st['self'][0] == [5.0, 'blue', 75, 100], st
    assert st['mates'] == [[[5.0, 'blue', 75, 100]]] and games[1]['ownKnocks'] == [], (st, games[1])


def test_ring_console_reveal_line():
    """pcs_hud.ring_reveal: the feed line "<name> revealed the next ring on map" (a squad member used a ring console)
    is told from other feed lines by the shape of its words (table in pcs_banner.json); ring_intel keeps one reveal per
    line even when the line was captured twice."""
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD
    T = HUD._ring_reveal_template()
    assert T is not None and T.shape == (14, 174)

    def line(words):                                     # a saved line picture: a name block, then the words
        a = np.full((22, 330, 3), 30, np.uint8)
        a[8:16, 6:60] = 235                                # stands in for the player's name
        a[4:18, 70:70 + words.shape[1]] = (120 + 100 * words)[..., None].astype(np.uint8)   # grey = white-letter strength
        return a
    assert HUD.ring_reveal(line(T)) >= 0.95
    rng = np.random.default_rng(5)
    other = (rng.random((14, 174)) > 0.6).astype(np.float32)          # some other words
    assert HUD.ring_reveal(line(other)) < HUD.RING_REVEAL_MIN
    assert HUD.ring_reveal(np.zeros((22, 100, 3), np.uint8)) == 0.0      # too short / empty: nothing
    lines = [{'t': 100.0}, {'t': 130.0, 'ringReveal': 0.9}, {'t': 139.0, 'ringReveal': 0.7}, {'t': 400.0, 'ringReveal': 0.8},
             {'t': 900.0, 'ringReveal': 0.8}]
    assert HUD.ring_intel(lines, 0, 800) == [{'t': 130.0}, {'t': 400.0}]


def test_ring_console_who_and_map_open():
    """Who used the console: "You revealed..." (the shape of "You", 74-77 px before the fixed words) = the recording
    player, a wider name = a teammate, a first word running into the picture's edge = unsure; ring_intel keeps the
    answer of the captures. Then: did the player open the full map within 15 s (coach, 5 Dec 2026, question 96; was
    20 s) (or while using the console)? A line
    seen while dead is the spectated player's feed (their "You")."""
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD, pcs_ring
    T, Y = HUD._ring_reveal_template(), HUD._you_template()
    assert Y is not None and Y.shape == (14, 28)

    def line(first, gap_to_words, x0=10):        # a saved line picture: first word, "revealed" block, the fixed words
        a = np.full((22, x0 + gap_to_words + 200, 3), 30, np.uint8)
        put = lambda x, w: a.__setitem__((slice(4, 18), slice(x, x + w.shape[1])), (120 + 100 * w)[..., None].astype(np.uint8))
        put(x0, first)
        blk = np.zeros((14, 40), np.float32); blk[3:11, ::3] = 1        # stands in for "revealed"
        put(x0 + gap_to_words - 45, blk)
        put(x0 + gap_to_words, T)
        return a
    assert HUD.ring_reveal(line(Y, 75)) >= 0.9
    assert HUD.ring_reveal_by(line(Y, 75)) == 'self'
    name = np.zeros((14, 70), np.float32); name[3:11, ::2] = 1
    assert HUD.ring_reveal_by(line(name, 118)) == 'mate'
    assert HUD.ring_reveal_by(line(name[:, :28], 75)) == 'mate'              # a short name: not the shape of "You"
    assert HUD.ring_reveal_by(line(name, 118, x0=0)) is None                 # runs into the picture's left edge
    lines = [{'t': 100.0, 'ringReveal': 0.9, 'ringRevealBy': 'self'}, {'t': 102.0, 'ringReveal': 0.8},
             {'t': 300.0, 'ringReveal': 0.9, 'ringRevealBy': 'mate'}, {'t': 301.0, 'ringReveal': 0.9, 'ringRevealBy': 'self'},
             {'t': 500.0, 'ringReveal': 0.9, 'ringRevealBy': 'mate'}]
    assert HUD.ring_intel(lines, 0, 1000) == [{'t': 100.0, 'by': 'self'}, {'t': 300.0}, {'t': 500.0, 'by': 'mate'}]
    # map opened? (map keyframe times from the scan's events)
    g = {'tStart': 0.0, 'tEndGame': 900.0, 'ownDeaths': [600.0, 800.0], 'respawns': [{'who': 'self', 't': 700.0}],
         'ringIntel': [{'t': 100.0, 'by': 'self'}, {'t': 200.0}, {'t': 300.0}, {'t': 590.0}, {'t': 650.0, 'by': 'self'},
                       {'t': 720.0}, {'t': 850.0}]}
    maps = [95.0, 96.0, 230.0, 780.0]
    pcs_ring.check_map_opens([g, {'tStart': 1000.0}], maps)
    got = [(x['t'], x['mapCheck'], x['mapOpenAt']) for x in g['ringIntel']]
    assert got == [(100.0, 'opened', 95.0), (200.0, 'notOpened', 230.0), (300.0, 'notOpened', 780.0), (590.0, 'died', 780.0),
                   (650.0, 'dead', 780.0), (720.0, 'notOpened', 780.0), (850.0, 'dead', None)], got
    assert g['ringIntel'][4].get('spectatedYou') and 'spectatedYou' not in g['ringIntel'][5]
    # the window: 15 s (question 96): a map opened 14 s after the line counts, 17 s after does not
    assert pcs_ring.MAP_OPEN_S == 15.0
    g2 = {'tStart': 0.0, 'tEndGame': 900.0, 'ringIntel': [{'t': 100.0}, {'t': 400.0}]}
    pcs_ring.check_map_opens([g2], [114.0, 417.0])
    assert [(x['mapCheck'], x['mapOpenAt']) for x in g2['ringIntel']] == [('opened', 114.0), ('notOpened', 417.0)]


def test_highlights_key_plays():
    """pcs_highlights: the player's own takedowns need two sources (kill line in his colour + kills number, a fight or
    damage); a line captured twice counts once; a kill line the kills number did not follow is not his; a knock and its
    kill are one enemy; chains of 8 s give multi-kills (3+), quick doubles (2 within 5 s), squad wipes (3 kills),
    clutches (2 enemies while last alive, fight won); Settings regroup them; best first."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_highlights as H
    assert H.parse_rules("8,3,5") == {'chainS': 8.0, 'multiMin': 3, 'doubleS': 5.0} == H.rules()
    assert H.parse_rules("") == H.rules() and H.parse_rules("x,y") == H.rules()
    assert H.parse_rules("99,1,40") == {'chainS': 30.0, 'multiMin': 2, 'doubleS': 30.0}
    # the kills plate only shows once above 0: reads of the strip without it before count as 0
    own = [(t, {'damage': 10}) for t in range(100, 110)] + [(t, {'kills': 1, 'damage': 80}) for t in range(112, 120)] + \
          [(120.0, {'kills': 7, 'damage': 80})] + [(t, {'kills': 3, 'damage': 200}) for t in range(124, 130)]
    assert H.counter_rises(own, 'kills', 0, 1e9) == [(112, 109, 1), (124, 119, 2)]      # one misread 7 never counts
    assert H.counter_rises(own + [(131.0, {'kills': 2}), (132.0, {'kills': 2})], 'kills', 0, 1e9) == []   # went down
    SQ = {'select': {'squad': [{'slot': 1, 'hue': 40, 'self': True}, {'slot': 2, 'hue': 180, 'self': False},
                               {'slot': 3, 'hue': 77, 'self': False}]}}
    def line(t, ev, hue=40, sig='a' * 36, weapon='r301', y=300):
        return {'t': float(t), 'y': y, 'event': ev, 'weapon': weapon, 'killer': {'side': 'squad', 'hue': hue},
                'victim': {'side': 'other'}, 'victimSig': sig}
    fight = lambda a, b, res='won': {'t0': a, 't1': b, 'result': res, 'ours': {'knocks': 1, 'kills': 1}}
    reads = lambda kills: [(float(t), {'kills': v, 'damage': 100 + 50 * v}) for t, v in kills]
    # two knocks 3 s apart (one captured twice), both killed: a quick double; the teammate's kill line is not ours
    lines = [line(200, 'knock', sig='1' * 36), line(202, 'knock', sig='3' * 36), line(203, 'knock', sig='2' * 36, weapon='flatline'),
             line(207, 'kill', sig='1' * 36), line(208, 'kill', sig='2' * 36, weapon='flatline'), line(209, 'kill', hue=180)]
    k = reads([(t, 0) for t in range(190, 206)] + [(t, 2) for t in range(210, 230)])
    g = {'tStart': 0.0, **SQ, 'fights': [fight(199, 209)]}
    td = H.takedowns(g, lines, k, 0, 1e9)
    assert [(e['t'], e['kind']) for e in td] == [(200, 'knock'), (203, 'knock'), (207, 'kill'), (208, 'kill')], td
    assert td[2]['sources'] == ['counter', 'damage', 'feed', 'fight']
    hl = H.find(td, g['fights'], [])
    assert len(hl) == 1 and hl[0]['kind'] == 'double' and hl[0]['count'] == 2 and hl[0]['t0'] == 200 and hl[0]['t1'] == 208
    assert hl[0]['gaps'] == [3.0, 4.0, 1.0] and hl[0]['kills'] == 2 and hl[0]['knocks'] == 2
    assert H.find(td, g['fights'], [], H.rules(8, 3, 2)) == []                            # stricter double: not one
    # a kill line in our colour while the kills number holds still around it: a teammate's (or misread), dropped
    still = reads([(t, 1) for t in range(290, 320)])
    assert H.takedowns(g, [line(300, 'kill')], still, 0, 1e9) == []
    # a single line with no second source never counts
    assert H.takedowns({'tStart': 0.0, **SQ}, [line(300, 'knock')], [], 0, 1e9) == []
    # kills the feed missed: the kills number + damage alone, three in a chain = multi-kill and squad wipe
    k3 = [(float(t), {'kills': 0, 'damage': 100}) for t in range(380, 392)] + \
         [(float(t), {'kills': 1, 'damage': 300}) for t in range(394, 398)] + \
         [(float(t), {'kills': 3, 'damage': 500}) for t in range(401, 410)]
    td3 = H.takedowns({'tStart': 0.0, **SQ}, [], k3, 0, 1e9)
    assert [e['sources'] for e in td3] == [['counter', 'damage']] * 3, td3
    h3 = H.find(td3, [], [])
    assert h3[0]['kind'] == 'wipe' and h3[0]['tags'] == ['multi', 'wipe'] and h3[0]['count'] == 3
    assert h3[0]['score'] > hl[0]['score']
    # clutch: two enemies while no teammate card is alive, in a fight that ends won
    bars = [(float(t), {'state': 'alive'}, [{'y': 1}, {'y': 2}], False) for t in range(500, 510)] + \
           [(float(t), {'state': 'alive'}, [], False) for t in range(510, 530)]
    assert H.last_alive(bars, 0, 1e9) == [[510.0, 529.0]]
    tdc = [{'t': 515.0, 'kind': 'knock', 'sources': ['feed', 'fight']}, {'t': 519.0, 'kind': 'knock', 'sources': ['feed', 'fight']},
           {'t': 522.0, 'kind': 'kill', 'sources': ['counter', 'fight']}]
    assert [h['tags'] for h in H.find(tdc, [fight(512, 524, 'lost')], [[510.0, 529.0]])] == [['double']]   # lost: no clutch
    hc = H.find(tdc, [fight(512, 524)], [[510.0, 529.0]])
    assert hc[0]['kind'] == 'clutch' and hc[0]['tags'] == ['double', 'clutch'] and 'cards' in hc[0]['sources'] and hc[0]['t0'] == 510.0
    # attach adds the fields to every game and never breaks a scan
    games = [{'tStart': 0.0, **SQ, 'fights': [fight(199, 209)]}, {'tStart': 1000.0}]
    H.attach(games, lines, k, [])
    assert games[0]['highlights'][0]['kind'] == 'double' and games[1]['highlights'] == [] and games[1]['takedowns'] == []
    bad = [{'tStart': 0.0, 'select': 'broken'}]
    H.attach(bad, lines, k, [])
    assert bad[0]['highlights'] == [] and 'highlightsError' in bad[0]


def test_highlights_new_line_same_second():
    """17 Nov 2045 / 2048 (21 Nov 2026): two knocks by the player with one weapon on two enemies, 3 s apart. When the
    second came in at the top of the feed, the first was captured in the same second further down: the second is a
    new line (lines never move up), not the first captured again. Both count: a quick double."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_highlights as H
    SQ = {'select': {'squad': [{'slot': 1, 'hue': 40, 'self': False}, {'slot': 2, 'hue': 177, 'self': True},
                               {'slot': 3, 'hue': 75, 'self': False}]}}
    v1, v2 = 'c0807f9eaeddbfffddffff5dbfff5fbfff5f', '800880ff67fffffefffde6fffc267f002001'      # the two names
    def knock(t, y, sig, hue=180):
        return {'t': float(t), 'y': y, 'event': 'knock', 'weapon': 'car', 'arrow': True,
                'killer': {'side': 'squad', 'hue': hue}, 'victim': {'side': 'other'}, 'victimSig': sig}
    lines = [knock(2045, 288, v1), knock(2046, 288, None, 179), knock(2047, 373, 'c0807fceac7fbfffddfbff5dbfff5ebfff5f', 183),
             knock(2048, 288, v2, 169), knock(2048, 458, 'c0807fce8c7fbfffddffff5dbfff5ebc1f0f', 164)]
    g = {'tStart': 0.0, **SQ, 'fights': [{'t0': 2043.0, 't1': 2055.0, 'result': 'won'}]}
    td = H.takedowns(g, lines, [], 0, 1e9)
    assert [(e['t'], e['kind']) for e in td] == [(2045.0, 'knock'), (2048.0, 'knock')], td
    hl = H.find(td, g['fights'], [])
    assert len(hl) == 1 and hl[0]['kind'] == 'double' and hl[0]['count'] == 2, hl
    # the first line captured again lower with a name read unlike (no capture of it below the new one): still one line
    again = [knock(2045, 288, v1), knock(2048, 330, v2)]
    assert [e['t'] for e in H.takedowns(g, again, [], 0, 1e9)] == [2045.0]


def test_fights_and_ring_damage():
    """pcs_fights: ring damage from the red screen edges and health ticks (shield untouched); fights from our squad's
    kill-feed lines, own knocks and hits: kills decide, the player's own death counts, a wiped squad lost; one line
    captured twice counts once; a name in a colour none of our squad has is not ours; third party = more enemy names
    than a squad, or shooting after every opponent died."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import numpy as np
    import pcs_fights as F
    a = np.zeros((1440, 2560, 3), np.uint8); a[...] = (90, 100, 110)
    assert F.read_storm(a) == (0.0, 0.0, 0.0, 0.0) and not F.storm_outside(F.read_storm(a))
    a[..., 0] = 230; a[..., 1] = 90; a[..., 2] = 60                            # red-orange haze everywhere
    assert F.storm_outside(F.read_storm(a))
    b = np.zeros((1440, 2560, 3), np.uint8); b[0:24] = (230, 90, 60)            # only the top strip: low health vignette
    assert not F.storm_outside(F.read_storm(b))
    A = lambda t, s, h: (float(t), {'state': 'alive', 'tier': 'blue', 'shield': s, 'health': h}, [], False)
    # ring: 3 health a tick for 8 reads, shield 50 untouched; a fight hit (shield) is not ring damage
    bars = [A(t, 50, 100) for t in range(100, 110)] + [A(110 + i, 50, 97 - 3 * i) for i in range(8)] +            [A(t, 50, 76) for t in range(118, 125)] + [A(125, 20, 76), A(126, 20, 76)]
    storm = [(float(t), (0.9, 0.9, 0.8, 0.7) if 111 <= t <= 117 else (0.0, 0.0, 0.0, 0.0)) for t in range(100, 127)]
    g = [{'tStart': 90.0, 'ring': [{'round': 1, 'kind': 'closing', 'firstSeen': 100.0, 'endsAt': 300.0}]}]
    F.attach(g, [], bars, storm)
    rd = g[0]['ringDamage']
    assert len(rd['segments']) == 1 and rd['segments'][0]['perTick'] == 3.0 and rd['segments'][0]['round'] == 1, rd
    assert 21 <= rd['measured'] <= 24 and rd['damage'] >= rd['measured'] and 6 <= rd['seconds'] <= 12, rd
    # ticks alone (no storm read), shield up: still ring; one or two drops: not
    g = [{'tStart': 90.0}]
    F.attach(g, [], [A(100 + i, 75, 100 - 3 * i) for i in range(6)], [])
    assert g[0]['ringDamage']['segments'] and g[0]['ringDamage']['segments'][0]['how'] == 'ticks'
    F.attach(g, [], [A(100, 75, 100), A(101, 75, 97), A(102, 75, 97)], [])
    assert g[0]['ringDamage']['segments'] == []
    # fights
    sq = lambda hue: {'side': 'squad', 'hue': hue}
    other = {'side': 'other'}
    sig1, sig2 = '0' * 36, 'f' * 36
    sig3 = '00ff' * 9
    line = lambda t, ev, k, v, ks=None, vs=None, y=290, w='r301': {'t': float(t), 'event': ev, 'weapon': w, 'killer': k,
                                                                     'victim': v, 'killerSig': ks, 'victimSig': vs, 'y': y}
    game = lambda: {'tStart': 0.0, 'tEndGame': 900.0, 'select': {'squad': [{'slot': 1, 'hue': 40, 'self': True},
                                                                            {'slot': 2, 'hue': 77}, {'slot': 3, 'hue': 179}]}}
    feed = [line(100, 'knock', sq(40), other, vs=sig1), line(103, 'knock', sq(40), other, vs=sig1, y=330),   # same line again, lower
            line(110, 'kill', sq(77), other, vs=sig1), line(112, 'knock', other, sq(179), ks=sig2),
            line(130, 'knock', sq(210), other, vs=sig3),                       # blue: none of us
            line(400, 'knock', other, sq(40), ks=sig3)]
    g = [game()]
    g[0]['ownKnocks'] = [{'t': 401.0, 'end': 420.0, 'reads': 10, 'outcome': 'died'}]
    g[0]['ownDeaths'] = [421.0]
    F.attach(g, feed, [A(t, 50, 100) for t in range(90, 140)], [])
    f1, f2 = g[0]['fights']
    assert (f1['ours'], f1['theirs'], f1['result']) == ({'knocks': 1, 'kills': 1}, {'knocks': 1, 'kills': 0}, 'won'), f1
    assert f1['opponents'] == 2 and not f1['thirdParty'] and f1['t0'] <= 100 <= 112 <= f1['t1'] < 130, f1
    assert f2['theirs'] == {'knocks': 1, 'kills': 1} and f2['result'] == 'lost', f2                     # he died in it
    assert F.verdict({'knocks': 3, 'kills': 0}, {'knocks': 1, 'kills': 0}) == 'won'
    assert F.verdict({'knocks': 1, 'kills': 0}, {'knocks': 0, 'kills': 0}) == 'won'      # any knock lead (decision 32)
    assert F.verdict({'knocks': 2, 'kills': 2}, {'knocks': 0, 'kills': 0}, wiped=True) == 'lost'
    # third party: a fourth enemy name in one fight
    sigs = ['0' * 36, 'f' * 36, '0f' * 18, 'f0' * 18]
    g = [game()]
    F.attach(g, [line(200 + 5 * k, 'knock', sq(77), other, vs=s_, w='w%d' % k) for k, s_ in enumerate(sigs)], [], [])
    f = g[0]['fights'][0]
    assert f['opponents'] == 4 and f['thirdParty'] and f['thirdPartyWhy'] == 'new enemy', f
    # shooting after every opponent we met died
    g = [game()]
    loud = np.full(int(400 / 0.05), -50.0, np.float32); loud[int(300 / 0.05):int(330 / 0.05)] = -10.0
    F.attach(g, [line(300, 'kill', sq(40), other, vs=sigs[0])], [], [], loud, 0.05)
    f = g[0]['fights'][0]
    assert f['result'] == 'won' and f['thirdParty'] and f['thirdPartyWhy'] == 'gunfire after opponents died', f


def test_fights_third_party_enemy_up_after_our_kill():
    """7 Nov 6300 (21 Nov 2026): we knock and kill one enemy; a second enemy knocks the player just after our kill (his
    line above ours in the same capture, or up to 5 s later) and keeps shooting. His name shape is close to the first enemy's (names are
    read over moving scenery), so the fight counts one opponent, yet he was still up: no 'gunfire after opponents
    died' third party. The same enemy line older than our kill (below it) leaves the rule as it was."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import numpy as np
    import pcs_fights as F
    sq = lambda hue: {'side': 'squad', 'hue': hue}
    other = {'side': 'other'}
    line = lambda t, ev, k, v, ks=None, vs=None, y=290, w='p2020': {'t': float(t), 'event': ev, 'weapon': w, 'killer': k,
                                                                     'victim': v, 'killerSig': ks, 'victimSig': vs, 'y': y}
    game = lambda: {'tStart': 0.0, 'tEndGame': 900.0, 'select': {'squad': [{'slot': 1, 'hue': 179}, {'slot': 2, 'hue': 76, 'self': True},
                                                                            {'slot': 3, 'hue': 39}]}}
    yani, bee = '0' * 36, 'ff' * 6 + '0' * 24                    # 48 points apart: read as one name
    assert F._bits(yani, bee) <= F.OPP_SAME_BITS
    loud = np.full(int(400 / 0.05), -50.0, np.float32); loud[int(304 / 0.05):int(330 / 0.05)] = -10.0
    def fight(bee_y, bee_t=304):
        g = [game()]
        feed = [line(296, 'knock', sq(73), other, vs=yani, y=287), line(bee_t, 'knock', other, sq(73), ks=bee, y=bee_y, w='car'),
                line(304, 'kill', sq(73), other, vs=yani, y=330)]
        F.attach(g, feed, [], [], loud, 0.05)
        assert len(g[0]['fights']) == 1, g[0]['fights']
        return g[0]['fights'][0]
    f = fight(288)                                                 # his knock is newer than our kill
    assert f['opponents'] == 1 and not f['thirdParty'], f
    f = fight(372)                                                 # older than our kill: every opponent met died
    assert f['thirdParty'] and f['thirdPartyWhy'] == 'gunfire after opponents died', f
    f = fight(288, 310)                                            # 6 s later: maybe a new squad, the rule stands
    assert f['thirdParty'] and f['thirdPartyWhy'] == 'gunfire after opponents died', f


def test_fights_even_rule_decision_32():
    """Coach's decision 32 (20 Nov 2026): a fight is even unless a side knocks; kills first, then any knock lead, then a
    large damage difference (damage dealt = the own damage number's rise during the fight, against damage taken). No
    knock and no large difference = even. The damage number read once, misread (going down) or not read = no figure."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_fights as F
    z = {'knocks': 0, 'kills': 0}
    k = lambda n, m=0: {'knocks': n, 'kills': m}
    assert F.KNOCK_LEAD == 1 and F.DAMAGE_LEAD == 100
    assert F.verdict(k(0, 1), k(3, 0)) == 'won' and F.decided_by(k(0, 1), k(3, 0)) == 'kills'     # kills first
    assert F.verdict(k(0), k(1), dealt=400, taken=0) == 'lost'                                  # then any knock
    assert F.verdict(k(2), k(1)) == 'won' and F.decided_by(k(2), k(1)) == 'knocks'
    assert F.verdict(z, z, dealt=180, taken=60) == 'won' and F.decided_by(z, z, dealt=180, taken=60) == 'damage'
    assert F.verdict(z, z, dealt=20, taken=150) == 'lost'
    assert F.verdict(k(1), k(1), dealt=0, taken=100) == 'lost'                                  # exactly the lead
    assert F.verdict(z, z, dealt=150, taken=60) == 'even' and F.decided_by(z, z, dealt=150, taken=60) == ''
    assert F.verdict(z, z, dealt=None, taken=500) == 'even'                                     # no figure: no damage rule
    assert F.verdict(k(3, 1), z, wiped=True) == 'lost' and F.decided_by(k(3, 1), z, wiped=True) == 'wiped'
    # damage dealt from the own stats strip: values read twice; the plate missing before the first read = 0
    reads = [(float(t), {'kills': 0}) for t in range(100, 104)] + [(float(t), {'damage': 0 if t < 110 else 75 if t < 120 else 230})
                                                         for t in range(104, 140)]
    vals = F.damage_values(reads, 90, 200)
    assert [v for _, _, v in vals] == [0, 75, 230], vals
    assert F.damage_dealt(vals, 108, 125) == 230 and F.damage_dealt(vals, 112, 115) == 0
    assert F.damage_dealt(vals, 112, 117) == 155                                                # DEALT_AFTER: 3 s later
    assert F.damage_dealt(vals, 50, 60) is None and F.damage_dealt([], 100, 110) is None
    assert F.damage_values(reads + [(140.0, {'damage': 99}), (141.0, {'damage': 99})], 90, 200) is None   # went down
    # through attach: a fight with hits only (no feed line, no knock) and a big damage lead = won; small = even
    A = lambda t, s, h: (float(t), {'state': 'alive', 'tier': 'blue', 'shield': s, 'health': h}, [], False)
    bars = [A(t, 75, 100) for t in range(100, 110)] + [A(110, 15, 100), A(111, 15, 100)] + \
           [A(t, 75, 100) for t in range(112, 130)]
    g = [{'tStart': 0.0, 'tEndGame': 900.0}]
    own = [(float(t), {'damage': 10 if t < 111 else 250}) for t in range(100, 130)]
    F.attach(g, [], bars, [], own_stats=own)
    f, = g[0]['fights']
    assert f['damageTaken'] == 60 and f['damageDealt'] == 240 and f['result'] == 'won' and f['decidedBy'] == 'damage', f
    own = [(float(t), {'damage': 10 if t < 111 else 90}) for t in range(100, 130)]
    F.attach(g, [], bars, [], own_stats=own)
    f, = g[0]['fights']
    assert f['damageDealt'] == 80 and f['result'] == 'even' and f['decidedBy'] == '', f
    F.attach(g, [], bars, [])                                                                    # no strip reads
    f, = g[0]['fights']
    assert f['damageDealt'] is None and f['result'] == 'even', f


def _usage_frame(item=None, bar=(40, 140, 240), p=0.4, tac=None, ult=None):
    """A frame with the heal panel (item icon + progress bar) and / or the ability icons bottom centre."""
    import numpy as np
    a = np.full((1440, 2560, 3), 60, np.uint8)
    if item:
        a[928:930, 1790:2200] = 235; a[1023, 1790:2200] = 235                   # the panel's frame lines
        a[991:1010, 1800:2172] = 25                                            # dark track
        a[991:1010, 1800:1800 + int(p * 372)] = bar                            # fill
        a[945:1012, 1640:1716] = 30
        if item == 'cell': a[958:998, 1660:1692] = (40, 60, 200)
        if item == 'battery': a[951:988, 1660:1692] = (40, 60, 200); a[990:1004, 1658:1696:3] = 240
        if item == 'medkit': a[956:1000, 1647:1708] = (210, 30, 30)
        if item == 'syringe': a[960:996, 1650:1700] = 240; a[975:985, 1672:1680] = (210, 30, 30)
        if item == 'phoenix': a[950:1000, 1655:1700] = 240; a[1000:1008, 1655:1700] = (240, 140, 30)
        if item == 'revive': a[935:1016, 1580:1626] = (40, 90, 230); a[950:1000, 1650:1700] = 240
    def hint(x0, y0=1383):
        a[y0:y0 + 24, x0:x0 + 28] = 240; a[y0 + 6:y0 + 18, x0 + 10:x0 + 18] = 20
    def text(x0, x1, y0=1386):
        a[y0:y0 + 19, x0:x1:3] = 240
    if tac == 'ready': a[1313:1355, 784:827:2] = 240; hint(806)
    if tac == 'cooldown': a[1313:1355, 784:827:2] = 110; text(801, 866)
    if ult == 'ready':
        a[1212:1366, 1193:1200] = (30, 140, 250); a[1212:1366, 1360:1367] = (30, 140, 250); a[1212:1219, 1193:1367] = (30, 140, 250)
        a[1260:1336, 1250:1308:2] = 240; hint(1266)
    if ult == 'charging': a[1260:1336, 1250:1308:2] = 120; text(1256, 1304)
    return a


def test_usage_heals_and_abilities():
    """Heal panel: the item from its icon (cell, battery, syringe, med kit, phoenix), the bar's colour and fill; a revive
    is not a heal. Ult / tactical: ready (key hint) vs charging / cooldown (text). Per game: a heal needs 2 panel reads or
    the bars going up after it; a use = ready, then the other state read twice soon after; spectating frames are left
    out; the legend comes from the legend select screen."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import numpy as np
    import pcs_usage as U
    for item, bar in (('cell', (40, 140, 240)), ('battery', (40, 140, 240)), ('medkit', (250, 10, 10)),
                      ('syringe', (250, 10, 10)), ('phoenix', (40, 140, 240))):
        h = U.read_heal(_usage_frame(item, bar, 0.4))
        assert h and h['item'] == item and abs(h['p'] - 0.4) < 0.02, (item, h)
    assert U.read_heal(_usage_frame('cell', (250, 10, 10)))['item'] is None   # a shield icon with a red bar: not trusted
    assert U.read_heal(_usage_frame('revive'))['item'] == 'revive'
    assert U.read_heal(_usage_frame()) is None and U.read_heal(np.zeros((1440, 2560, 3), np.uint8)) is None
    ab = U.read_abilities(_usage_frame(tac='ready', ult='ready'))
    assert ab['tac'] == 'ready' and ab['ult'] == 'ready' and ab['ultMask'].sum() > 0, ab
    ab = U.read_abilities(_usage_frame(tac='cooldown', ult='charging'))
    assert ab['tac'] == 'cooldown' and ab['ult'] == 'charging', ab
    assert U.read_abilities(_usage_frame()) == {'tac': None, 'ult': None}
    # packing for the scan's chunks keeps the masks
    row = U.read(_usage_frame('cell', tac='ready', ult='ready'), 5.0, {})
    back = U.unpack([row])[0]
    assert back[1]['item'] == 'cell' and back[2]['tacMask'].shape == (U.TAC_ICON[1] - U.TAC_ICON[0], U.TAC_ICON[3] - U.TAC_ICON[2])
    # per game
    C = lambda p: {'item': 'cell', 'bar': 'blue', 'p': p, 'dy': 0}
    B = lambda p: {'item': 'battery', 'bar': 'blue', 'p': p, 'dy': 0}
    R, Ch, T, Cd = {'tac': 'ready', 'ult': 'ready'}, {'tac': 'ready', 'ult': 'charging', 'ultText': 24}, {'tac': 'cooldown', 'tacText': True, 'ult': 'ready'}, {'tac': None, 'ult': None}
    usage = [(10.0, C(0.2), R), (11.0, C(0.6), R), (12.0, None, R),           # a cell, 2 reads
             (20.0, B(0.2), R), (21.0, B(0.4), R), (22.0, B(0.6), R), (23.0, B(0.8), R), (24.0, B(0.1), R), (25.0, B(0.3), R),
             (30.0, C(0.5), R),                                               # one read, no bars: not trusted
             (40.0, None, R), (41.0, None, T), (42.0, None, T), (50.0, None, Cd),    # tactical used at 41
             (60.0, None, R), (61.0, None, Ch), (62.0, None, Ch),                    # ult used at 61
             (70.0, None, R), (71.0, None, T),                                       # one cooldown read only
             (80.0, None, R), (81.0, None, T), (82.0, None, T)]                      # spectating: someone else's HUD
    alive = lambda s: {'state': 'alive', 'tier': 'blue', 'shield': s, 'health': 100}
    bars = [(9.0, alive(25), [], False), (13.0, alive(50), [], False), (19.0, alive(0), [], False), (26.0, alive(100), [], False)] +            [(t, {'state': 'spectating'}, [], True) for t in (80.0, 81.0, 82.0)]
    games = [{'tStart': 0.0, 'select': {'squad': [{'legend': 'seer', 'self': True}, {'legend': 'lifeline', 'self': False}]}},
             {'tStart': 100.0}]
    U.attach(games, usage, bars)
    hs = [(h['item'], h['done']) for h in games[0]['heals']]
    assert hs == [('cell', True), ('battery', True), ('battery', False)], games[0]['heals']   # 2nd battery: no bars, bar 0.3
    assert abs(games[0]['heals'][0]['t'] - 9.5) < 0.01, games[0]['heals'][0]     # started before the first read
    assert games[0]['abilities'] == [{'t': 41.0, 'kind': 'tactical', 'legend': 'seer'}, {'t': 61.0, 'kind': 'ult', 'legend': 'seer'}], games[0]['abilities']
    assert games[1]['heals'] == [] and games[1]['abilities'] == []
    # legend signs: a sign compared with itself is that legend
    leg, iou, margin = U.legend_of('ult', U._bits([s for s in U.SIGNS if s[:2] == ('ult', 'seer')][0][2]))
    assert leg == 'seer' and iou == 1.0, (leg, iou, margin)


def _ammo_frame(mag=None, res=None, heal=None, item=None, hint=False, slot=2):
    """A 1440p frame with the ammo panel and heal slot drawn from the reader's own digit shapes (pcs_banner.json 'ammo'):
    mag 2 cells, reserve 3 (leading zeros dim), heal count right-aligned at x 717."""
    import numpy as np
    from PIL import Image
    import pcs_ammo as A
    a = np.full((1440, 2560, 3), 25, np.uint8)
    def put(font, lab, box, ink=230, back=30):
        labels, S = A.T[font]
        g = S[list(labels).index(lab)].reshape(18, 12)
        x0, x1, y0, y1 = box
        im = np.asarray(Image.fromarray((g * 255).astype(np.uint8)).resize((x1 - x0, y1 - y0), Image.BILINEAR)) / 255.0
        a[y0:y1, x0:x1] = (back + im * (ink - back))[..., None].astype(np.uint8)
    B = A.cell_boxes(a)
    if mag is not None:
        for k, ch in enumerate(f'{mag:02d}'): put('M', ch, B['M'][k], 120 if (k == 0 and ch == '0' and mag) else 230)
    if res is not None:
        s = f'{res:03d}'; lead = len(s) - len(s.lstrip('0'))
        for k, ch in enumerate(s): put('R', ch, B['R'][k], 55 if k < lead and k < 2 else 200)
    if heal is not None:
        x = 717
        for ch in reversed(str(heal)):
            w = 7 if ch == '1' else 12
            put('H', ch, (x - w - 1, x + 1, A.HEAL_ROWS[0], A.HEAL_ROWS[1]), 245, 30); x -= w + 4
    if item in ('shield', 'cell'): a[1322:1360, 656:684] = (40, 70, 200)           # a cell: the blue box to the bottom
    if item == 'battery':                                                               # shorter box, white grille under it
        a[1318:1346, 656:684] = (40, 70, 200); a[1349:1359, 656:684] = 235
    if hint: a[1380:1406, 673:701] = 235
    if slot == 2: a[1390:1402, 2300:2420:2] = 240
    if slot == 1: a[1390:1402, 2080:2240:2] = 240
    return a


def _ban_tiles(d):
    """A fake private icons file with two made-up legend tiles (smooth random grey, no game image) -> (path, tiles)."""
    import numpy as np
    from PIL import Image
    rng = np.random.default_rng(7)
    tiles = {}
    for n in ('alpha', 'beta'):
        low = rng.integers(20, 235, (8, 12)).astype(np.uint8)
        tiles[n] = np.asarray(Image.fromarray(low).resize((95, 64), Image.BICUBIC)).clip(1, 255).astype(np.uint8)
    p = os.path.join(d, 'icons.npz')
    np.savez(p, **{'legend_' + k: v for k, v in tiles.items()}, legend_dummie=tiles['alpha'], r99=np.ones((5, 5), np.uint8))
    return p, tiles


def _ban_frame(a, tile, x0, y0, w, tag=False, sign=True):
    """Draw a banned portrait as the game does: orange-red frame (top edge at y0, x0..x0+w), the tile inside at the
    frame's scale, the round "no" sign under the middle, optionally a chance tag above (a roll candidate)."""
    import numpy as np
    from PIL import Image
    import pcs_bans as B
    OR = (232, 79, 60)
    k = B.TILE / (w / B.SRC_W); h = int(w * 0.95)
    up = np.asarray(Image.fromarray(tile).resize((int(tile.shape[1] / k), int(tile.shape[0] / k)), Image.BICUBIC))
    box = a[y0 + 6:y0 + h, x0 + 6:x0 + w - 6]
    ph, pw = min(box.shape[0], up.shape[0]), min(box.shape[1], up.shape[1])
    box[:ph, :pw] = up[:ph, :pw, None]
    a[y0:y0 + 4, x0:x0 + w] = OR; a[y0:y0 + h, x0:x0 + 4] = OR; a[y0:y0 + h, x0 + w - 4:x0 + w] = OR
    if tag: a[y0 - 28:y0 - 6, x0:x0 + w] = OR
    if sign:
        xm, yc, R = x0 + w // 2, y0 + int(w * 1.12), int(w * 0.2)
        yy, xx = np.ogrid[-R:R, -R:R]; rr = np.hypot(yy, xx)
        reg = a[yc - R:yc + R, xm - R:xm + R]
        reg[rr < R * 0.95] = OR; reg[rr < R * 0.7] = (5, 0, 0)
    return a


def test_legend_bans_reader():
    """Legend bans (pcs_bans): a banned portrait (orange-red frame + "no" sign) in the legend select grid and in the
    BANNED! box is found and named from the icons file's legend tiles; a roll candidate (chance tag above) and a frame
    without the sign are not bans; nothing on an empty frame; the ban phase's bottom bar is told. Per game: 2 reads
    make a ban, `bans` None = not read (no select screen), [] = select screen without bans."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import numpy as np
    import pcs_bans as B
    with tempfile.TemporaryDirectory() as d:
        path, tiles = _ban_tiles(d)
        R = B.Bans(path)
        assert sorted(n for n, *_ in R.T) == ['alpha', 'beta'], [n for n, *_ in R.T]
        empty = np.full((1440, 2560, 3), 40, np.uint8)
        assert B.frames(empty) == [] and R.read_if(empty, True) is None and not B.ban_phase(empty)
        a = np.full((1440, 2560, 3), 40, np.uint8)
        _ban_frame(a, tiles['alpha'], 478, 1116, 102)                      # legend select grid
        _ban_frame(a, tiles['beta'], 920, 1116, 102)
        _ban_frame(a, tiles['beta'], 1300, 1116, 102, tag=True)           # a roll candidate: not a ban
        _ban_frame(a, tiles['alpha'], 1600, 935, 102, sign=False)         # no sign: not a ban
        got = sorted((h, n) for h, n, sc, x, y in R.read(a))
        assert got == [('banned-portrait', 'alpha'), ('banned-portrait', 'beta')], got
        b = np.full((1440, 2560, 3), 40, np.uint8)
        _ban_frame(b, tiles['beta'], 1136, 706, 128)                       # the BANNED! box
        b[1340:1418] = (232, 79, 60)                                         # the ban phase's red bar
        assert B.ban_phase(b) and not B.ban_phase(a)
        r = R.read_if(b, False)
        assert r and [(h, n) for h, n, sc, x, y in r] == [('ban-screen', 'beta')], r
        assert R.read_if(b[:, :, :], False) and R.read_if(a, False) is None    # grid without bar: only with the select screen
        assert B.Bans(os.path.join(d, 'none.npz')).read(a) and all(n is None for _, n, *_ in B.Bans(os.path.join(d, 'none.npz')).read(a))
    reads = [(100.0, [('ban-screen', 'beta', 0.9, 1136)]), (101.0, [('ban-screen', 'beta', 0.9, 1136)]),
             (110.0, [('banned-portrait', 'alpha', 0.9, 478), ('banned-portrait', 'beta', 0.9, 920)]),
             (111.0, [('banned-portrait', 'alpha', 0.9, 478), ('banned-portrait', 'beta', 0.9, 920)]),
             (112.0, [('banned-portrait', 'gamma', 0.6, 1300)]),               # one read only: not a ban
             (900.0, [('banned-portrait', 'alpha', 0.9, 478)])]                 # after the game started: not its ban
    games = [{'tStart': 140.0, 'select': {'tFirst': 112.0, 'tLast': 140.0}},
             {'tStart': 800.0, 'select': {'tFirst': 770.0, 'tLast': 800.0}},
             {'tStart': 1500.0}]
    B.attach(games, reads)
    g0 = {e['legend']: (e['how'], e['reads']) for e in games[0]['bans']}
    assert g0 == {'beta': ('ban-screen', 4), 'alpha': ('banned-portrait', 2)}, games[0]['bans']
    assert games[0]['bansSeen'] is True
    assert games[1]['bans'] == [] and games[1]['bansSeen'] is False         # select screen, no bans shown
    assert games[2]['bans'] is None and games[2]['bansSeen'] is False       # no select screen: not read
    g = [{'tStart': 140.0, 'select': {'tFirst': 112.0, 'tLast': 140.0}}]
    B.attach(g, reads, stretched=True)
    assert g[0]['bans'] is None
    # two banned cells in one column of the grid (rows 1 and 2): two bans, not one
    g = [{'tStart': 140.0, 'select': {'tFirst': 112.0, 'tLast': 140.0}}]
    col = [(t, [('banned-portrait', 'alpha', 0.9, 700, 935), ('banned-portrait', 'beta', 0.9, 705, 1116)]) for t in (120.0, 121.0)]
    B.attach(g, col)
    assert sorted(e['legend'] for e in g[0]['bans']) == ['alpha', 'beta'], g[0]['bans']


def _recap_frame(cards, placement=None, squad_kills=None, banner=(200, 20, 30)):
    """A 1440p end-of-game summary drawn from the reader's own character shapes (pcs_banner.json 'recap'): three cards
    of numbers ('k/a/n' orange, then damage, m:ss, revives, respawns white) at the reader's places, the title band
    colour, and '#n' / squad kills big and yellow at its right. cards: [(k, a, n, damage, seconds, revives, respawns)
    or None] x 3."""
    import numpy as np
    from PIL import Image
    import pcs_recap as R
    a = np.full((1440, 2560, 3), 22, np.uint8)
    a[238:276, 300:520] = banner
    labels, S, Rt, sizes = R.T
    def put(ch, x, y, h, ink, size='S'):
        """One character from its shape (or a comma / colon drawn by hand), left edge x, top row y. -> right edge."""
        if ch == ',':
            a[y + h - 5:y + h + 3, x + 1:x + 5] = ink; return x + 7
        if ch == ':':
            a[y + 8:y + 13, x + 1:x + 6] = ink; a[y + h - 5:y + h, x + 1:x + 6] = ink; return x + 9
        i = next(k for k, l in enumerate(labels) if l == ch and sizes[k] == size)
        w = max(4, int(round(Rt[i] * h)))
        g = np.asarray(Image.fromarray((S[i].reshape(18, 12) * 255).astype(np.uint8)).resize((w, h), Image.BILINEAR)) / 255.0
        a[y:y + h, x:x + w] = (22 + g[..., None] * (np.array(ink, float) - 22)).astype(np.uint8)
        return x + w + 4
    def text(s, x, y, h, ink, size='S'):
        for ch in s:
            if ch == ' ': x += 8; continue
            x = put(ch, x, y, h, ink, size)
    for x0, c in zip(R.CARDS, cards):
        if c is None: continue
        k, as_, n, dmg, sec, rv, rs = c
        text(f'{k} / {as_} / {n}', x0 + 2, 552, 28, (255, 143, 55))
        text(f'{dmg:,}', x0, 646, 28, (245, 245, 245))
        text(f'{sec // 60}:{sec % 60:02d}', x0, 739, 28, (245, 245, 245))
        text(str(rv), x0, 833, 28, (245, 245, 245)); text(str(rs), x0, 926, 28, (245, 245, 245))
    if placement is not None: text(f'#{placement}', 1960, 228, 55, (255, 200, 20), 'B')
    if squad_kills is not None: text(str(squad_kills), 2360, 228, 55, (255, 200, 20), 'B')
    return a


def test_recap_reader_and_games():
    """End-of-game summary (pcs_recap): the player's card (middle) and his teammates' cards are read (k / a / knocks,
    damage with its comma, survival m:ss, revives, respawns), with '#n' placement and the squad's kills; nothing on
    an empty frame, on a frame where the screen is still sliding in (numbers off their place) or with a doubtful
    character. Per game: a value counts when read on two keyframes, never once, and two values read twice each = none."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import numpy as np
    import pcs_recap as R
    assert R.T is not None and {'0', '1', '2', '3', '4', '5', '6', '7', '8', '9', '/', '#'} <= set(R.T[0]), R.T and set(R.T[0])
    assert R.read(np.zeros((1440, 2560, 3), np.uint8)) is None
    cards = [(0, 1, 1, 449, 283, 1, 0), (3, 0, 3, 1910, 1059, 2, 0), (11, 2, 11, 2239, 663, 0, 1)]
    a = _recap_frame(cards, 14, 4)
    r = R.read(a)
    want = [dict(zip(R.FIELDS, c)) for c in cards]
    assert r and r['cards'] == want, r
    assert r.get('placement') == 14 and r.get('squadKills') == 4 and r['banner'] == 'red', r
    assert R.read(np.roll(a, 14, axis=1)) is None                           # sliding in: nothing where it should be
    b = a.copy(); b[646:675, R.CARDS[1] + 21:R.CARDS[1] + 38] = 22           # a digit missing: that number not read
    rb = R.read(b)
    assert rb and 'damage' not in rb['cards'][1] and rb['cards'][1]['kills'] == 3, rb
    # per game: two reads agree -> the value; a single read never counts; conflicting pairs -> no value
    me = lambda **kw: {'cards': [{}, dict(want[1], **kw), {}], 'banner': 'red', 'placement': 14}
    reads = [(100.0, me()), (101.0, me()),                                       # game 1: twice the same
             (900.0, me(knocks=5)),                                               # game 2: one read only
             (1500.0, me()), (1501.0, me()), (1502.0, me(damage=1911)), (1503.0, me(damage=1911))]   # game 3: two pairs
    games = [{'tStart': 0.0}, {'tStart': 600.0}, {'tStart': 1200.0}, {'tStart': 2000.0}]
    R.attach(games, reads)
    g = games[0]['recap']
    assert g['t'] == 100.0 and g['reads'] == 2 and g['banner'] == 'red', g
    assert g['fields'] == dict(want[1], placement=14) and g['mates'] == [{}, {}], g
    assert 'recap' not in games[1] and 'recap' not in games[3], games
    assert 'damage' not in games[2]['recap']['fields'] and games[2]['recap']['fields']['knocks'] == 3, games[2]['recap']
    g = [{'tStart': 0.0}]
    R.attach(g, [(t, r) for t in (10.0, 11.0)])                               # teammates' cards too
    assert g[0]['recap']['mates'] == [want[0], want[2]] and g[0]['recap']['fields']['squadKills'] == 4, g


def test_recap_single_keyframe_fine_frames():
    """A summary screen up on a single keyframe (the player went on to spectating): the frames between keyframes around
    it are read (pcs_recap.attach with frames). Its numbers count when read on frames at least FINE_SPAN apart, with no
    other value read on two frames or on the keyframe; frames closer together, or a second value read twice, = no
    value. Games read on two keyframes never ask for frames (their result is unchanged)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_recap as R
    cards = [(0, 1, 1, 449, 283, 1, 0), (3, 0, 3, 1910, 1059, 2, 0), (11, 2, 11, 2239, 663, 0, 1)]
    a = _recap_frame(cards, 14, 4)
    other = _recap_frame([cards[0], (3, 0, 4, 1910, 1059, 2, 0), cards[2]], 14, 4)     # knocks 4: another value
    r = R.read(a)
    want = dict(zip(R.FIELDS, cards[1]))
    asked = []

    def frames_of(pics):
        def frames(t0, t1):
            asked.append((t0, t1))
            return [(t, p) for t, p in pics if t0 <= t <= t1]
        return frames

    # one keyframe at 100: frames from 99.4 to 100.2 read the same -> confirmed
    g = [{'tStart': 0.0}]
    R.attach(g, [(100.0, r)], frames_of([(99.4, a), (99.7, a), (100.0, a), (100.2, a)]))
    assert asked == [(100.0 - R.FINE_WINDOW, 100.0 + R.FINE_WINDOW)], asked
    rc = g[0]['recap']
    assert rc['fields'] == dict(want, placement=14, squadKills=4) and rc['fineReads'] == 4 and rc['reads'] == 1, rc
    assert rc['mates'] == [dict(zip(R.FIELDS, cards[0])), dict(zip(R.FIELDS, cards[2]))], rc
    # frames too close together (< FINE_SPAN): nothing confirmed
    g = [{'tStart': 0.0}]
    R.attach(g, [(100.0, r)], frames_of([(99.9, a), (100.0, a), (100.2, a)]))
    assert 'recap' not in g[0], g
    # another knocks value read on two frames: knocks not given, the rest still is
    g = [{'tStart': 0.0}]
    R.attach(g, [(100.0, r)], frames_of([(99.4, a), (99.6, a), (100.0, a), (100.3, other), (100.4, other)]))
    f = g[0]['recap']['fields']
    assert 'knocks' not in f and f['kills'] == 3 and f['damage'] == 1910, f
    # the keyframe itself read another value: never overruled by the frames
    g = [{'tStart': 0.0}]
    R.attach(g, [(100.0, R.read(other))], frames_of([(99.4, a), (99.6, a), (100.0, a), (100.3, a)]))
    assert 'knocks' not in g[0]['recap']['fields'], g[0]['recap']
    # nothing between keyframes (frames None, or none read): one keyframe alone never counts
    g = [{'tStart': 0.0}]
    R.attach(g, [(100.0, r)])
    assert 'recap' not in g[0], g
    # two keyframes agree: no frames asked, same result as before
    asked.clear(); g = [{'tStart': 0.0}]
    R.attach(g, [(100.0, r), (101.0, r)], frames_of([(100.5, other), (100.7, other)]))
    assert asked == [] and g[0]['recap']['fields']['knocks'] == 3 and 'fineReads' not in g[0]['recap'], g


def test_ammo_reader_and_events():
    """Ammo panel and heal slot (pcs_ammo): magazine, reserve (dim leading zeros), heal count and item; an empty heal
    slot only with the key hint and the ammo read; nothing on an empty frame. Per game: a fight that starts with less
    than a magazine in reserve is a low-ammo fight; the heal slot empty twice after having heals = out of heals."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import numpy as np
    import pcs_ammo as A
    assert set(A.T) == {'M', 'R', 'H'}, list(A.T)
    assert A.read(np.zeros((1440, 2560, 3), np.uint8), 1.0) is None
    r = A.read(_ammo_frame(24, 72, 12, 'shield'), 5.0)
    assert r == (5.0, 24, 72, 'shield', 12, 2, 'cell'), r
    r = A.read(_ammo_frame(8, 140, 3, 'shield', slot=1), 6.0)
    assert r == (6.0, 8, 140, 'shield', 3, 1, 'cell'), r
    r = A.read(_ammo_frame(8, 140, 2, 'battery', slot=1), 6.0)                         # same blue, the battery's shape
    assert r == (6.0, 8, 140, 'shield', 2, 1, 'battery'), r
    assert A.read(_ammo_frame(30, 210, hint=True), 7.0)[3:5] == ('none', 0)             # heal slot empty
    assert A.read(_ammo_frame(30, 210, hint=True), 7.0)[6] == 'none'
    assert A.read(_ammo_frame(hint=True), 7.0) is None                                  # no ammo read: not trusted
    assert A.read(_ammo_frame(30, 210), 7.0)[3:5] == (None, None)                        # no key hint: unknown
    # per game
    rows = [(10.0, 28, 200, 'shield', 4, 1), (20.0, 28, 180, 'shield', 4, 1), (21.0, 28, 180, 'shield', 4, 1),   # fight 1 at 25: fine
            (40.0, 28, 20, 'medkit', 1, 1),                                              # fight 2 at 45: 20 left < 28
            (50.0, 12, 20, 'none', 0, 1), (52.0, 12, 20, 'none', 0, 1),                  # out of heals at 50 ...
            (70.0, 28, 20, 'syringe', 2, 1),                                             # ... until 70
            (90.0, 28, 0, None, None, 2),                                                # spectating: left out
            (130.0, 6, 0, 'none', 0, 1), (131.0, 6, 0, 'none', 0, 1)]                    # next game: never had heals
    bars = [(90.0, {'state': 'spectating'}, [], True)]
    games = [{'tStart': 0.0, 'tEndGame': 100.0, 'fights': [{'t0': 25.0, 't1': 35.0}, {'t0': 45.0, 't1': 48.0}]},
             {'tStart': 120.0, 'fights': [{'t0': 132.0, 't1': 140.0}]}]
    A.attach(games, rows, bars)
    g = games[0]
    assert [e['kind'] for e in g['ammoEvents']] == ['lowAmmoFight', 'outOfHeals'], g['ammoEvents']
    assert g['ammoEvents'][0]['t'] == 45.0 and g['ammoEvents'][0]['reserve'] == 20 and g['ammoEvents'][0]['magFull'] == 28
    assert g['ammoEvents'][1] == {'t': 50.0, 'kind': 'outOfHeals', 'end': 70.0}, g['ammoEvents'][1]
    assert g['fights'][0]['ammoAtStart']['low'] is False and g['fights'][1]['ammoAtStart']['low'] is True
    assert g['ammoSummary'] == {'reads': 7, 'healReads': 7, 'fightsChecked': 2, 'lowAmmoFights': 1, 'outOfHeals': 1,
                                'outOfHealsSeconds': 20.0}, g['ammoSummary']
    assert [r[0] for r in g['ammoTimeline']['rows']] == [10.0, 20.0, 40.0, 50.0, 70.0], g['ammoTimeline']   # same reads kept once
    assert g['healTimeline']['rows'][0] == [10.0, 'shield', 4]
    assert g['healSlot']['rows'] == [], g['healSlot']                                    # old 6-value reads: no exact item
    rows7 = [(10.0, 28, 200, 'shield', 4, 1, 'cell'), (11.0, 28, 200, 'shield', 4, 1, 'cell'),
             (12.0, 28, 200, 'shield', 2, 1, 'battery'),                                 # one read: not yet
             (13.0, 28, 200, 'shield', 3, 1, 'cell'),                                    # a new count: at once
             (14.0, 28, 200, 'shield', 2, 1, 'battery'), (15.0, 28, 200, 'shield', 2, 1, 'battery'),
             (16.0, 28, 200, 'shield', 2, 1, None),                                      # unsure: left out
             (17.0, 28, 200, 'none', 0, 1, 'none'), (18.0, 28, 200, 'none', 0, 1, 'none')]
    g2 = [{'tStart': 0.0, 'tEndGame': 100.0, 'fights': []}]
    A.attach(g2, rows7, [])
    assert g2[0]['healSlot'] == {'cols': ['t', 'item', 'count'], 'rows': [[10.0, 'cell', 4], [13.0, 'cell', 3],
                                 [14.0, 'battery', 2], [17.0, 'none', 0]]}, g2[0]['healSlot']
    assert [r[1] for r in g2[0]['healTimeline']['rows']] == ['shield'] * 4 + ['none']   # unchanged
    h = games[1]
    assert h['ammoEvents'] == [{'t': 132.0, 'kind': 'lowAmmoFight', 'mag': 6, 'reserve': 0, 'magFull': 6, 'fightEnd': 140.0}], h['ammoEvents']
    assert h['ammoSummary']['outOfHeals'] == 0                                           # empty from the start: not "ran out"


def _inventory_frame(weapon=None, items=(), armor=None, backpack=None):
    """A drawn inventory screen (pcs_inventory's layout): bottom bar, card number boxes, the card's weapon as its sign's
    shape, backpack slots with frames, the item's sign colours in its cells and a stack bar (lit, segments)."""
    import numpy as np
    import pcs_inventory as V
    a = np.full((1440, 2560, 3), 60, np.uint8)
    a[1360:1440] = 15                                                   # dark bottom bar
    for x0, x1, y0, y1 in V.BOXES:                                      # '1' / '2' boxes: light, a dark stroke inside
        a[y0:y1, x0:x1] = 210
        a[y0 + 8:y1 - 8, (x0 + x1) // 2 - 3:(x0 + x1) // 2 + 3] = 30
    if weapon:                                                          # card 1: the weapon's sign drawn white, 330 px wide
        ar, s = V.WEAPONS[weapon]
        cw = 8; ch = max(2, int(round(V.WSW * cw / ar / V.WSH)))
        grid = np.indices((ch, cw)).sum(0)                              # each cell filled in a diagonal order
        order = np.argsort(np.argsort(grid.ravel(), kind='stable')).reshape(ch, cw) / (ch * cw)
        big = np.kron(s, np.ones((ch, cw))) > np.tile(order, (V.WSH, V.WSW))
        h, w = big.shape; x0 = V.CARDS[0] + 230; y0 = 340 - h // 2
        a[y0:y0 + h, x0:x0 + w][big] = 255
    for (r, k), (name, lit, segs) in items:
        x0, y0 = V._slot_xy(r, k); n = V.SLOT_N
        a[y0:y0 + n, x0:x0 + n] = 30
        if name:
            rgb, _ = V.ITEMS[name]
            a[y0:y0 + 98, x0:x0 + 112] = np.kron(rgb, np.ones((7, 7, 1))).astype(np.uint8)
        a[y0:y0 + 3, x0:x0 + n] = 180; a[y0 + n - 3:y0 + n, x0:x0 + n] = 180   # the slot's frame
        a[y0:y0 + n, x0:x0 + 3] = 180; a[y0:y0 + n, x0 + n - 3:x0 + n] = 180
        seg = 110 // segs
        for j in range(segs):                                           # segments with dark gaps, lit ones first
            a[y0 + 103:y0 + 106, x0 + 4 + j * seg + 2:x0 + 4 + (j + 1) * seg - 2] = 210 if j < lit else 110
    if armor:
        a[1150:1180, 1030:1080] = {1: (220, 220, 220), 2: (40, 200, 250), 3: (200, 80, 250)}[armor]
    if backpack:
        a[1234:1238, 1737:1817] = {1: (210, 218, 218), 2: (106, 206, 254), 3: (207, 86, 254)}[backpack]
    return a


def test_inventory_reader():
    """Inventory screen (pcs_inventory): found by the bottom bar and the card number boxes only; weapon by its shape;
    backpack items by their signs and how many by the stack bar; nothing on other frames. Per game one entry per open
    of the screen, values that changed between its last two keyframes left out."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import numpy as np
    import pcs_inventory as V
    assert len(V.WEAPONS) >= 30 and {'medkit', 'syringe', 'battery', 'cell', 'phoenix', 'heavy', 'frag'} <= set(V.ITEMS)
    assert V.read(np.zeros((1440, 2560, 3), np.uint8), 1.0) is None
    assert V.read(np.full((1440, 2560, 3), 200, np.uint8), 1.0) is None               # bright frame: no bottom bar
    items = [((0, 0), ('heavy', 3, 3)), ((0, 1), ('cell', 4, 6)), ((0, 2), ('syringe', 6, 6)), ((1, 0), ('medkit', 1, 2)),
             ((1, 1), ('frag', 1, 1)), ((1, 2), (None, 1, 1))]
    a = _inventory_frame('hemlock', items, armor=2, backpack=3)
    r = V.read(a, 12.0)
    assert r and r['t'] == 12.0 and r['weapons'][0] == 'hemlock', r and r['weapons']
    assert sorted(tuple(s) for s in r['slots']) == [(0, 0, 'heavy', 3, 3), (0, 1, 'cell', 4, 6), (0, 2, 'syringe', 6, 6),
                                                    (1, 0, 'medkit', 1, 2), (1, 1, 'frag', 1, 1)], r['slots']
    assert r['armor'] == 2 and r['backpack'] == 3, (r['armor'], r['backpack'])
    s = V.summary(r)
    assert s == {'heals': {'cell': 4, 'syringe': 6, 'medkit': 1}, 'grenades': {'frag': 1}, 'ammoStacks': {'heavy': 1},
                 'ultAccel': 0, 'ammo': {}}, s                                  # no digits drawn: rounds unknown
    b = a.copy(); b[1368:1432] = 200                                                   # no dark bottom bar: not the screen
    assert V.read(b, 1.0) is None
    c = a.copy(); x0, y0 = V._slot_xy(0, 1); c[y0 - 20:y0 + 40, x0 + 6:x0 + 112] = 90    # a tooltip over the cell slot
    assert [s_[2] for s_ in V.read(c, 1.0)['slots']] == ['heavy', 'syringe', 'medkit', 'frag']
    # per game
    r2 = V.read(_inventory_frame('hemlock', items[:2] + [((0, 2), ('syringe', 5, 6))] + items[3:], armor=2), 13.0)
    r3 = V.read(_inventory_frame('hemlock', items, armor=2), 14.0)
    r4 = V.read(a, 60.0)
    games = [{'tStart': 0.0, 'tEndGame': 100.0}, {'tStart': 200.0}]
    V.attach(games, [r, r2, r3, r4])
    inv = games[0]['inventory']
    assert [(e['t'], e['tEnd'], e['reads']) for e in inv] == [(12.0, 14.0, 3), (60.0, 60.0, 1)], inv
    assert inv[0]['weapons'] == ['hemlock', None] and inv[0]['heals'] == {'cell': 4, 'medkit': 1}, inv[0]   # syringe 5 -> 6
    assert inv[0]['backpack'] is None and inv[0]['armor'] == 2                       # backpack only on the last read
    assert inv[1]['heals'] == {'cell': 4, 'syringe': 6, 'medkit': 1} and inv[1]['ammoStacks'] == {'heavy': 1}
    assert games[1]['inventory'] == []


def _draw_count(a, r, k, text):
    """Draws an ammo count at a slot's bottom right with the reader's own digit signs (whiteness -> light grey)."""
    import numpy as np
    import pcs_inventory as V
    x0, y0 = V._slot_xy(r, k)
    signs = {}
    for n, d in V.DIGITS:
        signs.setdefault(n, d)
    cells = [("units", text[-1])] + ([("tens", text[-2])] if len(text) > 1 else [])
    for cell, ch in cells:
        w = signs[ch]
        x, y = x0 + V.COUNT_X[cell], y0 + V.COUNT_Y
        a[y:y + V.COUNT_H, x:x + V.COUNT_W] = (40 + w * 170).astype(np.uint8)[..., None]
    return a


def test_inventory_ammo_counts():
    """Coach, 5 Dec 2026 (question 113): the inventory reader's next step, how many rounds each ammo slot holds. The
    digits at the slot's bottom right are read by shape (signs from our own recordings in pcs_inventory.json); a digit
    not sure = no number. Per open of the screen `ammo` {kind: rounds}, a kind only when every slot of it was read and
    the last two keyframes agree."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import numpy as np
    import pcs_inventory as V
    names = {n for n, _ in V.DIGITS}
    assert set("0123456789") <= names and " " in names, names
    assert all(d.shape == (V.COUNT_H, V.COUNT_W) for _, d in V.DIGITS)
    items = [((0, 0), ('heavy', 3, 3)), ((0, 1), ('heavy', 2, 3)), ((0, 2), ('light', 3, 3)), ((0, 3), ('cell', 4, 6))]

    def frame(counts):
        a = _inventory_frame('hemlock', items)
        for (r, k), txt in counts.items():
            x0, y0 = V._slot_xy(r, k)
            a[y0 + 60:y0 + 98, x0 + 70:x0 + 114] = 30                   # the slot's dark plate under the number
            if txt:
                _draw_count(a, r, k, txt)
        return a
    a = frame({(0, 0): "60", (0, 1): "45", (0, 2): "8"})
    assert all(V.count(a, r, k) == v for (r, k), v in {(0, 0): 60, (0, 1): 45, (0, 2): 8}.items())
    rd = V.read(a, 10.0)
    assert sorted(map(tuple, rd['ammo'])) == [(0, 0, 'heavy', 60), (0, 1, 'heavy', 45), (0, 2, 'light', 8)], rd['ammo']
    assert V.summary(rd)['ammo'] == {'heavy': 105, 'light': 8} and V.summary(rd)['ammoStacks'] == {'heavy': 2, 'light': 1}
    # no number shown (dark plate): none; one slot of a kind unsure: that kind left out
    b = frame({(0, 0): "60", (0, 1): "", (0, 2): "8"})
    assert V.count(b, 0, 1) is None and V.summary(V.read(b, 11.0))['ammo'] == {'light': 8}
    c = frame({(0, 0): "60", (0, 1): "45", (0, 2): "8"})
    x0, y0 = V._slot_xy(0, 2)
    c[y0 + 70:y0 + 90, x0 + 97:x0 + 112] = (240, 120, 40)                  # something orange over the digit
    assert V.count(c, 0, 2) is None
    # every digit, both cells
    for txt in ["10", "23", "37", "49", "56", "72", "80", "99", "5"]:
        assert V.count(frame({(0, 0): txt}), 0, 0) == int(txt), txt
    # per game: the last two keyframes must agree
    games = [{'tStart': 0.0, 'tEndGame': 500.0}]
    V.attach(games, [V.read(a, 10.0), V.read(frame({(0, 0): "60", (0, 1): "45", (0, 2): "7"}), 11.0)])
    e = games[0]['inventory'][0]
    assert e['ammo'] == {'heavy': 105} and e['ammoStacks'] == {'heavy': 2, 'light': 1}, e    # light 8 -> 7: left out
    old = V.read(a, 10.0); old.pop('ammo')                                   # a read without the field: no rounds
    assert V.summary(old)['ammo'] == {}

def test_inventory_hop_up_slot_on_one_keyframe_only():
    """Found by the hub agent (5 Dec 2026): a card lists a 5th (hop-up) slot only when its frame shows; when it showed
    on the last keyframe of an opening but not on the one before (covered), comparing the two raised IndexError and the
    scan lost the whole recording's inventory. That slot is now left out (None), like a value that differs."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_inventory as V
    base = {'weapons': ['r301', 'peacekeeper'], 'slots': [], 'ammo': [], 'unread': 0, 'locked': 0, 'open': 1,
            'armor': 2, 'core': 2, 'backpack': 2}
    four = dict(base, t=10.0, attachments=[[1, 2, 3, 4], [None, None, None, None]])
    five = dict(base, t=11.0, attachments=[[1, 2, 3, 4, 0], [None, None, None, None]])
    assert V._entry([four, five])['attachments'] == [[1, 2, 3, 4, None], [None, None, None, None]]
    assert V._entry([five, four])['attachments'] == [[1, 2, 3, 4], [None, None, None, None]]
    games = [{'tStart': 0.0, 'tEndGame': 100.0}]
    V.attach(games, [four, five])
    assert len(games[0]['inventory']) == 1 and games[0]['inventory'][0]['weapons'] == ['r301', 'peacekeeper']


def test_gpu_frames_converted_like_cpu_frames():
    """GPU decoders hand frames over as NV12, the CPU decoder as yuv420p, with the same values. ffmpeg's NV12 -> RGB
    route rounds differently (84 % of values off by up to 51 on the coach's recordings), so the scanner repacks GPU
    frames into the CPU decoder's format first (pcs_hud.sw_format): lossless, same RGB as the CPU byte for byte.
    Shown here without a GPU: frames passed through NV12 like a GPU decoder's."""
    import io
    import shutil
    import subprocess
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD
    import pcs_scan as SCAN
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        raise Skipped("ffmpeg / ffprobe not on PATH")
    with tempfile.TemporaryDirectory() as d:
        v = os.path.join(d, "Apex Legends_dec-test.mp4")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=10:d=2",
                        "-c:v", "libx264", "-preset", "ultrafast", "-g", "5", "-pix_fmt", "yuv420p", v], check=True)

        def rgb(vf):
            return subprocess.run(["ffmpeg", "-v", "error", "-i", v, "-vf", vf, "-f", "rawvideo", "-pix_fmt", "rgb24",
                                   "-"], capture_output=True, check=True).stdout
        cpu = rgb("null")
        assert rgb("format=nv12") != cpu                              # the GPU's hand-over format: another route
        assert HUD.sw_format(v, []) == ""                             # CPU decoding: nothing added
        fix = HUD.sw_format(v, ["-hwaccel", "d3d11va", "-c:v", "h264"])
        assert fix == "format=yuv420p,"
        assert rgb("format=nv12," + fix + "null") == cpu              # repacked first: the CPU's bytes

        seen = []                                                     # keyframes() and the 60 fps reads use it

        class P:
            def __init__(self, cmd, **kw):
                seen.append(cmd)
                self.stdout = io.BytesIO(b""); self.stderr = io.BytesIO(b"")
            def poll(self): return 0
            def kill(self): pass
            def wait(self): return 0
        old_dec, old_popen, old_run = SCAN.DECODER, SCAN.subprocess.Popen, HUD.subprocess.run
        try:
            SCAN.DECODER = ("GPU d3d11va", ["-hwaccel", "d3d11va", "-c:v", "h264"])
            SCAN.subprocess.Popen = P
            list(SCAN.keyframes(v))
            vf = seen[-1][seen[-1].index("-vf") + 1]
            assert vf.startswith("format=yuv420p,"), vf
            SCAN.DECODER = ("CPU", [])
            list(SCAN.keyframes(v))
            assert not seen[-1][seen[-1].index("-vf") + 1].startswith("format="), seen[-1]
            HUD.DEC = ["-hwaccel", "d3d11va", "-c:v", "h264"]
            HUD.subprocess.run = lambda cmd, **kw: (seen.append(cmd), subprocess.CompletedProcess(cmd, 0, b"", b""))[1]
            list(HUD._corner(v, 0.0, 0.5))
            assert seen[-1][seen[-1].index("-vf") + 1].startswith("format=yuv420p,scale="), seen[-1]
        finally:
            SCAN.DECODER, SCAN.subprocess.Popen, HUD.subprocess.run, HUD.DEC = old_dec, old_popen, old_run, []


def test_scanner_build_stamp():
    """Results say which build made them ('scannerBuild'): a test build between releases is VERSION+dev.N, a release
    build exactly VERSION; 'scanner' stays VERSION (the hub shows it)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import json as _json
    import pcs_scan as SCAN
    V = SCAN.VERSION
    with tempfile.TemporaryDirectory() as d:
        assert SCAN.build_stamp(d) == V + "+source"                            # from source: no build.json
        b = Path(d) / "build.json"
        b.write_text(_json.dumps({"version": "dev-52", "base": V}), encoding="utf-8-sig")   # BOM like PowerShell 5 writes
        assert SCAN.build_stamp(d) == V + "+dev.52"
        b.write_text(_json.dumps({"version": V, "base": V}))
        assert SCAN.build_stamp(d) == V


def test_fast_colour_masks_identical():
    """The faster readers (channel planes instead of .min(2) / .max(2), no whole-frame int16 copies, one integral
    image per feed line) give exactly what the old code gave."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import numpy as np
    import pcs_hud as HUD
    import pcs_scan as SCAN
    rng = np.random.default_rng(3)
    a = rng.integers(0, 256, (60, 90, 3), dtype=np.uint8)
    a[::7] = 230; a[:, ::5] = (240, 235, 250)                                  # some white strokes
    p = a.astype(np.int16)
    mn, mx = HUD.minmax(a)
    assert np.array_equal(mn, p.min(2)) and np.array_equal(mx, p.max(2)) and np.array_equal(mx - mn, np.ptp(p, axis=2))
    assert np.array_equal(HUD.minmax(p)[0], p.min(2))
    for lo in (170, 180):
        assert np.array_equal(HUD.white(a, lo), (p.min(2) > lo) & (np.ptp(p, axis=2) < 50))
    old_text = lambda q: ((q.min(2) > 222) & (np.ptp(q, axis=2) < 40)) | \
        ((q[..., 0] > 210) & (q[..., 1] > 90) & (q[..., 2] < 110) & (q[..., 0] - q[..., 2] > 120)) | \
        ((q.max(2) > 170) & ((q.max(2) - q.min(2)) > 0.45 * q.max(2)) & ~((q[..., 0] > 150) & (q[..., 1] < 100) & (q[..., 2] < 100)))
    assert np.array_equal(HUD.Feed._text(p), old_text(p))
    c = rng.random((40, 120)) * 255                                            # box sums: shared integral image = per-call one
    I = HUD.Weapons._integral(c)
    for h, w in ((5, 7), (12, 30)):
        assert np.array_equal(HUD.Weapons._box(None, h, w, I), HUD.Weapons._box(c, h, w))
    # whole frames: uint8 in = int16 in (the readers make int16 only the parts they compute on)
    img = rng.integers(0, 256, (1440, 2560, 3), dtype=np.uint8)
    img[1362:1430] = 10; img[1375:1420, 80:120] = 230                           # the full-map key bar and 'M' keycap
    img[88:1088:4, 1520:2520:4] = (200, 20, 20)                                 # drop screen gates
    img[1125:1180, 1740:1800] = (20, 200, 20); img[1125:1180, 2020:2075] = (200, 20, 20)
    for st in (False, True):
        assert SCAN.read_dropscreen(img, st) == SCAN.read_dropscreen(img.astype(np.int16), st)
        assert SCAN.MapReader.is_map(img) == SCAN.MapReader.is_map(img.astype(np.int16)) is True
        assert SCAN.MapReader().read(img, st) == SCAN.MapReader().read(img.astype(np.int16), st)
    assert HUD.read_ring(img) == HUD.read_ring(img.astype(np.int16)) and HUD.read_dbg(img) == HUD.read_dbg(img.astype(np.int16))


def test_debug_overlay_misreads():
    """The debug overlay's POS line: a clear line is read; an unreadable cell is never taken for a digit gap: a '?'
    inside a number (15?63 for 15863.63) or where a minus sign or first digit was (?1607 for 11607) gives no position
    from that frame instead of a wrong one. The decimal point read as '-' or '?' and the gap before a minus read as
    '-' are fine."""
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD
    def frame(text, y=22):
        img = np.zeros((1440, 2560, 3), np.uint8)
        for i, ch in enumerate(text):
            x = 3 + 8 * (6 + i)
            if ch == '.':
                img[40 + y + 7:40 + y + 9, x + 2:x + 4] = 255
            elif ch == '#':                                        # an unreadable blob
                img[40 + y:40 + y + 9, x:x + 7] = 255
            elif ch != ' ':
                g = np.array(HUD.DBG_T[ch], bool)
                img[40 + y:40 + y + 9, x:x + 7][g] = 255
        return img
    assert HUD.read_dbg(frame("29619.14 -26234.44 1149.94")) == ([29619.14, -26234.44, 1149.94], None)
    assert HUD.read_dbg(frame("29619#14 -26234.44 1149.94#"))[0] == [29619.14, -26234.44, 1149.94]   # a '?' point
    assert HUD.read_dbg(frame("15#63.82 -5643.20 5882.23"))[0] is None            # not 15.63
    assert HUD.read_dbg(frame("#1607.77 -30548.06 6348.02"))[0] is None           # not 1607.77
    assert HUD.read_dbg(frame("#24217.65 33525.88 867.56"))[0] is None            # a lost minus sign
    assert HUD.read_dbg(frame("100.00 200.00"))[0] is None                        # two numbers only
    for line, xyz in (("28619-14--26234-44 1148-94   ?", (28619.14, -26234.44, 1148.94)),
                      ("-28653?76--18149-44 707-08   -", (-28653.76, -18149.44, 707.08)),
                      ("15830-75 -26232-44 1270-57?-  ", (15830.75, -26232.44, 1270.57))):
        g = HUD.POSRX.match(line).groups()
        assert tuple(float(g[2 * i] + '.' + g[2 * i + 1]) for i in range(3)) == xyz
    for line in ("15?63-82--5643-20-5882-23  ---", "?1607-77--30548-06 6348-02   ?", "?28744-84--19830-08 545-97   -",
                 "-7?77-31-27333-04-8092-86-----"):
        assert HUD.POSRX.match(line) is None
    assert HUD.read_dbg(frame("299.00", y=50))[1] == 299.0                        # VEL line as before


def _tools():
    root = Path(__file__).resolve().parent.parent
    for p in (root / "scanner", root / "tools"):
        if str(p) not in sys.path: sys.path.insert(0, str(p))
    import region_cache, check_set
    return region_cache, check_set


def test_region_cache_round_trip():
    """Developer tool: the region cache keeps the readers' boxes bit for bit, so readers on the cache give exactly
    what they give on the full frame (synthetic frames: noise + a squads counter + an own-stats strip)."""
    import numpy as np
    RC, _ = _tools()
    import pcs_hud as HUD
    rng = np.random.default_rng(7)

    def cells(digit, h, w):
        bits = next(t for d, t in HUD.SquadsLeft.T if d == digit)
        g = np.array([(bits >> (191 - i)) & 1 for i in range(192)], np.uint8).reshape(16, 12)
        from PIL import Image
        return np.asarray(Image.fromarray(g * 255).resize((w, h), Image.NEAREST)) > 127

    def frame(n, kills):
        img = rng.integers(0, 120, (1440, 2560, 3), dtype=np.uint8)          # a noisy scene: no easy compression
        for x in range(2140, 2286, 16): img[77:99, x:x + 4] = 255
        img[77:99, 2288:2292] = 255
        x = 2130
        for ch in reversed(str(n)):
            img[77:99, x - 14:x][cells(ch, 22, 14)] = 255; x -= 18
        img[126:162, 2200:2380] = 40                                          # the damage plate
        d0, _ = _own_put(HUD, img, "S", str(kills * 100 + 7), x_end=2336)
        img[132:156, d0 - 40:d0 - 3] = 255                                   # its icon
        return img
    frames = [(60.0 * k + 0.5 * i, frame(20 - i, 1 + i % 5)) for k in (0, 2) for i in range(3)]   # two minutes, one gap
    with tempfile.TemporaryDirectory() as d:
        wr = RC.Writer(d)
        for t, img in frames: wr.add(t, img)
        wr.close(); RC.write_index(d, recording="synthetic.mp4", frames=len(frames))
        c = RC.Cache(d)
        assert c.minutes == [0, 2] and c.times() == [t for t, _ in frames]
        got = [(t, a.copy()) for t, a in c.frames()]
        assert [t for t, _ in got] == [t for t, _ in frames]
        for (t, a), (_, img) in zip(got, frames):
            for y0, y1, x0, x1 in RC.BOXES.values():
                assert np.array_equal(a[y0:y1, x0:x1], img[y0:y1, x0:x1]), t
            assert a[700:800, 1000:1100].max() == 0                         # outside the boxes: black
            for name in ("squads", "own", "ranked", "banner", "ring", "dbg"):
                assert RC.READERS[name][1](a) == RC.READERS[name][1](img), (t, name)
        assert [RC.READERS["squads"][1](a) for _, a in got] == [20, 19, 18, 20, 19, 18]
        assert RC.READERS["own"][1](got[1][1]) == {"damage": 207}
        # only the boxes a reader needs are decoded, and a time window only opens the minutes it covers
        assert [t for t, _ in c.crops(120, 121, ["counters"])] == [120.0, 120.5] and RC.boxes_for(["squads"]) == ["counters"]
        reads = RC.run_readers(c, ["squads"])
        assert [v for _, v in reads["squads"]] == [20, 19, 18, 20, 19, 18]
        assert RC.summary(reads)[0].startswith("   0 min: squads 3x")


def test_repo_check_refuses_private_files():
    """tools/repo_check.py (CI, before the tests): no game files, scan results, sign-in files or secrets in the
    public repo; our own icons pass. Never prints the matched text."""
    root = Path(__file__).resolve().parent.parent
    if str(root / "tools") not in sys.path:
        sys.path.insert(0, str(root / "tools"))
    import repo_check as R
    t = TMP / f"repo-{_uniq()}"
    files = {
        "app/ok.py": b"x = 1\nKEY = 'pcs_' + 'K' * 43   # built at run time: fine\n",
        "app/assets/pcs.png": b"\x89PNG\r\n\x1a\n\0\0",
        "scanner/pcs_weapons.npz": b"PK\x03\x04",
        "client.json": b"{}",
        "app/client_secret_123.json": b"{}",
        "data/x.scan.json": b"{}",
        "app/web/new.png": b"\x89PNG\r\n\x1a\n\0\0",
        "app/leak.py": ("token = 'ya29." + "a" * 60 + "'\n").encode(),
        "app/leak2.py": ("k = 'pcs_" + "Q" * 43 + "'\n").encode(),
        "app/leak3.txt": ("-----BEGIN " + "RSA PRIVATE KEY-----\nabc\n").encode(),   # split: this file stays clean
        "tools/big.json": b"[" + b"0," * 600000 + b"0]",
        "app/fake.py": b"t = 'ya29.a0Abc_def-ghi'  # a short test fake: fine\n",
    }
    for rel, data in files.items():
        p = t / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    bad = dict(R.check(str(t), list(files)))
    assert set(bad) == {"scanner/pcs_weapons.npz", "client.json", "app/client_secret_123.json", "data/x.scan.json",
                        "app/web/new.png", "app/leak.py", "app/leak2.py", "app/leak3.txt", "tools/big.json"}, bad
    assert bad["app/leak.py"] == "Google OAuth token" and bad["app/leak2.py"] == "hub key or invite code"
    assert "aaaa" not in " ".join(bad.values())
    # the real repo is clean (git ls-files when this is a checkout)
    try:
        tracked = R.tracked(str(root))
    except Exception:
        tracked = None
    if tracked:
        assert R.check(str(root), tracked) == []


def test_checksets_event_scorers():
    """Developer tool: tools/checksets.py scores the event check sets (bans, fights, highlights, mode, own state,
    respawns, heals / abilities) on made-up scan.json files: found / missed / false, results right, per split."""
    import json as _json
    root = Path(__file__).resolve().parent.parent
    if str(root / "tools") not in sys.path:
        sys.path.insert(0, str(root / "tools"))
    import checksets as C
    folder, scans = TMP / f"cs-{_uniq()}", TMP / f"cs-scans-{_uniq()}"
    folder.mkdir()
    scans.mkdir()

    def w(name, d):
        (folder / name).write_text(_json.dumps(d), encoding="utf-8")

    w("checkset-bans.json", {
        "games": [{"recording": "A", "game": 0, "selectAt": 100, "bans": ["crypto", "vantage"], "split": "dev"},
                  {"recording": "A", "game": 1, "selectAt": 900, "bans": ["seer", "wraith"], "split": "held"}],
        "negatives": ["B (no ban shown)"]})
    w("checkset-fights.json", {
        "fights": [{"rec": "A", "t0": 300, "t1": 320, "result": "won", "thirdParty": False, "split": "dev"},
                   {"rec": "A", "t0": 500, "t1": 510, "result": "lost", "thirdParty": True, "split": "dev"},
                   {"rec": "A", "t0": 700, "t1": 705, "result": "even", "split": "held"}],
        "notFights": [{"rec": "A", "t": 600, "split": "dev"}],
        "ring": [{"rec": "A", "t0": 400, "t1": 420, "outside": True, "split": "dev"},
                 {"rec": "A", "t": [450, 800], "outside": False, "split": "dev"}]})
    w("checkset-highlights.json", {
        "_about": "x",
        "A": {"split": "dev", "highlights": [{"t0": 300, "t1": 310, "kind": "multi+wipe"},
                                             {"t0": 1000, "t1": 1001, "kind": "double"}],
              "borderline": [{"t0": 1200, "t1": 1206}]}})
    w("checkset-mode.json", {"truths": {"A.mp4": {"split": "dev", "modes": ["ranked", "pubs"]},
                                        "B.mp4": {"split": "held", "modes": [None]}}})
    w("checkset-own-state.json", {
        "scope": {"A.mp4": [0, 2000]},
        "knocks": [{"recording": "A.mp4", "t": 330, "end": 340, "outcome": "revived", "split": "dev"},
                   {"recording": "A.mp4", "t": 520, "end": 530, "outcome": "died", "split": "dev"}],
        "bars": [{"recording": "A.mp4", "t": 250, "who": "self", "state": "alive", "tier": "blue", "shield": 72,
                  "health": 100, "split": "dev"},
                 {"recording": "A.mp4", "t": 335, "who": "self", "state": "knocked", "split": "dev"},
                 {"recording": "A.mp4", "t": 250, "who": "mate", "slot": 2, "state": "alive", "tier": "white",
                  "shield": 50, "health": 60, "split": "dev"}]})
    w("checkset-respawn-ring.json", {"respawns": [{"recording": "A.mp4", "t": 610, "tol": 6, "who": "self", "split": "dev"},
                                                  {"recording": "A.mp4", "t": 640, "tol": 6, "who": "teammate", "split": "dev"}]})
    w("checkset-usage.json", {
        "windows": [{"recording": "A.mp4", "from": 200, "to": 400, "what": "heals+tactical", "split": "dev"}],
        "heals": [{"recording": "A.mp4", "t": 210, "item": "cell", "done": True, "split": "dev"},
                  {"recording": "A.mp4", "t": 230, "item": "battery", "done": False, "split": "dev"}],
        "abilities": [{"recording": "A.mp4", "t": 260, "kind": "tactical", "split": "dev"}]})
    g0 = {"tStart": 120, "mode": "ranked", "select": {"tFirst": 95, "tLast": 110},
          "bans": [{"legend": "crypto"}, {"legend": "vantage"}],
          "fights": [{"t0": 298, "t1": 322, "result": "won", "thirdParty": False},
                     {"t0": 505, "t1": 512, "result": "even", "thirdParty": True},
                     {"t0": 598, "t1": 601, "result": "lost"}],
          "ringDamage": {"segments": [{"t0": 405, "t1": 415}, {"t0": 798, "t1": 802}]},
          "highlights": [{"t0": 305, "t1": 309, "kind": "multi", "tags": ["multi", "wipe"]},
                         {"t0": 1203, "t1": 1204, "kind": "double", "tags": ["double"]},
                         {"t0": 1500, "t1": 1501, "kind": "double", "tags": ["double"]}],
          "ownKnocks": [{"t": 331, "end": 340, "outcome": "revived"}, {"t": 900, "end": 905, "outcome": "died"}],
          "shieldTimeline": {"cols": ["t", "tier", "shield", "health"], "self": [[200, "blue", 75, 100], [331, "knocked"]],
                             "mates": [[[200, "white", 50, 98]], [[200, "white", 50, 62]]]},
          "respawns": [{"t": 613, "who": "self"}, {"t": 700, "who": "teammate"}],
          "heals": [{"t": 211, "item": "cell", "done": True}, {"t": 231, "item": "cell", "done": True},
                    {"t": 300, "item": "syringe", "done": True}],
          "abilities": [{"t": 261, "kind": "tactical"}, {"t": 350, "kind": "tactical"}]}
    g1 = {"tStart": 930, "mode": None, "select": {"tFirst": 880, "tLast": 905}, "bans": [{"legend": "seer"}]}
    (scans / "A.scan.json").write_text(_json.dumps({"games": [g0, g1]}), encoding="utf-8")
    (scans / "B.scan.json").write_text(_json.dumps({"games": [{"tStart": 10, "mode": "unknown"}]}), encoding="utf-8")
    assert C.recordings(str(folder)) == ["A", "B"]
    res, misses, missing = C.score_all(str(folder), str(scans))
    assert missing == []
    b = res["bans"]["all"]
    assert (b["games"], b["gamesRight"], b["legendsFound"], b["legends"], b["negativeFalse"]) == (2, 1, 3, 4, 0), b
    f = res["fights"]
    assert f["dev"]["found"] == 2 and f["dev"]["resultRight"] == 1 and f["dev"]["thirdPartyRight"] == 2, f
    assert f["held"]["fights"] == 1 and f["held"].get("found", 0) == 0
    assert f["dev"]["notFightsFalse"] == 1 and f["dev"]["ringFound"] == 1 and f["dev"]["redSceneryFalse"] == 1
    h = res["highlights"]["dev"]
    assert (h["highlights"], h["found"], h["kindRight"], h["borderline"], h["false"]) == (2, 1, 1, 1, 1), h
    m = res["mode"]
    assert m["dev"]["games"] == 2 and m["dev"]["right"] == 1 and m["held"]["notGamesRight"] == 1, m
    o = res["ownState"]["dev"]
    assert (o["knocks"], o["found"], o["outcomeRight"], o["false"]) == (2, 1, 1, 1), o
    assert o["bars"] == 3 and o["barsRead"] == 3 and o["barsRight"] == 3, o     # within 5: shield 75 / 72, health 62 / 60
    r = res["respawns"]["dev"]
    assert (r["respawns"], r["found"], r["selfFound"], r.get("teammateFound", 0)) == (2, 1, 1, 0), r
    u = res["usage"]["dev"]
    assert (u["heals"], u["healsFound"], u["itemRight"], u["doneRight"], u["healsFalse"]) == (2, 2, 1, 1, 1), u
    assert (u["tacticals"], u["tacticalsFound"], u["tacticalsFalse"]) == (1, 1, 1) and "ults" not in u, u
    assert any(x["what"] == "fight result" for x in misses["fights"])
    # a missing scan counts its truths as unread, never as false ones
    (scans / "A.scan.json").unlink()
    res, _, missing = C.score_all(str(folder), str(scans), split="dev")
    assert missing == ["A"] and res["fights"]["dev"]["missed"] == 2 and "false" not in res["highlights"]["dev"]
    assert C.main(["score", str(folder), "--scans", str(scans), "--json", str(folder / "out.json")]) == 0
    assert _json.loads((folder / "out.json").read_text(encoding="utf-8"))["format"] == "pcs-checksets-score/1"


def test_check_set_scoring():
    """Developer tool: the check set scorer counts truths, reads and correct reads per field, at the nearest
    keyframe and within 3 s."""
    _, CS = _tools()
    truths = [
        {"recording": "r.mp4", "t": 100, "squadsLeft": 8, "kills": 3, "damage": 1123},
        {"recording": "r.mp4", "t": 200, "squadsLeft": 14, "kills": 2},
        {"recording": "r.mp4", "t": 300, "legends": ["catalyst", "vantage", "bangalore"], "self": 3, "ranked": True},
        {"recording": "r.mp4", "t": 400, "mode": "ranked", "map": "SP"},
    ]
    sel = {"ranked": True, "squad": [{"slot": 1, "legend": "catalyst", "self": False}, {"slot": 2, "legend": "vantage", "self": False},
                                     {"slot": 3, "legend": "bangalore", "self": True}]}
    data = {   # keyframes: time -> reads
        99.0: {"squads": 8, "own": {"kills": 3}}, 100.0: {"squads": 8, "own": {"kills": 3}},
        199.0: {"squads": 14, "own": {"kills": 2}}, 200.0: {"squads": 41, "own": {}}, 202.0: {"squads": 14, "own": {}},
        300.0: {"legends": sel},
        401.0: {"banner": {"mode": "ranked", "map": None}}, 404.0: {"banner": {"mode": "ranked", "map": "SP"}},
    }

    def reads_at(rec, t0, t1, readers):
        return [(t, {r: v.get(r) for r in readers}) for t, v in sorted(data.items()) if t0 <= t <= t1]
    res = CS.score(truths, reads_at)
    row = lambda f: tuple(res[f][k] for k in ("n", "nearRead", "nearOk", "winRead", "winOk"))
    assert row("squadsLeft") == (2, 2, 1, 2, 2), row("squadsLeft")
    assert row("kills") == (2, 1, 1, 2, 2), row("kills")
    assert row("damage") == (1, 0, 0, 0, 0)
    assert row("legends") == row("self") == row("ranked") == (1, 1, 1, 1, 1)
    assert row("mode") == (1, 1, 1, 1, 1) and row("map") == (1, 0, 0, 0, 0), row("map")   # 404 is outside +-3 s
    assert [m["t"] for m in res["squadsLeft"]["misses"]] == [200] and res["squadsLeft"]["misses"][0]["nearest"] == 41
    assert CS.score(truths, reads_at, fields=["kills"]).keys() == {"kills"}
    assert "squadsLeft" in CS.table(res) and "miss damage" in CS.table(res)
    ex = Path(__file__).resolve().parent.parent / "tools" / "checkset_example.json"
    assert len(CS.load(str(ex))) >= 2
    # the strip's third number: legacy field 'knocks' (old truth files) and 'teamAssists' score the same read
    ta = CS.score([{"recording": "r.mp4", "t": 500, "knocks": 2, "teamAssists": 2}],
                  lambda rec, t0, t1, readers: [(500.0, {"own": {"knocks": 2}})])
    assert ta["knocks"]["nearOk"] == ta["teamAssists"]["nearOk"] == 1, ta
    # the end-of-game summary: the player's own card (middle) field by field, a teammate's card as a whole
    rc = {"cards": [{"kills": 1, "damage": 40}, {"kills": 3, "knocks": 3, "damage": 461}, {}], "placement": 14}
    sc = CS.score([{"recording": "r.mp4", "t": 600, "recapKnocks": 3, "recapDamage": 461, "recapPlacement": 14,
                    "recapSquadKills": 4, "recapLeft": {"kills": 1, "damage": 40}, "recapRight": {"kills": 0}}],
                  lambda rec, t0, t1, readers: [(600.0, {"recap": rc})])
    got = {f: (r["nearRead"], r["nearOk"]) for f, r in sc.items()}
    assert got == {"recapKnocks": (1, 1), "recapDamage": (1, 1), "recapPlacement": (1, 1), "recapSquadKills": (0, 0),
                   "recapLeft": (1, 1), "recapRight": (0, 0)}, got


def test_landing_place_broken_moon():
    """Broken Moon landings get map coordinates (the game's own minimap transform, checked on own-arrow / POS pairs) and a
    place name only near a POI centre (the map has centres, no outlines; the middle is named since PR #41). Maps without a transform still give None."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD
    import pcs_scan as SCAN
    x, y = HUD.to_map("BM", -13757.28, -22228.53)             # 4 Nov, landed in the domes of Cultivation
    assert 0 < x < 100 and 0 < y < 100 and abs(x - 36.32) < 0.05 and abs(y - 76.41) < 0.05, (x, y)
    assert SCAN.landing_poi("BM", x, y) == "bm-cultivation"
    assert SCAN.landing_poi("BM", *HUD.to_map("BM", -9555.07, 22030.99)) == "bm-the-core"    # 15 Nov, The Core
    assert SCAN.landing_poi("BM", *HUD.to_map("BM", -8772.64, -2841.75)) == "bm-quarantine-zone"  # the middle (PR #41)
    assert SCAN.landing_poi("BM", *HUD.to_map("BM", -5572.87, -10867.06)) == "bm-quarantine-zone"  # 11.5 % away, Hazmat 13.1
    assert SCAN.landing_poi("BM", 95, 95) is None                                            # > 12 % from every centre
    assert "BM" not in HUD.CAL_UNCHECKED and "KC" in HUD.CAL_UNCHECKED
    assert HUD.to_map("OL", 0, 0) is None and HUD.to_map("?", 0, 0) is None
    assert HUD.to_map("WE", 0, 0) == (49.46, 49.82)                                          # fitted maps unchanged
    for mx, my in ((10, 10), (50, 50), (90, 70)):                                           # outlined maps: as poi_at
        assert SCAN.landing_poi("WE", mx, my) == SCAN.poi_at("WE", mx, my)[0]


def test_landing_place_e_district():
    """E-District uses the game's own minimap transform (coach's decision, 16 Nov 2026): the map's centre is world 0, 0,
    own-arrow / POS pairs fit within half a percent, and the known landings keep their place."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD
    import pcs_scan as SCAN
    assert HUD.CAL["ED"] == HUD._game_tx(-43008, 43008, 21) and "ED" not in HUD.CAL_UNCHECKED
    assert HUD.to_map("ED", 0, 0) == (50.0, 50.0)
    ax, ay = HUD.to_map("ED", -11889, 8641)                   # 4 Nov: own arrow on the full map at 36.24, 40.35
    assert abs(ax - 36.24) < 0.5 and abs(ay - 40.35) < 0.5, (ax, ay)
    x, y = HUD.to_map("ED", 26519.45, 8113.98)                # 15 Nov, landed in The Heights (east edge: moved most)
    assert abs(x - 80.83) < 0.05 and abs(y - 40.57) < 0.05, (x, y)
    assert SCAN.landing_poi("ED", x, y) == "ed-heights"
    assert SCAN.landing_poi("ED", *HUD.to_map("ED", 4103.86, 6782.84)) == "ed-energy-bank"     # 4 Nov
    assert SCAN.landing_poi("ED", *HUD.to_map("ED", -23252.34, -8508.78)) == "ed-neon-square"  # 4 Nov
    assert SCAN.landing_poi("ED", *HUD.to_map("ED", -4046.32, -33641.3)) == "ed-shipyard-arcade"  # 3 Nov, south edge


def test_death_and_spectating_do_not_split_a_game():
    """A game is cut in two without a drop / select screen only where a new game's ring clock starts: round 1's
    countdown in the player's own view. After the player's death the overlay goes quiet, then shows a teammate's
    position and a later ring phase while spectating: the same game (14 Dec 2026, Broken Moon: game 1's recap landed in
    a "game 2" that started 4 min early, inside game 1). A game seen without its drop or select screen never takes a
    jump from the game before it."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD
    import pcs_scan as SCAN

    def s(t, v, x, y, spec=False, pre=False, z=1000.0, vel=0.0):
        return [float(t), 1 if v is not None else -1, v, spec, float(x), float(y), z, vel, False, pre]

    game = [s(t, 220 - t, -20000 + t, 5000, pre=True) for t in range(100, 161)]           # round 1 countdown, own view
    game += [s(t, 490 - t, -20000 + t, 4000) for t in range(230, 301)]                     # ring 1 closing
    # the player dies at 300: 40 s without the overlay, then a teammate's position far away and ring 2 closing (a
    # phase that fits no ring time of Broken Moon's schedule), seen while spectating
    spect = [s(t, None, 5000, 9000) for t in range(340, 346)] + [s(t, 600 - t, 5000, 9000, spec=True) for t in range(346, 361)]
    S = game + spect
    assert HUD.restart_cuts(S, HUD.ring_segments(S), "BM") == []
    # a real new game after the gap: round 1's countdown in own view, off the first game's schedule
    new = [s(t, None, 5000, 9000) for t in range(340, 351)] + [s(t, 520 - t, 5000, 9000, pre=True) for t in range(351, 391)]
    S = game + new
    assert HUD.restart_cuts(S, HUD.ring_segments(S), "BM") == [301.0]
    games = SCAN.split_restarts([{"tStart": 100.0, "tEnd": 160.0, "map": "BM", "drop": None, "harvesters": [],
                                  "select": {"tFirst": 80.0, "tLast": 100.0}}], game + spect)
    assert [g["tStart"] for g in games] == [100.0], games

    # game 2 (no drop or select screen read) never takes game 1's jump as its own
    fall = [s(170, None, -15000, 3000, z=3000.0, vel=0.0), s(171, None, -15010, 3000, z=2990.0, vel=120.0)]
    fall += [s(172 + k, None, -15020 - 30 * k, 3000, z=2900.0 - 350 * k, vel=1500.0) for k in range(6)]
    fall += [s(178 + k, None, -15200, 3000, z=500.0, vel=300.0) for k in range(3)]
    g1 = {"tStart": 100.0, "tEnd": 100.0, "map": "BM", "drop": None, "harvesters": [], "calib": [],
          "select": {"tFirst": 80.0, "tLast": 100.0, "squad": []}}
    g2 = {"tStart": 400.0, "tEnd": 400.0, "map": "BM", "drop": None, "harvesters": [], "calib": []}
    late = [s(t, 520 - t, 8000, 9000, pre=True) for t in range(400, 431)]
    samples = sorted(fall + game + late)
    out = SCAN.timeline([g1, g2], samples)
    assert out[0]["landing"] and out[0]["landing"]["exitAt"] == 171.0, out[0]["landing"]
    assert out[1]["landing"] is None and out[1]["tStart"] == 400.0, (out[1]["landing"], out[1]["tStart"])


def test_ring_rounds_numbered_on_broken_moon():
    """Broken Moon has its own ring schedule (measured on our BM scans, Dec 2026): every ring phase gets its round,
    where the World's Edge timings it borrowed before left every phase after ring 1 closing without a number."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD

    # a pubs game of 15 Nov 2026 (ring clock ends, seconds after round 1's countdown ended at 2214.5)
    seen = [("W", 0.0), ("C", 271.6), ("W", 396.0), ("C", 512.7), ("W", 605.0), ("C", 652.1), ("W", 746.0),
            ("C", 798.2), ("W", 877.0), ("C", 932.0), ("W", 996.0)]

    def segs():
        return [{"style": "roundIcon" if k == "W" else "bar", "firstV": 74 if k == "W" else 120, "endsAt": 2214.5 + o}
                for k, o in seen]

    got = [(r["kind"], r["round"]) for r in HUD.number_rounds(segs(), "BM")]
    assert got == [("wait", 1), ("closing", 1), ("wait", 2), ("closing", 2), ("wait", 3), ("closing", 3),
                   ("wait", 4), ("closing", 4), ("wait", 5), ("closing", 5), ("wait", 6)], got
    # the World's Edge timings do not fit Broken Moon (what BM got before)
    we = HUD.number_rounds(segs(), "WE")
    assert sum(r["round"] is None for r in we) >= 5, [(r["kind"], r["round"]) for r in we]
    # every map with a schedule: phases in time order, waits and closings alternating from ring 1 closing
    for mp, off in HUD.SCHED.items():
        assert [o for _, _, o in off] == sorted(o for _, _, o in off), mp
        assert [k for k, _, _ in off] == ["C", "W"] * (len(off) // 2) + ["C"] * (len(off) % 2), mp


def test_hub_answer_shown_on_recording():
    """What the hub answered for a recording ("Sent to hub: 11 games") is kept on it (Recordings list) and told."""
    from pcs_recorder.runtime import Sent

    class HubWithAnswer(FakeHub):
        def upload(self, files):
            self.uploads.append([f.name for f in files])
            out = Sent(["the team hub"])
            out.hub_note = "Sent to hub: 11 games"
            return out
    retention.INDEX_FILE.unlink(missing_ok=True)
    s = settings.load()
    s.folder = str(TMP / f"vids-{_uniq()}")
    v = make_file(s.folder_path, "Apex Legends_hub.mp4", UNIT)
    out = v.with_suffix(".scan")
    out.mkdir()
    (out / (v.stem + ".scan.json")).write_text('{"games": [{"map": "SP"}]}')
    (out / (v.stem + ".feed.json")).write_text("{}")
    hub, ui = HubWithAnswer(), FakeUI()
    r = Recorder(s, FakeOBS(s.folder_path), hub, ui, fake_scan, is_apex_running=lambda: False)
    r.idx = {"k": retention.Entry(path=str(v), started=time.time(), status="scanned")}
    r._retry_uploads()
    e = r.idx["k"]
    assert e.status == "uploaded" and e.note == "Sent to hub: 11 games", vars(e)
    assert hub.uploads == [[v.stem + ".feed.json", v.stem + ".scan.json"]], hub.uploads   # one upload, both files
    assert any(t == "Results sent" and "11 games" in m for t, m, *_ in ui.notes), ui.notes
    r._retry_uploads()
    assert len(hub.uploads) == 1                                                       # never sent twice


class HubThenDrive(FakeHub):
    """A Sender stand-in for results an older version sent to Google Drive only: the first upload "goes through"
    without the hub (hub_ok False = "Not on hub yet"), the hub fails with `fail` (a HubError kind) until it is None.
    `blocked` = what Sender.hub_blocked() would say (refused key, 429 wait)."""

    def __init__(self):
        super().__init__()
        self.fail, self.blocked, self.hub_calls = "network", "", []

    def upload(self, files):
        from pcs_recorder.runtime import Sent
        out = Sent(["Google Drive"])
        out.hub_ok, out.hub_why = False, "Hub not reachable"
        out.hub_note = "Not sent to hub: the team hub didn't answer"
        return out

    def hub_blocked(self):
        return self.blocked

    def upload_hub(self, files):
        from pcs_recorder import hub as hubmod
        self.hub_calls.append([f.name for f in files])
        if self.fail:
            raise hubmod.HubError("no", self.fail, {"refused": 401, "wait": 429, "http": 500}.get(self.fail, 0))
        return "Sent to hub: 2 games"


def _hub_recorder(n=1, status="scanned", age_days=0.0, note=""):
    retention.INDEX_FILE.unlink(missing_ok=True)
    retention.SENT_FILE.unlink(missing_ok=True)
    s = settings.load()
    s.folder, s.hub_url = str(TMP / f"vids-{_uniq()}"), "http://hub.test:8420"
    idx = {}
    for i in range(n):
        v = make_file(s.folder_path, f"Apex Legends_h{i}.mp4", UNIT)
        out = v.with_suffix(".scan")
        out.mkdir()
        (out / (v.stem + ".scan.json")).write_text('{"games": [{"map": "SP"}, {"map": "WE"}]}')
        idx[f"k{i}"] = retention.Entry(path=str(v), started=time.time() - age_days * 86400 - i, status=status, note=note)
    retention.save_index(idx)
    clock = {"t": time.time()}
    hub, ui = HubThenDrive(), FakeUI()
    r = Recorder(s, FakeOBS(s.folder_path), hub, ui, fake_scan, is_apex_running=lambda: False, clock=lambda: clock["t"])
    return r, hub, ui, clock


def test_hub_retried_when_only_drive_took_it():
    """Drive took the results, the hub was down: the recording shows "Not on hub yet", the hub is tried again on
    its own (backoff 1, 2, 4… min) until it takes them, then never again; nothing goes out while Apex runs."""
    r, hub, ui, clock = _hub_recorder()
    r._retry_uploads()
    assert r.idx["k0"].status == "uploaded" and r.hub_state("k0") == {"hub": "pending", "why": "Hub not reachable"}
    assert any(t == "Results sent" and "by itself" in m for t, m, *_ in ui.notes), ui.notes
    assert retention.load_sent(r.idx)["k0"]["hub"] == "pending"                        # kept on disk
    r._retry_hub()
    assert len(hub.hub_calls) == 1 and r.hub_state("k0")["hub"] == "pending"
    r._retry_hub(); r._retry_hub()
    assert len(hub.hub_calls) == 1                                                     # waits 1 min
    clock["t"] += 61; r._retry_hub()
    assert len(hub.hub_calls) == 2                                                     # then 2 min
    clock["t"] += 61; r._retry_hub()
    assert len(hub.hub_calls) == 2
    hub.fail = None                                                                    # hub back
    apex = {"on": True}
    r.is_apex_running = lambda: apex["on"]
    r._start = lambda: None                                                            # no recording in this test
    clock["t"] += 120; r.tick()
    assert len(hub.hub_calls) == 2                                                     # never while Apex runs
    apex["on"] = False; r.tick(); r.wait_uploads()
    assert len(hub.hub_calls) == 3 and r.hub_state("k0") == {"hub": "sent", "why": ""}
    assert r.idx["k0"].note == "Sent to hub: 2 games"
    assert any(t == "Sent to hub" and "2 games" in m for t, m, *_ in ui.notes), ui.notes
    clock["t"] += 3600; r.tick(); r.wait_uploads(); r._retry_hub()
    assert len(hub.hub_calls) == 3                                                     # a 200 is never re-sent
    # after a restart the state is read back: still on the hub, nothing re-sent
    r2 = Recorder(r.s, FakeOBS(r.s.folder_path), hub, FakeUI(), fake_scan, is_apex_running=lambda: False)
    assert r2.hub_state("k0")["hub"] == "sent"
    r2._retry_hub()
    assert len(hub.hub_calls) == 3


def test_hub_requests_say_the_app_version():
    """Every hub request carries `X-PCS-App: <version>` (the coach's health page: who runs an old app); an odd
    or unknown version is not sent. Never the key in it."""
    import json as _json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import pcs_core
    from pcs_recorder import hub
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            seen.append(self.headers.get("X-PCS-App"))
            data = _json.dumps({"name": "Moe", "role": "player"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    real = dict(pcs_core.BUILD)
    try:
        hub.set_key("pcs_" + "K" * 43)
        hub.reset()
        for version, sent in (("1.12.0", "1.12.0"), ("dev-291", "dev-291"), ("1.0 <x>", None), ("", None),
                              ("x" * 40, None)):
            pcs_core.BUILD["version"] = version
            assert hub.app_version() == (sent or "")
            assert hub.request(url, "GET", "/api/me").json()["name"] == "Moe"
            assert seen[-1] == sent, (version, seen)
        assert all("pcs_" not in (v or "") for v in seen)
    finally:
        pcs_core.BUILD.clear()
        pcs_core.BUILD.update(real)
        hub.set_key(None)
        hub.reset()
        srv.shutdown()


def test_hub_key_refused_then_fixed():
    """A refused key: nothing is tried while the key stays the same ("Key refused" shown); a new key = sent."""
    r, hub, ui, clock = _hub_recorder(n=2)
    r._retry_uploads()
    assert all(r.hub_state(k)["hub"] == "pending" for k in ("k0", "k1"))
    hub.fail = "refused"
    r._retry_hub()
    assert len(hub.hub_calls) == 1 and all(r.hub_state(k)["why"] == "Key refused" for k in ("k0", "k1"))
    hub.blocked = "Key refused"                                                        # what hub.py now knows
    for _ in range(5):
        clock["t"] += 3600; r._retry_hub()
    assert len(hub.hub_calls) == 1                                                     # stopped until the key changes
    hub.blocked, hub.fail = "", None                                                   # new key pasted
    r._retry_hub()
    assert len(hub.hub_calls) == 3 and all(r.hub_state(k)["hub"] == "sent" for k in ("k0", "k1"))
    assert [t for t, *_ in ui.notes].count("Sent to hub") == 1                         # one message for both
    # 429: waits, no backoff counted, goes out when the wait is over
    r3, hub3, _, clock3 = _hub_recorder()
    r3._retry_uploads()
    hub3.blocked = "Hub asks to wait"
    r3._retry_hub()
    assert not hub3.hub_calls and r3.hub_state("k0")["why"] == "Hub asks to wait"
    hub3.blocked, hub3.fail = "", None
    r3._retry_hub()
    assert r3.hub_state("k0")["hub"] == "sent"


def test_old_uploaded_recordings_not_flooded():
    """After the update: recordings "uploaded" by the old rule. Those the hub confirmed stay sent; only the last
    3 days' others are tried on the hub again; older ones are left alone."""
    r, hub, ui, clock = _hub_recorder(n=3, status="uploaded", age_days=10)
    assert all(r.hub_state(k)["hub"] == "" for k in r.idx), r.sent                # 10 days old: not re-sent
    hub.fail = None
    r._retry_hub()
    assert not hub.hub_calls
    r, hub, ui, clock = _hub_recorder(n=1, status="uploaded", age_days=1, note="Sent to hub: 4 games")
    assert r.hub_state("k0")["hub"] == "sent"                                          # the hub said so before
    r, hub, ui, clock = _hub_recorder(n=2, status="uploaded", age_days=1, note="Not sent to hub: key refused")
    assert all(r.hub_state(k)["hub"] == "pending" for k in r.idx)
    hub.fail = None
    r._retry_hub()
    assert len(hub.hub_calls) == 2 and all(r.hub_state(k)["hub"] == "sent" for k in r.idx)
    # done once: a later start never sorts them again (the file exists)
    r.idx["k0"].note = ""
    r2 = Recorder(r.s, FakeOBS(r.s.folder_path), hub, FakeUI(), fake_scan, is_apex_running=lambda: False)
    assert r2.hub_state("k0")["hub"] == "sent"
    # no hub set at update time: nothing pending
    retention.SENT_FILE.unlink()
    for e in r.idx.values():
        e.note = ""
    assert retention.load_sent(r.idx, "") == {}


def test_hub_and_drive_both_fine_or_no_hub():
    """Hub took it: "On hub", never retried. No hub set: no hub state at all."""
    from pcs_recorder.runtime import Sent
    r, hub, ui, clock = _hub_recorder()

    def both(files):
        out = Sent(["the team hub"])
        out.hub_ok, out.hub_note = True, "Sent to hub: 2 games"
        return out
    hub.upload = both
    r._retry_uploads()
    assert r.sent["k0"] == {"hub": "sent", "why": ""}
    r._retry_hub()
    assert not hub.hub_calls
    r, hub, ui, clock = _hub_recorder()
    hub.upload = lambda files: Sent(["somewhere else"])                                # hub not tried
    r._retry_uploads()
    assert r.hub_state("k0")["hub"] == ""


def test_no_hub_results_stay_on_pc():
    """No hub address (Google Drive results removed): the results stay on this PC, the player is told once in
    Activity (no pop-up), the recording says why; joining the hub sends them. An old sent.json with a "drive" field
    still loads."""
    from pcs_recorder.core import NoHub
    from pcs_recorder.runtime import Sender, Sent
    r, hub, ui, clock = _hub_recorder(n=2)
    r.s.hub_url = ""
    sender = Sender(r.s)
    try:
        sender.upload([Path("x.scan.json")])
        raise AssertionError("no NoHub")
    except NoHub as e:
        assert "No team hub yet" in str(e) and "stay on this PC" in str(e)
    said = []
    ui.activity = said.append
    r.hub = sender
    for _ in range(3):
        r.next_upload = 0
        r._retry_uploads()
    assert all(e.status == "scanned" for e in r.idx.values())
    assert r.idx["k0"].note == "not sent yet: no team hub"
    assert len(said) == 1 and "No team hub yet" in said[0] and not ui.notes, (said, ui.notes)   # once, no pop-up
    r.s.hub_url = "http://hub.test:8420"                                              # joined
    hub.upload = lambda files: (lambda o: (setattr(o, "hub_ok", True), o)[1])(Sent(["the team hub"]))
    r.hub = hub
    r.next_upload = 0
    r._retry_uploads(); r._retry_uploads()
    assert all(e.status == "uploaded" for e in r.idx.values()), r.idx
    import json
    retention.SENT_FILE.write_text(json.dumps({"k0": {"hub": "pending", "why": "", "drive": "sent"}}))
    assert retention.load_sent(r.idx)["k0"]["hub"] == "pending"                       # older file still read


def _silence_recorder(levels, tracks=("game", "discord", "mic"), consent=True, mutes=()):
    import numpy as np
    retention.INDEX_FILE.unlink(missing_ok=True)
    s = settings.load()
    s.folder = str(TMP / f"vids-{_uniq()}")
    s.comms_consent = consent
    s.game_audio, s.discord_audio, s.mic_audio = "game" in tracks, "discord" in tracks, "mic" in tracks
    s.record_call = "discord" in tracks
    s.voice_app, s.mic_device = "teamspeak", "default"
    clock = {"t": 1_000_000.0}
    ui = FakeUI()
    r = Recorder(s, FakeOBS(s.folder_path), FakeHub(), ui, fake_scan, is_apex_running=lambda: False,
                 clock=lambda: clock["t"])
    read = []

    def track_db(video, i):
        read.append(i)
        return np.array(levels[s.tracks()[i]], dtype=np.float32)
    r.track_db = track_db
    return r, ui, clock, read


def _record(r, clock, minutes, mutes=()):
    r.events = [{"t": 1, "kind": "mute", "track": t, "muted": True} for t in mutes]
    r.silence_thread = None
    r._start_silence_check(str(TMP / "x.mp4"), minutes * 60)
    if r.silence_thread:
        r.silence_thread.join(10)


def test_silent_voice_or_mic_track_warned_once():
    """A voice or mic track silent from start to end (loudest half second under -60 dBFS): told once, short and
    literal; not again for the same setting; again after the setting changed. Normal tracks, short recordings,
    tracks turned off, no consent, a track muted by hotkey: nothing."""
    (settings.APP_DIR / "silence.json").unlink(missing_ok=True)
    quiet, talk = [-120.0] * 1200, [-120.0] * 1100 + [-30.0] * 100
    noise = [-75.0] * 1200                                         # mic noise floor only: still "silent"
    r, ui, clock, read = _silence_recorder({"game": talk, "discord": quiet, "mic": talk})
    _record(r, clock, 60)
    assert [t for t, *_ in ui.notes] == ["Voice track was silent"], ui.notes
    assert "TeamSpeak" in ui.notes[0][1] and "Settings → Voice app" in ui.notes[0][1]
    assert read == [1, 2]                                          # tracks 2 and 3 only, never the game's
    _record(r, clock, 60)
    assert len(ui.notes) == 1                                      # same setting: not told again
    r.s.voice_app = "discord"                                      # setting changed, still silent: told again
    _record(r, clock, 60)
    assert len(ui.notes) == 2 and "Discord" in ui.notes[1][1]
    # mic silent
    r, ui, clock, read = _silence_recorder({"game": talk, "discord": talk, "mic": noise})
    _record(r, clock, 30)
    assert [t for t, *_ in ui.notes] == ["Mic track was silent"] and "Settings → Microphone" in ui.notes[0][1]
    # normal tracks: nothing; and sound again resets, so a later silence is told
    (settings.APP_DIR / "silence.json").unlink(missing_ok=True)
    r, ui, clock, read = _silence_recorder({"game": talk, "discord": talk, "mic": talk})
    _record(r, clock, 60)
    assert ui.notes == []
    # short recording, no consent, track off, muted by hotkey: not checked
    r, ui, clock, read = _silence_recorder({"game": talk, "discord": quiet, "mic": quiet})
    _record(r, clock, 3)
    assert ui.notes == [] and read == []
    r, ui, clock, read = _silence_recorder({"game": talk}, tracks=("game",), consent=False)
    _record(r, clock, 60)
    assert ui.notes == [] and read == []
    r, ui, clock, read = _silence_recorder({"game": talk, "mic": quiet}, tracks=("game", "mic"))
    _record(r, clock, 60, mutes=("mic",))
    assert ui.notes == [] and read == []
    r, ui, clock, read = _silence_recorder({"game": talk, "mic": quiet}, tracks=("game", "mic"))
    _record(r, clock, 60)
    assert [t for t, *_ in ui.notes] == ["Mic track was silent"] and read == [1]      # mic = 2nd track here


def test_youtube_cuts_firing_range():
    """Coach, 27 Nov 2026: Firing Range minutes are cut out of a block's YouTube video when the recording also has
    games, from the scan's `firingRange` stretches, on the safe side (margins around games and hand marks, pieces of
    60 s or more, the next piece starting on the keyframe at or before the cut's end). Chapters, marks and what the
    hub is told (offsets, durations, each recording's kept parts) follow the cut video; a scan without `firingRange`
    is not cut."""
    import json
    import shutil
    import subprocess
    from pcs_recorder import youtube as Y
    games = [{"tStart": 1000.0, "tEndGame": 2000.0}, {"tStart": 6000.0, "tEndGame": 7000.0}]
    fr = [{"t0": 2010.0, "t1": 5900.0, "reads": 3000}, {"t0": 100.0, "t1": 150.0, "reads": 40}]
    assert Y.range_cuts({"games": games}) == [] and Y.range_cuts({"games": [], "firingRange": fr}) == []
    assert Y.range_cuts({"games": games, "firingRange": fr}) == [(2030.0, 5850.0)]       # 30 s after, 150 s before
    marks = {"events": [{"t": 4000.0, "kind": "mark"}, {"t": 3000.0, "kind": "mute", "track": "mic", "muted": True}]}
    assert Y.range_cuts({"games": games, "firingRange": fr}, marks) == [(2030.0, 3940.0), (4060.0, 5850.0)]
    segs = [[0.0, 2030.0, 0.0], [5849.0, 8000.0, 2030.0]]
    assert Y.video_at(segs, 0, 1000.0) == 1000.0 and Y.video_at(segs, 0, 6000.0) == 2030.0 + 151.0
    assert Y.video_at(segs, 0, 3000.0) == 2030.0 and Y.video_at(None, 50.0, 10.0) == 60.0     # in a cut: where it goes on

    if shutil.which("ffmpeg") is None:
        print("  (no ffmpeg: cutting not tested)")
        return
    folder = TMP / f"ytcut-{_uniq()}"
    folder.mkdir()
    real_margin = Y.GAME_MARGIN_S
    Y.GAME_MARGIN_S = (10, 5)                                    # short test videos
    try:
        idx = {}
        for key, scan in (("a", {"games": [{"map": "WE", "mode": "scrim", "tStart": 5.0, "tEndGame": 15.0,
                                           "drop": {"spots": [{"poi": "x"}] * 20}, "landing": {"exitAtExact": 8.0}},
                                          {"map": "SP", "mode": "scrim", "tStart": 110.0, "tEndGame": 115.0,
                                           "drop": {"spots": [{"poi": "x"}] * 20}, "landing": {"exitAtExact": 112.0}}],
                                "firingRange": [{"t0": 30.0, "t1": 95.4, "reads": 60}]}),
                          ("b", {"games": [{"map": "WE", "mode": "scrim", "tStart": 10.0, "tEndGame": 20.0,
                                           "drop": {"spots": [{"poi": "x"}] * 20}, "landing": {"exitAtExact": 12.0}}]})):
            v = folder / f"Apex Legends_{key}.mp4"
            subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=160x90:d=120:r=30",
                            "-f", "lavfi", "-i", "sine=440:d=120", "-map", "0:v", "-map", "1:a", "-c:v", "mpeg4", "-g", "30",
                            "-c:a", "aac", "-shortest", str(v)], check=True)
            (v.with_suffix(".scan")).mkdir()
            (v.with_suffix(".scan") / (v.stem + ".scan.json")).write_text(json.dumps(scan))
            v.with_suffix(".events.json").write_text(json.dumps({"tracks": ["game"], "events": []}))
            idx[key] = retention.Entry(path=str(v), started=time.time() - 3600 + (200 if key == "b" else 0), status="scanned")
        cuts = Y.range_cuts(Y.scan_of(idx["a"]))
        assert cuts == [(30.0, 95.4)], cuts
        pieces = Y.plan_cuts(idx["a"].path, cuts, Y.duration(idx["a"].path))
        assert pieces == [(0.0, 30.0), (95.0, None)], pieces                  # keyframe at or before 95.4
        assert Y.plan_cuts(idx["b"].path, [], 120.0) is None

        class Rec:
            current = None
        rec = Rec()
        rec.idx = idx
        Y.STATE_FILE.unlink(missing_ok=True)
        s = settings.Settings(player="Moe", folder=str(folder), yt_enabled=True, yt_wait_eec=False)
        up = Y.Uploader(s, rec, FakeUI(), lambda: None, lambda: False)
        sent, kept = [], {}

        def send(path, title, desc, privacy=None, kind=None):
            sent.append(desc)
            shutil.copy(path, folder / "uploaded.mp4")
            return "AbCdEfGhIjK"
        up._send = send
        up.state["a"] = {"keys": ["a", "b"]}
        up._upload_block(["a", "b"])
        st = up.state["a"]
        assert st["status"] == "done", st
        sg = st["segments"]
        assert [x[:2] for x in sg[0]] == [[0.0, 30.0], [95.0, 120.0]] and [x[:2] for x in sg[1]] == [[0.0, 120.0]], sg
        assert sg[0][0][2] == 0.0 and abs(sg[0][1][2] - 30.0) < 0.1 and abs(sg[1][0][2] - 55.0) < 0.2, sg
        assert st["offsets"] == [0.0, sg[1][0][2]] and abs(st["durations"][0] - 55.0) < 0.2, st
        out = folder / "uploaded.mp4"
        assert abs(Y.duration(str(out)) - 175.0) < 0.5                       # 65 s of Firing Range cut out
        # the same picture at the mapped times (testsrc draws a moving pattern + counter)
        import numpy as np

        def frame(f, t):
            r = subprocess.run(["ffmpeg", "-loglevel", "error", "-ss", f"{t:.3f}", "-i", f, "-frames:v", "1", "-f",
                                "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True).stdout
            return np.frombuffer(r, np.uint8).astype(int)
        for k, t in (("a", 10.0), ("a", 112.0), ("b", 12.0)):
            i = ["a", "b"].index(k)
            vt = Y.video_at(sg[i], st["offsets"][i], t)
            assert np.abs(frame(idx[k].path, t) - frame(str(out), vt)).mean() < 1.0, (k, t, vt)
        # chapters follow the cut video: game 2 of "a" at 30 + (110 - 95) = 0:45, "b"'s game at 55 + 10 = 1:05
        assert "0:45 Game 2" in sent[0] and "1:05 Game 3" in sent[0], sent[0]
        m = up.video_mapping("a")
        assert m["recordings"][0]["segments"] == sg[0] and "segments" in m["recordings"][1]
        assert [round(g["videoAt"]) for g in m["games"]] == [8, 47, 67], m["games"]     # 112 -> 30 + 17
        assert m["recordings"][0]["offset"] == 0.0
    finally:
        Y.GAME_MARGIN_S = real_margin
        Y.STATE_FILE.unlink(missing_ok=True)


def test_youtube_video_map_to_hub():
    """After a block is on YouTube, the app tells the hub which recordings the video holds, at what offsets (Watch
    together). No hub: nothing. Same retry rules as the scan results; an older hub (404) is asked again later."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pcs_recorder import hub, youtube
    youtube.STATE_FILE.unlink(missing_ok=True)
    folder = TMP / f"ytmap-{_uniq()}"
    folder.mkdir()
    idx = {}
    for key, jump in (("a", 300.5), ("b", 120.0)):
        v = folder / f"Apex Legends_2026.11.13-17.2{key == 'b' and 9 or 4}.mp4"
        v.write_bytes(b"x")
        (v.with_suffix(".scan")).mkdir()
        (v.with_suffix(".scan") / (v.stem + ".scan.json")).write_text(json.dumps(
            {"games": [{"map": "SP", "tStart": 10.0, "landing": {"exitAtExact": jump}}, {"map": "SP", "tStart": 5.0}]}))
        idx[key] = retention.Entry(path=str(v), started=time.time() - 7200, status="scanned")
    seen, answer = [], {"code": 200}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            seen.append((self.path, self.headers.get("Authorization"), json.loads(self.rfile.read(n))))
            data = b'{"ok": true}'
            self.send_response(answer["code"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    key = "pcs_" + "K" * 43                                                  # an obviously fake key

    class Rec:
        current = None
    rec = Rec()
    rec.idx = idx
    clock = [1000.0]
    s = settings.Settings(player="Moe", folder=str(folder), yt_enabled=True, hub_url="")
    up = youtube.Uploader(s, rec, FakeUI(), lambda: None, lambda: False, clock=lambda: clock[0])
    up.state = {"a": {"keys": ["a", "b"], "status": "done", "video": "AbCdEfGhIjK", "title": "Scrims", "at": 1.0,
                      "offsets": [0.0, 3600.25], "durations": [3600.25, 1800.0], "privacy_used": "unlisted",
                      "hub_video": "pending"}}
    try:
        hub.set_key(None)
        hub.reset()
        assert up.send_to_hub() == 0 and not seen                            # no hub address
        s.hub_url = f"http://127.0.0.1:{srv.server_address[1]}"
        assert up.send_to_hub() == 0 and not seen                            # no key
        hub.set_key(key)
        answer["code"] = 500                                                 # the hub fails: backoff
        assert up.send_to_hub() == 0 and len(seen) == 1 and up.hub_next == clock[0] + 60
        assert up.send_to_hub() == 0 and len(seen) == 1                      # not before the backoff
        clock[0] += 61
        answer["code"] = 404                                                 # a hub from before 0.5
        assert up.send_to_hub() == 0 and len(seen) == 2 and up.state["a"]["hub_video_next"] == clock[0] + 6 * 3600
        assert up.send_to_hub() == 0 and len(seen) == 2
        clock[0] += 6 * 3600 + 1
        answer["code"] = 200
        assert up.send_to_hub() == 1 and up.state["a"]["hub_video"] == "sent"
        path, auth, body = seen[-1]
        assert path == "/api/videos" and auth == "Bearer " + key and key not in json.dumps(body)
        assert body == {"video": "AbCdEfGhIjK", "privacy": "unlisted", "title": "Scrims", "duration": 5400.25,
                        "recordings": [{"file": "Apex Legends_2026.11.13-17.24", "offset": 0.0, "duration": 3600.25},
                                       {"file": "Apex Legends_2026.11.13-17.29", "offset": 3600.25, "duration": 1800.0}],
                        "games": [{"file": "Apex Legends_2026.11.13-17.24", "jumpAt": 300.5, "videoAt": 300.5},
                                  {"file": "Apex Legends_2026.11.13-17.29", "jumpAt": 120.0, "videoAt": 3720.25}]}, body
        assert json.loads(youtube.STATE_FILE.read_text())["a"]["hub_video"] == "sent"
        assert up.send_to_hub() == 0 and len(seen) == 3                      # never twice
        # the hub says no (another player's video): not asked again
        up.state["c"] = dict(up.state["a"], video="ZZZZZZZZZZZ", hub_video="pending", at=2.0)
        answer["code"] = 403
        assert up.send_to_hub() == 0 and up.state["c"]["hub_video"] == "refused" and len(seen) == 4
        assert up.send_to_hub() == 0 and len(seen) == 4
        # recordings gone: nothing to tell
        up.state["d"] = dict(up.state["a"], keys=["x"], video="YYYYYYYYYYY", hub_video="pending", at=3.0)
        assert up.send_to_hub() == 0 and up.state["d"]["hub_video"] == "gone" and len(seen) == 4
        # Apex running: the YouTube tick does nothing at all
        up.state["c"]["hub_video"] = "pending"
        up.is_apex_running = lambda: True
        up.tick()
        assert len(seen) == 4
    finally:
        srv.shutdown()
        srv.server_close()
        hub.set_key(None)
        hub.reset()


def test_audio_tracks_cut_after_recording():
    """The review's separate audio tracks are queued for cutting as soon as a recording ends (not when the review
    opens); at start, recent recordings without tracks are queued again and unfinished .part files removed."""
    class FakeCutter:
        def __init__(self):
            self.added, self.cleaned = [], []

        def add(self, path, asked=False):
            self.added.append((Path(path).name, asked))

        def clean(self, folders=()):
            self.cleaned.append(set(folders))
    r, ui, clock, read = _silence_recorder({"game": [], "discord": [], "mic": []})
    r.cutter = FakeCutter()
    apex = {"on": False}
    r.is_apex_running = lambda: apex["on"]
    r._final_file = lambda p, wait_s=0: p
    apex["on"] = True; r.tick()
    apex["on"] = False; r.tick()
    assert r.cutter.added == [("Apex Legends_1.mp4", False)], r.cutter.added       # background, right away
    # one track only: nothing to cut (the video plays its own sound)
    r2, *_ = _silence_recorder({"game": []}, tracks=("game",), consent=False)
    r2.cutter = FakeCutter()
    r2._queue_tracks(str(TMP / "x.mp4"))
    assert r2.cutter.added == []
    # start of the app: a stopped cut's .part file goes, recent recordings without tracks are queued, old ones not
    folder = Path(r.s.folder)
    old = make_file(folder, "Apex Legends_old.mp4", 1000)
    done = make_file(folder, "Apex Legends_done.mp4", 1000)
    done.with_suffix(".events.json").write_text("{}")
    time.sleep(0.05)
    (folder / "Apex Legends_done.track1.m4a").write_bytes(b"x")
    now = clock["t"]
    r.idx["old"] = retention.Entry(path=str(old), started=now - 3 * 86400, status="uploaded")
    r.idx["done"] = retention.Entry(path=str(done), started=now - 3600, status="uploaded")
    c = r.cutter = FakeCutter()
    r.resume_tracks()
    assert c.cleaned and str(folder) in c.cleaned[0]
    assert c.added == [("Apex Legends_1.mp4", False)], c.added
    from pcs_recorder import tracks
    part = folder / "Apex Legends_1.track2.part.m4a"
    part.write_bytes(b"half")
    assert tracks.clean_parts([folder]) == 1 and not part.exists()
    assert (folder / "Apex Legends_done.track1.m4a").exists()                    # finished tracks stay


# ------------------------------------------------------------------ crash reports to the team hub

def _crash_setup(hub_url="http://hub.test:8420", on=True, key=True):
    """The crash reporter attached to a scratch settings object, with a fake key and a send() that records."""
    from pcs_recorder import crash, hub
    s = settings.Settings(hub_url=hub_url, crash_reports=on, encoder="jim_nvenc")
    s.obs_password = "Obs-Pw-" + "q7" * 6
    log_f = TMP / f"app-{_uniq()}.log"
    log_f.write_text("".join(f"2026-11-17 20:00:00 INFO recorder: line {i} " + "x" * 600 + "\n" for i in range(500)),
                     encoding="utf-8")
    crash.R.__init__()
    crash.R.attach(s, "1.10.99", "1.10.98", str(log_f))
    crash.R.sync = True
    sent = []
    crash.R.send = lambda rep: (sent.append(rep), True)[1]
    hub.S.loaded, hub.S.key = True, ("pcs_" + "T3st" * 10 + "abc") if key else None
    return crash, s, sent


def _crash_teardown():
    from pcs_recorder import crash, hub
    crash.R.__init__()
    hub.S.loaded, hub.S.key = False, None


def test_crash_redaction():
    """Keys, tokens, passwords, e-mails, the Windows user / PC name and user folders never leave the PC."""
    crash, s, sent = _crash_setup()
    try:
        key = "pcs_" + "T3st" * 10 + "abc"
        old = os.environ.get("USERNAME"), os.environ.get("COMPUTERNAME")
        os.environ["USERNAME"], os.environ["COMPUTERNAME"] = "Jeanne Testeur", "JEANNE-GAMINGPC"
        try:
            sec = crash.own_secrets(s)
        finally:
            for k, v in zip(("USERNAME", "COMPUTERNAME"), old):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        dirty = [f"hub key {key}", f"obs pw {s.obs_password}", "Authorization: Bearer abcdefghijklmnop1234",
                 "C:\\Users\\Jeanne Testeur\\Videos\\PCS Recordings\\a.mp4", "c:/users/someone/AppData/Local/x",
                 "mail player.one@example.org now", "token=ya29.a0Abc_def-ghi", "refresh 1//0gAbCdEfGhIjKlMnOpQrStUv",
                 "obsws connect password='hunter22'", '{"hub_key": "zzz", "client_secret": "GOCSPX-abcdef"}',
                 "http://hub:8420/login?next=/#key=" + key, "machine JEANNE-GAMINGPC user jeanne testeur",
                 "D:\\OneDrive - Jeanne Testeur\\Videos"]
        out = "\n".join(crash.clean_lines(dirty, sec))
        for bad in (key, s.obs_password, "abcdefghijklmnop1234", "Jeanne", "jeanne", "someone", "player.one@example.org",
                    "ya29.a0Abc", "1//0gAbCd", "hunter22", "zzz", "GOCSPX-abcdef", "GAMINGPC"):
            assert bad not in out, (bad, out)
        assert "Users\\<user>\\Videos" in out and "<email>" in out, out
        plain = "2026-11-17 20:00:01 INFO recorder: encoder jim_av1_nvenc 12 Mb/s, capture window, hotkey ctrl+alt+m"
        assert crash.redact(plain) == plain
        t0 = time.time()
        crash.clean_lines(["y" * 100000] * 200, sec)                  # long lines are cut first: stays fast
        assert time.time() - t0 < 2
    finally:
        _crash_teardown()


_INVITE_T = "pcsi_" + "Inv1te" * 7 + "x"                 # 43 characters after pcsi_, like the hub's codes
_KEY_T = "pcs_" + "K3yz" * 10 + "abc"


def test_redaction_is_shared():
    """app.log (pcs_core.redact) and crash reports (crash.redact) use one cleaner: pcs_recorder/redaction.py."""
    import re as _re
    from pcs_recorder import crash, redaction
    assert crash._PATTERNS is redaction.PATTERNS
    for line in (f"key {_KEY_T} invite {_INVITE_T}", "GET http://192.168.1.20:8420/api/x", "plain line 1.15.0"):
        assert crash.redact(line) == redaction.redact(line), line
    src = (Path(__file__).resolve().parent.parent / "app" / "pcs_core.py").read_text(encoding="utf-8")
    assert "_redaction.redact(text)" in src and not _re.search(r"^_SECRET\s*=", src, _re.M)     # no second list


def test_redaction_keys_invites_and_secrets():
    """Hub keys and invite codes (pcsi_, missed by crash reports before), tokens and password values."""
    from pcs_recorder import crash, redaction as R
    for text in (f"invite {_INVITE_T} used", f"http://h:8420/join#code={_INVITE_T}", f"Bearer {_KEY_T}",
                 f"key={_KEY_T}", f'{{"code": "{_INVITE_T}"}}'):
        for out in (R.redact(text), crash.redact(text), "\n".join(crash.clean_lines([text]))):
            assert _INVITE_T not in out and _KEY_T not in out, (text, out)
    assert R.redact(f"x {_INVITE_T} y") == "x pcsi_<code> y" and R.redact(f"x {_KEY_T}") == "x pcs_<key>"
    # long lower-case names are not keys
    assert R.redact("module pcs_recorder_teamtracks_download_thing") == "module pcs_recorder_teamtracks_download_thing"
    assert R.redact("password: 'hunter22' and api_key=abc123") == "password: *** and api_key=***"


def test_redaction_ip_addresses():
    """IP addresses are masked by kind (home network, Tailscale, other) with a short stable tag; 127.0.0.1,
    localhost and ::1 stay readable."""
    import re as _re
    from pcs_recorder import redaction as R
    out = R.redact("lan 192.168.1.20:4466, 10.0.0.5 and 172.16.3.4; tailscale 100.101.102.103:8420; public 8.8.8.8.")
    for ip in ("192.168.1.20", "10.0.0.5", "172.16.3.4", "100.101.102.103", "8.8.8.8"):
        assert ip not in out, (ip, out)
    assert _re.search(r"lan-ip#[0-9a-f]{4}:4466,", out) and _re.search(r"ts-ip#[0-9a-f]{4}:8420", out), out
    assert _re.search(r"public ip#[0-9a-f]{4}\.$", out), out
    assert R.redact("a 192.168.1.20 b")[2:-2] == R.redact("c 192.168.1.20 d")[2:-2]     # same address, same tag
    assert R.redact("192.168.1.20") != R.redact("192.168.1.21")                   # still told apart
    for v6 in ("fe80::1c2b:3a4d%12", "2001:4860:4860::8888", "fd7a:115c:a1e0:ab12::5"):
        assert v6.split("%")[0] not in R.redact(f"addr {v6} x"), v6
    assert "ts-ip#" in R.redact("[fd7a:115c:a1e0::5]:8420")
    keep = "http://127.0.0.1:4466 localhost:8420 ws://localhost:4466 [::1]:80 bind 0.0.0.0:8420 127.0.0.1"
    assert R.redact(keep) == keep


def test_redaction_hosts_in_links():
    """The host of a link is masked (the team hub's own host as <hub>), scheme, port and path kept; public services
    the app uses stay readable; host='…' in Python errors and *.ts.net names are masked too."""
    import re as _re
    from pcs_recorder import redaction as R
    R.remember_host("https://hub.ourteam-example.gg")
    out = R.redact("GET https://hub.ourteam-example.gg:443/api/scans?x=1 -> 200")
    assert out == "GET https://<hub>:443/api/scans?x=1 -> 200", out
    out = R.redact("HTTPSConnectionPool(host='hub.ourteam-example.gg', port=443): Max retries exceeded with url: /api/crash")
    assert "ourteam" not in out and "host='<hub>'" in out and "url: /api/crash" in out, out
    out = R.redact("wss://other-site.net/watch/abc and Failed to resolve 'other-site.net'")
    assert "other-site" not in out and _re.search(r"wss://host#[0-9a-f]{4}/watch/abc", out), out
    out = R.redact("http://pcs-hub.tail1234.ts.net:8420/x and pcs-hub.tail1234.ts.net")
    assert "tail1234" not in out and ":8420/x" in out, out
    out = R.redact("http://someone:pw@pcs-box:8420/api")
    assert "someone" not in out and "pw@" not in out and out.endswith(":8420/api"), out
    keep = ("https://github.com/BLAKYY5/pcs-scanner/releases/latest https://api.github.com/repos/x "
            "https://www.googleapis.com/upload/youtube/v3 https://youtu.be/abc https://huggingface.co/x")
    assert R.redact(keep) == keep


def test_redaction_discord_and_devices():
    """Discord names (window titles OBS logs, name= values) are masked; audio device names become a short stable
    tag (dev#a1b2) so different devices can still be told apart; "Default" stays."""
    import re as _re
    from pcs_recorder import redaction as R
    for title in ("@blakey_fr - Discord", "#scrims | Project Conquerors - Discord"):
        out = R.redact(f"\twindow: {title}:Chrome_WidgetWin_1:Discord.exe")
        assert "blakey" not in out and "scrims" not in out and "<discord-name> - Discord:Chrome_WidgetWin_1" in out, out
    out = R.redact("discord username='Blakey#1234' display_name=Coachy nick: Bob")
    assert "Blakey" not in out and "Coachy" not in out and "Bob" not in out, out
    a = R.redact("\tdevice name: Microphone (Blue Yeti)")
    b = R.redact("WASAPI: Device 'Microphone (Blue Yeti)' [48000 Hz] initialized")
    c = R.redact("\tdevice name: Headset Microphone (Arctis 7 Chat)")
    ta, tb, tc = (_re.search(r"dev#[0-9a-f]{4}", x).group(0) for x in (a, b, c))
    assert ta == tb != tc and "Yeti" not in a + b and "Arctis" not in c, (a, b, c)
    assert b.endswith("' [48000 Hz] initialized") and a == "\tdevice name: " + ta
    assert R.redact("\tdevice name: Default") == "\tdevice name: Default"
    assert R.tag("dev", "Microphone (Blue Yeti)") == ta                       # same name, same tag, any day / PC
    assert R.redact("\tdevice id: {0.0.1.00000000}.{1c7d0f4b-aaaa-bbbb-cccc-1234567890ab}") == \
        "\tdevice id: {0.0.1.00000000}.{1c7d0f4b-aaaa-bbbb-cccc-1234567890ab}"   # ids are not names: kept


def test_redaction_keeps_useful_numbers():
    """Not over-masked: versions, timestamps, durations, file sizes, ports, Windows / driver versions stay readable,
    and cleaning twice changes nothing."""
    from pcs_recorder import redaction as R
    keep = ["2026-12-15 10:23:45,123 INFO recorder: Recording started (app 1.15.0, scanner v1.10.14)",
            "12:00:00.000: [obs-websocket] port 4466, 59.94 fps, 2560x1440, 1:02:03 long",
            "clip made: Apex Legends_2026.11.02-09.03.mp4 (1234.5 MB, 3.2 GB free), took 12.5 s",
            "Windows 11 Pro 10.0.26200, driver 32.0.15.6094, OBS 30.2.3, Python 3.12.7, ffmpeg n7.1",
            "encoder jim_av1_nvenc 12 Mb/s, capture window, hotkey ctrl+alt+m, 48000 Hz, -60.0 dBFS",
            "File \"pcs_recorder\\core.py\", line 812, in tick", "std::bad_alloc Class::Method 0x7ff6a0b3"]
    for line in keep:
        assert R.redact(line) == line, (line, R.redact(line))
    dirty = (f"key {_KEY_T} invite {_INVITE_T} http://hub.x-example.gg:8420/a 192.168.1.4 fe80::1 "
             "\tdevice name: Mic (USB) WASAPI: Device 'Mic (USB)' window: @bob - Discord password=x mail a@b.org")
    once = R.redact(dirty)
    assert R.redact(once) == once, (once, R.redact(once))


def test_redaction_never_crosses_lines():
    """(review 1) A quote left open, or a key at a line's end, never eats the next lines (CRLF and LF)."""
    from pcs_recorder import redaction as R
    for nl in ("\r\n", "\n"):
        text = nl.join(["l1 ok", "l3 auth: 'hello", "l4 keep me", "l5 Apex's thing", "l6 end", "l7 password:",
                        "l8 still here", 'l9 username="open', "l10 last"]) + nl
        out = R.redact(text)
        assert out.count(nl) == text.count(nl), repr(out)
        for keep in ("l4 keep me", "l5 Apex's thing", "l6 end", "l8 still here", "l10 last"):
            assert keep in out, (keep, repr(out))
        assert "hello" not in out and "open" not in out, repr(out)
    out = R.redact("a\r\n\tdevice name: Mic (CRLF Yeti)\r\nb\r\n")              # (review 5) device names in CRLF files
    assert "Yeti" not in out and out.count("\r\n") == 3 and "\tdevice name: dev#" in out, repr(out)


def test_redaction_user_name_only_in_context():
    """(review 3) The Windows user name is hidden in paths and after user= / username / account, never as an
    ordinary word in any case ("Max retries", max_tokens); the PC name in exact case."""
    from pcs_recorder import redaction as R
    sec = [("Max", "<user>"), ("MAX-GAMINGPC", "<pc>")]
    for line in ("urllib3: Max retries exceeded", "max_tokens=12 for the model", "the max value", "MAXimum"):
        assert R.redact(line, sec) == line, (line, R.redact(line, sec))
    out = R.redact("C:\\Users\\max\\Videos\\a.mp4 and D:/Users/Max/x and user=Max, username: 'max' on MAX-GAMINGPC", sec)
    assert "max" not in out.lower().replace("<user>", "").replace("max-gamingpc", "x"), out
    assert out.count("<user>") >= 3 and "<pc>" in out, out
    assert R.redact("pc max-gamingpc lower case", sec) == "pc max-gamingpc lower case"


def test_redaction_link_hosts_stop_at_query():
    """(review 4) A link's host ends before its query: & = * % stay out of it (an OAuth redirect line stays whole)."""
    import re as _re
    from pcs_recorder import redaction as R
    line = "redirect http://127.0.0.1:8085/?state=abc&code=***&scope=x and https://myhost&x=1/path"
    out = R.redact(line)
    assert out.startswith("redirect http://127.0.0.1:8085/?state=abc&code=***&scope=x"), out
    assert _re.search(r"https://host#[0-9a-f]{4}&x=1/path$", out), out
    assert R.redact("Connection to hub.conn-example.gg timed out. (connect timeout=15)").startswith(   # (review 2)
        "Connection to host#")


def test_redaction_not_over_masked_review():
    """(review 6) Words and numbers that only look like secrets stay readable."""
    from pcs_recorder import redaction as R
    keep = ["basic settings applied", "Bearer of bad news", "Mozilla/5.0 Chrome/131.0.0.0 Safari/537.36",
            "file version 1.0.0.0, driver 31.0.101.5186, build 10.0.0.1, v2.4.0.1",
            "installed numpy@2.1.0 and scipy@1.14.1", "pcs_scan_2026_11_15_recording_abc", "pcs_" + "a" * 43,
            "authenticated: True", "tokens_used=12", "auth flow ok, authorization pending", "obs@30.2.3"]
    for line in keep:
        assert R.redact(line) == line, (line, R.redact(line))
    for dirty, bad in (("Authorization: Bearer abc123def456ghi", "abc123def456ghi"), ("Basic dXNlcjpwYXNzMTIz", "dXNlcj"),
                       ("access_token=ya29.x refresh_token: 'zz9'", "zz9"), ("client_secret=GOCSPX-abc", "GOCSPX-abc"),
                       ("mail me at someone@team-example.org", "someone"), ("ip 192.168.0.12 up", "192.168.0.12")):
        assert bad not in R.redact(dirty), (dirty, R.redact(dirty))


def test_crash_report_masks_network_and_devices():
    """A crash report with an OBS log attachment: invite code, IPs, the hub's host and device names masked."""
    crash, s, sent = _crash_setup(hub_url="https://hub.crash-example.gg")
    try:
        obs_lines = ["12:00:00.000: [win-wasapi: 'PCS Mic'] update settings:", "12:00:00.001: \tdevice name: Mic (Rode NT-USB)",
                     "12:00:00.002: WASAPI: Device 'Mic (Rode NT-USB)' [48000 Hz] initialized",
                     "12:00:00.003: window: @teammate - Discord:Chrome_WidgetWin_1:Discord.exe"]
        assert crash.report("record_start", f"join failed http://100.80.1.2:8420/join#code={_INVITE_T}",
                            f"ConnectionError: HTTPSConnectionPool(host='hub.crash-example.gg', port=443) {_INVITE_T}",
                            [("OBS log", obs_lines)])
        import json
        text = json.dumps(sent[0])
        for bad in (_INVITE_T, "100.80.1.2", "crash-example", "Rode", "teammate"):
            assert bad not in text, (bad, text[:2000])
        assert "dev#" in text and "ts-ip#" in text and "<hub>" in text, text[:2000]
    finally:
        _crash_teardown()


def test_crash_report_contents_and_limits():
    """A report: kind, error, versions, Windows, GPU, context, the last 200 log lines (each cut), small in all."""
    import json
    crash, s, sent = _crash_setup()
    crash._sysinfo["gpu"] = "NVIDIA GeForce RTX 3060 Ti"
    try:
        assert crash.report("record_start", "OBS didn't answer on port 4466", "Traceback ...",
                            [("OBS log", ["12:00:00.000: line"] * 500)], {"minutes": 1.5})
        rep = sent[0]
        assert rep["kind"] == "record_start" and rep["error"] == "OBS didn't answer on port 4466"
        assert rep["app"] == "1.10.99" and rep["scanner"] == "1.10.98" and rep["gpu"].startswith("NVIDIA")
        assert rep["windows"] and len(rep["log"]) == crash.LOG_LINES and "line 499" in rep["log"][-1]
        assert all(len(x) <= crash.MAX_LINE for x in rep["log"])
        assert len(rep["attachments"][0]["lines"]) == crash.ATTACH_LINES
        assert rep["context"]["encoder"] == "jim_nvenc" and rep["context"]["minutes"] == 1.5
        assert "capture_apps" in rep["context"]
        assert len(json.dumps(rep).encode()) < 200 * 1024                  # the hub takes up to 256 KB
        assert crash.report("bogus", "x") and sent[-1]["kind"] == "other"
    finally:
        crash._sysinfo.clear()
        _crash_teardown()


def test_crash_reports_only_on_the_hub_and_when_on():
    for kw in ({"hub_url": ""}, {"on": False}, {"key": False}):
        crash, s, sent = _crash_setup(**kw)
        try:
            assert not crash.report("unhandled", "ValueError: x") and sent == [], kw
        finally:
            _crash_teardown()
    from pcs_recorder import crash
    assert not crash.report("unhandled", "not attached")                     # never set up: nothing, no error
    assert settings.Settings().crash_reports is True                         # on by default (used only on the hub)


def test_crash_throttle_and_retry():
    """The same error once per 30 min, 10 a day; a hub that can't be reached gets them later."""
    crash, s, sent = _crash_setup()
    try:
        assert crash.report("unhandled", "KeyError: 12")
        assert not crash.report("unhandled", "KeyError: 13")               # same error (numbers don't count)
        for i in range(12):
            crash.report("scan_failed", f"error {chr(65 + i)}")
        assert len(sent) == crash.PER_DAY, len(sent)
        crash.R.__init__(); crash.R.attach(s, "1", "", None); crash.R.sync = True
        crash.R.send = lambda rep: None                                    # hub not reachable
        assert not crash.report("record_stop", "OBS didn't stop") and len(crash.R.pending) == 1
        got = []
        crash.R.send = lambda rep: (got.append(rep), True)[1]
        crash.R.tick()
        assert len(got) == 1 and crash.R.pending == []
    finally:
        _crash_teardown()


def test_crash_reports_from_the_recorder():
    """Recording that doesn't start / runs without OBS recording / gives no file, and a failed scan, are reported."""
    import subprocess
    crash, s, sent = _crash_setup()
    try:
        retention.INDEX_FILE.unlink(missing_ok=True)
        s.folder = str(TMP / f"vids-{_uniq()}")
        s.folder_path.mkdir(parents=True, exist_ok=True)
        apex = {"on": False}
        clock = {"t": time.time()}
        obs = FakeOBS(s.folder_path)

        def bad_start():
            raise RuntimeError("OBS didn't answer on port 4466")
        obs.start = bad_start
        r = Recorder(s, obs, FakeHub(), FakeUI(False), fake_scan, is_apex_running=lambda: apex["on"],
                     clock=lambda: clock["t"])
        r._final_file = lambda p, wait_s=0: p
        apex["on"] = True; r.tick()
        assert sent[-1]["kind"] == "record_start" and "4466" in sent[-1]["error"], sent
        # starts, but OBS never says it records: reported once, 30 s later
        obs.start = lambda: None
        obs.elapsed = lambda: None
        crash.R.sent.clear()
        clock["t"] += 31                                   # a failed start is tried again after 30 s
        r.tick(); n = len(sent)
        clock["t"] += 31; r.tick(); r.tick()
        assert len(sent) == n + 1 and "isn't recording" in sent[-1]["error"], sent[-1]
        # Apex closes, OBS gives no file
        obs.stop = lambda: None
        apex["on"] = False; r.tick()
        assert sent[-1]["kind"] == "record_stop" and "OBS wasn't recording" in sent[-1]["error"], sent[-1]
        # a scan that fails
        e = retention.Entry(path=str(make_file(s.folder_path, "Apex Legends_x.mp4", UNIT)), started=clock["t"],
                            status="recorded")
        r.idx["rec-x"] = e
        (s.folder_path / "Apex Legends_x.scan").mkdir()
        (s.folder_path / "Apex Legends_x.scan" / "scan.log").write_text("Traceback\nValueError: bad frame\n")
        r.start_scan = lambda v, o: subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(2)"])
        r._begin_scan("rec-x")
        for _ in range(40):
            r.tick(); time.sleep(0.1)
            if r.scan_proc is None:
                break
        rep = sent[-1]
        assert rep["kind"] == "scan_failed" and "exit code 2" in rep["error"], rep
        assert rep["attachments"][0]["name"] == "scan.log" and "ValueError: bad frame" in rep["attachments"][0]["lines"]
        assert rep["context"]["exit_code"] == 2
    finally:
        _crash_teardown()


def test_failed_recording_never_deletes_other_files():
    """A recording without a file (path "") is older than the keep limit: retention removes the entry only, never the
    files of the folder the app runs in (Path("") is the working folder; its glob matched every file there)."""
    work = TMP / f"workdir-{_uniq()}"
    work.mkdir()
    keep = [make_file(work, n, 10) for n in ("PCS-Scanner.exe", "notes.txt", ".gitignore")]
    old_cwd = os.getcwd()
    os.chdir(work)
    try:
        idx = {"f": retention.Entry(path="", started=time.time() - 30 * 86400, status="failed"),
               "g": retention.Entry(path="relative.mp4", started=time.time() - 30 * 86400, status="failed")}
        assert retention.files_of(idx["f"]) == [] and retention.files_of(idx["g"]) == []
        removed = retention.enforce(idx, keep_days=7, max_gb=0.0)
        assert all(p.exists() for p in keep), [p.name for p in work.iterdir()]
        assert [n for n, _ in removed] == [""] and idx == {}                # entries gone, no file deleted
        idx = {"new": retention.Entry(path="", started=time.time() - 3600, status="failed")}
        retention.enforce(idx, keep_days=7, max_gb=0.0)
        assert "new" in idx                                                 # a fresh failure stays listed
    finally:
        os.chdir(old_cwd)


def test_crash_obs_crash_files():
    """A new OBS crash file is reported once (on first run: those of the last 7 days, at most 3)."""
    from pcs_recorder import obs as obsmod
    crash, s, sent = _crash_setup()
    try:
        crashes = obsmod.CONFIG / "crashes"
        crashes.mkdir(parents=True, exist_ok=True)
        old = crashes / "Crash 2026-10-01 10-00-00.txt"
        old.write_text("Unhandled exception: c0000005\nDate/Time: 2026-10-01\n")
        os.utime(old, (time.time() - 30 * 86400,) * 2)
        new = crashes / "Crash 2026-11-17 20-00-00.txt"
        new.write_text("Unhandled exception: c0000005\nFault address: 7FF8 (c:\\users\\someone\\obs.dll)\n")
        crash.STATE_FILE.unlink(missing_ok=True)
        crash.check_obs_crashes.last = 0
        assert crash.check_obs_crashes() == 1
        assert sent[-1]["kind"] == "obs_crash" and "c0000005" in sent[-1]["error"]
        assert "someone" not in str(sent[-1])
        crash.check_obs_crashes.last = 0
        assert crash.check_obs_crashes() == 0                              # not again
        newer = crashes / "Crash 2026-11-17 21-00-00.txt"
        newer.write_text("Unhandled exception: 80000003\n")
        os.utime(newer, (time.time() + 5,) * 2)
        crash.check_obs_crashes.last = 0
        assert crash.check_obs_crashes() == 1
    finally:
        _crash_teardown()


def _scanner():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_scan
    return pcs_scan


def test_wildcard_games_left_out():
    """Coach, 21 Nov 2026: Wildcard games are ignored altogether. The scan keeps each one as a minimal entry (times,
    map, mode, modeSeen, skipped "wildcard"), drops every read inside it before the readers work, makes no 60 fps reads
    for it; a mode set by hand (--mode) wins. The app never scans a recording labelled Wildcard by hand, passes any
    other label set by hand as --mode, and sends no mic track or transcript for a Wildcard-only recording."""
    import subprocess
    SCAN = _scanner()
    import pcs_ring, pcs_mapicons, pcs_respawn, pcs_bars, pcs_minimap, pcs_usage, pcs_fights, pcs_ammo, pcs_highlights, pcs_bans
    import pcs_hud as HUD

    def games3():
        out = []
        for t, word in ((100.0, "ranked"), (2000.0, "wildcard"), (4000.0, "pubs")):
            g = SCAN.new_game(t, "SP"); g.update(banner={"mode": word, "map": "SP"}, harvesters=[]); out.append(g)
        return out
    samples = [[float(t), 0, 300.0, False, None, None, None, None, False, False] for t in range(100, 5000, 50)]
    refined = []
    real = HUD.refine_phases, HUD.refine_landing
    HUD.refine_phases = lambda path, segs, S: refined.append(("phases", S[0][0] if S else None))
    HUD.refine_landing = lambda path, ld: refined.append(("landing", ld))
    try:
        games = SCAN.timeline(games3(), samples, "rec.mp4", [], None, [], [], [])
    finally:
        HUD.refine_phases, HUD.refine_landing = real
    assert [g["mode"] for g in games] == ["ranked", "wildcard", "pubs"], [g["modeSeen"] for g in games]
    assert len([r for r in refined if r[0] == "phases"]) == 2 and games[1]["ring"] == [] and games[1]["landing"] is None
    W = SCAN.skip_windows(games)
    assert W == [(max(1940.0, games[0]["tEndGame"]), 3940.0)], W
    reads = [(1000.0, "a"), [1990.0, "b"], {"t": 2500.0}, 3000.0, (3950.0, "c"), {"t": 4100.0}, ("x",)]
    assert SCAN.drop_skipped(reads, W) == [(1000.0, "a"), (3950.0, "c"), {"t": 4100.0}, ("x",)]
    assert SCAN.drop_skipped(reads, []) is reads
    # every reader copes with a skipped game that has no reads of its own
    pcs_ring.attach(games, []); pcs_mapicons.attach(games, []); pcs_respawn.attach(games, [], samples)
    pcs_bars.attach(games, [], samples); pcs_minimap.attach(games, []); pcs_usage.attach(games, [], [])
    pcs_fights.attach(games, [], [], [], None); pcs_ammo.attach(games, [], []); pcs_bans.attach(games, [], False)
    pcs_highlights.attach(games, [], [], [], None)
    m = SCAN.minimal(games[1])
    assert m["skipped"] == "wildcard" and m["mode"] == "wildcard" and m["modeSeen"]["mode"] == "wildcard", m
    assert (m["tStart"], m["map"], m["drop"], m["harvesters"], m["ring"], m["landing"]) == (2000.0, "SP", None, [], [], None)
    assert not ({"samples", "own", "fights", "respawns", "select", "banner"} & set(m)), sorted(m)
    # a mode forced by hand: nothing skipped
    forced = SCAN.timeline(games3(), samples, None, [], "ranked", [], [], [])
    assert [g["mode"] for g in forced] == ["ranked"] * 3 and SCAN.skip_windows(forced) == []
    assert forced[1]["modeSeen"]["mode"] == "wildcard"            # what the screen showed stays as data

    # the app: labels set by hand
    from pcs_recorder import comms, labels, runtime
    v = make_file(TMP, f"Apex Legends_wc-{_uniq()}.mp4", 10)
    assert labels.scan_mode(str(v)) is None and not labels.skips_scan(str(v))
    seen = []
    real_popen = runtime.subprocess.Popen
    runtime.subprocess.Popen = lambda cmd, **kw: seen.append(cmd)
    try:
        for kind, mode in (("scrims", "scrim"), ("ranked", "ranked"), ("pubs", "pubs"), (None, None)):
            labels.set_label(str(v), kind)
            assert labels.scan_mode(str(v)) == mode
            runtime.scan_process(str(v), str(TMP))
            assert (seen[-1][-2:] == ["--mode", mode]) if mode else ("--mode" not in seen[-1]), seen[-1]
    finally:
        runtime.subprocess.Popen = real_popen
    assert labels.skipped_games({"games": [{"skipped": "wildcard"}, {"mode": "ranked"}]}) == 1
    assert labels.all_skipped({"games": [{"skipped": "wildcard"}]}) and not labels.all_skipped({"games": []})
    assert not labels.all_skipped({"games": [{"skipped": "wildcard"}, {"mode": "pubs"}]})

    # a recording labelled Wildcard by hand is never scanned (nor scanned again)
    retention.INDEX_FILE.unlink(missing_ok=True)
    s = settings.load(); s.folder = str(TMP / f"vids-{_uniq()}"); s.folder_path.mkdir(parents=True, exist_ok=True)
    starts = []
    r = Recorder(s, FakeOBS(s.folder_path), FakeHub(), FakeUI(), lambda p, o: starts.append(p), is_apex_running=lambda: False)
    w = make_file(s.folder_path, "Apex Legends_wild.mp4", UNIT)
    r.idx["w"] = retention.Entry(path=str(w), started=time.time(), status="recorded")
    labels.set_label(str(w), "wildcard")
    try:
        r._begin_scan("w")
        assert starts == [] and r.scan_proc is None and r.idx["w"].status == "skipped", vars(r.idx["w"])
        assert r.idx["w"].note == "Wildcard: not scanned"
        assert r.rescan("w") is False and starts == []
        assert comms._wildcard_only(str(w))
        labels.set_label(str(w), None)
        assert not comms._wildcard_only(str(w))
        out = w.with_suffix(".scan"); out.mkdir(exist_ok=True)
        (out / (w.stem + ".scan.json")).write_text(json.dumps({"games": [{"tStart": 5.0, "mode": "wildcard",
                                                                          "skipped": "wildcard"}]}), encoding="utf-8")
        assert comms._wildcard_only(str(w))
        # no mic track for a Wildcard-only recording
        s.comms_consent, s.send_mic = True, True
        w.with_suffix(".events.json").write_text(json.dumps({"tracks": ["game", "discord", "mic"]}), encoding="utf-8")
        import pcs_recorder.core as rcore
        cut = []
        real_x = rcore.extract_track
        rcore.extract_track = lambda video, i, o: cut.append(o)
        try:
            r._add_extras(r.idx["w"])
            assert cut == [], cut
            (out / (w.stem + ".scan.json")).write_text(json.dumps({"games": [{"tStart": 5.0, "mode": "ranked"}]}),
                                                       encoding="utf-8")
            r._add_extras(r.idx["w"])
            assert len(cut) == 1, cut
        finally:
            rcore.extract_track = real_x
    finally:
        labels.set_label(str(w), None)
        labels.set_label(str(v), None)


def _range_frame(text=True, gap=False, lines=True, base=40):
    """A 1440p frame with the Firing Range's settings box drawn the way the game draws it (measured on 7 Nov 2026):
    grey border lines (top, bottom, right), two rows of white labels ending at x 2382, ON / OFF values from x 2432."""
    import numpy as np
    a = np.full((1440, 2560, 3), base, np.uint8)
    if lines:
        a[70:72, 2140:2497] = 150; a[165:167, 2090:2497] = 150; a[70:167, 2495:2497] = 150
    if text:
        for y0, y1, x0 in ((90, 108, 2245), (130, 148, 2140)):
            for x in range(x0, 2382, 9):
                a[y0:y1, x:x + 5] = 235                         # letters: white strokes with gaps
        a[90:108, 2432:2464] = (240, 140, 40)                   # ON (orange)
        a[130:148, 2432:2470] = 150                             # OFF (grey)
    if gap:
        a[95:105, 2395:2420] = 240
    return a


def test_firing_range_left_out():
    """Coach, 26 Nov 2026: the Firing Range is a training ground. The scan reads its settings box, keeps the stretches
    at the top level (`firingRange`) and drops every read inside them before games are put together, so it never
    starts, extends or feeds a game; --firing-range keeps it as a game of its own for a test. A recording of the
    Firing Range only is a recording with no game (deleted first), unless the player marked a moment by hand; it gets
    no mic track and goes in no YouTube block."""
    import json
    SCAN = _scanner()
    import pcs_hud as HUD
    P = HUD.RangePanel
    assert P.read(_range_frame()) is True
    assert P.read(_range_frame(base=110)) is True                 # see-through box over a bright scene
    assert P.read(_range_frame(text=False)) is False              # border-grey lines alone: a grey rock, legend select
    assert P.read(_range_frame(text=False, base=150)) is False    # a plain grey scene
    assert P.read(_range_frame(gap=True)) is False                # something white between labels and values
    assert P.read(_range_frame(lines=False)) is False
    # stretches: reads joined over short gaps (a menu hides the box), a stray read alone is none, in-game reads cancel
    reads = [float(t) for t in range(200, 800, 2)] + [900.0, 1010.0, 1100.0] + [5000.0]
    st = HUD.range_stretches(reads)
    assert [(s["t0"], s["t1"]) for s in st] == [(200.0, 1100.0)], st
    assert HUD.range_stretches(reads, [float(t) for t in range(300, 700)]) == []
    assert HUD.range_stretches([10.0, 20.0]) == []
    # everything read inside is dropped before games are put together
    W = SCAN.range_windows(st)
    assert W == [(195.0, 1105.0)]
    events = [{"t": 300.0, "kind": "map", "data": {"map": "SP", "harv": []}}, {"t": 2000.0, "kind": "select", "data": {}}]
    samples = [[float(t), -1, None, False, 1.0, 2.0, 3.0, None, False, False] for t in (150, 300, 900, 1200)]
    perf = {"_feed": [{"t": 250.0}, {"t": 260.0}, {"t": 1500.0}], "_usage": [(400.0, "heal"), (1300.0, "heal")],
            "_squads": [(1200.0, 50)], "frames": 9, "decoder": "CPU"}
    ev, sm, n = SCAN.drop_range(events, samples, perf, W)
    assert [e["t"] for e in ev] == [2000.0] and [s[0] for s in sm] == [150.0, 1200.0] and n == 2
    assert perf["_feed"] == [{"t": 1500.0}] and perf["_usage"] == [(1300.0, "heal")] and perf["frames"] == 9
    assert SCAN.drop_range(events, samples, {}, []) == (events, samples, 0)
    # --firing-range: the stretch becomes a game of its own (no ring, no landing), games keep their place
    g = SCAN.new_game(2000.0, "SP"); g["harvesters"] = []
    games = SCAN.range_games([g], st)
    assert [x["tStart"] for x in games] == [200.0, 2000.0] and games[0]["firingRange"] and games[0]["map"] == "?"
    S = [[float(t), -1, None, False, 1.0, 2.0, 3.0, 40.0, False, False] for t in range(200, 1100, 5)]
    out = SCAN.timeline(games, S, None, [], None, [], [], [])
    assert out[0]["ring"] == [] and out[0]["landing"] is None and out[0]["hud"]["samples"] > 0
    assert SCAN.range_games([g], [{"t0": 1998.0, "t1": 2100.0, "reads": 5}]) == [g]   # a game starts in it: no extra

    # the app: a Firing Range-only recording has no game; its feed lines don't count; a hand mark keeps it
    from pcs_recorder import labels, youtube
    from pcs_recorder.core import no_game, hand_marks
    folder = TMP / f"range-{_uniq()}"
    folder.mkdir()
    fr = [{"t0": 30.0, "t1": 900.0, "reads": 700}]

    def rec(name, scan, events=None):
        v = folder / f"{name}.mp4"
        v.write_bytes(b"\0" * 10)
        (v.with_suffix(".scan")).mkdir()
        (v.with_suffix(".scan") / f"{name}.scan.json").write_text(json.dumps(scan))
        if events is not None:
            v.with_suffix(".events.json").write_text(json.dumps({"tracks": ["game"], "events": events}))
        return retention.Entry(path=str(v), started=time.time() - 3600, status="scanned")
    votes = {"layoutVotes": {"16:9": 900}}
    only = rec("only", {"games": [], "firingRange": fr, "perf": dict(votes, feedLines=12, feedLinesFiringRange=12)})
    marked = rec("marked", {"games": [], "firingRange": fr, "perf": dict(votes, feedLines=12, feedLinesFiringRange=12)},
                 [{"t": 400.0, "kind": "mark"}])
    muted = rec("muted", {"games": [], "firingRange": fr, "perf": dict(votes, feedLines=0)},
                [{"t": 40.0, "kind": "mute", "track": "mic", "muted": True}])
    more = rec("more", {"games": [], "firingRange": fr, "perf": dict(votes, feedLines=13, feedLinesFiringRange=12)})
    game = rec("game", {"games": [{"map": "SP", "mode": "ranked"}], "firingRange": fr, "perf": dict(votes, feedLines=40)})
    assert no_game(only) and no_game(muted) and not no_game(marked) and not no_game(more) and not no_game(game)
    assert hand_marks(marked) and not hand_marks(muted) and not hand_marks(only)
    assert labels.firing_range_only(youtube.scan_of(only)) and labels.all_skipped(youtube.scan_of(only))
    assert not labels.firing_range_only(youtube.scan_of(game)) and not labels.all_skipped(youtube.scan_of(game))
    # no YouTube block for it (a no-game recording of the lobby stays where it was)
    only.nogame = True
    lobby = rec("lobby", {"games": [], "perf": dict(votes, feedLines=0)}); lobby.nogame = True
    idx = {"only": only, "lobby": lobby, "game": game}
    only.started, lobby.started, game.started = 1000.0, 1100.0, 1200.0
    keys = [k for b in youtube.blocks(idx, 100000) for k in b]
    assert keys == ["lobby", "game"], keys


def test_firing_range_snippets_around_marks():
    """Coach, 29 Nov 2026: in a recording of the Firing Range only, keep "only a quick snippet (around 30s before the
    key was pressed)" of each marked moment. Each mark gives 30 s before to 5 s after (overlapping ones joined), copied
    out (no re-encoding) from the keyframe at or before its start into the Clips folder (retention never touches it),
    without the voice-app track. Only once every clip is saved and its length checked does the recording count as one
    with no game (deleted first). Lobby-only recordings with a mark: clips too since 5 Dec 2026 (see
    test_lobby_marks_keep_clips_only); recordings with games unchanged."""
    import shutil
    import subprocess
    import threading
    from pcs_recorder import rangeclips as RC, youtube
    from pcs_recorder.core import no_game
    # the pieces: 30 s before, 5 s after, joined when they overlap, never past the ends
    assert RC.windows([100.0]) == [(70.0, 105.0)]
    assert RC.windows([100.0, 120.0, 300.0]) == [(70.0, 125.0), (270.0, 305.0)]
    assert RC.windows([10.0, 118.0], dur=120.0) == [(0.0, 15.0), (88.0, 120.0)]
    assert RC.windows([]) == []
    assert RC.clip_name(r"C:\r\Apex Legends_1.mp4", 70.0, 3725.0) == "Apex Legends_1 Firing Range clip 1m10s-1h02m05s.mp4"
    assert RC.audio_maps({"tracks": ["game", "discord", "mic"]}) == ["-map", "0:a:0?", "-map", "0:a:2?"]
    assert RC.audio_maps({}) == ["-map", "0:a:0?"]
    assert RC.plausible(35.0, 70.0, 105.0) and RC.plausible(36.0, 69.0, 105.0) and not RC.plausible(10.0, 70.0, 105.0)
    assert not RC.plausible(None, 70.0, 105.0)
    assert RC.keyframe_at("x", 69.5, near=lambda p, t: (1.0, [60.0, 70.0, 71.0])) == 69.0    # file start 1.0
    assert RC.keyframe_at("x", 69.5, near=lambda p, t: (0.0, [])) == 69.5                     # none found: ffmpeg seeks
    cmd = RC.cut_cmd("v.mp4", 69.0, 105.0, "o.part", ["-map", "0:a:0?"])
    assert cmd[cmd.index("-ss") + 1] == "69.000" and cmd[cmd.index("-to") + 1] == "105.000" and "copy" in cmd

    folder = TMP / f"frsnip-{_uniq()}"
    folder.mkdir()
    votes = {"layoutVotes": {"16:9": 900}}
    fr = [{"t0": 5.0, "t1": 118.0, "reads": 100}]

    def rec(name, scan, events):
        v = folder / f"{name}.mp4"
        v.write_bytes(b"\0" * 10)
        (v.with_suffix(".scan")).mkdir()
        (v.with_suffix(".scan") / f"{name}.scan.json").write_text(json.dumps(scan))
        v.with_suffix(".events.json").write_text(json.dumps({"tracks": ["game", "discord"], "events": events}))
        old = time.time() - 3 * 86400                      # recorded 3 days ago (retention reads the file's time)
        os.utime(v, (old, old))
        return retention.Entry(path=str(v), started=old, status="uploaded")
    mark = [{"t": 50.0, "kind": "mark"}]
    marked = rec("marked", {"games": [], "firingRange": fr, "perf": dict(votes, feedLines=3, feedLinesFiringRange=3)}, mark)
    lobby = rec("lobby", {"games": [], "perf": dict(votes, feedLines=0)}, mark)
    game = rec("game", {"games": [{"map": "SP", "mode": "ranked", "tStart": 10.0}], "firingRange": fr,
                        "perf": dict(votes, feedLines=40)}, mark)
    assert RC.wanted(youtube.scan_of(marked), marked.path)
    assert RC.wanted(youtube.scan_of(lobby), lobby.path) and not RC.wanted(youtube.scan_of(game), game.path)
    assert not no_game(marked) and not no_game(lobby) and not no_game(game)
    # a Firing Range-only recording is in no YouTube block, also while its clips wait
    assert all("marked" not in b for b in youtube.blocks({"marked": marked, "lobby": lobby}, 100000))

    # a cut that fails: nothing marked done, the recording stays kept whole
    try:
        RC.make(marked.path, run=lambda cmd: None, length=lambda p: 120.0, near=lambda p, t: (0.0, [t - 0.5]))
        raise AssertionError("a missing clip must fail")
    except RuntimeError:
        pass
    assert not RC.done(marked.path) and not no_game(marked)
    assert not list((folder / "Clips").glob("*.part"))

    # a fake ffmpeg: the clip appears, its length checked
    cuts = []

    def fake_run(cmd):
        cuts.append(cmd)
        Path(cmd[-1]).write_bytes(b"clip")

    def lengths(p):
        return 120.0 if p == marked.path else 35.5
    got = RC.make(marked.path, run=fake_run, length=lengths, near=lambda p, t: (0.0, [t - 0.5]))
    assert [Path(p).name for p in got] == ["marked Firing Range clip 0m20s-0m55s.mp4"], got
    c = cuts[0]
    assert c[c.index("-ss") + 1] == "19.500" and c[c.index("-to") + 1] == "55.000"              # keyframe before 20
    assert "0:a:1?" not in c and "0:a:0?" in c                                                  # no voice-app track
    assert RC.done(marked.path) and no_game(marked) and not no_game(lobby)
    assert not RC.wanted(youtube.scan_of(marked), marked.path)
    # again (an earlier run stopped after saving it): the saved clip is used, nothing cut twice
    RC.done_file(marked.path).unlink()
    RC.make(marked.path, run=fake_run, length=lengths, near=lambda p, t: (0.0, [t - 0.5]))
    assert len(cuts) == 1 and len(list((folder / "Clips").glob("*.mp4"))) == 1
    # retention: the full recording goes as a no-game one, the clip stays
    marked.nogame, lobby.nogame = no_game(marked), no_game(lobby)
    idx = {"m": marked, "l": lobby, "g": game}
    removed = retention.enforce(idx, keep_days=30, max_gb=100, nogame_keep_h=24)
    assert [n for n, _ in removed] == ["marked.mp4"], removed
    assert not Path(marked.path).exists() and Path(got[0]).exists() and Path(lobby.path).exists()
    # unfinished clips of ours removed at start, nothing else
    (folder / "Clips" / "x Firing Range clip 0m01s-0m02s.part").write_bytes(b"x")
    (folder / "Clips" / "my clip.part").write_bytes(b"x")
    assert RC.clean_parts([str(folder)]) == 1 and (folder / "Clips" / "my clip.part").exists()

    # the worker: waits while a game runs / Apex records / a scan runs, then saves and reports
    busy = {"why": "Apex"}
    done_calls = []
    ev = threading.Event()
    w = RC.Worker(lambda: busy["why"], lambda v, c: (done_calls.append((v, c)), ev.set()),
                  make_fn=lambda v, wait_free: (wait_free(), ["clip"])[1], wait_s=0.05)
    w.add("a.mp4")
    w.add("a.mp4")                                                      # once
    time.sleep(0.3)
    assert done_calls == [] and not w.idle()
    busy["why"] = ""
    assert ev.wait(5) and done_calls == [("a.mp4", ["clip"])]
    for _ in range(100):                                                # the thread ends: it says so under the lock
        if w.thread is None:
            break
        time.sleep(0.02)
    assert w.thread is None and w.idle()
    ev.clear()
    w.add("b.mp4")                                                      # a later recording starts a new thread
    assert ev.wait(5) and done_calls[-1] == ("b.mp4", ["clip"])
    # the recorder: waits during a recording or a scan; done = no-game, cleaned up at once with "delete at once"
    s = settings.Settings(player="Moe", folder=str(folder))
    r = Recorder(s, FakeOBS(folder), FakeHub(), FakeUI(), fake_scan, is_apex_running=lambda: False)
    r.current = "x"
    assert r._range_busy() == "recording"
    r.current, r.scan_proc = None, object()
    assert r._range_busy() == "scanning"
    r.scan_proc = None
    assert not r._range_busy()
    m2 = rec("m2", {"games": [], "firingRange": fr, "perf": dict(votes, feedLines=0)}, mark)
    r.idx = {"m2": m2}
    queued = []

    class W:
        def add(self, v):
            queued.append(v)
    r.range_worker = W()
    r.resume_range_clips()
    assert queued == [m2.path]
    RC.done_file(m2.path).write_text(json.dumps({"clips": ["c.mp4"]}))
    s.nogame_keep_h = 0
    r._range_done(m2.path, ["c.mp4"])
    assert "m2" not in r.idx and not Path(m2.path).exists()

    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        print("  (no ffmpeg: real cut not tested)")
        return
    # a real recording: keyframe every second, game + voice-app tracks
    v = folder / "real.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=160x90:d=120:r=30",
                    "-f", "lavfi", "-i", "sine=440:d=120", "-f", "lavfi", "-i", "sine=880:d=120",
                    "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "mpeg4", "-g", "30", "-c:a", "aac",
                    "-shortest", str(v)], check=True)
    v.with_suffix(".events.json").write_text(json.dumps({"tracks": ["game", "discord"], "events": [
        {"t": 50.4, "kind": "mark"}, {"t": 60.0, "kind": "mark"}, {"t": 117.0, "kind": "mark"}]}))
    got = RC.make(str(v))
    names = [Path(p).name for p in got]
    assert names == ["real Firing Range clip 0m20s-1m05s.mp4", "real Firing Range clip 1m27s-2m00s.mp4"], names
    from pcs_recorder.stitch import media_duration
    d1, d2 = media_duration(got[0]), media_duration(got[1])
    assert 44.5 <= d1 <= 46.5 and 32.5 <= d2 <= 34.5, (d1, d2)                # from the keyframe at or before
    a = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of",
                        "csv=p=0", got[0]], capture_output=True, text=True).stdout.split()
    assert len(a) == 1, a                                                         # voice-app track left out
    assert RC.done(str(v)) and not list((folder / "Clips").glob("real *.part"))   # ("my clip.part" above is not ours)


def test_lobby_marks_keep_clips_only():
    """Coach, 5 Dec 2026 (question 117, "clip only"): a recording of the lobby only (no game, no kill-feed line, no
    Firing Range; the scan read it) where the player pressed the mark key keeps only a clip around each mark (30 s
    before to 5 s after, as the Firing Range, #136), named "Lobby clip", then is deleted as a no-game recording.
    Not clipped: a recording with games, one with a kill-feed line (doubtful: could be a game), one whose scan read
    nothing (failed scan). A Firing Range-only recording without the debug overlay (players: nothing votes there) is a
    read, not a failed scan."""
    from pcs_recorder import rangeclips as RC, youtube
    from pcs_recorder.core import no_game, read_nothing
    votes = {"layoutVotes": {"16:9": 40}}
    fr = [{"t0": 5.0, "t1": 118.0, "reads": 100}]
    assert RC.kind({"games": [], "perf": dict(votes, feedLines=0)}) == "lobby"
    assert RC.kind({"games": [], "firingRange": fr, "perf": dict(votes, feedLines=2, feedLinesFiringRange=2)}) == "range"
    assert RC.kind({"games": [], "firingRange": fr, "perf": {"feedLines": 0, "layoutVotes": {"16:9": 0}}}) == "range"
    assert RC.kind({"games": [], "perf": dict(votes, feedLines=1)}) is None                 # a feed line: maybe a game
    assert RC.kind({"games": [], "perf": {"feedLines": 0, "layoutVotes": {"16:9": 0, "4:3": 0}}}) is None   # read nothing
    assert RC.kind({"games": [{"map": "SP"}], "perf": dict(votes, feedLines=0)}) is None
    assert RC.kind(None) is None and RC.kind({"games": [], "perf": {"feedLines": "x"}}) is None
    assert RC.clip_name(r"C:\r\Apex Legends_1.mp4", 70.0, 105.0, RC.LOBBY_NAME) == "Apex Legends_1 Lobby clip 1m10s-1m45s.mp4"

    folder = TMP / f"lobbysnip-{_uniq()}"
    folder.mkdir()

    def rec(name, scan, events):
        v = folder / f"{name}.mp4"
        v.write_bytes(b"\0" * 10)
        (v.with_suffix(".scan")).mkdir()
        (v.with_suffix(".scan") / f"{name}.scan.json").write_text(json.dumps(scan))
        v.with_suffix(".events.json").write_text(json.dumps({"tracks": ["game", "discord", "mic"], "events": events}))
        old = time.time() - 3 * 86400
        os.utime(v, (old, old))
        return retention.Entry(path=str(v), started=old, status="uploaded")
    mark = [{"t": 100.0, "kind": "mark"}, {"t": 110.0, "kind": "mark"}]
    lobby = rec("lobby", {"games": [], "perf": dict(votes, feedLines=0)}, mark)
    plain = rec("plain", {"games": [], "perf": dict(votes, feedLines=0)}, [])
    doubt = rec("doubt", {"games": [], "perf": dict(votes, feedLines=1)}, mark)
    blind = rec("blind", {"games": [], "perf": {"feedLines": 0, "layoutVotes": {"16:9": 0}}}, mark)
    range0 = rec("range0", {"games": [], "firingRange": fr, "perf": {"feedLines": 0, "layoutVotes": {"16:9": 0}}}, mark)
    assert RC.wanted(youtube.scan_of(lobby), lobby.path) and not no_game(lobby)        # kept until its clips are saved
    assert no_game(plain) and not RC.wanted(youtube.scan_of(plain), plain.path)        # no mark: deleted first, as before
    assert not RC.wanted(youtube.scan_of(doubt), doubt.path) and not no_game(doubt)
    assert read_nothing(blind) and not RC.wanted(youtube.scan_of(blind), blind.path) and not no_game(blind)
    assert not read_nothing(range0) and RC.wanted(youtube.scan_of(range0), range0.path)

    cuts = []

    def fake_run(cmd):
        cuts.append(cmd)
        Path(cmd[-1]).write_bytes(b"clip")
    got = RC.make(lobby.path, run=fake_run, length=lambda p: 600.0 if p == lobby.path else 45.5,
                  near=lambda p, t: (0.0, [t - 0.5]))
    assert [Path(p).name for p in got] == ["lobby Lobby clip 1m10s-1m55s.mp4"], got           # two marks joined
    c = cuts[0]
    assert c[c.index("-ss") + 1] == "69.500" and c[c.index("-to") + 1] == "115.000"
    assert "0:a:1?" not in c and "0:a:0?" in c and "0:a:2?" in c                              # no voice-app track
    assert json.loads(RC.done_file(lobby.path).read_text())["kind"] == "lobby"
    assert RC.done(lobby.path) and no_game(lobby) and not RC.wanted(youtube.scan_of(lobby), lobby.path)
    # retention: the full recording goes as a no-game one, the clip stays
    lobby.nogame = no_game(lobby)
    removed = retention.enforce({"l": lobby}, keep_days=30, max_gb=100, nogame_keep_h=24)
    assert [n for n, _ in removed] == ["lobby.mp4"] and Path(got[0]).exists()
    (folder / "Clips" / "x Lobby clip 0m01s-0m02s.part").write_bytes(b"x")
    assert RC.clean_parts([str(folder)]) == 1

    # the recorder: "Lobby: n clip(s) ..." in Activity, then deleted at once with "delete at once"
    s = settings.Settings(player="Moe", folder=str(folder))
    lines = []

    class UI(FakeUI):
        def activity(self, text):
            lines.append(text)
    r = Recorder(s, FakeOBS(folder), FakeHub(), UI(), fake_scan, is_apex_running=lambda: False)
    l2 = rec("l2", {"games": [], "perf": dict(votes, feedLines=0)}, mark)
    r.idx = {"l2": l2}
    queued = []

    class W:
        def add(self, v):
            queued.append(v)
    r.range_worker = W()
    r.resume_range_clips()
    assert queued == [l2.path]
    RC.done_file(l2.path).write_text(json.dumps({"clips": ["c.mp4"], "kind": "lobby"}))
    s.nogame_keep_h = 0
    r._range_done(l2.path, ["c.mp4"])
    assert lines == ["Lobby: 1 clip(s) of your marked moments saved in the Clips folder."], lines
    assert "l2" not in r.idx and not Path(l2.path).exists()
    from pcs_i18n import tx, set_language
    try:
        set_language("fr")
        assert tx(lines[0]) == "Lobby : 1 clip(s) de tes moments marqués enregistrés dans le dossier Clips."
    finally:
        set_language("en")


def test_scan_resumes_from_finished_chunks():
    """A scan stopped part-way (Apex started: the app stops it) goes on from the chunks it had finished, and the
    merged result is the same as one uninterrupted scan. Chunks are reused only for the same file and cuts; the
    pieces are the same as before (results depend on the cuts), whatever the number of worker processes."""
    import numpy as np
    SCAN = _scanner()
    video = TMP / f"resume-{_uniq()}.mp4"
    video.write_bytes(b"x" * 100)
    ran = []

    def seg(job, fail_at=None):
        path, start, end, snap, dec, layout, crop = job
        k = int(round(start / 600))
        if k == fail_at:
            raise KeyboardInterrupt("stopped")                     # the process is ended here
        ran.append(k)
        lab = np.zeros((24, 230), bool); lab[2 * k:2 * k + 4, :20] = True
        return (start, [{"t": start + 1, "kind": "map", "data": {"map": "SP", "k": k}}],
                [[start + 1, 0, 100 - k, False, None, None, None, None, False, False]], [(lab, 1)],
                {"frames": 10, "decode": 0.5, "analysis": 1.0, "_feed": [{"t": start + 2}], "_rank": [(start + 1, False)],
                 "_squads": [], "_own": [], "_votes43": 0, "_votes169": 3})
    real = (SCAN.duration, SCAN.pick_decoder, SCAN._segment)
    try:
        SCAN.duration = lambda p: 3600.0
        SCAN.pick_decoder = lambda p: ("CPU", [])
        assert SCAN.default_chunks(3600) == max(1, min(8, (os.cpu_count() or 2) // 2)) and SCAN.default_chunks(200) == 1
        SCAN._segment = seg
        ev, sm, lb, perf = SCAN.scan_video(str(video), workers=1, chunks=6)            # reference: no stop
        whole = (ev, sm, lb.export(), perf["_feed"], perf["_rank"])
        folder = TMP / f"resume-{_uniq()}.partial"
        SCAN._segment = lambda j: seg(j, fail_at=3)
        ran.clear()
        try:
            SCAN.scan_video(str(video), workers=1, chunks=6, resume=str(folder))
            raise AssertionError("should have stopped")
        except KeyboardInterrupt:
            pass
        assert ran == [0, 1, 2] and sorted(p.name for p in folder.glob("chunk*.pkl")) == [
            "chunk00.pkl", "chunk01.pkl", "chunk02.pkl"]
        (folder / "chunk01.pkl").write_bytes(b"half")               # damaged: scanned again
        SCAN._segment = seg
        ran.clear()
        ev, sm, lb, perf = SCAN.scan_video(str(video), workers=1, chunks=6, resume=str(folder))
        assert sorted(ran) == [1, 3, 4, 5], ran
        assert (ev, sm, lb.export(), perf["_feed"], perf["_rank"]) == whole
        assert perf["chunks"] == 6 and perf["chunksResumed"] == 2 and perf["workers"] == 1
        ran.clear()                                                  # other cuts: earlier chunks are not used
        SCAN.scan_video(str(video), workers=1, chunks=4, resume=str(folder))
        assert len(ran) == 4, ran
        ran.clear()
        os.utime(video, (time.time() + 50, time.time() + 50))      # the file changed: not used either
        SCAN.scan_video(str(video), workers=1, chunks=4, resume=str(folder))
        assert len(ran) == 4, ran
        SCAN.Resume(str(folder), str(video), [], ("", []), None).clear()
        assert not folder.exists()
    finally:
        SCAN.duration, SCAN.pick_decoder, SCAN._segment = real


def test_scan_result_files_skip_kept_chunks():
    """The chunks an unfinished scan keeps are never sent with the results."""
    from pcs_recorder.core import result_files
    out = TMP / f"res-{_uniq()}.scan"
    (out / "x.partial").mkdir(parents=True)
    (out / "x.partial" / "chunk00.pkl").write_bytes(b"1")
    (out / "x.scan.json").write_text("{}")
    (out / "scan.log").write_text("")
    assert [p.name for p in result_files(out)] == ["scan.log", "x.scan.json"]
    assert result_files(out / "missing") == []


def test_stop_tree_ends_scan_and_workers():
    """Stopping a scan for Apex ends it and every process it started (frees their memory), not a pause."""
    import psutil
    from pcs_recorder.core import stop_tree
    out = TMP / f"stop-{_uniq()}"
    out.mkdir()
    p = fake_scan("v.mp4", str(out))
    root = psutil.Process(p.pid)
    for _ in range(50):
        if root.children(recursive=True):
            break
        time.sleep(0.1)
    tree = [root] + root.children(recursive=True)
    assert len(tree) >= 2
    stop_tree(p)
    assert p.poll() is not None
    assert not any(q.is_running() and q.status() != psutil.STATUS_ZOMBIE for q in tree)
    assert not (out / "session.scan.json").exists()
    stop_tree(p)                                                       # already ended: nothing happens


def _test_video(path, secs=4):
    import shutil
    import subprocess
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        return False
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc=s=320x180:r=30:d={secs}",
                    "-c:v", "mpeg4", "-g", "30", str(path)], check=True)
    return True


def test_keyframes_same_frames_unbuffered():
    """keyframes() reads each frame straight from ffmpeg into its own buffer (the old 100 MB Python buffer cost about
    100 ms and most of the scan's kernel time per keyframe): same bytes and times as ffmpeg gives, read-only frames."""
    import hashlib
    import subprocess
    SCAN = _scanner()
    v = TMP / f"kf-{_uniq()}.mp4"
    if not _test_video(v):
        print("  (no ffmpeg: keyframes test skipped)")
        return
    real = SCAN.DECODER
    try:
        SCAN.DECODER = ("CPU", [])
        got = [(t, img.shape, img.flags.writeable, hashlib.sha1(img.tobytes()).hexdigest())
               for t, img in SCAN.keyframes(str(v), 0.0, None)]
        raw = subprocess.run(["ffmpeg", "-v", "error", "-skip_frame", "nokey", "-i", str(v), "-fps_mode", "passthrough",
                              "-vf", "scale=2560:1440", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                             capture_output=True, check=True).stdout
        n = 2560 * 1440 * 3
        ref = [hashlib.sha1(raw[k * n:(k + 1) * n]).hexdigest() for k in range(len(raw) // n)]
        assert [g[0] for g in got] == [0.0, 1.0, 2.0, 3.0], got
        assert [g[3] for g in got] == ref and all(g[1] == (1440, 2560, 3) and g[2] is False for g in got)
        mid = [t for t, _ in SCAN.keyframes(str(v), 1.5, 3.5)]          # a piece in the middle
        assert mid == [2.0, 3.0], mid
    finally:
        SCAN.DECODER = real


def test_screen_shapes_the_scanner_cannot_read():
    """Odd-resolution audit, 17 Dec 2026: every frame is scaled to 2560 x 1440 and the readers know 16:9 and 4:3
    stretched only. A 16:10, 21:9, 32:9 or 5:4 recording is not read at all (no reader on wrong boxes): the scan says so
    (`perf.layout` 'unsupported', `layoutUnsupported`). A 16:9 / 4:3 picture inside black bars is cut out and read."""
    import json
    import subprocess
    import numpy as np
    SCAN = _scanner()
    import pcs_hud as HUD
    shapes = {(2560, 1440): "16:9", (1920, 1080): "16:9", (1366, 768): "16:9", (1280, 960): "4:3", (1024, 768): "4:3",
              (1920, 1200): "16:10", (1680, 1050): "16:10", (2560, 1080): "21:9", (3440, 1440): "21:9", (3840, 1600): "21:9",
              (5120, 1440): "32:9", (4096, 1152): "32:9", (1280, 1024): "5:4", (1080, 1920): "portrait", (2000, 1000): "2000x1000",
              (0, 0): ""}
    assert {k: SCAN.shape_of(*k) for k in shapes} == shapes
    # black bars: centred on both sides, the picture inside 16:9 or 4:3; anything else is no picture
    def frames(w, h, box, n=3, level=200):
        out = []
        for k in range(n):
            f = np.full((h, w), 16, np.uint8)
            x, y, cw, ch = box
            f[y:y + ch, x:x + cw] = np.random.default_rng(k).integers(0, level, (ch, cw), dtype=np.uint8)
            f[y, x:x + cw] = f[y + ch - 1, x:x + cw] = f[y:y + ch, x] = f[y:y + ch, x + cw - 1] = level   # HUD reaches the edges
            out.append(f)
        return out
    assert SCAN.find_picture(frames(1920, 1200, (0, 60, 1920, 1080)), 1920, 1200) == [0, 60, 1920, 1080]     # 16:9 in 16:10
    assert SCAN.find_picture(frames(3440, 1440, (440, 0, 2560, 1440)), 3440, 1440) == [440, 0, 2560, 1440]   # 16:9 in 21:9
    assert SCAN.find_picture(frames(2560, 1080, (320, 0, 1920, 1080)), 2560, 1080) == [320, 0, 1920, 1080]
    assert SCAN.find_picture(frames(1920, 1200, (0, 0, 1920, 1200)), 1920, 1200) is None          # no bars: a 16:10 HUD
    assert SCAN.find_picture(frames(1920, 1200, (0, 0, 1920, 1080)), 1920, 1200) is None          # bar on one side only
    assert SCAN.find_picture(frames(3440, 1440, (200, 0, 3040, 1440)), 3440, 1440) is None        # inside: not readable
    assert SCAN.find_picture(frames(1920, 1200, (0, 60, 1920, 1080), level=30), 1920, 1200) is None   # all dark: unsure
    assert SCAN.find_picture([], 1920, 1200) is None
    # layout_check: readable shapes are never sampled; others are cut out of their bars or refused with the reason
    real_probe = SCAN.probe
    try:
        def check(w, h, fr=None):
            SCAN.probe = lambda p: (w, h)
            return SCAN.layout_check("x.mp4", sample=lambda p, w_, h_: fr if fr is not None else 1 / 0)
        assert check(1920, 1080) == {"size": [1920, 1080], "shape": "16:9", "crop": None, "source": None, "unsupported": None}
        assert check(1280, 960)["unsupported"] is None and check(0, 0)["unsupported"] is None     # ffprobe failed: as before
        c = check(1920, 1200, frames(1920, 1200, (0, 60, 1920, 1080)))
        assert c["crop"] == [0, 60, 1920, 1080] and c["unsupported"] is None
        u = check(3440, 1440, frames(3440, 1440, (0, 0, 3440, 1440)))
        assert u["crop"] is None and u["unsupported"] == "recorded at 3440x1440 (21:9): the scanner reads 16:9 and 4:3 stretched only"
        assert SCAN.crop_filter([0, 60, 1920, 1080]) == "crop=1920:1080:0:60," and SCAN.crop_filter(None) == ""
        # the game's own picture size from events.json: a 16:9 game stretched over a 21:9 canvas is readable (no
        # sampling, no suspicion); an odd source keeps the suspicion
        SCAN.probe = lambda p: (3440, 1440)
        assert SCAN.layout_check("x.mp4", sample=lambda *a: 1 / 0, source=(2560, 1440))["unsupported"] is None
        assert SCAN.layout_check("x.mp4", sample=lambda *a: [], source=(3440, 1440))["unsupported"]
        # the verdict comes after the scan: only an odd shape that read nothing (no game, < 10 layout votes, no Firing
        # Range), never with --layout forced
        odd = {"size": [3440, 1440], "shape": "21:9", "unsupported": "x"}
        V = SCAN.unsupported_verdict
        assert V(odd, [], {"layoutVotes": {"16:9": 3, "4:3": 0}}) is True
        assert V(odd, [], {"layoutVotes": {"16:9": 10, "4:3": 0}}) is False         # read: a stretched 16:9 game
        assert V(odd, [{"map": "WE"}], {"layoutVotes": {}}) is False
        assert V(odd, [], {"layoutVotes": {}}, firing=[{"t0": 0, "t1": 60}]) is False
        assert V(odd, [], {"layoutVotes": {}}, layout=False) is False                # --layout 16:9 (developers)
        assert V(dict(odd, unsupported=None), [], {"layoutVotes": {}}) is False
        # never sent to the team server (its probe reads 16:9 only)
        SCAN.probe = lambda p: (3440, 1440)
        v = SCAN.mode_probe("x.mp4")
        assert v["send"] is False and v["why"] == "not a 16:9 recording" and v["stretches"] == []
    finally:
        SCAN.probe = real_probe
    # real files (ffmpeg): a 21:9 recording that reads nothing gives an "unsupported" scan; a 16:9 game stretched over a
    # 21:9 canvas is read as before; a 16:9 picture inside black bars gives the same frames as the picture alone
    import shutil
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        print("  (no ffmpeg: file part skipped)")
        return
    folder = TMP / f"shapes-{_uniq()}"
    folder.mkdir()

    def make(name, size, pad=None):
        f = folder / name
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc=s={size}:r=30:d=3"]
                       + (["-vf", f"pad={pad}"] if pad else []) + ["-c:v", "libx264", "-g", "30", "-pix_fmt", "yuv420p",
                                                                   "-qp", "0", str(f)], check=True)
        return f
    wide = make("Apex Legends_2026.12.17-20.00.mp4", "640x270")                 # 21:9
    out = folder / "out"
    (out).mkdir()
    env = dict(os.environ, PCS_DATA_DIR=str(folder))

    def scan(video, *extra):
        r = subprocess.run([sys.executable, str(Path(SCAN.__file__)), str(video), "--out", str(out), "--cpu", *extra],
                           env=env, capture_output=True, text=True, timeout=180)
        assert r.returncode == 0, r.stdout + r.stderr
        return json.loads((out / (Path(video).stem + ".scan.json")).read_text()), r.stdout
    d, said = scan(wide)
    assert d["games"] == [] and d["perf"]["layout"] == "unsupported" and d["perf"]["frames"] == 3, d   # scanned, then judged
    assert d["layoutUnsupported"] == {"size": [640, 270], "shape": "21:9",
                                      "reason": "recorded at 640x270 (21:9): the scanner reads 16:9 and 4:3 stretched only"}
    assert "nothing read" in said and not (out / (wide.stem + ".partial")).exists()
    d, _ = scan(wide, "--layout", "16:9")                                        # forced (developers): no verdict
    assert "layoutUnsupported" not in d and d["perf"]["layout"] == "16:9"
    # a 16:9 game stretched over a 21:9 canvas (exclusive fullscreen on an ultrawide, OBS bounds stretch): 12 ring clock
    # frames, read through the scale to 2560 x 1440 as before #188
    from PIL import Image

    def ring(v):
        img = np.full((1440, 2560, 3), 40, np.uint8)
        img[441:443, 70:370] = 240
        m, s_ = divmod(v, 60)
        for dg, (x0, x1) in zip((m, s_ // 10, s_ % 10), HUD.RSLOTS):
            g = np.asarray(Image.fromarray((HUD.RING_T[str(dg)] * 255).astype(np.uint8)).resize((x1 - x0, 22), Image.BILINEAR)) > 127
            img[452:474, x0:x1][g] = 245
        img[460:464, 322:326] = img[468:472, 322:326] = 245
        img[452:474, 60:62] = 245
        return img
    for i in range(12):
        Image.fromarray(ring(170 - i)).resize((3440, 1440), Image.BICUBIC).save(folder / f"r{i:03d}.png")
    stretched = folder / "Apex Legends_2026.12.17-21.30.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-framerate", "1", "-i", str(folder / "r%03d.png"), "-c:v", "libx264",
                    "-g", "1", "-pix_fmt", "yuv420p", "-crf", "12", str(stretched)], check=True)
    d, _ = scan(stretched)
    assert "layoutUnsupported" not in d and d["perf"]["layout"] == "16:9" and d["perf"]["shape"] == "21:9", d["perf"]
    assert d["perf"]["layoutVotes"]["16:9"] >= 10, d["perf"]["layoutVotes"]
    # the same file with the game picture's size in events.json: no bar search, read as before
    stretched.with_suffix(".events.json").write_text(json.dumps({"video": {"source": [2560, 1440]}}))
    d, _ = scan(stretched)
    assert "layoutUnsupported" not in d and d["perf"]["sourceSize"] == [2560, 1440]
    plain = make("plain.mp4", "320x180")
    boxed = make("boxed.mp4", "320x180", "320:200:0:10")                       # 16:9 inside 16:10, lossless
    shape = SCAN.layout_check(str(boxed))
    assert shape["shape"] == "16:10" and shape["crop"] == [0, 10, 320, 180], shape
    real_dec, real_crop = SCAN.DECODER, HUD.CROP
    try:
        SCAN.DECODER = ("CPU", [])
        a = [img.astype(np.int16) for _, img in SCAN.keyframes(str(plain))]
        HUD.CROP = SCAN.crop_filter(shape["crop"])
        b = [img.astype(np.int16) for _, img in SCAN.keyframes(str(boxed))]
    finally:
        SCAN.DECODER, HUD.CROP = real_dec, real_crop
    assert len(a) == len(b) == 3 and all(x.shape == (1440, 2560, 3) for x in b)
    assert max(float(np.abs(x - y).mean()) for x, y in zip(a, b)) < 2, [float(np.abs(x - y).mean()) for x, y in zip(a, b)]


def test_unsupported_shape_is_kept_and_told():
    """App side: a scan of a shape the scanner doesn't read is neither a failed scan nor a recording with no game (never
    deleted early); the player reads why, in plain words, and the lists show it."""
    import json
    from pcs_recorder.core import no_game, read_nothing, summary, unsupported_shape
    folder = TMP / f"odd-{_uniq()}"
    folder.mkdir()
    v = folder / "Apex Legends_odd.mp4"
    v.write_bytes(b"\0" * UNIT)
    sc = v.with_suffix(".scan")
    sc.mkdir()
    e = retention.Entry(path=str(v), started=time.time(), status="scanned")
    odd = {"games": [], "perf": {"layout": "unsupported", "feedLines": 0, "layoutVotes": {"4:3": 0, "16:9": 0}},
           "layoutUnsupported": {"size": [3440, 1440], "shape": "21:9", "reason": "x"}}
    (sc / "Apex Legends_odd.scan.json").write_text(json.dumps(odd))
    assert not read_nothing(e) and not no_game(e)
    assert unsupported_shape(e) == "Recorded at 3440x1440 (21:9): the scanner reads 16:9 and 4:3 stretched only"
    assert summary(e) == "Screen shape not supported: nothing read"
    odd.pop("layoutUnsupported")                                    # the same empty scan without the flag: as before
    (sc / "Apex Legends_odd.scan.json").write_text(json.dumps(odd))
    assert read_nothing(e) and not no_game(e) and unsupported_shape(e) == ""
    # what the player reads is in both languages, with its values
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
    import pcs_i18n
    try:
        pcs_i18n.reset(); pcs_i18n.set_language("fr")
        assert pcs_i18n.tx("Recorded at 3440x1440 (21:9): the scanner reads 16:9 and 4:3 stretched only. The recording is kept.") == \
            "Enregistré en 3440x1440 (21:9) : le scanner lit seulement le 16:9 et le 4:3 étiré. L'enregistrement est gardé."
        assert pcs_i18n.tx("Screen shape not supported") == "Format d'écran non pris en charge"
    finally:
        pcs_i18n.set_language("en")
    # one corner message per shape, then Activity lines only
    from types import SimpleNamespace
    from pcs_recorder.core import Recorder as R
    from pcs_recorder.settings import APP_DIR
    (APP_DIR / "odd-shapes.json").unlink(missing_ok=True)
    odd["layoutUnsupported"] = {"size": [3440, 1440], "shape": "21:9", "reason": "x"}
    (sc / "Apex Legends_odd.scan.json").write_text(json.dumps(odd))
    notes, lines = [], []
    fake = SimpleNamespace(ui=SimpleNamespace(notify=lambda *a, **k: notes.append(a)), _activity=lines.append)
    text = unsupported_shape(e)
    R._tell_odd_shape(fake, e, text)
    R._tell_odd_shape(fake, e, text)
    assert len(notes) == 1 and notes[0][0] == "Screen shape not supported" and lines == [f"{text}. The recording is kept."]
    odd["layoutUnsupported"]["shape"] = "16:10"                     # another shape: told once too
    (sc / "Apex Legends_odd.scan.json").write_text(json.dumps(odd))
    R._tell_odd_shape(fake, e, unsupported_shape(e))
    assert len(notes) == 2 and json.loads((APP_DIR / "odd-shapes.json").read_text()) == ["16:10", "21:9"]
    # the game picture's own size goes into events.json (`video.source`), read from OBS at the recording check
    from pcs_recorder import obs as obsmod
    o = obsmod.OBS(settings.Settings())
    o.c = SimpleNamespace(get_scene_item_id=lambda sc_, src: SimpleNamespace(scene_item_id=7),
                          get_scene_item_transform=lambda sc_, i: SimpleNamespace(
                              scene_item_transform={"sourceWidth": 2560.0, "sourceHeight": 1440.0}))
    assert o.source_size() == (2560, 1440)
    o.c = SimpleNamespace(get_scene_item_id=lambda *a: 1 / 0)
    assert o.source_size() is None
    rec = SimpleNamespace(rec_check_at=1.0, clock=lambda: 100.0, rec_video={"screen": [3440, 1440]},
                          obs=SimpleNamespace(source_size=lambda: (2560, 1440), elapsed=lambda: 30.0))
    R._check_recording(rec)
    assert rec.rec_video == {"screen": [3440, 1440], "source": [2560, 1440]} and rec.rec_check_at == 0


def test_keyframes_same_bytes_at_1440p():
    """keyframes() always scales to 2560 x 1440 (#188): at that size the scale is a no-op. Pinned on the build's own
    ffmpeg: a 2560 x 1440 file gives the very bytes ffmpeg gives without any scale filter."""
    import hashlib
    import shutil
    import subprocess
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        print("  (no ffmpeg: skipped)")
        return
    SCAN = _scanner()
    v = TMP / f"kf1440-{_uniq()}.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=2560x1440:r=30:d=2",
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-pix_fmt", "yuv420p", str(v)], check=True)
    real = SCAN.DECODER
    try:
        SCAN.DECODER = ("CPU", [])
        got = [hashlib.sha1(img.tobytes()).hexdigest() for _, img in SCAN.keyframes(str(v))]
    finally:
        SCAN.DECODER = real
    raw = subprocess.run(["ffmpeg", "-v", "error", "-skip_frame", "nokey", "-i", str(v), "-fps_mode", "passthrough",
                          "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    n = 2560 * 1440 * 3
    ref = [hashlib.sha1(raw[k * n:(k + 1) * n]).hexdigest() for k in range(len(raw) // n)]
    assert len(got) == 2 and got == ref, (len(got), len(ref))


def _hud_frames_1440(squad_counts=(20, 17, 13, 11, 9, 4, 1, 58, 36, 45, 28, 3)):
    """Synthetic 1440p HUD pictures drawn from the readers' own shape tables (no game picture): ring clock m:ss, own
    stats strip, squads counter, playlist emblem. -> (name, frame, value the reader must give)."""
    import numpy as np
    from PIL import Image
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD

    def ring(v):
        img = np.full((1440, 2560, 3), 40, np.uint8)
        img[441:443, 70:370] = 240
        m, s = divmod(v, 60)
        for d, (x0, x1) in zip((m, s // 10, s % 10), HUD.RSLOTS):
            g = np.asarray(Image.fromarray((HUD.RING_T[str(d)] * 255).astype(np.uint8)).resize((x1 - x0, 22), Image.BILINEAR)) > 127
            img[452:474, x0:x1][g] = 245
        img[460:464, 322:326] = img[468:472, 322:326] = 245                  # colon
        img[452:474, 60:62] = 245                                             # the label starts at x 60
        return img

    def squads(n):
        img = np.full((1440, 2560, 3), 40, np.uint8)
        for x in range(2140, 2286, 16): img[77:99, x:x + 4] = 255            # stands in for the words
        img[77:99, 2288:2292] = 255
        x = 2130
        for ch in reversed(str(n)):
            bits = next(t for d, t in HUD.SquadsLeft.T if d == ch)
            g = np.array([(bits >> (191 - i)) & 1 for i in range(192)], np.uint8).reshape(16, 12)
            img[77:99, x - 14:x][np.asarray(Image.fromarray(g * 255).resize((14, 22), Image.NEAREST)) > 127] = 255
            x -= 18
        return img

    def strip(kills, assists, knocks, damage):
        img = np.full((1440, 2560, 3), 40, np.uint8)
        d0, _ = _own_put(HUD, img, "S", str(damage), x_end=2336)
        img[132:156, d0 - 40:d0 - 3] = 255
        left = d0 - 70
        img[126:162, left - 105:left] = 250; img[131:157, left - 80:left - 44] = 20
        _own_put(HUD, img, "K", str(knocks), x_start=left - 41); left -= 125
        a0 = left - 20 - 15 * len(str(assists))
        _own_put(HUD, img, "B", str(assists), x_start=a0); img[132:157, a0 - 41:a0 - 3] = 255
        k0, _ = _own_put(HUD, img, "B", str(kills), x_end=a0 - 41 - 24); img[132:157, k0 - 34:k0 - 9] = 255
        return img

    def emblem(i):
        key, mode, rgb, mask = [e for e in HUD.ModeEmblem.T if e[1]][i]
        img = np.full((1440, 2560, 3), 90, np.uint8)
        h, w = HUD.ModeEmblem.SIZE
        big = np.asarray(Image.fromarray(rgb.astype(np.uint8)).resize((w, h), Image.NEAREST))
        m = np.asarray(Image.fromarray(mask.astype(np.uint8) * 255).resize((w, h), Image.NEAREST)) > 0
        img[8:8 + h, 2422:2422 + w][m] = big[m]
        return img, (key, mode)
    out = [("ring", ring(v), v) for v in (155, 154, 59, 452, 7, 288)]
    out += [("own", strip(*k), dict(zip(("kills", "assists", "knocks", "damage"), k))) for k in ((3, 1, 2, 716), (12, 10, 6, 2051), (0, 0, 1, 54))]
    out += [("squads", squads(n), n) for n in squad_counts]
    out += [("emblem",) + emblem(i) for i in range(len([e for e in HUD.ModeEmblem.T if e[1]]))]
    return out


def test_readers_at_1080p():
    """Odd-resolution audit fix 1 (17 Dec 2026): 1920 x 1080 is the most common player screen and had no evidence.
    The HUD is drawn at the screen's height (design x 1080 / 1080), so a 1080p recording is the 1440p picture at 0.75,
    scaled back up x1.33 by the scanner: same places, softer text. Synthetic HUD pictures (the readers' own shapes, no
    game picture) go down to 1080p and back up, as a picture and through a real 1080p H.264 file and keyframes(): ring
    clock, own stats and playlist emblem read as at 1440p; layout votes say 16:9; no reader gives a wrong value. The
    squads counter's 16:9 reader read nothing at 1080p (tight white cut and digit heights): on recordings 1200 high or
    less (`soft_text`) the soft-text reader of 4:3 stretched recordings (confirmed by a second digit test) is tried
    after it; at 1440p nothing changes."""
    import shutil
    import subprocess
    import numpy as np
    from PIL import Image
    SCAN = _scanner()
    import pcs_hud as HUD
    frames = _hud_frames_1440()

    def read(name, a, soft):
        if name == "ring":
            return (HUD.read_ring(a) or {}).get("v")
        if name == "own":
            return HUD.OwnStats.read(a)
        if name == "squads":
            v = HUD.SquadsLeft.read(a)
            return HUD.SquadsLeft43.read(a) if v is None and soft else v
        r = HUD.ModeEmblem.read(a)
        return r[:2] if r else None

    def p1080(img):
        return np.asarray(Image.fromarray(img).resize((1920, 1080), Image.BICUBIC).resize((2560, 1440), Image.BICUBIC))
    got = {}
    for name, img, want in frames:
        assert read(name, img, False) == want, (name, want, read(name, img, False))     # 1440p: as before
        v = read(name, p1080(img), True)
        assert v in (want, None), (name, want, v)                                       # never a wrong value
        got.setdefault(name, []).append(v == want)
    assert all(got["ring"]) and all(got["own"]) and all(got["emblem"]), got
    assert sum(got["squads"]) >= 7, got["squads"]                                      # 8 / 12 on 17 Dec 2026
    assert not any(HUD.SquadsLeft.read(p1080(img)) not in (want, None) for n, img, want in frames if n == "squads")
    # every count 1..60 at 1080p (dark plate), through HUD.read_squads as the scanner reads it: never a wrong count; the
    # holes are named (counts ending in 6, 8, 9 and 60: the second digit test refuses them), so the timeline's first
    # entry is not the start count and its last may be above the placement: scans say so (`squadsLeftSoft`).
    # Real 1080p footage (check-scan) is still needed before a release.
    real_soft = HUD.SOFT
    try:
        HUD.SOFT = True
        wrong, unread = [], []
        for _, img, n in [f for f in _hud_frames_1440(range(1, 61)) if f[0] == "squads"]:
            v = HUD.read_squads(p1080(img))
            if v is None: unread.append(n)
            elif v != n: wrong.append((n, v))
        HUD.SOFT = False
        sq17 = next(f[1] for f in _hud_frames_1440([17]) if f[0] == "squads")
        assert HUD.read_squads(p1080(sq17)) is None and HUD.read_squads(sq17) == 17       # not soft: as before
    finally:
        HUD.SOFT = real_soft
    assert wrong == [], wrong
    assert unread == [6, 8, 9, 16, 18, 19, 26, 28, 29, 36, 38, 39, 46, 48, 49, 56, 58, 59, 60], unread
    # a real 1080p file (area downscale, H.264, one keyframe a second) through the scanner's own decoding
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        print("  (no ffmpeg: file part skipped)")
        return
    folder = TMP / f"p1080-{_uniq()}"
    folder.mkdir()
    first = lambda kind: next(f for f in frames if f[0] == kind)
    pick = [f for f in frames if f[0] == "ring"][:3] + [first("own"), first("squads"), first("emblem")]
    for i, (_, img, _) in enumerate(pick):
        Image.fromarray(img).save(folder / f"{i:03d}.png")
    v = folder / "Apex Legends_2026.12.17-21.00.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-framerate", "1", "-i", str(folder / "%03d.png"), "-vf",
                    "scale=1920:1080:flags=area", "-c:v", "libx264", "-g", "1", "-pix_fmt", "yuv420p", "-crf", "12", str(v)],
                   check=True)
    assert SCAN.probe(str(v)) == (1920, 1080) and SCAN.soft_text(str(v)) is True
    real_dec, real_soft = SCAN.DECODER, HUD.SOFT
    try:
        SCAN.DECODER = ("CPU", [])
        kf = list(SCAN.keyframes(str(v)))
        assert [t for t, _ in kf] == [float(i) for i in range(len(pick))] and all(a.shape == (1440, 2560, 3) for _, a in kf)
        for (name, _, want), (_, a) in zip(pick, kf):
            assert read(name, a, True) == want, (name, want, read(name, a, True))
        HUD.SOFT = SCAN.soft_text(str(v))
        perf = {}
        _, samples, _ = SCAN.scan_frames(iter(kf), quiet=True, perf=perf)
        assert perf["_votes169"] == 3 and perf["_votes43"] == 0, perf                   # layout: 16:9
        assert [s[2] for s in samples] == [w for n, _, w in pick if n == "ring"]
        assert perf.get("_squads") == [(4.0, 20)], perf.get("_squads")
        assert perf["_own"][0][1] == {"kills": 3, "assists": 1, "knocks": 2, "damage": 716}, perf["_own"]
    finally:
        SCAN.DECODER, HUD.SOFT = real_dec, real_soft
    assert SCAN.soft_text(str(folder / "missing.mp4")) is False
    assert SCAN.soft_text("x.mp4", height=1080) is True and SCAN.soft_text("x.mp4", height=1440) is False
    # the scan says it read soft text
    import json
    out = folder / "out"
    r = subprocess.run([sys.executable, str(Path(SCAN.__file__)), str(v), "--out", str(out), "--cpu"],
                       env=dict(os.environ, PCS_DATA_DIR=str(folder)), capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads((out / (v.stem + ".scan.json")).read_text())["perf"]["softText"] is True
    # a game's squads counts read on soft text carry the mark: not the start count, maybe above the placement
    real_soft = HUD.SOFT
    try:
        for soft in (True, False):
            HUD.SOFT = soft
            g = SCAN.new_game(0.0, "WE"); g.update(harvesters=[])
            SCAN.timeline([g], [], None, [], None, [(10.0, 20), (11.0, 20), (20.0, 17), (21.0, 17)], [], [])
            assert g["squadsLeft"] == [[10.0, 20], [20.0, 17]] and g.get("squadsLeftSoft") is (True if soft else None), g
    finally:
        HUD.SOFT = real_soft


def test_crash_join_parts_of_two_sizes_stay_apart():
    """Odd-resolution audit fix 5 (17 Dec 2026): the screen size changed between an Apex crash and the restart. Joined
    by stream copy, the file's picture would change size halfway (the scanner decided its scale from the first part).
    Parts of two sizes or two codecs are now kept as separate recordings, as when a join fails."""
    import subprocess
    import shutil
    from pcs_recorder import stitch
    fmts = {"a": (2560, 1440, "av1"), "b": (2560, 1440, "av1"), "c": (1920, 1080, "av1"), "d": (2560, 1440, "hevc"),
            "x": (0, 0, "")}
    probe = fmts.__getitem__
    assert stitch.different_formats(["a", "b"], probe) == ""
    assert stitch.different_formats(["a", "x", "b"], probe) == ""                 # unreadable: the join's own checks
    assert stitch.different_formats(["a", "c"], probe) == "the parts were recorded at different sizes: 1920x1080, 2560x1440"
    assert stitch.different_formats(["a", "d"], probe) == "the parts were recorded with different encoders: av1, hevc"
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        print("  (no ffmpeg: file part skipped)")
        return
    folder = TMP / f"join2-{_uniq()}"
    folder.mkdir()
    for name, size in (("big.mp4", "320x180"), ("small.mp4", "256x144")):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc=s={size}:r=30:d=1",
                        "-c:v", "mpeg4", "-g", "30", str(folder / name)], check=True)
    assert stitch.video_format(str(folder / "big.mp4")) == (320, 180, "mpeg4")
    assert stitch.video_format(str(folder / "nothing.mp4")) == (0, 0, "")
    assert "different sizes" in stitch.different_formats([str(folder / "big.mp4"), str(folder / "small.mp4")])
    # the recorder keeps both, with the usual Activity line
    r, ui, clock, apex, sig, durs, ends, recycled, session = _crash_recorder(real=True, minutes=1)
    real = stitch.different_formats
    stitch.different_formats = lambda paths, probe=None: "the parts were recorded at different sizes: 1920x1080, 2560x1440"
    try:
        session(2, crash="Apex crash window (crashmsg.exe)", gap=1)
        apex["on"] = True; r.tick()
        clock["t"] += 10 * 60
        apex["on"] = False; r.tick()
        for _ in range(50):
            if not r.js["joins"]:
                break
            time.sleep(0.05); r.tick()
    finally:
        stitch.different_formats = real
    assert r.join_job is None and not r.js["joins"] and len(r.idx) == 2 and recycled == []
    assert all(Path(e.path).exists() for e in r.idx.values())
    assert ui.lines[-1] == ("Not joined after Apex crash (the parts were recorded at different sizes: 1920x1080, "
                            "2560x1440): the recordings are kept as they are."), ui.lines
    import pcs_i18n                                                     # the line in French, reason included
    try:
        pcs_i18n.reset(); pcs_i18n.set_language("fr")
        assert pcs_i18n.tx(ui.lines[-1]) == ("Pas joint après le crash d'Apex (les parties ont été enregistrées à des "
                                             "tailles différentes : 1920x1080, 2560x1440) : les enregistrements sont "
                                             "gardés tels quels."), pcs_i18n.tx(ui.lines[-1])
    finally:
        pcs_i18n.set_language("en")


def test_chunk_cut_short_is_not_kept():
    """A chunk whose ffmpeg stops before the chunk's end (killed with the scan tree, a decoder crash) must fail, never
    count as finished. 20 Nov 2026: a scan stopped mid-chunk kept such a chunk in .partial; the rerun went on from it,
    and the 18 Nov 22.28 Broken Moon game ended at 4155 s instead of 4310 s, the next game and every feed line up to the
    next chunk (4613 s) were lost. Here the first chunk's ffmpeg is killed after one frame."""
    SCAN = _scanner()
    v = TMP / f"kf-cut-{_uniq()}.mp4"
    if not _test_video(v, secs=6):
        print("  (no ffmpeg: chunk test skipped)")
        return
    real_popen, real_dec = SCAN.subprocess.Popen, SCAN.DECODER
    n = SCAN.W * SCAN.H * 3
    cut = []

    class Cut:                                     # gives one frame, then kills ffmpeg: the pipe ends early
        def __init__(self, pr):
            self.pr, self.out, self.left = pr, pr.stdout, n
        def readinto(self, mv):
            if self.left <= 0:
                self.pr.kill(); self.pr.wait(); return 0
            r = self.out.readinto(mv[:self.left]); self.left -= r; return r

    def popen(cmd, *a, **kw):
        pr = real_popen(cmd, *a, **kw)
        if "nokey" in cmd and not cut:             # the first keyframe reader only
            cut.append(cmd); pr.stdout = Cut(pr)
        return pr
    res = TMP / f"kf-cut-{_uniq()}.partial"
    try:
        SCAN.DECODER = ("CPU", [])
        whole = [t for t, _ in SCAN.keyframes(str(v), 0.0, None)]
        assert whole == [0.0, 1.0, 2.0, 3.0, 4.0, 5.0], whole           # read to the end: no error
        SCAN.subprocess.Popen = popen
        got = []
        try:
            for t, _ in SCAN.keyframes(str(v), 0.0, None):
                got.append(t)
        except RuntimeError as e:
            assert "ffmpeg stopped" in str(e), e
        else:
            raise AssertionError(f"ended quietly after {got}")
        assert got == [0.0], got
        cut.clear()
        try:
            SCAN.scan_video(str(v), workers=1, chunks=2, resume=str(res))
        except RuntimeError:
            pass
        else:
            raise AssertionError("a chunk cut short counted as done")
        assert not (res / "chunk00.pkl").exists(), sorted(p.name for p in res.iterdir())
    finally:
        SCAN.subprocess.Popen, SCAN.DECODER = real_popen, real_dec


def test_stretched_views_fill_reader_boxes():
    """4:3 stretched recordings: the views fill only the boxes the readers look at, with the same pixels as the full
    remapped frames they replace (which were built 3 to 4 times per keyframe)."""
    import numpy as np
    SCAN = _scanner()
    img = np.random.default_rng(1).integers(0, 256, (1440, 2560, 3), dtype=np.uint8)
    old_top = img[SCAN.ROWS_TOP]
    old_map = img.copy(); old_map[:1340] = img[SCAN.ROWS_MAP]
    old_drop = img.copy(); old_drop[88:1088, 1520:2520] = img[SCAN.ROWS_DROP, 1520:2520]
    old_drop[1125:1180, 1740:2075] = img[1140:1195, 1983:2318]
    top, mp, drop = SCAN.view_top(img), SCAN.view_map(img), SCAN.view_drop(img)
    import pcs_hud as HUD
    boxes = {"top": [(417, 563 + 1, 0, 400), (40, 110, 0, 300), (120, 190, 2480, 2545), (HUD.Feed.Y0, HUD.Feed.Y1, HUD.Feed.X0, HUD.Feed.X1),
                     (0, SCAN.TOP_ROWS, 0, 2560)],
             "map": [(0, 1340, 560, 1960), (1362, 1430, 0, 2560)],
             "drop": [(88, 1088, 1520, 2520), (1125, 1180, 1740, 2075)]}
    assert 441 + HUD.SPEC_OFF + 1 <= 563 + 1 and 478 + HUD.SPEC_OFF <= SCAN.TOP_ROWS and HUD.Feed.Y1 <= SCAN.TOP_ROWS
    for name, new, old in (("top", top, old_top), ("map", mp, old_map), ("drop", drop, old_drop)):
        for y0, y1, x0, x1 in boxes[name]:
            assert np.array_equal(new[y0:y1, x0:x1], old[y0:y1, x0:x1]), (name, y0, y1, x0, x1)
    img.flags.writeable = False                                            # frames are read-only: views still work
    assert np.array_equal(SCAN.view_top(img)[:SCAN.TOP_ROWS], old_top[:SCAN.TOP_ROWS])


def test_stretched_layout_from_the_real_recording():
    """4:3 stretched (the coach's first real 4:3 session, 15 Dec 2026, checked against the game files' layout rules):
    bottom HUD elements sit at 75 % of their distance from the bottom edge, the heal panel and the summary screen's cards
    at 75 % of their distance from the centre line, the summary's title band from the top, the legend select roster keeps
    its rows with x distances x 4/3. The views put each element back where the 16:9 readers look for it."""
    import numpy as np
    SCAN = _scanner()
    img = np.random.default_rng(3).integers(0, 256, (1440, 2560, 3), dtype=np.uint8)
    low, rec, ros = SCAN.view_low(img), SCAN.view_recap(img), SCAN.view_roster(img)
    bot = lambda y: int(round(1440 - (1440 - y) * 0.75))
    mid = lambda y: int(round(720 + (y - 720) * 0.75))
    # own health bar (16:9 row 1344, measured 1368 on the real frames), teammate card names, ability icons
    for y in (1344, 1065, 1153, 1300, 1439):
        assert np.array_equal(low[y, :1500], img[bot(y), :1500]), y
    for y in (928, 1023):                                           # heal panel frame lines
        assert np.array_equal(low[y, 1560:2300], img[mid(y), 1560:2300]), y
    for y in (552, 646, 739, 833, 926):                             # summary card rows (pcs_recap.ROWS)
        assert np.array_equal(rec[y], img[mid(y)]), y
    assert np.array_equal(rec[250], img[int(round(250 * 0.75))])   # title band: under the tabs, from the top
    assert np.array_equal(ros[300, 312], img[300, 416]) and np.array_equal(ros[172, 0], img[172, 0])
    assert not low[:SCAN.LOW_ROWS].any() and not rec[1000:].any() and not ros[600:].any() and not ros[:, 700:].any()
    img.flags.writeable = False
    assert np.array_equal(SCAN.view_low(img), low)


def test_debug_overlay_on_a_stretched_recording():
    """4:3 stretched: the debug overlay is drawn at the render size (12.79 px per character, glyphs 11 rows from rows
    74 / 108 on the real recording), so it is read on its own grid with glyphs from that recording (read_dbg43). A
    doubtful character makes the line unread, never another number; the 16:9 reader is unchanged."""
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD
    keys, _ = HUD.DBG43_T
    glyph = {k: np.array([int(c, 16) * 17 for c in HUD.BANNER_T["dbg43"][k]], np.uint8).reshape(11, 11) for k in keys}

    def overlay(pos, vel, bg=30):
        img = np.full((1440, 2560, 3), bg, np.uint8)
        for top, text in ((HUD.DBG43_ROWS[0], pos), (HUD.DBG43_ROWS[1], vel)):
            for k, ch in enumerate(text, start=6):
                x = int(round(HUD.DBG43_X0 + HUD.DBG43_PX * k))
                if ch in glyph: img[top:top + 11, x:x + 11] = np.maximum(glyph[ch], bg)[..., None]
                elif ch == ".": img[top + 8:top + 10, x + 4:x + 6] = 230
                elif ch == "-": img[top + 4:top + 6, x + 2:x + 8] = 230
        return img
    assert HUD.read_dbg43(overlay("29393.70 -12009.84 240.64", "440.92")) == ([29393.7, -12009.84, 240.64], 440.92)
    assert HUD.read_dbg43(overlay("-1607.05 7.31 5938.16", "0.00")) == ([-1607.05, 7.31, 5938.16], 0.0)
    bad = overlay("29393.70 -12009.84 240.64", "440.92")
    x = int(round(HUD.DBG43_X0 + HUD.DBG43_PX * 8)); bad[74:85, x:x + 11] = 200     # a blotted digit: line unread
    assert HUD.read_dbg43(bad)[0] is None
    assert HUD.read_dbg43(np.full((1440, 2560, 3), 30, np.uint8)) == (None, None)
    assert HUD.read_dbg(overlay("29393.70 -12009.84 240.64", "440.92")) == (None, None)   # not the 16:9 grid


def _stretch43():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
    import stretch43
    return stretch43.stretch


def test_stretched_top_readers():
    """4:3 stretched recordings: the playlist emblem, the legend select screen, the loading banner, the squads counter
    and the own stats strip are read on the scanner's remapped top (view_top). Test frames: 16:9 HUD pictures turned
    into what a 4:3 stretched player records (tools/stretch43.py: rows squashed to 75 % towards the top, drawn at the
    1440 x 1080 render size and scaled back up). The 16:9 readers keep their old values."""
    import numpy as np
    from PIL import Image
    SCAN = _scanner()
    import pcs_hud as HUD
    stretch = _stretch43()
    top = lambda img: SCAN.view_top(stretch(img))
    assert (HUD.SquadsLeft.WHITE, HUD.SquadsLeft.BITS, HUD.OwnStats.INK, HUD.OwnStats.INK_K, HUD.Banner.WHITE) == (232, 26, 35, 0.5, 215)

    # playlist emblem (in game and on the waiting screen)
    E = HUD.ModeEmblem
    rng = np.random.default_rng(5)
    for key, mode, rgb, mask in [e for e in E.T if e[1]]:
        for y, x in ((8, 2422), (142, 2420)):
            img = np.full((1440, 2560, 3), 90, np.uint8)
            img[:300, 2160:] = rng.integers(60, 200, (300, 400, 3), dtype=np.uint8)
            h, w = E.SIZE
            big = np.asarray(Image.fromarray(rgb.astype(np.uint8)).resize((w, h), Image.NEAREST))
            m = np.asarray(Image.fromarray(mask.astype(np.uint8) * 255).resize((w, h), Image.NEAREST)) > 0
            img[y:y + h, x:x + w][m] = big[m]
            r = E.read(top(img))
            assert r and r[:2] == (key, mode), (mode, y, r)

    # squads counter: test digits drawn from the table's shapes (one pixel bolder, as the game's font) are not the game's
    # own glyphs, so some come out doubtful once softened; a stretched read is right or nothing, never another number
    def cells(digit):
        bits = next(t for d, t in HUD.SquadsLeft.T if d == digit)
        g = np.array([(bits >> (191 - i)) & 1 for i in range(192)], np.uint8).reshape(16, 12)
        g = np.asarray(Image.fromarray(g * 255).resize((14, 22), Image.NEAREST)) > 127
        g[:, :-1] |= g[:, 1:]
        return g.astype(np.float32)[..., None]

    def hud(number, plate=40):
        img = np.full((1440, 2560, 3), plate, np.uint8)
        for x in range(2140, 2286, 16): img[77:99, x:x + 4] = 255
        img[77:99, 2288:2292] = 255
        x = 2130
        for ch in reversed(str(number)):
            box = img[77:99, x - 14:x].astype(np.float32); img[77:99, x - 14:x] = box * (1 - cells(ch)) + 255 * cells(ch); x -= 18
        return img
    got = {n: HUD.SquadsLeft43.read(top(hud(n))) for n in (20, 17, 13, 9, 4, 1, 58, 36)}
    assert all(v in (n, None) for n, v in got.items()) and {17, 13, 1} <= {n for n, v in got.items() if v == n}, got
    assert HUD.SquadsLeft43.read(top(np.full((1440, 2560, 3), 40, np.uint8))) is None

    # own stats strip
    put = lambda *a, **k: _own_put(HUD, *a, **k)

    def strip(kills=None, assists=None, knocks=None, damage=None, font="B", plate=40):
        img = np.full((1440, 2560, 3), plate, np.uint8)
        d0, _ = put(img, "S", str(damage), x_end=2336)
        img[132:156, d0 - 40:d0 - 3] = 255
        left = d0 - 70
        if knocks is not None:
            img[126:162, left - 105:left] = 250
            img[131:157, left - 80:left - 44] = 20
            put(img, "K", str(knocks), x_start=left - 41)
            left -= 125
        if kills is not None:
            a0 = left - 20 - 15 * len(str(assists))
            put(img, font, str(assists), x_start=a0)
            img[132:157, a0 - 41:a0 - 3] = 255
            k0, _ = put(img, font, str(kills), x_end=a0 - 41 - 24)
            img[132:157, k0 - 34:k0 - 9] = 255
        return img
    # the strip's places come from its icons (the damage icon and the knocks icon fall apart once softened: joined
    # again); the test digits are the table's averaged shapes, softer than the game's, so some stay doubtful: every
    # number read must be right, and the plates must be found
    O = HUD.OwnStats43
    seen = set()
    for kw in ({"damage": 54}, {"damage": 174}, {"knocks": 2, "damage": 160}, {"kills": 3, "assists": 1, "knocks": 2, "damage": 716},
               {"kills": 12, "assists": 10, "knocks": 6, "damage": 2051}, {"kills": 2, "assists": 0, "damage": 589, "font": "S"}):
        want = {k: v for k, v in kw.items() if k != "font"}
        assert HUD.OwnStats.read(strip(**kw)) == want                 # 16:9 reader on the 16:9 picture
        got = O.read(top(strip(**kw)))
        assert set(got.pop("_seen")) == set(want), (kw, got)            # every plate found, read or not
        assert all(want[k] == v for k, v in got.items()), (kw, got)
        seen |= set(got)
    assert seen == {"kills", "assists", "knocks", "damage"}, seen
    assert O.read(top(np.full((1440, 2560, 3), 40, np.uint8))) == {}
    # the red flash after a change (icons red / pink, digits still white) is read on 4:3 too (OwnStatsRed43; on the
    # 15 Dec 2026 recording most damage changes and game 2's final 386 showed only on flashing strips); the damage
    # icon's place is searched further right (a short 4:3 number moves the icon to x ~2276)
    def flash(damage, kills=None, assists=None, knocks=None, icon=(245, 5, 15), plate=(130, 0, 0)):
        img = np.zeros((1440, 2560, 3), np.uint8); img[:] = plate
        d0, _ = put(img, "S", str(damage), x_end=2336)
        img[132:156, d0 - 40:d0 - 3] = icon
        left = d0 - 70
        if knocks is not None:
            img[126:162, left - 105:left] = (250, 0, 0); img[131:157, left - 80:left - 44] = 20
            put(img, "K", str(knocks), x_start=left - 41); left -= 125
        if kills is not None:
            a0 = left - 20 - 15 * len(str(assists)); put(img, "B", str(assists), x_start=a0)
            img[132:157, a0 - 41:a0 - 3] = icon
            k0, _ = put(img, "B", str(kills), x_end=a0 - 41 - 24); img[132:157, k0 - 34:k0 - 9] = icon
        return img
    reds = {}
    for kw in ({"damage": 54}, {"damage": 386}, {"damage": 2051}, {"damage": 716, "kills": 3, "assists": 1, "knocks": 2},
               {"damage": 386, "icon": (250, 120, 130), "plate": (90, 10, 10)}):
        img = top(flash(**kw))
        if "icon" not in kw: assert O._read(img) == {} and HUD.OwnStatsRed43.flash(img), kw   # white-icon reader: nothing
        got = O.read(img); got.pop("_seen", None)
        assert got.get("damage") == kw["damage"] and all(kw[k] == v for k, v in got.items()), (kw, got)
        reds[kw["damage"]] = got
    assert len(reds) == 4, reds
    img = flash(716); img[135:152, 2310:2318] = 255                                     # a digit smudged: still no guess
    assert "damage" not in O.read(top(img))
    img = flash(716); img[132:156, 2230:2300] = (130, 0, 0)                             # no red icon: nothing
    assert "damage" not in O.read(top(img)) and not HUD.OwnStatsRed43.flash(top(img))
    assert O.read(top(np.full((1440, 2560, 3), (200, 0, 0), np.uint8))) == {}             # red screen, no strip
    # damage digits as the real 4:3 strip draws them: three digits run together into one blob are cut in three; a
    # damage digit 1-2 rows taller than its neighbours (round tops, the flash's soft rows) still makes the number
    img = top(strip(damage=462))
    W = O.white(img); dig = [b for b in W if b[0] >= 2270]
    x0, x1 = dig[0][0], dig[-1][1]
    y0, y1 = min(b[2] for b in dig), max(b[3] for b in dig)
    m = np.zeros((O.Y1 - O.Y0 - 6 + 3, O.X1 - O.X0), bool)[:27]
    m[y0 - O.Y0 - 3:y1 - O.Y0 - 3, x0 - O.X0:x1 - O.X0] = True                           # one 3-digit blob
    parts = [b for b in O._split(m, False) if b[0] >= 2270]
    assert len(parts) == 3 and all(10 <= b[1] - b[0] <= 18 for b in parts), parts
    assert O.kind((2300, 2313, 133, 154)) == "S" and O.kind((2000, 2013, 133, 154)) != "S"      # 21 rows: only right of the icon
    assert HUD.OwnStats.kind((2300, 2313, 133, 154)) != "S"                                   # 16:9: unchanged
    # a game's total: refused when the number was on the strip but not read twice after its last read (it may have
    # grown); read to the end: as before
    rd = [(t, {"damage": 300, "_seen": ("damage",)}) for t in range(10, 20)]
    games = [{"tStart": 0.0, "drop": None, "map": "?", "select": {"tFirst": 0.0}}]
    SCAN.timeline(games, [], own=rd)
    assert games[0]["own"]["damage"] == 300, games[0]
    games = [{"tStart": 0.0, "drop": None, "map": "?", "select": {"tFirst": 0.0}}]
    SCAN.timeline(games, [], own=rd + [(20, {"_seen": ("damage",)}), (21, {"_seen": ("damage",)})])
    assert "own" not in games[0], games[0]
    games = [{"tStart": 0.0, "drop": None, "map": "?", "select": {"tFirst": 0.0}}]
    SCAN.timeline(games, [], own=rd + [(20, {"_seen": ("damage",)})])          # once: a doubtful digit, as in 16:9
    assert games[0]["own"]["damage"] == 300, games[0]

    # legend select screen in a whole scan: read on the widened-back roster (view_roster) once the layout is known
    # (forced here), and also while nothing is known yet (a chunk that starts in the lobby); a 16:9 scan of the same
    # screens is unchanged. The real 4:3 recording (15 Dec 2026) showed the roster scaled by the screen's height, not
    # squashed: same rows, x distances x 4/3 from the left edge (widen() below).
    tiles = {n: np.clip(rng.integers(1, 255, (16, 25)).repeat(4, 0).repeat(4, 1), 1, 255).astype(np.uint8) for n in ("alpha", "bravo", "charlie")}
    f = TMP / "legends-43.npz"
    np.savez_compressed(f, **{"legend_" + n: t for n, t in tiles.items()})
    COL = [(240, 160, 40), (40, 180, 190), (140, 200, 50)]

    def screen():
        img = np.full((1440, 2560, 3), 60, np.uint8)
        for k, n in enumerate(tiles):
            y0 = int(round(172 + 106.5 * k))
            img[y0 + 9:y0 + 73, 215:315] = tiles[n][..., None]
            img[y0 + 60:y0 + 80, 300:328] = COL[k]
            img[y0 + 64:y0 + 76, 312:316] = 255
            img[y0 + 30:y0 + 46, 196:204] = COL[k]
            for x in range(330, 520, 6): img[y0 + 10:y0 + 30, x:x + 3] = COL[k] if k == 1 else (255, 255, 255)
        for y in range(170, 254, 8): img[y:y + 4, 72:156] = 230             # rank badges (ranked)
        return img
    old = os.environ.get("PCS_WEAPON_ICONS"); os.environ["PCS_WEAPON_ICONS"] = str(f); layout = SCAN.LAYOUT
    try:
        flat = screen()
        cols = np.clip(np.round(np.arange(2560) * 3 / 4), 0, 2559).astype(int)
        widen = lambda img: np.ascontiguousarray(img[:, cols])
        for lay, img in ((True, widen(flat)), (None, widen(flat)), (None, flat), (False, flat)):
            SCAN.LAYOUT = lay
            events, _, _ = SCAN.scan_frames([(100.0 + k, img) for k in range(10)], quiet=True)
            sel = [e for e in events if e["kind"] == "select"]
            assert len(sel) == 10, (lay, [e["kind"] for e in events])
            assert [s["legend"] for s in sel[0]["data"]["squad"]] == ["alpha", "bravo", "charlie"], (lay, sel[0])
            assert [s["self"] for s in sel[0]["data"]["squad"]] == [False, True, False] and sel[0]["data"]["ranked"], (lay, sel[0])
        SCAN.LAYOUT = False                                     # a 16:9 scan never tries the stretched view
        assert not [e for e in SCAN.scan_frames([(100.0, widen(flat))], quiet=True)[0] if e["kind"] == "select"]
    finally:
        SCAN.LAYOUT = layout
        os.environ.pop("PCS_WEAPON_ICONS", None)
        if old is not None: os.environ["PCS_WEAPON_ICONS"] = old


def test_clean_old_unpacked_copies():
    """At start the app removes the copies of itself left unpacked in %TEMP% (crash, shutdown), and nothing else:
    not the one it runs from, not one being unpacked, not one in use, not another program's folder."""
    import shutil
    import subprocess
    import pcs_core as core
    tmp = TMP / f"temp-{_uniq()}"
    tmp.mkdir()
    src = Path(sys.base_prefix) / "python3.dll"
    if not src.exists():
        src = Path(sys.executable).parent / "python3.dll"

    def bundle(name, markers=True):
        d = tmp / name
        (d / "web").mkdir(parents=True)
        shutil.copy(src, d / "python312.dll")
        (d / "lib.pyd").write_bytes(b"x" * 1000)
        if markers:
            for m in ("pcs_maps.json", "pcs_fonts.json", "web/index.html"):
                (d / m).write_text("{}")
            (d / "build.json").write_text('{"version": "1.10.11"}', encoding="utf-8-sig")
        return d
    old = bundle("_MEI1001")
    current = bundle("_MEI1002")
    other = bundle("_MEI1003", markers=False)                             # another PyInstaller program's folder
    busy = bundle("_MEI1004")
    left = tmp / "_MEI1005.pcs-old"                                       # renamed by an earlier start
    left.mkdir(); (left / "a.txt").write_text("x")
    (tmp / "_MEI1006").write_text("a file, not a folder")
    plain = tmp / "_MEIabc"; plain.mkdir()
    user = tmp / "my folder"; user.mkdir()
    holder = subprocess.Popen([sys.executable, "-c", f"import ctypes,time; ctypes.WinDLL(r'{busy / 'python312.dll'}'); "
                               "print('ok', flush=True); time.sleep(30)"], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "ok"
        gone = core.clean_old_unpacked(str(tmp), str(current))               # just unpacked: too new to judge,
        assert [Path(p).name for p, _ in gone] == ["_MEI1005.pcs-old"], gone  # except what an earlier start renamed
        gone = core.clean_old_unpacked(str(tmp), str(current), now=time.time() + 3600)
        assert [Path(p).name for p, _ in gone] == ["_MEI1001.pcs-old"], gone
        assert not old.exists() and not left.exists() and current.exists() and other.exists()
        assert busy.exists() and (busy / "python312.dll").exists() and (busy / "lib.pyd").exists()   # in use: untouched
        assert (tmp / "_MEI1006").is_file() and plain.exists() and user.exists()
    finally:
        holder.kill(); holder.wait()
    gone = core.clean_old_unpacked(str(tmp), str(current), now=time.time() + 3600)   # no longer in use: removed
    assert [Path(p).name for p, _ in gone] == ["_MEI1004.pcs-old"] and gone[0][1] > 1000, gone


# ------------------------------------------------------------------ short sessions and Apex crashes (stitch.py)
class ActivityUI(FakeUI):
    def __init__(self, answer=False):
        super().__init__(answer)
        self.lines = []

    def activity(self, text):
        self.lines.append(text)


class VideoOBS(FakeOBS):
    """Gives a real short video (when `real`) or a placeholder file per session."""
    def __init__(self, folder, real=False):
        super().__init__(folder)
        self.real, self.secs = real, [3, 4, 2]

    def stop(self):
        self.rec = False
        self.n += 1
        p = Path(self.folder) / f"Apex Legends_2026.11.18-16.{self.n:02d}.mp4"
        if not (self.real and _test_video(p, self.secs[(self.n - 1) % len(self.secs)])):
            p.write_bytes(b"x" * 1000)
        return str(p)


def _crash_recorder(real=False, minutes=5):
    """A recorder with a fake clock, fake Apex and fake crash signals: `sig` = [(time, reason)] seen by the
    crash probe, `durs` / `ends` = fake length and in-game end per file name (None = can't be read)."""
    from pcs_recorder import stitch
    retention.INDEX_FILE.unlink(missing_ok=True)
    stitch.STATE_FILE.unlink(missing_ok=True)
    s = settings.load()
    s.folder = str(TMP / f"crash-{_uniq()}")
    s.enabled, s.min_record_min, s.comms_consent = True, minutes, False
    clock, apex = {"t": 1_800_000_000.0}, {"on": False}
    ui, obs = ActivityUI(False), VideoOBS(s.folder_path, real)
    r = Recorder(s, obs, FakeHub(), ui, fake_scan, is_apex_running=lambda: apex["on"], clock=lambda: clock["t"])
    r._final_file = lambda p, wait_s=0: p
    r.cutter = type("C", (), {"add": lambda self, p, asked=False: None, "clean": lambda self, f=(): None})()
    sig, durs, ends, recycled = [], {}, {}, []
    r.crash_probe = lambda since, until: next((why for t, why in sig if since <= t <= until), "")
    if not real:
        r.duration_probe = lambda p: durs.get(Path(p).name)
    r.end_probe = lambda p, d: ends.get(Path(p).name, False)

    def recycle(path):
        recycled.append(Path(path).name)
        os.remove(path)
    r.recycle = recycle

    def session(mins, crash=None, gap=0.0):
        """Apex runs `mins` minutes, then closes; `crash` = a crash sign at the end; then `gap` minutes pass."""
        apex["on"] = True; r.tick()
        clock["t"] += mins * 60
        if crash:
            sig.append((clock["t"] - 5, crash))
        apex["on"] = False; r.tick()
        clock["t"] += gap * 60
        r.tick()
        return obs.n
    return r, ui, clock, apex, sig, durs, ends, recycled, session


def test_short_recording_not_kept():
    """A session under min_record_min: no scan prompt, nothing sent, and once no restart came in 10 min its files
    go to the Recycle Bin with one Activity line (no pop-up). Longer sessions, min 0 and unreadable files: kept."""
    r, ui, clock, apex, sig, durs, ends, recycled, session = _crash_recorder()
    durs["Apex Legends_2026.11.18-16.01.mp4"] = 170
    session(3)
    (k1,) = r.idx
    assert ui.asked == 0 and r.queue == [] and r.scan_proc is None and r.idx[k1].status == "recorded"
    assert k1 in r.waiting_keys() and not r.rescan(k1)              # waits: not scanned, not cleaned up
    clock["t"] += 9 * 60; r.tick()
    assert k1 in r.idx and recycled == []                           # still within the 10 min
    clock["t"] += 2 * 60; r.tick(); r.tick()
    assert k1 not in r.idx and set(recycled) == {"Apex Legends_2026.11.18-16.01.mp4",
                                                 "Apex Legends_2026.11.18-16.01.events.json"}, recycled
    assert ui.lines == ["Too short: not kept (Apex Legends_2026.11.18-16.01.mp4, 3 min)"], ui.lines
    assert ui.notes == [] and ui.asked == 0 and r.hub.uploads == []
    # a long one: the scan prompt as before
    durs["Apex Legends_2026.11.18-16.02.mp4"] = 20 * 60
    session(20)
    assert ui.asked == 1 and len(r.idx) == 1
    # unreadable file (length unknown): kept
    session(2)
    assert ui.asked == 2 and len(r.idx) == 2
    # 0 = keep every session
    r.s.min_record_min = 0
    durs["Apex Legends_2026.11.18-16.04.mp4"] = 60
    session(1)
    assert ui.asked == 3 and len(r.idx) == 3
    # short, then Apex started again without any crash sign: the short one goes at once, the new one is recorded
    r.s.min_record_min = 5
    durs["Apex Legends_2026.11.18-16.05.mp4"] = 120
    session(2, gap=1)
    apex["on"] = True; r.tick()
    assert "Apex Legends_2026.11.18-16.05.mp4" in recycled and r.current is not None
    assert ui.lines[-1] == "Too short: not kept (Apex Legends_2026.11.18-16.05.mp4, 2 min)"
    assert sum(x.startswith("Too short") for x in ui.lines) == 2
    assert r.s.min_record_min == settings.Settings().min_record_min == 5
    assert settings.Settings(min_record_min=99).clamp().min_record_min == 30


def test_in_progress_imported_and_older_never_touched():
    """The recording in progress, files added by hand and recordings from before this change are never dropped."""
    r, ui, clock, apex, sig, durs, ends, recycled, session = _crash_recorder()
    folder = r.s.folder_path
    by_hand = folder / "my clip.mp4"; by_hand.write_bytes(b"x")
    durs["my clip.mp4"] = 30
    old = folder / "Apex Legends_2026.11.01-10.00.mp4"; old.write_bytes(b"x")
    durs[old.name] = 60
    r.idx["rec-1"] = retention.Entry(path=str(old), started=clock["t"] - 3600, status="recorded")
    retention.save_index(r.idx)
    apex["on"] = True; r.tick()
    cur = r.current
    for _ in range(4):
        clock["t"] += 5 * 60; r.tick()                     # 20 min of play
    assert r.idx[cur].status == "recording" and recycled == []
    durs["Apex Legends_2026.11.18-16.01.mp4"] = 120
    apex["on"] = False; r.tick()                           # Apex closes after the in-progress one: kept (long run)
    clock["t"] += 11 * 60; r.tick()
    assert by_hand.exists() and old.exists() and "rec-1" in r.idx and recycled == []


def test_short_kept_and_joined_after_crash():
    """Apex crashed (crash sign at the end) and was started again within 10 min: the short first piece is kept, the
    next recording continues it, and once that session ends both are joined (stream copy) into one recording with
    the first one's name, checked, scanned; the originals go to the Recycle Bin only after the check."""
    from pcs_recorder import stitch
    import json
    r, ui, clock, apex, sig, durs, ends, recycled, session = _crash_recorder(real=True, minutes=1)
    if not _test_video(TMP / "probe.mp4", 1):
        print("  (no ffmpeg: join test skipped)")
        return
    first = r.s.folder_path / "Apex Legends_2026.11.18-16.01.mp4"
    r.events = []
    session(2, crash="EA Javelin Anticheat: The game r5apex_dx12.exe exited unexpectedly", gap=3)
    (k1,) = r.idx
    assert ui.asked == 0 and k1 in r.js["holds"] and r.idx[k1].note == "Waiting: Apex may restart"
    Path(first).with_suffix(".events.json").write_text(json.dumps({"tracks": ["game"], "events": [
        {"t": 1.5, "kind": "mark"}]}), encoding="utf-8")
    apex["on"] = True; r.tick()                             # restarted 3 min later: the next one continues it
    assert ui.lines == ["Apex restarted after a crash: this recording will be joined with the one before."], ui.lines
    k2 = r.current
    r.events = [{"t": 0.5, "kind": "mark"}]
    clock["t"] += 20 * 60
    apex["on"] = False; r.tick()
    assert ui.asked == 0 and r.js["joins"] == [[k1, k2]], r.js
    for _ in range(200):                                    # ffmpeg runs in the background
        if not r.js["joins"]:
            break
        time.sleep(0.1); r.tick()
    assert not r.js["joins"] and list(r.idx) == [k1], (r.js, r.idx)
    e = r.idx[k1]
    assert Path(e.path) == first and first.exists(), e.path   # the first recording's name, now the whole session
    assert abs(stitch.media_duration(e.path) - 7) < 0.5
    assert {"Apex Legends_2026.11.18-16.01.mp4", "Apex Legends_2026.11.18-16.02.mp4"} <= set(recycled), recycled
    assert not (r.s.folder_path / stitch.JOIN_DIR).exists()
    ev = json.loads(first.with_suffix(".events.json").read_text(encoding="utf-8"))
    ts = [x["t"] for x in ev["events"]]                     # second part's mark moved by the first part's length
    assert len(ts) == 2 and ts[0] == 1.5 and abs(ts[1] - 3.5) < 0.1, ev
    assert ev["joined"][0]["offset"] == 0 and abs(ev["joined"][1]["offset"] - 3.0) < 0.1, ev
    assert ui.asked == 1 and e.note == "Joined after Apex crash (2 parts)"
    assert ui.lines[-1].startswith("Joined after Apex crash: Apex Legends_2026.11.18-16.01.mp4 (2 recordings")
    assert ui.notes == []


def test_join_waits_for_apex_and_failed_join_keeps_both():
    """A join is stopped when Apex starts (its unfinished file removed, started again later); a joined file that
    fails the check (length, playable) is removed and both recordings are kept as they are, even a short one."""
    from pcs_recorder import stitch
    r, ui, clock, apex, sig, durs, ends, recycled, session = _crash_recorder(real=True, minutes=1)
    if not _test_video(TMP / "probe.mp4", 1):
        print("  (no ffmpeg: join test skipped)")
        return
    session(2, crash="Apex crash window (crashmsg.exe)", gap=1)
    apex["on"] = True; r.tick()
    clock["t"] += 10 * 60
    apex["on"] = False; r.tick()                              # the session ends: the join starts in the same tick
    job = r.join_job
    assert job is not None
    r._join_tick(True)                                        # Apex starts: stopped, nothing left behind
    assert r.join_job is None and not job["out"].exists() and len(r.js["joins"]) == 1
    real_check = stitch.check_joined
    stitch.check_joined = lambda out, expected: (False, "the joined file can't be played")
    try:
        for _ in range(200):
            if not r.js["joins"]:
                break
            time.sleep(0.1); r.tick()
    finally:
        stitch.check_joined = real_check
    assert len(r.idx) == 2 and recycled == [] and all(Path(e.path).exists() for e in r.idx.values())
    assert ui.lines[-1] == ("Not joined after Apex crash (the joined file can't be played): the recordings are kept "
                            "as they are."), ui.lines
    assert ui.asked == 2 and not (r.s.folder_path / stitch.JOIN_DIR).exists()


def test_unsure_crash_keeps_recordings():
    """When it can't be told: a crash sign but no restart = kept; the end of a short recording can't be read and
    Apex restarts = both kept as they are; ended in game, no restart, short = not kept."""
    r, ui, clock, apex, sig, durs, ends, recycled, session = _crash_recorder()
    durs["Apex Legends_2026.11.18-16.01.mp4"] = 150
    session(3, crash="Application Error: Faulting application name: r5apex_dx12.exe", gap=11)
    assert len(r.idx) == 1 and recycled == [] and ui.asked == 1          # crashed, never restarted: kept, scanned
    durs["Apex Legends_2026.11.18-16.02.mp4"] = 150
    ends["Apex Legends_2026.11.18-16.02.mp4"] = None                     # its end can't be read
    session(3, gap=2)
    k2 = [k for k in r.idx if r.idx[k].path.endswith("16.02.mp4")][0]
    assert k2 in r.js["holds"]
    apex["on"] = True; r.tick()                                          # restart, no crash sign: unsure
    assert k2 in r.idx and r.idx[k2].status == "waiting" and k2 in r.queue and recycled == []
    k3 = r.current
    durs["Apex Legends_2026.11.18-16.03.mp4"] = 100
    clock["t"] += 2 * 60
    apex["on"] = False; r.tick()
    assert k3 in r.idx and k3 not in r.js["holds"]                       # the second one is kept too
    durs["Apex Legends_2026.11.18-16.04.mp4"] = 150
    ends["Apex Legends_2026.11.18-16.04.mp4"] = True                     # ended in game, never restarted
    session(3, gap=11)
    assert "Apex Legends_2026.11.18-16.04.mp4" in recycled


def test_apex_crash_events_read():
    """The event log lines about Apex (as wevtutil prints them on this PC) are recognised, others are not."""
    from pcs_recorder import stitch
    text = ("Event[0]\n  Log Name: Application\n  Source: EA Javelin Anticheat\n  Date: 2026-11-18T15:06:43.000\n"
            "  Event ID: 1000\n  Level: Error\n  Description: \nThe game r5apex_dx12.exe exited unexpectedly, exit code: "
            "0x40010004\n\nEvent[1]\n  Log Name: Application\n  Source: Application Error\n  Event ID: 1000\n"
            "  Description: \nFaulting application name: KillerNetworkService.exe, version: 3.1122.104.2\n")
    assert stitch.parse_events(text) == ["EA Javelin Anticheat: The game r5apex_dx12.exe exited unexpectedly, "
                                         "exit code: 0x40010004"], stitch.parse_events(text)
    assert stitch.parse_events("") == []
    assert stitch.media_duration(str(TMP / "nothing.mp4")) is None
    assert stitch.ended_in_game(str(TMP / "nothing.mp4"), None) is None


def test_feed_ranked_kill_lines():
    """Ranked kill lines (20 Nov 2026): the feed's right edge sits ~85 px in from the box (pubs ~55), so a line ending
    there is captured; a line '[badge] killer [weapon] [badge] victim +N RP' reads killer = ours, victim = enemy (the
    victim's badge is no squad-coloured name) with the victim's name shaped as on the same line before the RP showed;
    a line with no weapon icon ('[Bleed Out]', an ability) that ends in '+N RP' with the victim's badge is our kill.
    pcs_fights: one enemy line on one of us captured again lower in the feed counts once whatever its enemy name's
    shape (read over the scenery), two of our knocks on different enemies still count twice."""
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD
    import pcs_ranked as R
    import pcs_fights as F
    from PIL import Image
    rng = np.random.default_rng(5)
    s = (rng.random((10, 18)) > 0.45).repeat(2, 0).repeat(3, 1)[:20, :54]
    gun = np.pad((s * 255).astype(np.uint8), ((2, 2), (3, 3)))
    f = TMP / "weapons_ranked.npz"
    np.savez_compressed(f, alpha_gun=gun)
    GREEN, ORANGE, WHITE = (70, 245, 80), (255, 165, 40), (235, 235, 235)

    def digit(ch, w, h):
        row = next(r for r in R._T["feedDigits"] if r[0] == ch)
        a = np.array([int(c, 16) / 15.0 for c in row[1]], np.float32).reshape(18, 12)
        return np.asarray(Image.fromarray((a * 255).astype(np.uint8)).resize((w, h), Image.BILINEAR)) / 255.0

    def name(img, x, y, n, colour):                                  # stands in for a name: short strokes
        for k in range(n):
            img[y + (0 if k % 2 else 9):y + (11 if k % 2 else 20), x + 7 * k:x + 7 * k + 3] = colour
        return x + 7 * n

    def line(y, rp=None, weapon=True, badge=True, end=2384, killer=ORANGE, victim_n=12, arrow=False):
        """Right-aligned at `end` (Ranked's edge). Left to right: killer, weapon (or '[Bleed Out]'), badge, victim, +N RP."""
        img = np.full((1440, 2560, 3), 30, np.uint8)
        x = end
        if rp is not None:                                            # '+N RP' in green, as pcs_ranked reads it
            x -= 14; img[y:y + 20, x:x + 14] = GREEN; x -= 17; img[y:y + 20, x:x + 14] = GREEN; x -= 10
            for ch in reversed(str(rp)):
                r = next(r for r in R._T["feedDigits"] if r[0] == ch); w = int(round((r[2] + r[3]) / 2)); x -= w
                d = digit(ch, w, 20); reg = img[y:y + 20, x:x + w].astype(np.float32)
                img[y:y + 20, x:x + w] = (reg * (1 - d[..., None]) + np.array(GREEN) * d[..., None]).astype(np.uint8); x -= 2
            x -= 12; img[y + 9:y + 11, x:x + 10] = GREEN; img[y + 5:y + 15, x + 4:x + 6] = GREEN
            x -= 12
        x -= 7 * victim_n; name(img, x, y, victim_n, WHITE)
        if badge:
            T = R.BADGES["diamond"]; v = (T - T.min()) / (T.max() - T.min())
            x -= 34; img[y - 4:y + 24, x:x + 28] = (40 + 200 * v[..., None] * np.array((0.45, 0.7, 1.0))).astype(np.uint8)
        if arrow: x -= 30; img[y + 1:y + 19, x:x + 12] = (230, 40, 30)
        if weapon:
            x -= gun.shape[1] + 20; img[y - 2:y - 2 + gun.shape[0], x:x + gun.shape[1]] = gun[..., None]
        else:                                                         # '[Bleed Out]': white words
            x -= 100; name(img, x, y, 13, WHITE)
        x -= 18 + 7 * 10; name(img, x, y, 10, killer)
        return img

    W = HUD.Weapons(str(f))
    # 1. the Ranked edge: a plain kill line ending 86 px in from the box is captured (before: only with something
    # bright in the last 60 px)
    feed = HUD.Feed(W)
    feed.read(line(300, badge=False), 10.0)
    assert len(feed.lines) == 1 and feed.lines[0].get("event") == "kill", feed.lines
    plain = feed.lines[0]
    assert plain["killer"]["side"] == "squad" and plain["victim"] == {"side": "other"}, plain
    # 2. the same kill once its RP shows: badge + '+7 RP' around the victim's name
    feed = HUD.Feed(W)
    feed.read(line(300, rp=7), 20.0)
    L = feed.lines[0]
    assert L["event"] == "kill" and L["rp"] == 7 and L["marker"] == "rank", L
    assert L["killer"]["side"] == "squad" and L["killer"]["color"] == "orange" and L["victim"] == {"side": "other"}, L
    assert HUD._same_sig(L["victimSig"], plain["victimSig"]), (L["victimSig"], plain["victimSig"])
    # 3. no weapon icon ('[Bleed Out]'), '+5 RP' and the victim's badge: our kill, killer's colour read
    feed = HUD.Feed(W)
    feed.read(line(300, rp=5, weapon=False), 30.0)
    B = feed.lines[0]
    assert B["event"] == "kill" and B["rp"] == 5 and "weapon" not in B, B
    assert B["killer"]["side"] == "squad" and B["killer"]["color"] == "orange" and B["victim"] == {"side": "other"}, B
    # ... but a white line with no RP and no weapon is no kill, and without the icons file nothing changes
    feed = HUD.Feed(W)
    feed.read(line(300, weapon=False, badge=False, killer=WHITE), 40.0)
    assert "event" not in feed.lines[0], feed.lines[0]
    feed = HUD.Feed(HUD.Weapons(str(TMP / "no-such-file.npz")))
    feed.read(line(300, rp=5, weapon=False), 50.0)
    assert set(feed.lines[0]) == {"t", "y", "jpg"}, feed.lines[0]

    # pcs_fights: captures of one line as the feed scrolls
    sq = lambda hue: {"side": "squad", "hue": hue}
    other = {"side": "other"}
    ln = lambda t, ev, k, v, ks=None, vs=None, y=290, **kw: dict({"t": float(t), "event": ev, "weapon": "r301", "killer": k,
                                                                  "victim": v, "killerSig": ks, "victimSig": vs, "y": y}, **kw)
    squad = [(1, 40, True), (2, 77, False), (3, 179, False)]
    a, b, c = "fda1ef95a129c5e12975edef95a16bf5a129", "0000000020c5e000f7f0007fe600f7c00000", "5fc0007fdf1fffdf9fafcfff0fdd1f0fc000"
    # one knock on us, captured at 290, 416 and 457 with three unlike enemy-name shapes (17 Nov 6526 / 6528 / 6532)
    on_us = [ln(100, "knock", other, sq(40), ks=a, y=290), ln(102, "knock", other, sq(40), ks=b, y=416),
             ln(106, "knock", other, sq(40), ks=c, y=457)]
    assert len(F.squad_lines(on_us, 0, 900, squad)) == 1
    # two of our knocks on two enemies with one weapon, the second first captured lower: both count
    v1, v2 = "f0" * 18, "0f" * 18                                  # two names: 144 points apart
    ours = [ln(200, "knock", sq(77), other, vs=v1, y=290), ln(203, "knock", sq(77), other, vs=v2, y=330)]
    assert len(F.squad_lines(ours, 0, 900, squad)) == 2
    # a '+N RP' kill line whose killer name was cut off (no colour) is ours; captured twice it counts once
    rp = [ln(300, "kill", {"side": "squad"}, other, vs=v1, y=290, rp=12, marker="rank", weapon=None),
          ln(302, "kill", {"side": "squad"}, other, vs=v1, y=330, rp=12, marker="rank", weapon=None)]
    assert len(F.squad_lines(rp, 0, 900, squad)) == 1
    # a coloured name in none of our colours and no RP is still not ours
    assert F.squad_lines([ln(400, "kill", sq(220), other, vs=v1)], 0, 900, squad) == []


def test_feed_name_colour_vs_background():
    """Kill-feed names (21 Nov 2026): the feed's plate is see-through, so on a bright orange / yellow / red / blue screen
    the background between white letters passed the colour test and outnumbered them: an enemy read as our squad (about
    1 in 30 new Ranked kill lines). The game draws a name white or in its squad colour, never both: a word with white
    letters gets no side. Squad names, also pale ones on a light plate or on a red screen, stay ours."""
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD

    def seg(bg, ink, n=10):
        """33 rows like kill_parts' slice; n letters (3 px strokes, rows 8..26) from x 4 in `ink` on `bg`."""
        a = np.zeros((33, 80, 3), np.int16) + np.array(bg, np.int16)
        for k in range(n):
            a[8 if k % 2 else 12:27, 4 + 7 * k:7 + 7 * k] = ink
        return a

    def side(a):
        white, red, col, gold = HUD._feed_masks(a)
        r = HUD._gap_runs((white | col).sum(0) >= 2, 9)[0]
        old_squad = int(col[:, r[0]:r[1]].sum()) > 0.6 * int((white | col)[:, r[0]:r[1]].sum())   # the rule before
        return HUD._name(a, white, col, r), old_squad

    WHITE = (240, 240, 240)
    # white enemy names on bright screens: the colour between the letters outnumbers them (read as ours before)
    for bg in ((235, 150, 45), (200, 112, 100), (125, 178, 216), (170, 100, 190)):     # orange, red, blue, purple
        got, old = side(seg(bg, WHITE))
        assert old and got is None, (bg, got)
    # our orange name on a dark olive plate (7 Nov 6427, a teammate with +8 RP a second later): still ours
    got, _ = side(seg((70, 62, 30), (235, 160, 45)))
    assert got and got["side"] == "squad" and got["color"] == "orange", got
    # our green name on a red screen, and a pale green name on a light plate (firing range, 7 Nov): still ours
    for bg, ink in (((200, 40, 35), (150, 215, 60)), ((150, 160, 120), (150, 171, 51))):
        got, _ = side(seg(bg, ink))
        assert got and got["side"] == "squad" and got["color"] == "green", (bg, got)
    # white name on a dark plate: an enemy, as before
    got, _ = side(seg((40, 40, 45), WHITE))
    assert got == {"side": "other"}, got


def test_ranked_rp_and_badges():
    """Ranked: the green '+N RP' at the end of our kill lines (and Team Eliminated / Previous Kill Points lines), the
    victim's rank badge, and the game's RP counter under the rank emblem. Digits are drawn from the table's own shapes."""
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_ranked as R
    from PIL import Image
    assert R.FEED_D and set(R.FEED_D.labs) == set("0123456789") and set(R.BADGES) == {"diamond", "platinum", "gold"}

    def shape(table, ch, w, h):                       # a table shape back to a w x h picture (0..1)
        g = R.FEED_D.M if table is None else table.M
        row = next(r for r in (R._T["feedDigits"] if table is None else table.rows) if r[0] == ch)
        a = np.array([int(c, 16) / 15.0 for c in row[1]], np.float32).reshape(18, 12)
        return np.asarray(Image.fromarray((a * 255).astype(np.uint8)).resize((w, h), Image.BILINEAR)) / 255.0

    def paint(img, y, x, ink, colour):
        h, w = ink.shape; reg = img[y:y + h, x:x + w].astype(np.float32)
        img[y:y + h, x:x + w] = (reg * (1 - ink[..., None]) + np.array(colour, np.float32) * ink[..., None]).astype(np.uint8)

    GREEN = (70, 245, 80)
    def feed_line(img, y, value, x_end=2384, badge=None, killer=None, words=None):
        """One feed line whose text rows start at frame row y; '+N RP' ends at x_end."""
        x = x_end - 14; img[y:y + 20, x:x + 14] = GREEN                        # P
        x -= 17; img[y:y + 20, x:x + 14] = GREEN                               # R (gap 3)
        x -= 10
        for ch in reversed(str(value)):
            r = next(r for r in R._T["feedDigits"] if r[0] == ch); w = int(round((r[2] + r[3]) / 2)); x -= w
            paint(img, y, x, shape(None, ch, w, 20), GREEN); x -= 2
        x -= 12; img[y + 9:y + 11, x:x + 10] = GREEN; img[y + 5:y + 15, x + 4:x + 6] = GREEN      # +
        if words:                                                              # white words left of it
            img[y + 2:y + 18, x - 6 - words:x - 6] = 235; img[y + 2:y + 18, x - 6 - words + 3:x - 6:7] = 40
        if badge:
            T = R.BADGES[badge]; v = (T - T.min()) / (T.max() - T.min())
            tint = {"diamond": (0.45, 0.7, 1.0), "platinum": (0.3, 1.0, 0.85), "gold": (1.0, 0.75, 0.3)}[badge]
            bx = x - 150; by = y - 4
            img[by:by + 28, bx:bx + 28] = (40 + 200 * v[..., None] * np.array(tint)).astype(np.uint8)
            img[y + 2:y + 18, bx + 34:bx + 100] = 235; img[y + 2:y + 18, bx + 37:bx + 100:6] = 40           # victim's name, white
            if killer: img[y + 2:y + 18, bx - 300:bx - 200] = killer; img[y + 2:y + 18, bx - 297:bx - 200:6] = 30
        return img

    def blank(): return np.full((1440, 2560, 3), 35, np.uint8)
    for v in (5, 7, 9, 12, 16, 25, 31, 3, 20):
        img = feed_line(blank(), 330, v)
        assert R.feed_rp(img[320:361, 1820:2470]) == v, (v, R.feed_rp(img[320:361, 1820:2470]))
    assert R.feed_rp(blank()[320:361, 1820:2470]) is None
    img = feed_line(blank(), 330, 7, badge="diamond", killer=(240, 160, 40))
    band = img[320:361, 1820:2470]
    assert R.victim_rank(band) == "diamond", R.victim_rank(band)
    assert R.killer_color(band, R.victim_badge(band)[0]) == "orange"
    assert R.victim_rank(feed_line(blank(), 330, 7, badge="platinum")[320:361, 1820:2470]) == "platinum"
    assert R.victim_rank(feed_line(blank(), 330, 7, badge="gold")[320:361, 1820:2470]) == "gold"
    no_name = feed_line(blank(), 330, 7, badge="diamond"); no_name[332:348, 2084 + 34 - 150:2084 + 100 - 150] = 35
    # (the victim's badge must be followed by a white name; a badge followed by nothing is not the victim's)

    # The tracker: a kill line read on 4 keyframes (moving down one place, its value going +8 -> +10 after a bonus),
    # a Team Eliminated line read twice, a line seen once (never counted), a line whose two reads differ (never counted).
    tr = R.Tracker()
    frames = [
        (100, [(288, 8, "diamond", None), (330, 5, None, 193)]),
        (101, [(330, 8, "diamond", None), (373, 5, None, 193)]),
        (102, [(330, 10, "diamond", None), (373, 5, None, 193), (288, 6, None, 383)]),
        (103, [(373, 10, "diamond", None)]),
        (110, [(288, 9, None, 383)]),
    ]
    for t, lines in frames:
        img = blank()
        for y, v, b, words in lines: feed_line(img, y, v, badge=b, killer=(60, 200, 210) if b else None, words=words)
        tr.read(img, t)
    out = tr.finish()
    assert [(e["t"], e["rp"], e["kind"]) for e in out] == [(100, 10, "kill"), (100, 5, "team")], out
    assert out[0]["victimRank"] == "diamond" and out[0]["color"] == "teal" and out[0]["reads"] == 2
    assert 150 <= out[0]["hue"] < 195, out[0]
    f = R.game_feed(out, 0, 200)
    assert f == {"kills": [{"t": 100, "rp": 10, "victimRank": "diamond", "color": "teal", "hue": out[0]["hue"]}], "killRp": 10, "lines": 2, "unknownLines": 0}, f
    assert R.game_feed(out, 200, 300) is None

    # RP counter: red '-48 RP' at the start, white '+237 RP' later; the box's side lines are not digits.
    def panel(value):
        img = blank(); red = value < 0; col = (225, 60, 70) if red else (240, 240, 240)
        img[135:172, 2402:2405] = col; img[135:172, 2520:2523] = col                       # the box's sides
        x = 2420; t = R.PANEL_D["red" if red else "white"]
        if red: img[154:157, x:x + 9] = col
        else: img[149:160, x + 4:x + 6] = col; img[153:156, x:x + 10] = col
        x += 13
        for ch in str(abs(value)):
            wr = next(r for r in R._T["panelWidths"] if r[0] == ch); w = int(round((wr[1] + wr[2]) / 2))
            paint(img, 146, x, shape(t, ch, w, 18), col); x += w + 2
        x += 7; img[146:164, x:x + 12] = col; x += 15; img[146:164, x:x + 12] = col
        return img
    for v in (-48, -35, -2, 8, 52, 237, 94, 110, -17):
        assert R.panel_rp(panel(v)) == v, (v, R.panel_rp(panel(v)))
    assert R.panel_rp(blank()) is None

    # Per game: two reads in a row; a change needs a green feed line from 20 s before to 5 s after it; never lower.
    reads = [(10, -48), (12, -48), (14, -46), (16, -46), (20, -48), (60, -41), (62, -41), (64, -48), (66, -48), (90, 3), (92, 3), (94, 30)]
    g = R.game_rp(reads, 0, 100, seen=[50, 51, 85])
    assert g == {"start": -48, "last": 3, "lastAt": 92, "reads": 12}, g
    assert R.game_rp(reads, 0, 100, seen=[])["last"] == -48             # no green line at all: nothing earned
    assert R.game_rp([(5, 12)], 0, 100) is None
    assert R.last_twice([5, 5, None, 7, 7, 8]) == (7, 2) and R.last_twice([5, None, 5]) == (None, 0)


# ------------------------------------------------------------------ scan on the team server (serverscan.py)

def _ss_video(folder: Path, secs: int = 6) -> Path:
    """A small mp4 with a keyframe every second (30 fps) and one audio track, like a recording."""
    import subprocess
    v = folder / "Apex Legends_2026.11.15-17.09.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc=s=320x180:r=30:d={secs}",
                    "-f", "lavfi", "-i", f"sine=440:d={secs}", "-map", "0:v", "-map", "1:a", "-c:v", "mpeg4",
                    "-g", "30", "-bf", "0", "-q:v", "4", "-c:a", "aac", "-shortest", str(v)], check=True)
    return v


def test_server_scan_light_copy_and_clips_give_the_same_frames():
    """The light copy holds only keyframes (same times); a clip cut for a window gives the scanner's 60 fps reader
    exactly the frames the whole recording gives."""
    import shutil
    import subprocess
    if shutil.which("ffmpeg") is None:
        print("  (no ffmpeg: skipped)")
        return
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import numpy as np
    import pcs_hud
    from pcs_recorder import serverscan
    folder = TMP / f"ss-{_uniq()}"
    folder.mkdir()
    v = _ss_video(folder)
    light = folder / "light" / v.name
    light.parent.mkdir()
    subprocess.run(serverscan.light_cmd(str(v), light), check=True)
    pk = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                  "packet=pts_time,flags", "-of", "csv=p=0", str(light)]).decode().split()
    assert [p.split(",")[1].startswith("K") for p in pk] == [True] * len(pk) and len(pk) == 6, pk
    assert [round(float(p.split(",")[0]), 2) for p in pk] == [0.0, 1.0, 2.0, 3.0, 4.0, 5.0]
    aud = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                                   "-of", "csv=p=0", str(light)]).decode().split()
    assert len(aud) == 1
    clips = folder / "clips"
    clips.mkdir()
    subprocess.run(serverscan.clip_cmd(str(v), 2.0, 3.05, clips / "clip000.mp4"), check=True)
    whole = [(round(t, 3), f.copy()) for t, f in pcs_hud._corner(str(v), 2.0, 3.05)]
    old = pcs_hud.CLIPS, list(pcs_hud.NEEDS), pcs_hud._clip_list
    try:
        pcs_hud.CLIPS, pcs_hud._clip_list = str(clips), None
        pcs_hud.NEEDS[:] = []
        fromclip = [(round(t, 3), f.copy()) for t, f in pcs_hud._corner(str(light), 2.0, 3.05)]
        assert pcs_hud.NEEDS == []
        missing = list(pcs_hud._corner(str(light), 4.0, 4.5))          # no clip for this window: asked for
        assert missing == [] and pcs_hud.NEEDS == [[4.0, 4.5]]
    finally:
        pcs_hud.CLIPS, pcs_hud._clip_list = old[0], old[2]
        pcs_hud.NEEDS[:] = old[1]
    assert len(whole) == len(fromclip) > 20, (len(whole), len(fromclip))
    assert all(a[0] == b[0] and np.array_equal(a[1], b[1]) for a, b in zip(whole, fromclip))


class _FakeHubForScan:
    """The hub's scan-job routes as the app sees them (job: queued -> needs_clips -> done)."""

    def __init__(self, files):
        self.files, self.calls, self.status, self.sent = files, [], "queued", None

    def send_in_parts(self, url, kind, f, fields=None, stop=None, tries=3):
        self.calls.append(("upload", kind, Path(f).name, dict(fields or {})))
        return {"job": {"id": "sj-0000000000000001", "status": "queued"}}

    def request(self, url, method, path, **kw):
        self.calls.append((method, path))

        class R:
            def __init__(s, code, data=None, content=b""):
                s.status_code, s._d, s.content = code, data, content

            def json(s):
                return s._d
        if method == "GET" and "/files/" in path:
            return R(200, content=self.files[path.rsplit("/", 1)[-1]])
        if method == "GET":
            st = self.status
            if st == "queued":
                self.status = "needs_clips"
                return R(200, {"status": "queued"})
            if st == "needs_clips":
                return R(200, {"status": "needs_clips", "needs": [[100.0, 101.05], [200.0, 202.6]]})
            return R(200, {"status": "done", "passes": 2, "seconds": 90, "files": list(self.files)})
        if method == "POST" and path.endswith("/clips"):
            self.sent = [f[1][0] for f in kw["files"]]
            self.status = "done"
            return R(200, {"status": "queued"})
        if method == "DELETE":
            return R(200, {"status": "cancelled"})
        return R(404, {})


def _ss_patch(serverscan, **kw):
    """Swap module functions for fakes; returns a function that puts them back."""
    targets = {"request": serverscan.hub, "send_in_parts": serverscan.hub}
    old = {}
    for k, v in kw.items():
        mod = targets.get(k, serverscan)
        old[k] = (mod, getattr(mod, k))
        setattr(mod, k, v)

    def undo():
        for k, (mod, v) in old.items():
            setattr(mod, k, v)
    return undo


def _SS_RANKED(video):
    """The mode probe's answer for a recording of ranked games only (sent to the server)."""
    return {"send": True, "why": "only scrim and ranked games", "stretches": [{"t0": 100.0, "verdict": "ok",
            "signs": ["ranked", "game"]}], "firingRange": False, "frames": 20, "seconds": 0.1}


def _ss_run(runs):
    def run(cmd, timeout=900):
        runs.append(cmd)
        Path(cmd[-1]).write_bytes(b"v" * 100)
    return run


def test_server_scan_round_trip_with_clips():
    import json
    from pcs_recorder import serverscan
    folder = TMP / f"ssr-{_uniq()}"
    folder.mkdir()
    v = folder / "Apex Legends_2026.11.15-17.09.mp4"
    v.write_bytes(b"x" * 1000)
    out = folder / "out"
    files = {v.stem + ".scan.json": b'{"games": [1]}', v.stem + ".feed.json": b'{"lines": []}'}
    fake = _FakeHubForScan(files)
    runs = []
    undo = _ss_patch(serverscan, request=fake.request, send_in_parts=fake.send_in_parts, _run=_ss_run(runs),
                     media_duration=lambda p: 3213.683, chunks_for=lambda t: 8, scanner_version=lambda: "9.9.9",
                     probe_modes=_SS_RANKED)
    try:
        got = serverscan.ServerScan(str(v), str(out), "http://hub", say=lambda m: None, sleep=lambda s: None).run()
    finally:
        undo()
    assert sorted(p.name for p in got) == sorted(files)
    assert (out / (v.stem + ".scan.json")).read_bytes() == files[v.stem + ".scan.json"]
    up = [c for c in fake.calls if c[0] == "upload"][0]
    assert up[1] == "scan-source" and up[2] == v.name and up[3]["duration"] == 3213.683 and up[3]["chunks"] == 8
    assert up[3]["scanner"] == "9.9.9"
    assert "noise=drop=not(key)" in runs[0] and "-copyts" in runs[0]           # light copy: keyframes, own times
    assert len(runs) == 3 and fake.sent == ["clip000.mp4", "clip001.mp4"]      # one clip per window asked for
    assert runs[1][runs[1].index("-ss") + 1] == "99.950" and runs[1].index("-t") < runs[1].index("-i")
    assert not (out / "server").exists() and not (out / serverscan.STATE).exists()   # light copy and state gone
    assert json.loads((out / (v.stem + ".scan.json")).read_text()) == {"games": [1]}


def test_server_scan_falls_back_to_this_pc():
    """Off, no hub, worker off on the hub, an old hub or a bug: None, and the app scans here."""
    import json
    from pcs_recorder import hub, serverscan, settings as st
    folder = TMP / f"ssf-{_uniq()}"
    folder.mkdir()
    v = folder / "rec.mp4"
    v.write_bytes(b"x")
    keep = st.SETTINGS_FILE.read_text(encoding="utf-8") if st.SETTINGS_FILE.exists() else None

    def off(*a, **k):
        raise hub.HubError("the team hub answered 409: off", "http", 409, code="server_scan_off")
    undo = _ss_patch(serverscan, send_in_parts=off, _run=_ss_run([]), media_duration=lambda p: 60.0,
                     chunks_for=lambda t: 1, scanner_version=lambda: "9.9.9", probe_modes=_SS_RANKED)
    try:
        st.SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        st.SETTINGS_FILE.write_text(json.dumps({"hub_url": "http://hub", "server_scan": False}), encoding="utf-8")
        assert serverscan.wanted() == (False, "http://hub")
        assert serverscan.scan(str(v), str(folder / "o1"), say=lambda m: None) is None
        st.SETTINGS_FILE.write_text(json.dumps({"hub_url": "", "server_scan": True}), encoding="utf-8")
        assert serverscan.wanted()[0] is False
        st.SETTINGS_FILE.write_text(json.dumps({"hub_url": "http://hub", "server_scan": True}), encoding="utf-8")
        assert serverscan.wanted() == (True, "http://hub")
        said = []
        assert serverscan.scan(str(v), str(folder / "o2"), say=said.append) is None
        assert "Scanning on this PC" in said[-1] and not (folder / "o2" / "server").exists(), said
        serverscan.hub.send_in_parts = lambda *a, **k: None                    # hub without /api/uploads
        assert serverscan.scan(str(v), str(folder / "o3"), say=said.append) is None
        assert "older hub" in said[-1]

        def boom(*a, **k):
            raise RuntimeError("bug")
        serverscan.hub.send_in_parts = boom                                     # never lose a scan to a bug
        assert serverscan.scan(str(v), str(folder / "o4"), say=said.append) is None
    finally:
        undo()
        if keep is None:
            st.SETTINGS_FILE.unlink(missing_ok=True)
        else:
            st.SETTINGS_FILE.write_text(keep, encoding="utf-8")


def test_server_scan_picks_up_its_job_after_a_stop():
    """Stopped while Apex ran: the next try asks the hub for the same job instead of sending the recording again."""
    import json
    from pcs_recorder import serverscan
    folder = TMP / f"ssp-{_uniq()}"
    folder.mkdir()
    v = folder / "rec.mp4"
    v.write_bytes(b"x")
    out = folder / "out"
    out.mkdir()
    (out / serverscan.STATE).write_text(json.dumps({"job": "sj-0000000000000001"}), encoding="utf-8")
    fake = _FakeHubForScan({"rec.scan.json": b"{}"})
    fake.status = "done"
    undo = _ss_patch(serverscan, request=fake.request, send_in_parts=fake.send_in_parts, _run=_ss_run([]))
    try:
        got = serverscan.ServerScan(str(v), str(out), "http://hub", say=lambda m: None, sleep=lambda s: None).run()
    finally:
        undo()
    assert [p.name for p in got] == ["rec.scan.json"]
    assert not [c for c in fake.calls if c[0] == "upload"]


def test_server_scan_only_scrim_and_ranked():
    """Coach, 5 Dec 2026 (question 100): "scan on the pc first for the gamemode, isolate the scrim and ranked games,
    disregard everything else for the server". This PC reads the modes first (pcs_scan.mode_probe); anything but
    scrim / ranked games only (pubs, Wildcard, another playlist, a game it can't name, no game, a probe that fails)
    is scanned here and nothing is made or sent. The answer is kept for the same file. Coach, 6 Dec 2026 (decision
    120): Firing Range time is allowed (his ranked sessions start with a warm-up there): it counts neither way."""
    import json
    from pcs_recorder import serverscan
    SCAN = _scanner()
    import pcs_hud as HUD
    pubs, wild, other = "0x3917D11A174C728A", "0x89ACA90DA52C6EF4", "0xCBE63EB0CA36D9A4"
    names = {k: m for k, m, *_ in HUD.ModeEmblem.T}
    assert names[pubs] == "pubs" and names[wild] == "wildcard" and names[other] is None    # the emblem table's names

    def R(**kw):
        r = {"start": [], "select": [], "banner": [], "drop": [], "ring": [], "rank": [], "emblem": [], "range": [], "frames": 1}
        r.update(kw)
        return r

    def game(t0, n=60):                       # ring clock reads every 3 s from t0 + 200
        return [t0 + 200 + 3 * i for i in range(n)]
    ranked1 = dict(start=[1000.0, 1003.0, 1050.0], banner=[(1000.0, "ranked")], select=[1050.0])
    v = SCAN.probe_verdict(R(ring=game(1000), **ranked1))
    assert v["send"] and [s["verdict"] for s in v["stretches"]] == ["none", "ok"], v
    # ranked by the RP panel alone (>= 20 % of the HUD reads)
    rank = [(t, i % 4 == 0) for i, t in enumerate(game(1000))]
    assert SCAN.probe_verdict(R(start=[1000.0], ring=game(1000), rank=rank))["send"]
    assert not SCAN.probe_verdict(R(start=[1000.0], ring=game(1000), rank=[(t, False) for t in game(1000)]))["send"]
    # scrim: the drop screen; an emblem we can't name next to it is ignored (as the scan's mode_seen)
    em = [(1100.0 + 3 * i, other, None) for i in range(20)]
    v = SCAN.probe_verdict(R(start=[1000.0], drop=[1000.0], ring=game(1000), emblem=em))
    assert v["send"] and v["stretches"][1]["signs"] == ["drop", "other playlist", "game"], v
    # ... but alone it is another playlist: not sent
    v = SCAN.probe_verdict(R(start=[1000.0], ring=game(1000), emblem=em))
    assert not v["send"] and v["stretches"][1]["verdict"] == "other" and "another playlist" in v["why"], v
    # a ranked game, then a Wildcard game (emblem from 150 s before its loading screen): not sent
    wc = [(5000.0 - 120 + 3 * i, wild, "wildcard") for i in range(100)]
    v = SCAN.probe_verdict(R(start=[1000.0, 5000.0], ring=game(1000) + game(5000), emblem=wc, **{k: v for k, v in ranked1.items() if k != "start"}))
    assert not v["send"] and [s["verdict"] for s in v["stretches"]] == ["none", "ok", "other"], v
    # pubs by the banner word; a single stray emblem read is not enough to block
    assert not SCAN.probe_verdict(R(start=[1000.0], banner=[(1000.0, "pubs")], ring=game(1000)))["send"]
    one = [(1500.0, pubs, "pubs"), (1503.0, pubs, "pubs")]
    assert SCAN.probe_verdict(R(ring=game(1000), emblem=one, **ranked1))["send"]
    # a pubs emblem in a ranked stretch: a conflict, never sent
    assert not SCAN.probe_verdict(R(ring=game(1000), emblem=[(1500.0 + 3 * i, pubs, "pubs") for i in range(5)], **ranked1))["send"]
    # a game nothing names (unknown): not sent; lobby time without a game: no matter
    v = SCAN.probe_verdict(R(start=[1000.0, 5000.0], ring=game(1000) + game(5000), banner=[(1000.0, "ranked")]))
    assert not v["send"] and "could not be read" in v["why"] and v["stretches"][2]["verdict"] == "unknown", v
    assert SCAN.probe_verdict(R(ring=game(1000) + [10.0, 13.0], **ranked1))["send"]          # 2 clock reads: no game
    # Firing Range time (decision 120, 6 Dec 2026): allowed next to scrim / ranked games, and nothing read inside it
    # counts (a ring clock or an unnamed emblem read there would otherwise make an 'unknown' / 'other' stretch)
    fr = [float(t) for t in range(80, 870, 3)]
    v = SCAN.probe_verdict(R(ring=game(1000), range=fr, **ranked1))
    assert v["send"] and v["firingRange"] and v["why"] == "only scrim and ranked games", v
    stray = dict(ring=[100.0 + 3 * i for i in range(40)] + game(1000), emblem=[(300.0 + 3 * i, other, None) for i in range(10)])
    v = SCAN.probe_verdict(R(range=fr, **stray, **ranked1))
    assert v["send"] and [s["verdict"] for s in v["stretches"]] == ["none", "ok"], v
    v = SCAN.probe_verdict(R(**stray, **ranked1))                                  # the same reads outside a Firing Range
    assert not v["send"], v
    # ...but it never makes a send on its own: Firing Range only, or Firing Range + pubs / an unknown game, stay here
    v = SCAN.probe_verdict(R(range=fr))
    assert not v["send"] and v["why"] == "no scrim or ranked game found", v
    v = SCAN.probe_verdict(R(start=[1000.0], banner=[(1000.0, "pubs")], ring=game(1000), range=fr))
    assert not v["send"] and "pubs" in v["why"], v
    v = SCAN.probe_verdict(R(start=[1000.0, 5000.0], ring=game(1000) + game(5000), banner=[(1000.0, "ranked")], range=fr))
    assert not v["send"] and "could not be read" in v["why"], v
    # nothing at all: not sent
    v = SCAN.probe_verdict(R())
    assert not v["send"] and v["why"] == "no scrim or ranked game found"
    v = SCAN.probe_verdict(R(start=[50.0], banner=[(50.0, "ranked")]))      # a ranked loading screen, no game played
    assert not v["send"] and v["why"] == "no scrim or ranked game found" and v["stretches"][1]["verdict"] == "ok", v
    # the probe reads only one keyframe every 3 s: ffmpeg's select filter, the normal scan unchanged
    assert PROBE_FILTER_OK(SCAN)

    # the app: not sent = nothing made, nothing sent, scanned here; the answer kept for the same file
    folder = TMP / f"ssm-{_uniq()}"
    folder.mkdir()
    rec = folder / "rec.mp4"
    rec.write_bytes(b"x" * 100)
    fake = _FakeHubForScan({"rec.scan.json": b"{}"})
    fake.status = "done"
    runs, probes, said = [], [], []

    def pubs_only(video):
        probes.append(video)
        return {"send": False, "why": "a game that is not scrim or ranked (pubs, Wildcard or another playlist)",
                "stretches": [{"t0": 50.0, "verdict": "other", "signs": ["pubs", "game"]}], "seconds": 1.0}
    undo = _ss_patch(serverscan, request=fake.request, send_in_parts=fake.send_in_parts, _run=_ss_run(runs),
                     media_duration=lambda p: 60.0, chunks_for=lambda t: 1, scanner_version=lambda: "9.9.9")
    try:
        out = folder / "o1"
        for _ in range(2):
            try:
                serverscan.ServerScan(str(rec), str(out), "http://hub", say=said.append, sleep=lambda s: None).run(pubs_only)
                raise AssertionError("a pubs recording must not go to the server")
            except serverscan.Fallback as e:
                assert "not sent to the team server" in str(e) and "pubs" in str(e), e
        assert len(probes) == 1 and runs == [] and fake.calls == [], (probes, runs, fake.calls)   # read once, nothing sent
        assert json.loads((out / serverscan.STATE).read_text())["probe"]["send"] is False
        assert any("game modes read on this PC" in m and "other (pubs game)" in m for m in said), said
        rec.write_bytes(b"x" * 200)                                         # another file: read again
        try:
            serverscan.ServerScan(str(rec), str(out), "http://hub", say=said.append, sleep=lambda s: None).run(pubs_only)
        except serverscan.Fallback:
            pass
        assert len(probes) == 2
        # an answer kept by the first version of this rule ("Firing Range time") is read again (decision 120)
        o5 = folder / "o5"; o5.mkdir()
        (o5 / serverscan.STATE).write_text(json.dumps({"probe": {"send": False, "why": "Firing Range time",
                                                                  "size": rec.stat().st_size}}), encoding="utf-8")
        try:
            serverscan.ServerScan(str(rec), str(o5), "http://hub", say=said.append, sleep=lambda s: None).run(pubs_only)
        except serverscan.Fallback as e:
            assert "pubs" in str(e), e
        assert len(probes) == 3

        def broken(video):
            raise RuntimeError("ffmpeg stopped")
        try:
            serverscan.ServerScan(str(rec), str(folder / "o2"), "http://hub", say=said.append, sleep=lambda s: None).run(broken)
            raise AssertionError("a failed probe must not send")
        except serverscan.Fallback as e:
            assert "couldn't read the game modes first" in str(e)
        assert runs == [] and fake.calls == []
        # scrim / ranked only: sent as before
        got = serverscan.ServerScan(str(rec), str(folder / "o3"), "http://hub", say=said.append, sleep=lambda s: None).run(_SS_RANKED)
        assert [p.name for p in got] == ["rec.scan.json"] and [c[0] for c in fake.calls][:1] == ["upload"] and len(runs) == 1
        # serverscan.scan(): the reason said, None = this PC scans it
        from pcs_recorder import settings as st
        keep = st.SETTINGS_FILE.read_text(encoding="utf-8") if st.SETTINGS_FILE.exists() else None
        try:
            st.SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            st.SETTINGS_FILE.write_text(json.dumps({"hub_url": "http://hub", "server_scan": True}), encoding="utf-8")
            said.clear()
            assert serverscan.scan(str(rec), str(folder / "o4"), say=said.append, probe=pubs_only) is None
            assert "only scrim and ranked games are sent" in said[0] and "Scanning on this PC" in said[-1], said
        finally:
            if keep is None:
                st.SETTINGS_FILE.unlink(missing_ok=True)
            else:
                st.SETTINGS_FILE.write_text(keep, encoding="utf-8")
    finally:
        undo()


def PROBE_FILTER_OK(SCAN):
    """keyframes(every=3): the select filter first in the chain, before any format change; every=0: as before."""
    import inspect
    src = inspect.getsource(SCAN.keyframes)
    return "select='isnan(prev_selected_t)+gte(t-prev_selected_t," in src and "if every > 0 else ''" in src


def test_hub_told_of_wildcard_label():
    """Coach, 5 Dec 2026 (answer 101): a recording labelled Wildcard by hand after its scan leaves the hub's pages
    (hub `PUT /api/scans/<id>/label {"label": "wildcard" | null}`). The app finds its own newest scan of that recording,
    tells the hub, keeps the change while the hub can't be reached (1, 2, 4, 8, then 15 min), quietly gives up on an
    older hub (404 / 405), asks again later when the scan isn't on the hub yet, and drops it after 7 days."""
    from pcs_recorder import hub, hublabels as HL
    assert HL.told("ranked", "wildcard") == (True, "wildcard") and HL.told(None, "wildcard") == (True, "wildcard")
    assert HL.told("wildcard", None) == (True, None) and HL.told("wildcard", "scrims") == (True, None)
    assert HL.told("ranked", "pubs") == (False, None) and HL.told("wildcard", "wildcard") == (False, None)
    HL.FILE.unlink(missing_ok=True)

    class R:
        def __init__(self, code, data=None):
            self.status_code, self._d, self.headers = code, data, {}

        def json(self):
            return self._d
    rows = [{"id": 5, "kind": "scan", "recording": "Apex Legends_x", "uploader": "Moe"},
            {"id": 9, "kind": "scan", "recording": "Apex Legends_x", "uploader": "moe "},      # newer scan, same player
            {"id": 12, "kind": "scan", "recording": "Apex Legends_x", "uploader": "Zed"},      # a teammate's
            {"id": 13, "kind": "feed", "recording": "Apex Legends_x", "uploader": "Moe"},
            {"id": 14, "kind": "scan", "recording": "Apex Legends_y", "uploader": "Moe"}]
    calls = []

    def req(put_code=200):
        def request(url, method, path, **kw):
            calls.append((method, path, kw.get("json")))
            return R(200, rows) if method == "GET" else R(put_code, {"scan_id": 9})
        return request
    assert HL.scan_id("http://h", "Moe", "Apex Legends_x", req()) == 9
    assert HL.scan_id("http://h", "Moe", "Apex Legends_z", req()) is None
    calls.clear()
    assert HL.send("http://h", "Moe", "Apex Legends_x", "wildcard", req()) == "done"
    assert calls[-1] == ("PUT", "/api/scans/9/label", {"label": "wildcard"})
    assert HL.send("http://h", "Moe", "Apex Legends_x", None, req())== "done" and calls[-1][2] == {"label": None}
    assert HL.send("http://h", "Moe", "Apex Legends_x", None, req(404)) == "old"
    assert HL.send("http://h", "Moe", "Apex Legends_x", None, req(405)) == "old"
    assert HL.send("http://h", "Moe", "Apex Legends_z", None, req()) == "missing"
    try:
        HL.send("http://h", "Moe", "Apex Legends_x", None, req(500))
        raise AssertionError("a hub error must raise")
    except hub.HubError:
        pass

    # the queue: the latest change wins; due ones sent, the others wait their turn
    HL.queue("C:/r/Apex Legends_x.mp4", "wildcard", now=1000.0)
    HL.queue("C:/r/Apex Legends_y.mp4", "wildcard", now=1001.0)
    HL.queue("C:/r/Apex Legends_x.mp4", None, now=1002.0)
    assert {k: v["label"] for k, v in HL.pending().items()} == {"Apex Legends_x": None, "Apex Legends_y": "wildcard"}
    assert HL.tick("", "Moe", now=1003.0, send_fn=lambda *a: "done") == []                 # no hub: nothing
    out = []

    def down(url, player, rec, label):
        out.append(rec)
        raise hub.HubError("no answer", "network")
    assert HL.tick("http://h", "Moe", now=1003.0, send_fn=down) == [] and out == ["Apex Legends_y"]   # stops at once
    e = HL.pending()["Apex Legends_y"]
    assert e["fails"] == 1 and e["next"] == 1063.0
    sent = []
    ok = lambda url, player, rec, label: sent.append((rec, label)) or "done"
    assert HL.tick("http://h", "Moe", now=1010.0, send_fn=ok) == ["Apex Legends_x"]          # y waits its minute
    assert sent == [("Apex Legends_x", None)]
    assert HL.tick("http://h", "Moe", now=1064.0, send_fn=lambda *a: "missing") == []       # not on the hub yet
    assert HL.pending()["Apex Legends_y"]["next"] == 1064.0 + HL.BACKOFF[-1]
    assert HL.tick("http://h", "Moe", now=1064.0 + 900, send_fn=lambda *a: "old") == ["Apex Legends_y"]   # old hub
    assert HL.pending() == {}
    HL.queue("C:/r/Apex Legends_y.mp4", "wildcard", now=0.0)
    assert HL.tick("http://h", "Moe", now=HL.KEEP_S + 1.0, send_fn=lambda *a: 1 / 0) == ["Apex Legends_y"]   # too old
    refused = lambda *a: (_ for _ in ()).throw(hub.HubError("key refused", "refused", 401))
    HL.queue("C:/r/Apex Legends_y.mp4", "wildcard", now=10.0)
    assert HL.tick("http://h", "Moe", now=20.0, send_fn=refused) == [] and HL.pending()["Apex Legends_y"]["fails"] == 0
    HL.FILE.unlink(missing_ok=True)
    src = (Path(__file__).resolve().parent.parent / "app" / "pcs_recorder" / "core.py").read_text(encoding="utf-8")
    assert "hublabels.tick(self.s.hub_url, self.s.player)" in src.split("def _upload_round")[1].split("def ")[0]


def test_server_scan_decoder_family_follows_this_pc():
    import json
    from pcs_recorder import serverscan
    f = serverscan.APP_DIR / "decoder.json"
    keep = f.read_text() if f.exists() else None
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"av1-2560x1440-gpu": ["CPU", []]}))
        assert serverscan.decoder_family() == "cpu"
        f.write_text(json.dumps({"av1-2560x1440-gpu": ["GPU d3d11va", ["-hwaccel", "d3d11va"]]}))
        assert serverscan.decoder_family() == "gpu"
        f.unlink()
        assert serverscan.decoder_family() == "gpu"
    finally:
        if keep is not None:
            f.write_text(keep)
def _check_settings(**kw):
    kw = {"encoder": "av1_texture_amf", "comms_consent": True, "record_call": True, **kw}
    s = settings.Settings(folder=str(TMP / f"vids-{_uniq()}"), **kw)
    return s.clamp()


class _Usage:
    def __init__(self, free_gb):
        self.free = free_gb * 1e9


def test_rec_check_items():
    """Each item of the recording check: green / red / amber with a short fix line, nothing personal in the summary."""
    from pcs_recorder import precheck as pc
    s = _check_settings()
    # disk: a 4 h session at the chosen bitrate
    need = s.gb_per_hour * pc.SESSION_H
    assert pc.disk_item(s, lambda p: _Usage(need + 50))["state"] == "ok"
    low = pc.disk_item(s, lambda p: _Usage(need / 2))
    assert low["state"] == "bad" and "GB free" in low["text"] and low["fix"]

    def gone(p):
        raise OSError("drive missing")
    assert pc.disk_item(s, gone)["state"] == "bad"
    # other capture apps: Medal red, NVIDIA overlay / AMD Instant Replay / Game Bar amber, our own OBS ignored
    ours = str(pc.obsmod.OBS_EXE)
    assert pc.apps_item([("obs64.exe", ours), ("explorer.exe", "")])["state"] == "ok"
    red = pc.apps_item([("Medal.exe", "C:/x/Medal.exe"), ("MedalEncoder.exe", ""), ("Overwolf.exe", "")])
    assert red["state"] == "bad" and red["text"].startswith("Medal, Overwolf are running") and "Close Medal" in red["fix"]
    amber = pc.apps_item([("NVIDIA Share.exe", "")], amd_replay=True, gamebar_bg=True)
    assert amber["state"] == "warn" and "Alt+Z" in amber["fix"] and "Record what happened" in amber["fix"]
    assert pc.apps_item([("obs64.exe", "C:/Program Files/obs-studio/bin/64bit/obs64.exe")])["state"] == "warn"
    # encoder: the test's result is reused
    assert pc.encoder_item(s, "amd radeon rx 9070 xt")["state"] == "ok"
    assert "AV1 on your AMD card" in pc.encoder_item(s, "amd radeon rx 9070 xt")["text"]
    assert pc.encoder_item(s, "nvidia geforce rtx 3060 ti")["state"] == "bad"          # card changed since the test
    assert pc.encoder_item(s, None, last_failed=True)["state"] == "warn"
    assert pc.encoder_item(s, None, setting_up=True)["state"] == "wait"
    assert pc.encoder_item(_check_settings(encoder=""), None)["state"] == "bad"
    # game sound: only once Apex runs
    assert pc.game_item(s, False)["text"] == "Checked when Apex starts"
    assert pc.game_item(s, True, 0.2)["state"] == "ok" and pc.game_item(s, True, 0.0, done=True)["state"] == "bad"
    assert pc.game_item(_check_settings(game_audio=False), True)["state"] == "off"
    # voice app and mic
    assert pc.voice_item(s, set())["state"] == "bad" and "Discord isn't open" in pc.voice_item(s, set())["text"]
    early = pc.voice_item(s, set(), apex=False)                                         # before Apex: normal, grey
    assert early["state"] == "wait" and "checked when Apex starts" in early["text"]
    assert pc.voice_item(s, {"discord.exe"}, 0.3)["state"] == "ok"
    assert pc.voice_item(s, {"discord.exe"}, 0.0)["state"] == "wait"                   # nobody talks: not red
    assert pc.voice_item(settings.Settings().clamp(), set())["state"] == "off"          # no team consent
    mics = [{"id": "{0.0.1.00000000}.{abc}", "name": "Mic"}]
    assert pc.mic_item(s, mics, True)["state"] == "bad"                                 # Windows privacy blocks it
    s2 = _check_settings(mic_device="{0.0.1.00000000}.{gone}")
    assert pc.mic_item(s2, mics, False)["state"] == "bad" and pc.mic_item(s, [], False)["state"] == "bad"
    assert pc.mic_item(s, mics, False, 0.01)["state"] == "ok" and pc.mic_item(s, mics, False, 0.0)["state"] == "warn"
    # the summary for crash reports: states and app names only
    items = {"obs": pc.obs_item(True, False, "OBS didn't answer on port 4466: refused"), "apps": red,
             "disk": low, "mic": pc.mic_item(s2, mics, False)}
    line = pc.summary(items)
    assert line.startswith("obs:bad(") and "apps:bad(Medal, Overwolf)" in line and "disk:bad" in line, line
    assert "vids-" not in line and "{gone}" not in line and len(line) <= 300


class _FakeAdapter:
    """Stands in for runtime.ObsAdapter: ensure_ready() starts OBS (obs["on"]) when it isn't running."""
    def __init__(self, fail=None, obs=None):
        self.fail, self.calls, self.ready = fail, 0, False
        self.obs = obs if obs is not None else {"on": False}

    def ensure_ready(self):
        self.calls += 1
        self.obs["on"] = True
        if self.fail:
            raise RuntimeError(self.fail)
        self.ready = True


def _check_for(s, rec=None, adapter=None, ui=None, procs=(), peaks=None):
    from pcs_recorder import precheck as pc
    c = pc.RecCheck(s, adapter if adapter is not None else _FakeAdapter(), rec, ui)
    c.threaded = False
    c.procs = lambda: list(procs)
    c.disk = lambda p: _Usage(500)
    c.mics = lambda: [{"id": "{0.0.1.00000000}.{abc}", "name": "Mic"}]
    c.mic_blocked = c.amd_replay = c.gamebar = lambda: False
    c.installed = lambda: True
    c.read_gpu = lambda: "amd radeon rx 9070 xt"
    c.obs_log = c.obs_start_log = lambda: ""         # no OBS log of this PC, no Defender read (PowerShell)
    c.defender = lambda: {"cfa": 0, "blocked": []}
    ad = c.adapter
    obs_ = ad.obs if isinstance(ad, _FakeAdapter) else {"on": False}
    c.obs_state, c.closes = obs_, []
    c.obs_running = lambda: obs_["on"]
    c.close_obs = lambda: (c.closes.append(1), obs_.update(on=False))
    c.listened = []

    def listen(s_, names, seconds, stop=lambda: False, enough=lambda p: False):
        c.listened.append((sorted(set(names.values())), seconds))
        return dict(peaks or {})
    c.listen = listen
    c.confirm_after = 0
    return c


def test_rec_check_full_run():
    """Check again: OBS started and asked (no encoder test, no restart), voice / mic from the level meters."""
    s = _check_settings()
    ad = _FakeAdapter()
    c = _check_for(s, adapter=ad, procs=[("Discord.exe", "")], peaks={"discord": 0.2, "mic": 0.0})
    assert c.start(manual=True)
    pub = c.public()
    st_ = {i["id"]: i["state"] for i in pub["items"]}
    assert ad.calls == 1 and not pub["running"] and pub["at"], pub
    assert c.closes == [1] and not c.obs_state["on"]                       # started by the check: closed again
    assert st_ == {"obs": "ok", "encoder": "ok", "folder": "ok", "game": "wait", "voice": "ok", "mic": "warn",
                   "disk": "ok", "apps": "ok"}, st_
    assert c.listened == [(["discord", "mic"], c.listen_s)]                 # game sound is not listened before Apex
    assert pub["red"] == 0
    # OBS doesn't answer: red with a fix, the meters aren't asked
    c2 = _check_for(s, adapter=_FakeAdapter("OBS didn't answer on port 4466: refused"), procs=[("Discord.exe", "")])
    c2.start(manual=True)
    obs_ = c2.public()["items"][0]
    assert obs_["id"] == "obs" and obs_["state"] == "bad" and "Check again" in obs_["fix"] and c2.listened == []
    assert c2.public()["red"] == 1


def test_rec_check_leaves_obs_as_found():
    """The automatic run (app start, Windows logon) never starts OBS; Check again starts it only to check and closes
    it again when it wasn't running, never while Apex runs or the encoder test runs."""
    s = _check_settings()

    class _R:
        apex, current = False, None
        idx = {}
    rec = _R()
    ad = _FakeAdapter()
    c = _check_for(s, rec=rec, adapter=ad, peaks={"discord": 0.1, "mic": 0.1})
    c.start()                                                                    # automatic, OBS not running
    st_ = {i["id"]: i for i in c.public()["items"]}
    assert ad.calls == 0 and not c.obs_state["on"] and c.closes == [] and c.listened == []
    assert st_["obs"]["state"] == "wait" and st_["obs"]["text"] == "Checked when Apex starts"
    assert st_["voice"]["state"] == "wait" and st_["game"]["state"] == "wait"   # Discord not open yet: grey
    from pcs_recorder import precheck as pc
    c.last_start = pc_item = pc.item("obs", "ok", "Started fine")
    c.start()
    assert c.public()["items"][0] == pc_item and ad.calls == 0                  # the last real start's result
    c.obs_state["on"] = True                                                     # OBS already running: asked, kept
    c.start()
    assert ad.calls == 0 and c.public()["items"][0]["text"] == "Running" and c.closes == [] and c.listened
    c.start(manual=True)
    assert ad.calls == 1 and c.closes == [] and c.obs_state["on"]               # was running: left running
    c.obs_state["on"] = False
    rec.apex = True                                                              # Apex runs (not recording yet)
    c.start(manual=True)
    assert ad.calls == 1 and not c.obs_state["on"] and c.closes == []
    rec.apex = False
    c.setting_up = lambda: True                                                  # encoder test running
    c.start(manual=True)
    assert ad.calls == 1 and c.public()["items"][0]["state"] == "wait"
    c.setting_up = lambda: False
    # Apex starts while Check again listens: OBS stays open for the recording
    c.listen = lambda *a, **k: (setattr(rec, "apex", True), {})[1]
    c.start(manual=True)
    assert ad.calls == 2 and c.obs_state["on"] and c.closes == []


def test_rec_check_at_apex_start():
    """Apex starts: one message when something is red (once per Apex session), Apex's sound confirmed from the
    meters in the first minutes; no sound = red, a message and a crash report carrying the check's summary."""
    crash, s, sent = _crash_setup()
    try:
        retention.INDEX_FILE.unlink(missing_ok=True)
        s.folder = str(TMP / f"vids-{_uniq()}")
        s.comms_consent = s.record_call = True
        apex = {"on": False}
        obs, ui = FakeOBS(s.folder_path), FakeUI(False)
        r = Recorder(s, obs, FakeHub(), ui, fake_scan, is_apex_running=lambda: apex["on"])
        r._final_file = lambda p, wait_s=0: p
        c = _check_for(s, rec=r, ui=ui, procs=[("Medal.exe", ""), ("Discord.exe", "")],
                       peaks={"game": 0.0, "discord": 0.1, "mic": 0.05})
        r.check = c
        r.tick()
        apex["on"] = True; r.tick(); r.tick()
        notes = [n for n in ui.notes if n[0] == "Recording check"]
        assert len(notes) == 2, ui.notes                       # Medal (at start) + no Apex sound (first minutes)
        assert "Medal" in notes[0][1] and "Fix:" in notes[0][1] and notes[0][2] is True
        assert "No Apex sound" in notes[1][1]
        st_ = {i["id"]: i["state"] for i in c.public()["items"]}
        assert st_["game"] == "bad" and st_["voice"] == "ok" and st_["mic"] == "ok" and st_["obs"] == "ok", st_
        assert sent[-1]["kind"] == "record_start" and "No Apex sound" in sent[-1]["error"]
        assert "apps:bad(Medal)" in sent[-1]["context"]["check"] and "game:bad" in sent[-1]["context"]["check"]
        apex["on"] = False; r.tick()
        # next session, sound fine: one message again (Medal still runs), no new report
        n_sent = len(sent)
        c.listen = lambda *a, **k: {"game": 0.3, "discord": 0.1, "mic": 0.05}
        apex["on"] = True; r.tick()
        assert len([n for n in ui.notes if n[0] == "Recording check"]) == 3
        assert {i["id"]: i["state"] for i in c.public()["items"]}["game"] == "ok" and len(sent) == n_sent
        apex["on"] = False; r.tick()
    finally:
        _crash_teardown()


def test_rec_check_in_failed_start_report():
    """Recording doesn't start: the crash report carries the check (what was red), once per Apex session. Nothing on
    the screen during the game (the reason on Home and one Activity line); one message with the cause and its fix once
    Apex has closed. Tried again after 30 s, 1 min, 2 min, then every 5 min, not every tick."""
    crash, s, sent = _crash_setup()
    try:
        retention.INDEX_FILE.unlink(missing_ok=True)
        s.folder = str(TMP / f"vids-{_uniq()}")
        apex, now = {"on": False}, {"t": 1000.0}
        obs, ui = FakeOBS(s.folder_path), FakeUI(False)
        ui.lines = []
        ui.activity = ui.lines.append
        tries = []

        def bad_start():
            tries.append(now["t"])
            raise RuntimeError("OBS didn't answer on port 4466")
        obs.start = bad_start
        r = Recorder(s, obs, FakeHub(), ui, fake_scan, is_apex_running=lambda: apex["on"], clock=lambda: now["t"])
        r.check = _check_for(s, rec=r, ui=ui, procs=[("Outplayed.exe", "")])
        r.check.read_gpu = lambda: "nvidia geforce rtx 3060"               # the encoder (jim_nvenc) fits: green
        apex["on"] = True
        for _ in range(3):
            r.tick(); now["t"] += 3                              # ticks every 3 s: no new try before 30 s
        assert len(tries) == 1, tries
        for _ in range(40):
            r.tick(); now["t"] += 3
        assert [round(t - tries[0]) for t in tries] == [0, 30, 90], tries
        assert len(sent) == 1, sent                              # one crash report per Apex session
        ctx = sent[0]["context"]["check"]
        assert sent[0]["kind"] == "record_start" and "obs:bad(" in ctx and "apps:bad(Outplayed)" in ctx, ctx
        assert ui.notes == [], ui.notes                          # nothing on the screen during the game
        assert ui.lines == ["Recording didn't start: OBS didn't answer on port 4466"], ui.lines
        assert r.status.startswith("Couldn't start recording: OBS didn't answer")
        apex["on"] = False; r.tick()
        assert len(ui.notes) == 1 and ui.notes[0][0] == "Recording didn't start" and ui.notes[0][2] is True, ui.notes
        assert "wasn't recorded" in ui.notes[0][1] and "Fix: Close Outplayed" in ui.notes[0][1], ui.notes
        r.tick()
        assert len(ui.notes) == 1                                # said once
        apex["on"] = True; r.tick()                              # next session: tried at once again
        assert len(tries) == 4                                   # (the same report again waits: crash.REPEAT_S)
    finally:
        _crash_teardown()


# ------------------------------------------------------------------ graphics chips and the recordings folder (20 Nov 2026)

def _fake_obs_log(render=0, cards=(("NVIDIA GeForce RTX 5070", 12523143168), ("AMD Radeon(TM) Graphics", 509353984)),
                  record=""):
    """An OBS log as OBS 33 writes it at start-up (made up here, no player's log), plus the recording lines given."""
    lines = ["10:00:00.000: OBS 33.0.1 (64-bit, windows)", "10:00:00.001: Initializing D3D11...",
             "10:00:00.002: Available Video Adapters: "]
    for i, (name, vram) in enumerate(cards):
        lines += [f"10:00:00.003: \tAdapter {i}: {name}", f"10:00:00.003: \t  Dedicated VRAM: {vram} (x GiB)",
                  "10:00:00.003: \t  Shared VRAM:    16704622592 (15.6 GiB)"]
    lines += [f"10:00:00.004: Loading up D3D11 on adapter {cards[render][0]} ({render})",
              "10:00:01.000: ==== Startup complete ==============================================="]
    return "\n".join(lines) + "\n" + record


def test_encoder_order_follows_the_chip_obs_draws_on():
    """An RTX 5070 next to a Ryzen 7800X3D's Radeon chip (a player's PC, 20 Nov 2026): NVENC first, AMD's encoder
    last, whatever order Windows lists the chips in and also when Windows' list can't be read. "Wrong adapter" and
    fallback encoders are seen in OBS's log."""
    from pcs_recorder import obs as obsmod
    ad = obsmod.log_adapters(_fake_obs_log())
    assert ad["render"] == 0 and [a["vendor"] for a in ad["adapters"]] == ["nvidia", "amd"], ad
    assert [a["integrated"] for a in ad["adapters"]] == [False, True] and ad["adapters"][1]["vram_gb"] < 1
    both = "amd radeon(tm) graphics\nnvidia geforce rtx 5070"
    assert obsmod.gpu_vendor(both) == "nvidia" and obsmod.gpu_vendor("amd radeon(tm) graphics") == "amd"
    for names in (both, "", "amd radeon(tm) graphics"):
        c = obsmod.encoder_candidates(obsmod.gpu_vendor(names) if names else "unknown", names, ad)
        assert c[0] == "obs_nvenc_av1_tex", (names, c)
        assert c.index("obs_nvenc_h264_tex") < c.index("h265_texture_amf") and not any("qsv" in e for e in c), c
    c = obsmod.encoder_candidates("amd", both)                      # no OBS log yet: Windows' names alone
    assert c[0] == "obs_nvenc_av1_tex" and c[-1] == "h264_texture_amf", c
    # other PCs keep their order: a Radeon card with an Intel chip, an Intel chip + NVIDIA laptop, AMD only
    c = obsmod.encoder_candidates("amd", "intel(r) uhd graphics 770\namd radeon rx 9070 xt")
    assert c[0] == "av1_texture_amf" and c[-1].startswith("obs_qsv"), c
    assert obsmod.encoder_candidates("nvidia", "intel(r) iris(r) xe graphics\nnvidia geforce rtx 4060 laptop gpu")[0] == "obs_nvenc_av1_tex"
    assert obsmod.encoder_candidates("amd", "amd radeon rx 6700 xt")[0] == "h265_texture_amf"
    assert obsmod.encoder_candidates("amd", "amd radeon(tm) graphics")[0] == "h265_texture_amf"   # only the chip
    # an Arc card drawing in OBS with a Radeon chip too
    arc = obsmod.log_adapters(_fake_obs_log(cards=(("Intel(R) Arc(TM) A770 Graphics", 16 * 1024 ** 3),
                                                   ("AMD Radeon(TM) Graphics", 536870912))))
    assert obsmod.encoder_candidates("amd", "", arc)[0] == "obs_qsv11_av1"
    # the log lines
    wrong = "10:00:02.044: [texture-amf-h264] amf_avc_create_texencode: Wrong adapter\n" \
            "10:00:02.117: [fallback-amf-h264: 'advanced_video_recording'] settings:\n"
    assert "Wrong adapter" in obsmod.wrong_chip(wrong)
    assert "fallback-amf" in obsmod.wrong_chip("x\n[fallback-amf-hevc: 'advanced_video_recording'] settings:\n")
    assert obsmod.wrong_chip("[obs-nvenc: 'advanced_video_recording'] settings:\n==== Recording Start ====\n") == ""
    fail = "10:00:02.121: [mp4 output: 'adv_file_output'] Unable to open file 'X:/Rec Folder/Apex Legends_x.mp4'\n"
    assert Path(obsmod.unable_to_open(fail)) == Path("X:/Rec Folder")
    assert obsmod.unable_to_open(fail + "10:05:00.000: ==== Recording Start ===============================\n") == ""
    assert obsmod.unable_to_open("==== Recording Start ====\n" + fail)


def test_encoder_test_skips_the_wrong_chip():
    """The encoder test reorders the candidates once OBS has said which chip it draws on (Windows' list empty here,
    as when it can't be read), and an encoder whose test shows "Wrong adapter" / a fallback encoder in OBS's log is
    skipped; it is kept only when no other encoder records."""
    from pcs_recorder import obs as obsmod
    log_text = {"text": ""}
    current, calls = {}, []
    works = {"all": True}

    class Fake:
        def __init__(self, s):
            self.s = s

        def connect(self):
            log_text["text"] = _fake_obs_log()                    # OBS writes its start-up lines

        def prepare(self, w, h, enc):
            pass

        @property
        def c(self):
            class C:
                def start_record(self):
                    calls.append(current["enc"])
                    if "amf" in current["enc"]:
                        log_text["text"] += ("[texture-amf-h264] amf_avc_create_texencode: Wrong adapter\n"
                                             "[fallback-amf-h264: 'advanced_video_recording'] settings:\n")
                    log_text["text"] += "==== Recording Start ===============================================\n"
            return C()

        def recording(self):
            return works["all"] or "amf" in current["enc"]

        def stop(self):
            return None
    fake_log = TMP / "fake-obs.txt"
    saved = (obsmod.OBS, obsmod.close, obsmod.write_config, obsmod.launch, obsmod.gpu_names, obsmod.time.sleep,
             obsmod.obs_adapters, obsmod.newest_log, obsmod.log_size, obsmod.read_log)
    obsmod.OBS = Fake
    obsmod.close = lambda: None
    obsmod.write_config = lambda s, enc, w, h: current.update(enc=enc)
    obsmod.launch = lambda: None
    obsmod.gpu_names = lambda: ""                                  # Windows' list couldn't be read
    obsmod.time.sleep = lambda x: None
    obsmod.obs_adapters = lambda: obsmod.log_adapters(log_text["text"])
    obsmod.newest_log = lambda: fake_log if log_text["text"] else None
    obsmod.log_size = lambda p=None: len(log_text["text"])
    obsmod.read_log = lambda p=None, start=0: log_text["text"][start:]
    try:
        enc = obsmod.pick_encoder(settings.Settings(), 1920, 1080, progress=lambda m: None)
        assert enc == "obs_nvenc_av1_tex" and calls == ["obs_nvenc_av1_tex"], (enc, calls)
        # no NVENC records: AMD's fallback is better than nothing, after every other one was tried
        log_text["text"], calls[:] = "", []
        works["all"] = False
        enc = obsmod.pick_encoder(settings.Settings(), 1920, 1080, progress=lambda m: None)
        assert enc == "h265_texture_amf" and calls[0] == "obs_nvenc_av1_tex", calls
        assert calls.index("h265_texture_amf") > calls.index("jim_nvenc") and "h264_texture_amf" in calls, calls
    finally:
        (obsmod.OBS, obsmod.close, obsmod.write_config, obsmod.launch, obsmod.gpu_names, obsmod.time.sleep,
         obsmod.obs_adapters, obsmod.newest_log, obsmod.log_size, obsmod.read_log) = saved


def test_rec_check_recordings_folder():
    """Recordings folder item: made when missing, a test file written; a folder that can't be made or written, or in
    which OBS couldn't open its file, is red, with Controlled folder access named when Windows Defender has it on
    or blocked our OBS (read only). The encoder item says when the encoder runs on the wrong chip."""
    from pcs_recorder import precheck as pc
    from pcs_recorder import obs as obsmod
    # write test: a missing folder is made (only that one), the test file removed
    f = TMP / f"recf-{_uniq()}" / "My Apex VODs"
    assert pc.write_test(f) == "" and f.is_dir() and list(f.iterdir()) == []
    blocker = TMP / f"afile-{_uniq()}"
    blocker.write_text("x")
    assert pc.write_test(blocker / "sub") == "create"
    # the items
    assert pc.folder_item("")["state"] == "ok"
    it = pc.folder_item("", cfa=1, obs_failed=True, obs_exe="C:/Data/PCS Scanner/obs/bin/64bit/obs64.exe")
    assert it["state"] == "bad" and "Controlled folder access" in it["text"] and "Allow PCS Scanner's OBS" in it["fix"]
    assert "obs64.exe" in it["fix"] and "Settings → Recordings → Folder" in it["fix"]
    assert pc.folder_item("", cfa=0, obs_failed=True)["text"] == "Can't write to the recordings folder"
    assert pc.folder_item("write", cfa_event=True)["fix"].startswith("Allow PCS Scanner and its OBS")
    assert pc.folder_item("create")["text"] == "Can't create the recordings folder"
    assert pc.folder_item("", cfa=1, protected=True)["state"] == "warn"
    assert pc.folder_item("", cfa=1, protected=True, verified=True)["state"] == "ok"
    assert pc.folder_item("", cfa=2, protected=True)["state"] == "ok"               # audit mode blocks nothing
    # every sentence the player reads is in both tables
    tables = {c: json.loads((Path(__file__).resolve().parent.parent / "app" / "web" / "i18n" / f"{c}.json")
                            .read_text(encoding="utf-8")) for c in ("en", "fr")}
    for txt in (it["text"], pc.folder_item("create")["text"], pc.CFA_FIX, pc.FOLDER_FIX, "Recordings folder",
                "Uses the wrong graphics chip", "Uses the wrong graphics chip, not your {card} card",
                "PCS Scanner's OBS", "This Apex session wasn't recorded: {why}. Fix: {fix}"):
        assert txt in tables["en"] and tables["fr"][txt] != txt, txt
    # paths the player sees never carry the Windows user name
    base = os.environ.get("LOCALAPPDATA")
    if base:
        assert pc.display_path(Path(base) / "PCS Scanner" / "obs" / "bin" / "64bit" / "obs64.exe").startswith("%LOCALAPPDATA%\\")
    assert pc.inside("C:/Users/x/Videos/My Apex VODs", ["C:\\Users\\x\\Videos"])
    assert not pc.inside("C:/Users/x/Videos2", ["C:\\Users\\x\\Videos"])
    # Defender: read only, one PowerShell call; a single event comes back flattened
    exe = "C:\\Users\\x\\AppData\\Local\\PCS Scanner\\obs\\bin\\64bit\\obs64.exe"

    class _Run:
        def __init__(self, out):
            self.stdout = out
    one = json.dumps({"cfa": 1, "blocked": ["2026-11-20", "x", "C:\\Users\\x\\Videos\\My Apex VODs\\a.mp4",
                                            "\\Device\\HarddiskVolume3\\Users\\x\\AppData\\Local\\PCS Scanner\\obs\\bin\\64bit\\obs64.exe"]})
    d = pc.defender_state(lambda *a, **k: _Run(one))
    assert d["cfa"] == 1 and len(d["blocked"]) == 1 and pc.cfa_blocked(d["blocked"], [exe])
    assert not pc.cfa_blocked(d["blocked"], ["C:\\Program Files\\other\\obs64.exe"])
    assert pc.defender_state(lambda *a, **k: _Run(""))["cfa"] is None
    assert pc.defender_state(lambda *a, **k: (_ for _ in ()).throw(OSError("no powershell")))["cfa"] is None
    assert "Get-MpPreference" in pc._DEFENDER_PS and "Set-" not in pc._DEFENDER_PS and "Add-" not in pc._DEFENDER_PS
    # the whole check, as on that player's PC: AMD encoder on the Radeon chip, OBS couldn't open its file
    s = _check_settings(encoder="h264_texture_amf")
    c = _check_for(s)
    rec_log = _fake_obs_log(record="[texture-amf-h264] amf_avc_create_texencode: Wrong adapter\n"
                                   "[fallback-amf-h264: 'advanced_video_recording'] settings:\n"
                                   f"[mp4 output: 'adv_file_output'] Unable to open file '{s.folder}/Apex Legends_x.mp4'\n")
    c.obs_log = c.obs_start_log = lambda: rec_log
    c.read_gpu = lambda: "nvidia geforce rtx 5070\namd radeon(tm) graphics"
    c.defender = lambda: {"cfa": 1, "blocked": []}
    c.start()
    st_ = {i["id"]: i for i in c.public()["items"]}
    assert st_["folder"]["state"] == "bad" and "Controlled folder access" in st_["folder"]["text"], st_["folder"]
    assert st_["encoder"]["state"] == "bad" and st_["encoder"]["text"] == "Uses the wrong graphics chip, not your NVIDIA card"
    assert "folder:bad" in c.summary() and "My Apex" not in c.summary()
    # Check again: the app can write, OBS records a test file there: green once OBS could
    ad = _FakeAdapter()
    c2 = _check_for(s, adapter=ad)
    c2.obs_log = c2.obs_start_log = lambda: rec_log
    c2.defender = lambda: {"cfa": 1, "blocked": []}
    ad.test_write = lambda: (setattr(c2, "obs_log", lambda: rec_log + "==== Recording Start ====\n"), True)[1]
    c2.start(manual=True)
    assert {i["id"]: i["state"] for i in c2.public()["items"]}["folder"] == "ok"
    # NVENC on the card: fine
    assert pc.encoder_item(_check_settings(encoder="obs_nvenc_av1_tex"), "nvidia geforce rtx 5070", obs_log=_fake_obs_log())["state"] == "ok"


def test_start_checks_the_folder_first():
    """Before every start the recordings folder is made and written to; when that fails OBS is never asked (its error
    box would show in the game). OBS saying it couldn't open the file = no new try in this Apex session, unless
    another folder is chosen."""
    from pcs_recorder import obs as obsmod
    crash, s, sent = _crash_setup()
    try:
        retention.INDEX_FILE.unlink(missing_ok=True)
        blocker = TMP / f"afile-{_uniq()}"
        blocker.write_text("x")
        s.folder = str(blocker / "My Apex VODs")                  # can't be made
        apex, now = {"on": False}, {"t": 1000.0}
        obs, ui = FakeOBS(TMP), FakeUI(False)
        asked = []
        obs.ensure_ready = lambda: asked.append(1)
        r = Recorder(s, obs, FakeHub(), ui, fake_scan, is_apex_running=lambda: apex["on"], clock=lambda: now["t"])
        r.check = _check_for(s, rec=r, ui=ui, peaks={"game": 0.3})          # Apex sound heard once recording
        apex["on"] = True; r.tick()
        assert asked == [] and not obs.rec and r.status == "Couldn't start recording: Can't create the recordings folder"
        assert {i["id"]: i["state"] for i in r.check.public()["items"]}["folder"] == "bad"
        now["t"] += 31; r.tick()
        assert asked == []                                            # tried again (the app's own test), still no OBS
        # OBS couldn't open the file (Controlled folder access lets the app write, not OBS)
        s.folder = str(TMP / f"vids-{_uniq()}")

        def refused():
            raise obsmod.FolderError("Can't write to the recordings folder")
        obs.start = refused
        now["t"] += 1; r.tick()
        assert len(asked) == 1 and r.start_retry_at == float("inf")
        now["t"] += 3600; r.tick()
        assert len(asked) == 1                                        # not again in this Apex session
        s.folder = str(TMP / f"vids-{_uniq()}")                 # another folder chosen: at once
        obs.start = lambda: setattr(obs, "rec", True)
        r.tick()
        assert len(asked) == 2 and obs.rec and r.status == "Recording Apex"
        assert not [n for n in ui.notes if n[0] != "Recording check"], ascii(ui.notes)
        assert len(sent) == 1, ascii([x.get("error") for x in sent])
    finally:
        _crash_teardown()


def test_capture_draws_the_cursor():
    """Coach, 19 Dec 2026: the mouse cursor was missing from recordings (deathbox looting, inventory, menus). The Apex
    picture source is made with the cursor on for every capture choice, and it is made afresh at every prepare (every
    OBS start), so a player's OBS set up by an older version gets it too."""
    from pcs_recorder import obs as obsmod
    key = {"window_capture": "cursor", "game_capture": "capture_cursor", "monitor_capture": "capture_cursor"}
    for capture, kind in (("window", "window_capture"), ("game", "game_capture"), ("display", "monitor_capture")):
        calls = []

        class C:
            def __getattr__(self, name):
                def f(*a, **k):
                    calls.append((name, a))
                    if name == "get_scene_item_id":
                        return type("x", (), {"scene_item_id": 7})()
                    if name == "get_scene_list":
                        return type("x", (), {"scenes": [{"sceneName": obsmod.SCENE}]})()
                    if name == "get_input_list":        # an OBS set up by an older version: our source is there
                        gone = any(n == "remove_input" for n, _ in calls)
                        return type("x", (), {"inputs": [] if gone else [{"inputName": obsmod.SOURCE}]})()
                    if name == "get_special_inputs":
                        return type("x", (), {})()
                return f
        o = obsmod.OBS(settings.Settings(capture=capture))
        o.c = C()
        o.prepare(2560, 1440)
        names = [n for n, _ in calls]
        made = [a for n, a in calls if n == "create_input" and a[1] == obsmod.SOURCE]
        assert len(made) == 1, (capture, names)
        assert made[0][2] == kind, (capture, made[0])
        assert made[0][3][key[kind]] is True, (capture, made[0][3])
        assert ("remove_input", (obsmod.SOURCE,)) in calls, (capture, names)     # the old source is replaced
        assert names.index("remove_input") < names.index("create_input"), names
        assert obsmod.capture_source(capture) == (kind, made[0][3])


def test_inventory_stack_ignores_a_cursor():
    """Recordings show the mouse cursor since 1.16.2. Drawn over an inventory slot's stack bar it cut a segment in two or
    whitened a dim one, and the heals / grenades count came out one higher (cursor study, 19 Dec 2026). A bar whose
    segments are not even and flat is now not read (None) instead of counted wrong; a clean bar reads as before."""
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_inventory as INV
    x0, y0 = INV._slot_xy(0, 0)

    def bar(levels, width=110, gap=3):
        a = np.zeros((1440, 2560, 3), np.uint8)
        n = len(levels); w = (width - gap * (n - 1)) / n
        for i, lv in enumerate(levels):
            s = int(round(i * (w + gap))); e = int(round(i * (w + gap) + w))
            a[y0 + 103:y0 + 106, x0 + 4 + s:x0 + 4 + e] = lv
        return a
    for levels, want in (([190, 190, 100, 100], (2, 4)), ([175, 175], (2, 2)), ([190], (1, 1)),
                         ([193] * 3 + [97] * 3, (3, 6)), ([192, 100, 100], (1, 3))):
        assert INV.stack(bar(levels), 0, 0) == want, (levels, INV.stack(bar(levels), 0, 0))
    a = bar([190, 190, 100, 100])
    a[y0 + 103:y0 + 106, x0 + 4 + 14:x0 + 4 + 17] = 0          # a cursor's dark outline across the first segment
    assert INV.stack(a, 0, 0) is None
    a = bar([190, 190, 100, 100])
    a[y0 + 103:y0 + 106, x0 + 4 + 56:x0 + 4 + 70] = 200        # a cursor's light body over part of a dim segment:
    assert INV.stack(a, 0, 0) is None                           # read (3, 4) before; a patchy lit segment now
    assert INV.stack(bar([250, 206, 100]), 0, 0) is None        # two lit levels 44 apart (> LIT_LEVEL): was (2, 3)
    a = bar([190, 190, 100])
    a[y0 + 103:y0 + 106, x0 + 4 + 8:x0 + 4 + 18] = 240          # a bright blotch on a third of a lit segment
    assert INV.stack(a, 0, 0) is None                           # (> LIT_PATCHY): was (2, 3)
    a = bar([150, 175]); a[y0 + 103:y0 + 106, x0 + 4:x0 + 4 + 22] = 46    # a segment being filled starts late: read
    assert INV.stack(a, 0, 0) == (2, 2), INV.stack(a, 0, 0)
    # a heal or grenade with one bar not read is left out of the opening's totals (never the sum of the rest)
    rd = {'slots': [[0, 0, 'cell', 6, 6], [0, 1, 'cell', None, None], [0, 2, 'battery', 2, 2], [1, 0, 'frag', 1, 1]],
          'ammo': []}
    s = INV.summary(rd)
    assert s['heals'] == {'battery': 2} and s['grenades'] == {'frag': 1}, s
    rd = {'slots': [[0, 0, 'ultaccel', None, None], [0, 1, 'ultaccel', 1, 1]], 'ammo': []}
    assert INV.summary(rd)['ultAccel'] is None                  # ult accelerants alike: left out, not 1
    rd = {'slots': [[0, 0, 'ultaccel', 2, 2], [0, 1, 'ultaccel', 1, 1]], 'ammo': []}
    assert INV.summary(rd)['ultAccel'] == 3


def test_feed_keeps_the_best_capture():
    """Recordings show the mouse cursor since 1.16.2 (death / deathbox screens, map, inventory). The feed reader kept the
    first capture of each line: a cursor over it then (white over our squad's orange name, or over the weapon icon) gave a
    wrong or lost read although the next captures were clean (review, 19 Dec 2026). Now the clean capture's read wins, the
    line is still saved once, at the time and place it was first seen ('bestT' / 'bestY' = the capture read)."""
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as HUD
    rng = np.random.default_rng(3)

    def shape(h, w):                                                 # made-up icons, as in test_feed_weapon_icon
        s = (rng.random((h // 2, w // 3)) > 0.45).repeat(2, 0).repeat(3, 1)[:h, :w]
        return np.pad((s * 255).astype(np.uint8), ((2, 2), (3, 3)))
    icons = {"alpha_gun": shape(20, 54), "beta_gun": shape(24, 36)}
    f = TMP / "weapons-best.npz"
    np.savez_compressed(f, **icons)
    ORANGE, WHITE = (255, 165, 40), (255, 255, 255)

    def kill_line(y=300, knock=False):                               # orange (our squad) kills white, alpha_gun
        img = np.zeros((1440, 2560, 3), np.uint8)

        def name(x, n, colour):
            for k in range(n):                                       # strokes of 3 heights: a shape that shows a shift
                a, b = ((0, 11), (9, 20), (4, 15))[k % 3]
                img[y + a:y + b, x + 7 * k:x + 7 * k + 3] = colour
            return x + 7 * n
        x = name(1960, 14, ORANGE) + 18
        t = icons["alpha_gun"]; img[y - 2:y - 2 + t.shape[0], x:x + t.shape[1]] = t[..., None]; x += t.shape[1] + 22
        if knock: img[y + 1:y + 19, x:x + 12] = (230, 40, 30)          # the red knock arrow
        name(x + (34 if knock else 4), 16 if knock else 19, WHITE)
        img[y + 9:y + 20, 2440:2468:7] = 255
        img[y + 9:y + 20, 2441:2469:7] = 255
        return img

    def cursor(img, x, y, h):                                        # an arrow: white body, black outline, tip at x, y
        img = img.copy()
        for r in range(h):
            w = r // 2 + 1
            img[y + r, x - 1:x + w + 2] = 0
            img[y + r, x:x + w] = 255
        return img

    def read(frames):
        feed = HUD.Feed(HUD.Weapons(str(f)))
        for t, a in frames: feed.read(a, t)
        return feed.lines

    clean = kill_line()
    want = {"event": "kill", "weapon": "alpha_gun"}
    # 1. a small cursor over our killer's name on the first capture: its white read the name as an enemy's
    L = read([(10.0, cursor(clean, 2066, 296, 22)), (11.0, clean), (12.0, clean), (13.0, clean)])
    assert len(L) == 1, L
    l = L[0]
    assert {k: l.get(k) for k in want} == want, l
    assert l["killer"]["side"] == "squad" and l["killer"]["color"] == "orange" and l["victim"]["side"] == "other", l
    assert l["t"] == 10.0 and l["bestT"] == 11.0 and "bestY" in l, l
    # 2. a big cursor over the weapon icon: the band grew, the clean captures looked like another line (saved twice,
    #    the first without the kill); now one line, the kill read from a clean capture, first seen at 10 s
    L = read([(10.0, cursor(clean, 2102, 296, 34)), (11.0, clean), (12.0, clean)])
    assert len(L) == 1, [(x["t"], x.get("event")) for x in L]
    assert {k: L[0].get(k) for k in want} == want and L[0]["t"] == 10.0 and L[0]["killer"]["side"] == "squad", L[0]
    # 3. clean first, the cursor on a later capture: the clean read stays, still one line
    L = read([(10.0, clean), (11.0, cursor(clean, 2066, 296, 22)), (12.0, cursor(clean, 2102, 296, 34)), (13.0, clean)])
    assert len(L) == 1 and L[0]["killer"]["side"] == "squad" and "bestT" not in L[0], L
    # 4. no cursor: the line exactly as the first capture reads it (nothing added)
    L = read([(10.0, clean), (11.0, clean), (12.0, clean)])
    assert len(L) == 1 and "bestT" not in L[0] and L[0]["killer"]["color"] == "orange", L
    # 6. a knock then the kill of the same player (same names, weapon, place: the most common pair in the feed) stays two
    #    lines, also when the cursor is over the kill's first capture (review of #200: the kill was merged into the knock)
    knock = kill_line(knock=True)
    for frames in ([(10.0, knock), (11.0, clean), (12.0, clean)],
                   [(10.0, knock), (11.0, cursor(clean, 2102, 296, 34)), (12.0, clean), (13.0, clean)],
                   [(10.0, knock), (11.0, cursor(clean, 2066, 296, 22)), (12.0, clean)]):
        L = [x for x in read(frames) if "event" in x]
        assert [x["event"] for x in L] == ["knock", "kill"], [(x["t"], x["event"], x.get("bestT")) for x in L]
    # the rule itself: a knock and a kill are never one line, whichever capture is covered; nor two markers
    kn = {"event": "knock", "weapon": "alpha_gun", "marker": "arrow"}; kl = {"event": "kill", "weapon": "alpha_gun"}
    assert HUD.Feed._other_line(kn, kl) and HUD.Feed._other_line(kl, kn) and HUD.Feed._other_line(kn, kl, names=False)
    assert HUD.Feed._other_line(dict(kl, marker="skull"), dict(kl, marker="rank"))
    assert not HUD.Feed._other_line(kl, dict(kl)) and not HUD.Feed._other_line(kl, {})
    # 5. without the icons file nothing more can be read: lines as before
    plain = HUD.Feed(HUD.Weapons(str(TMP / "missing-best.npz")))
    for t, a in ((10.0, cursor(clean, 2102, 296, 34)), (11.0, clean)): plain.read(a, t)
    assert all(set(x) == {"t", "y", "jpg"} for x in plain.lines), plain.lines


def test_capture_fills_the_canvas():
    """4:3 stretched (coach, 15 Dec 2026: the recording showed the picture cut off): the picture source is stretched over
    the whole canvas (OBS bounds 'stretch', top left at 0, 0, no crop), right after it is made and again at every
    recording start, for every capture choice. The canvas is the desktop's saved size, not the mode a game in
    exclusive fullscreen switched the screen to."""
    from pcs_recorder import obs as obsmod
    from pcs_recorder import runtime
    want = {"positionX": 0.0, "positionY": 0.0, "rotation": 0.0, "alignment": 5,
            "boundsType": "OBS_BOUNDS_STRETCH", "boundsAlignment": 0, "boundsWidth": 2560.0, "boundsHeight": 1440.0,
            "cropLeft": 0, "cropRight": 0, "cropTop": 0, "cropBottom": 0}
    assert obsmod.canvas_transform(2560, 1440) == want

    def prepared(capture, fail=False):
        calls = []

        class C:
            def __getattr__(self, name):
                def f(*a, **k):
                    calls.append((name, a))
                    if name == "get_scene_item_id":
                        if fail:
                            raise RuntimeError("no such item")
                        return type("x", (), {"scene_item_id": 7})()
                    if name == "get_scene_list":
                        return type("x", (), {"scenes": []})()
                    if name == "get_input_list":
                        return type("x", (), {"inputs": []})()
                    if name == "get_special_inputs":
                        return type("x", (), {})()
                return f
        o = obsmod.OBS(settings.Settings(capture=capture))
        o.c = C()
        o.prepare(2560, 1440)
        return o, calls
    for capture in ("window", "game", "display"):
        o, calls = prepared(capture)
        names = [n for n, _ in calls]
        made = next(i for i, (n, a) in enumerate(calls) if n == "create_input" and a[1] == obsmod.SOURCE)
        fit = names.index("set_scene_item_transform")
        assert fit > made, (capture, names)                          # fitted right after the source is made
        assert calls[fit][1] == (obsmod.SCENE, 7, want), calls[fit]
        assert calls[names.index("get_scene_item_id")][1] == (obsmod.SCENE, obsmod.SOURCE)
        calls.clear()
        assert o.fit_capture() is True and [n for n, _ in calls] == ["get_scene_item_id", "set_scene_item_transform"]
    # OBS refusing never stops the setup or a recording
    o, calls = prepared("window", fail=True)
    assert "set_scene_item_transform" not in [n for n, _ in calls] and o.fit_capture() is False
    assert obsmod.OBS(settings.Settings()).fit_capture() is False        # not prepared yet: nothing asked

    # every recording start fits it again, before OBS starts recording
    saved = (obsmod.newest_log, obsmod.log_size, obsmod.read_log)
    obsmod.newest_log, obsmod.log_size, obsmod.read_log = lambda: None, lambda p=None: 0, lambda p=None, start=0: ""
    try:
        order = []

        class O:
            def fit_capture(self):
                order.append("fit")
                return True

            def start(self):
                order.append("start")

            def recording(self):
                return True
        a = runtime.ObsAdapter(settings.Settings())
        a.obs, a.ready = O(), True
        a.start()
        assert order == ["fit", "start"], order
    finally:
        obsmod.newest_log, obsmod.log_size, obsmod.read_log = saved

    # canvas: the desktop's saved size wins over the size right now (Apex 4:3 in exclusive fullscreen = 1440 x 1080)
    assert runtime.canvas_size((2560, 1440), (1440, 1080)) == (2560, 1440)
    assert runtime.canvas_size((1920, 1080), (1728, 1080)) == (1920, 1080)
    assert runtime.canvas_size((2560, 1440), (2560, 1440)) == (2560, 1440)    # 16:9: unchanged
    assert runtime.canvas_size(None, (1920, 1080)) == (1920, 1080)
    assert runtime.canvas_size((0, 0), (1920, 1080)) == (1920, 1080)
    # desktop itself at 4:3 (driver stretch) on a 16:9 screen: 16:9 of the same height, else the next taller one
    modes = [(1280, 960), (1440, 1080), (1920, 1080), (2560, 1440), (3840, 2160)]
    assert runtime.canvas_size((1440, 1080), (1440, 1080), modes) == (1920, 1080)
    assert runtime.canvas_size((1280, 960), (1280, 960), modes) == (1920, 1080)
    assert runtime.canvas_size((1440, 1080), (1440, 1080), [(1024, 768), (1440, 1080)]) == (1440, 1080)  # 4:3 screen
    assert runtime.canvas_size((2560, 1440), (2560, 1440), modes) == (2560, 1440)    # 16:9 desktop: never moved
    assert runtime.canvas_size((1920, 1200), (1920, 1200), modes) == (1920, 1200)    # 16:10 screen: kept
    if os.name == "nt":
        d = runtime.desktop_mode()
        assert d is None or (d[0] >= 640 and d[1] >= 360), d
        w, h = runtime.screen_size()
        assert w > 0 and h > 0


def test_screen_choice_for_odd_monitors():
    """Odd-resolution audit (17 Dec 2026), fixes 7 and 8, and the Screen shape item of the recording check.
    8: a 4:3 / 5:4 desktop is swapped to a 16:9 size only on a 16:9 screen (its largest size, the panel's own): a real
    4:3 or 5:4 monitor lists 16:9 sizes through GPU scaling and was recorded stretched. 7: the canvas follows the screen
    Apex is on (its window now, else the screen it was last seen on while recording), not always the primary one."""
    import json
    from types import SimpleNamespace
    from pcs_recorder import runtime, precheck as pc
    from pcs_recorder.core import Recorder as R
    # fix 8
    assert runtime.canvas_size((1280, 1024), (1280, 1024), [(800, 600), (1024, 768), (1280, 720), (1280, 1024)]) == (1280, 1024)
    assert runtime.canvas_size((1024, 768), (1024, 768), [(1024, 768), (1280, 720), (1600, 900), (1600, 1200)]) == (1024, 768)
    assert runtime.canvas_size((1440, 1080), (1440, 1080),                          # 16:10 screen, 4:3 desktop: kept
                               [(1440, 1080), (1680, 1050), (1920, 1080), (1920, 1200)]) == (1440, 1080)
    assert runtime.canvas_size((1440, 1080), (1440, 1080),                          # 16:9 screen (+ DSR sizes): as before
                               [(1440, 1080), (1920, 1080), (2560, 1440), (3840, 2160)]) == (1920, 1080)
    assert runtime.canvas_size((1280, 960), (1280, 960), [(1280, 960), (1920, 1080), (2560, 1440)]) == (1920, 1080)
    # fix 7: Apex's screen now, else the remembered one if still there, else the primary one
    assert runtime.target_screen(found=("\\\\.\\DISPLAY2", False)) == "\\\\.\\DISPLAY2"
    assert runtime.target_screen(found=("\\\\.\\DISPLAY1", True)) is None
    assert runtime.target_screen(found=False, remembered="\\\\.\\DISPLAY3", exists=lambda d: True) == "\\\\.\\DISPLAY3"
    assert runtime.target_screen(found=False, remembered="\\\\.\\DISPLAY3", exists=lambda d: False) is None   # unplugged
    runtime.SCREEN_FILE.unlink(missing_ok=True)
    assert runtime.target_screen(found=False, exists=lambda d: True) is None
    runtime.remember_screen(("\\\\.\\DISPLAY2", False), (3440, 1440))
    assert json.loads(runtime.SCREEN_FILE.read_text()) == {"device": "\\\\.\\DISPLAY2", "size": [3440, 1440]}
    assert runtime.target_screen(found=False, exists=lambda d: True) == "\\\\.\\DISPLAY2"
    runtime.remember_screen(None)                                       # no window seen: kept as it was
    assert runtime.target_screen(found=False, exists=lambda d: True) == "\\\\.\\DISPLAY2"
    runtime.remember_screen(("\\\\.\\DISPLAY1", True))                  # back on the primary screen
    assert runtime.target_screen(found=False, exists=lambda d: True) is None
    assert runtime.apex_monitor({}) is None                             # Apex not running: nothing looked up
    # the recorder keeps the screen once Apex's window is up (the check a little after the start)
    real = runtime.apex_monitor
    try:
        runtime.apex_monitor = lambda names=None: ("\\\\.\\DISPLAY5", False)
        a = runtime.ObsAdapter(settings.Settings())
        fake = SimpleNamespace(rec_check_at=1.0, clock=lambda: 100.0, obs=SimpleNamespace(note_screen=a.note_screen,
                                                                                          elapsed=lambda: 30.0))
        R._check_recording(fake)
        assert fake.rec_check_at == 0 and runtime.target_screen(found=False, exists=lambda d: True) == "\\\\.\\DISPLAY5"
        # the canvas was taken from the primary screen but Apex is on DISPLAY5: one Activity line and a mark in
        # events.json (OBS can't change its canvas while recording; the next session records Apex's screen)
        a.canvas_screen = None
        lines = []
        rec = SimpleNamespace(rec_check_at=1.0, clock=lambda: 100.0, rec_video={"screen": [2560, 1440]}, _activity=lines.append,
                              obs=SimpleNamespace(note_screen=a.note_screen, elapsed=lambda: 30.0))
        R._check_recording(rec)
        assert rec.rec_video["screenMismatch"] == {"apex": "\\\\.\\DISPLAY5", "canvas": "primary"}, rec.rec_video
        assert lines and lines[0].startswith("Apex is on another screen than the one being recorded"), lines
        a.canvas_screen = "\\\\.\\DISPLAY5"                              # same screen: nothing said
        rec2 = SimpleNamespace(rec_check_at=1.0, clock=lambda: 100.0, rec_video={}, _activity=lines.append,
                               obs=SimpleNamespace(note_screen=a.note_screen, elapsed=lambda: 30.0))
        R._check_recording(rec2)
        assert "screenMismatch" not in rec2.rec_video and len(lines) == 1
    finally:
        runtime.apex_monitor = real
        runtime.SCREEN_FILE.unlink(missing_ok=True)
    # no saved desktop size from Windows (0 x 0 on some PCs): the size while Apex is closed is kept and used while it runs
    assert runtime.known_desktop(None, (2560, 1440), lambda: True) is None            # nothing known yet
    assert runtime.known_desktop(None, (2560, 1440), lambda: False) == (2560, 1440)
    assert runtime.known_desktop(None, (1440, 1080), lambda: True) == (2560, 1440)    # a 4:3 fullscreen game: kept size
    assert runtime.known_desktop("\\\\.\\DISPLAY2", (1920, 1080), lambda: True) is None
    runtime.SCREEN_FILE.unlink(missing_ok=True)
    # Win32 (CI): an existing visible window stands in for Apex (no window is made): its screen is one of the screens in
    # use, and the screens list says which one is the primary
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        screens = runtime.attached_screens()
        assert not screens or sum(screens.values()) == 1, screens       # one primary screen (a runner may show none)
        u = ctypes.WinDLL("user32")
        pids = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def each(hwnd, _):
            if u.IsWindowVisible(hwnd):
                pid = wintypes.DWORD()
                u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                pids.append(pid.value)
            return True
        u.EnumWindows(each, 0)
        if pids:
            found = runtime.apex_monitor({pids[0]: "r5apex_dx12.exe"})
            assert found is None or (found[0] in screens and found[1] == screens[found[0]]), (found, screens)
        else:
            print("  (no visible window on this runner: the Apex window lookup is not checked)")
    # the recording check's shape names are the scanner's (#188)
    SCAN = _scanner()
    if hasattr(SCAN, "shape_of"):
        for size in ((2560, 1440), (1920, 1080), (1280, 960), (1920, 1200), (3440, 1440), (2560, 1080), (5120, 1440),
                     (1280, 1024), (2000, 1000)):
            assert pc.screen_shape(*size) == SCAN.shape_of(*size), size
    # recording check: the shape of the screen OBS records, said before the first game
    assert pc.screen_item((2560, 1440))["state"] == "ok" and pc.screen_item((1920, 1080))["text"] == "1920x1080 (16:9)"
    assert pc.screen_item((1440, 1080)) == pc.item("screen", "ok", "1440x1080 (4:3, read as 4:3 stretched)")
    w = pc.screen_item((3440, 1440))
    assert w["state"] == "warn" and w["text"] == "3440x1440 (21:9): Apex drawn at this shape can't be scanned"
    assert w["label"] == "Screen shape" and "16:9 or 4:3 resolution" in w["fix"]
    assert [pc.screen_shape(*x) for x in ((1920, 1200), (5120, 1440), (1280, 1024), (2000, 1000))] == \
        ["16:10", "32:9", "5:4", "2000x1000"]
    assert pc.screen_item(None) is None and pc.screen_item((0, 0)) is None
    s = _check_settings()
    c = _check_for(s)
    c.screen = lambda: (2560, 1080)
    c.start(manual=True)
    items = {i["id"]: i for i in c.public()["items"]}
    assert items["screen"]["state"] == "warn" and list(items)[-2:] == ["screen", "apps"], list(items)
    # in the player's language
    import pcs_i18n
    try:
        pcs_i18n.reset(); pcs_i18n.set_language("fr")
        assert pcs_i18n.tx("Screen shape") == "Format d'écran"
        assert pcs_i18n.tx(w["text"]) == "3440x1440 (21:9) : Apex affiché dans ce format ne peut pas être scanné"
        assert pcs_i18n.tx(lines[0]).startswith("Apex est sur un autre écran")
    finally:
        pcs_i18n.set_language("en")


def test_record_size_cap():
    """Old-app resolution audit, fix 2 (17 Dec 2026): obs-websocket refuses a canvas or output side above 4096, so a
    32:9 (5120 x 1440) or 8K screen never recorded at all. OBS's canvas is the screen unless a side is over 4096 (then
    scaled to fit), the recording is at most 1440 high and 4096 wide, aspect kept, never upscaled, width a multiple of
    4 and height of 2 (what libobs did anyway). Screens up to 1440p record exactly as before."""
    import json
    from pcs_recorder import obs as obsmod
    from pcs_recorder import runtime
    want = {                       # screen: (canvas, recorded)
        (5120, 1440): ((4096, 1152), (4096, 1152)),
        (5120, 2160): ((4096, 1728), (3412, 1440)),
        (7680, 4320): ((4096, 2304), (2560, 1440)),
        (3840, 2160): ((3840, 2160), (2560, 1440)),
        (3440, 1440): ((3440, 1440), (3440, 1440)),
        (2560, 1080): ((2560, 1080), (2560, 1080)),
        (1920, 1200): ((1920, 1200), (1920, 1200)),
        (1366, 768): ((1366, 768), (1364, 768)),        # libobs already recorded 1364 x 768
        (1919, 1079): ((1919, 1079), (1916, 1078)),     # libobs already recorded 1916 x 1078
        (1280, 1024): ((1280, 1024), (1280, 1024)),
        (1024, 768): ((1024, 768), (1024, 768)),
        (2560, 1440): ((2560, 1440), (2560, 1440)),
        (1920, 1080): ((1920, 1080), (1920, 1080)),
    }
    for (w, h), sizes in want.items():
        got = obsmod.video_sizes(w, h)
        assert got == sizes, ((w, h), got, sizes)
        (bw, bh), (ow, oh) = got
        assert 8 <= bw <= 4096 and 8 <= bh <= 4096 and 8 <= ow <= 4096 and 8 <= oh <= 1440, (w, h, got)
        assert ow % 4 == 0 and oh % 2 == 0, (w, h, got)
        assert ow <= min(w, bw) and oh <= min(h, bh), (w, h, got)                 # never upscaled
        assert abs(ow / oh - w / h) / (w / h) < 0.005 and abs(bw / bh - w / h) / (w / h) < 0.005, (w, h, got)
        if w <= 4096 and h <= 1440:        # up to 1440p: what OBS recorded before (libobs rounds the output down)
            assert got == ((w, h), (w & ~3, h & ~1)), (w, h, got)

    # the cases the scanner was validated on are unchanged, 4:3 stretched included (canvas_size as before)
    modes = [(1280, 960), (1440, 1080), (1920, 1080), (2560, 1440)]
    for saved, current, mds, screen in (((2560, 1440), (2560, 1440), None, (2560, 1440)),     # coach
                                         ((1920, 1080), (1920, 1080), None, (1920, 1080)),
                                         ((2560, 1440), (1280, 960), None, (2560, 1440)),     # 4:3 in game
                                         ((1280, 960), (1280, 960), modes, (1920, 1080)),     # 4:3 desktop
                                         ((1280, 960), (1280, 960), [(1280, 960)], (1280, 960))):
        canvas = runtime.canvas_size(saved, current, mds)
        assert canvas == screen, (saved, canvas)
        assert obsmod.video_sizes(*canvas) == (screen, screen), canvas

    # what is sent to OBS (fake remote control) and written to basic.ini never has a side over 4096
    for (w, h), ((bw, bh), (ow, oh)) in want.items():
        calls = []

        class C:
            def __getattr__(self, name):
                def f(*a, **k):
                    calls.append((name, a))
                    if name == "get_scene_item_id":
                        return type("x", (), {"scene_item_id": 7})()
                    if name == "get_scene_list":
                        return type("x", (), {"scenes": []})()
                    if name == "get_input_list":
                        return type("x", (), {"inputs": []})()
                    if name == "get_special_inputs":
                        return type("x", (), {})()
                return f
        o = obsmod.OBS(settings.Settings())
        o.c = C()
        o.prepare(w, h)
        sent = [a for n, a in calls if n == "set_video_settings"]
        assert sent == [(60, 1, bw, bh, ow, oh)], ((w, h), sent)
        assert all(8 <= v <= 4096 for v in sent[0][2:]) and sent[0][4] % 4 == 0 and sent[0][5] % 2 == 0, sent
        fit = [a for n, a in calls if n == "set_scene_item_transform"][-1][2]
        assert (fit["boundsWidth"], fit["boundsHeight"]) == (float(bw), float(bh)), fit      # fills the canvas
        assert o.video == {"screen": [w, h], "canvas": [bw, bh], "recorded": [ow, oh]}, o.video
        obsmod.write_config(settings.Settings(folder=str(TMP / "cap")), "obs_nvenc_h264_tex", w, h)
        ini = dict(x.split("=", 1) for x in (obsmod.CONFIG / "basic" / "profiles" / "PCS" / "basic.ini")
                   .read_text(encoding="utf-8").splitlines() if "=" in x)
        assert [int(ini[k]) for k in ("BaseCX", "BaseCY", "OutputCX", "OutputCY")] == [bw, bh, ow, oh], ((w, h), ini)

    # the sizes are kept with the recording (events.json `video`); an OBS stand-in without them: no field
    for video in ({"screen": [5120, 1440], "canvas": [4096, 1152], "recorded": [4096, 1152]}, None):
        retention.INDEX_FILE.unlink(missing_ok=True)
        s = settings.load()
        s.folder = str(TMP / f"vids-{_uniq()}")
        s.enabled = True
        apex = {"on": False}
        obs = FakeOBS(s.folder_path)
        if video:
            obs.video = video
        r = Recorder(s, obs, FakeHub(), FakeUI(False), fake_scan, is_apex_running=lambda: apex["on"])
        r._final_file = lambda p, wait_s=0: p
        apex["on"] = True; r.tick()
        apex["on"] = False; r.tick()
        e = list(r.idx.values())[0]
        data = json.loads(Path(e.path).with_suffix(".events.json").read_text(encoding="utf-8"))
        assert data.get("video") == video, data
    import types
    a = runtime.ObsAdapter.__new__(runtime.ObsAdapter)
    a.obs = types.SimpleNamespace()
    assert a.video is None
    a.obs.video = {"recorded": [2560, 1440]}
    assert a.video == {"recorded": [2560, 1440]}


def test_obs_start_failure_closes_obs():
    """OBS can't open the recording file: the adapter sees it in OBS's log within seconds, closes OBS (and its error
    box with it) and says why."""
    from pcs_recorder import obs as obsmod
    from pcs_recorder import runtime
    text = {"t": "start-up lines\n"}
    closed = []
    saved = (obsmod.newest_log, obsmod.log_size, obsmod.read_log, obsmod.close, runtime.time.sleep)
    obsmod.newest_log = lambda: TMP / "fake-obs.txt"
    obsmod.log_size = lambda p=None: len(text["t"])
    obsmod.read_log = lambda p=None, start=0: text["t"][start:]
    obsmod.close = lambda: closed.append(1)
    runtime.time.sleep = lambda x: None
    try:
        a = runtime.ObsAdapter(settings.Settings())
        a.ready = True

        class O:
            rec = False

            def start(self):
                text["t"] += "[mp4 output: 'adv_file_output'] Unable to open file 'X:/v/Apex Legends_x.mp4'\n"

            def recording(self):
                return self.rec
        a.obs = O()
        try:
            a.start()
            raise AssertionError("no error")
        except obsmod.FolderError as e:
            assert str(e) == "Can't write to the recordings folder"
        assert closed == [1] and a.ready is False
        a.obs.start = lambda: setattr(a.obs, "rec", True)              # fine: returns at once, OBS left alone
        a.start()
        assert closed == [1]
    finally:
        obsmod.newest_log, obsmod.log_size, obsmod.read_log, obsmod.close, runtime.time.sleep = saved


def _scanned_recordings(folder: Path, n: int, age_days: float = 0) -> dict:
    """n scanned recordings (video + results folder), oldest first, waiting for their results upload."""
    folder.mkdir(parents=True, exist_ok=True)
    idx = {}
    for i in range(n):
        v = make_file(folder, f"Apex Legends_r{i}.mp4", 10)
        scan = v.with_suffix(".scan")
        scan.mkdir()
        (scan / f"{v.stem}.scan.json").write_text("{}")
        idx[f"r{i}"] = retention.Entry(path=str(v), started=time.time() - age_days * 86400 - (n - i) * 3600,
                                       status="scanned")
    return idx


class AnswerHub(FakeHub):
    """`answer(stem)` -> None (taken) or an exception the real Sender raises; every try is kept in `tries`."""

    def __init__(self, answer):
        super().__init__()
        self.answer, self.tries = answer, []

    def upload(self, files):
        stem = files[0].parent.stem
        self.tries.append(stem)
        ex = self.answer(stem)
        if ex is not None:
            raise ex
        self.uploads.append(stem)
        return ["the team hub"]


def _upload_recorder(hub, idx, clock, url="http://hub.test:8420"):
    retention.INDEX_FILE.unlink(missing_ok=True)
    s = settings.load()
    s.folder, s.hub_url = str(Path(next(iter(idx.values())).path).parent), url
    ui = FakeUI()
    ui.lines = []
    ui.activity = ui.lines.append
    r = Recorder(s, FakeOBS(s.folder_path), hub, ui, fake_scan, is_apex_running=lambda: False,
                 clock=lambda: clock["t"])
    r.upload_in_thread = False
    r.idx, r.sent = idx, {}
    return r, s, ui


def _too_large(stem):
    from pcs_recorder import hub as hubmod, runtime
    e = hubmod.HubError(f"the team hub answered 413: {stem}.mic.m4a (207 MB) is larger than the hub's limit of "
                        "200 MB for one file of this kind.", "http", 413, code="too_large")
    return runtime.NotTaken(str(e), e)


def test_upload_refused_recording_never_blocks_the_others():
    """19 Dec 2026: the hub refused one recording's 207 MB mic track (413) and the app stopped there, every minute,
    so the recordings after it were never sent. Now a lasting refusal marks that recording `refused` (with its
    reason) and the next ones go; it is tried again after 6 h, or at once with another hub address."""
    clock = {"t": 1000.0}
    refuse = {"Apex Legends_r0"}
    hub = AnswerHub(lambda stem: _too_large(stem) if stem in refuse else None)
    idx = _scanned_recordings(TMP / f"refused-{_uniq()}", 3)
    r, s, ui = _upload_recorder(hub, idx, clock)
    r._retry_uploads()
    assert hub.tries == ["Apex Legends_r0", "Apex Legends_r1", "Apex Legends_r2"], hub.tries
    assert hub.uploads == ["Apex Legends_r1", "Apex Legends_r2"]
    assert r.idx["r0"].status == "scanned" and r.idx["r1"].status == r.idx["r2"].status == "uploaded"
    st = r.sent["r0"]
    assert st["hub"] == "refused" and st["why"] == "Too big for the hub" and st["status"] == 413, st
    assert st["code"] == "too_large" and st["url"] == s.hub_url and "207 MB" in st["detail"]
    assert r.hub_state("r0") == {"hub": "refused", "why": "Too big for the hub"}
    assert "207 MB" in r.idx["r0"].note and r.upload_fails == 0 and r.next_upload == 0
    assert len(ui.lines) == 1 and "refused" in ui.lines[0] and "other recordings are sent" in ui.lines[0], ui.lines
    assert not any(n[2] for n in ui.notes)                       # no sticky corner message for it
    # not asked again within 6 h, even when other rounds run
    hub.tries.clear()
    clock["t"] += 3600
    r._retry_uploads()
    assert hub.tries == []
    clock["t"] += r.REFUSED_WAIT_S
    r._retry_uploads()
    assert hub.tries == ["Apex Legends_r0"] and r.sent["r0"]["hub"] == "refused" and len(ui.lines) == 1
    # another hub address: at once
    hub.tries.clear()
    s.hub_url = "http://hub-new.test:8420"
    r._retry_uploads()
    assert hub.tries == ["Apex Legends_r0"] and r.sent["r0"]["url"] == s.hub_url
    # the hub takes it later (its limit raised): sent, refused no more
    refuse.clear()
    s.hub_url = "http://hub.test:8420"
    r._retry_uploads()
    assert r.idx["r0"].status == "uploaded" and r.sent["r0"]["hub"] != "refused"
    # the web list knows the state
    js = (Path(__file__).resolve().parent.parent / "app" / "web" / "app.js").read_text(encoding="utf-8")
    assert "h.hub === 'refused'" in js and "t('Refused by hub')" in js
    for lang in ("en", "fr"):
        table = json.loads((Path(__file__).resolve().parent.parent / "app" / "web" / "i18n" / f"{lang}.json")
                           .read_text(encoding="utf-8"))
        assert table.get("Refused by hub") and table.get("Too big for the hub"), lang


def test_upload_refusal_rules():
    """Review of #194: a 403 with no code (Cloudflare's HTML page, a key's role) on every recording is not a refusal
    of one recording: nothing is marked refused, the round stops at the first and backs off. Several refusals in one
    round = one Activity line. A refusal merges into the recording's sent.json record; a refusal time in the future
    counts as expired. A new key (fingerprint) starts the tries afresh. _retry_hub handles refusals the same way."""
    from pcs_recorder import hub as hubmod, runtime
    clock = {"t": 5000.0}

    def forbidden(stem):
        e = hubmod.HubError("the team hub answered 403", "http", 403)
        return runtime.NotTaken(str(e), e)
    hub = AnswerHub(forbidden)
    r, s, ui = _upload_recorder(hub, _scanned_recordings(TMP / f"rules403-{_uniq()}", 3), clock)
    r._retry_uploads()
    assert hub.tries == ["Apex Legends_r0"] and not any(v.get("hub") == "refused" for v in r.sent.values()), r.sent
    assert r.upload_fails == 1 and r.next_upload == clock["t"] + 60 and not ui.lines
    # a new key: at once, without waiting for the backoff
    real_key = hubmod.get_key
    try:
        hubmod.get_key = lambda: "pcs_" + "k" * 43
        r._retry_uploads()
        assert hub.tries == ["Apex Legends_r0"] * 2 and r.upload_fails == 1, hub.tries
    finally:
        hubmod.get_key = real_key
    # three refusals in one round: one Activity line; the record keeps its other fields
    hub.answer = _too_large
    r.sent["r1"] = {"hub": "", "why": "", "drive": "", "note": "kept"}
    r.next_upload = 0
    r._retry_uploads()
    assert all(r.sent[k]["hub"] == "refused" for k in ("r0", "r1", "r2")), r.sent
    assert r.sent["r1"]["note"] == "kept" and r.sent["r1"]["drive"] == ""
    assert len(ui.lines) == 1 and ui.lines[0].startswith("Results of 3 recording(s) not sent"), ui.lines
    hub.tries.clear()
    r._retry_uploads()
    assert hub.tries == [] and len(ui.lines) == 1                  # within 6 h: not asked, not told again
    # a refusal time in the future (clock set back): expired, tried again; same reason = no new line
    r.sent["r0"]["at"] = clock["t"] + 10 * 86400
    r._retry_uploads()
    assert hub.tries == ["Apex Legends_r0"] and len(ui.lines) == 1
    # _retry_hub (results that reached Drive with an older version): a refusal goes on to the next one
    idx = _scanned_recordings(TMP / f"rules-hub-{_uniq()}", 2)
    for e in idx.values():
        e.status = "uploaded"
    hub2 = AnswerHub(lambda stem: _too_large(stem) if stem == "Apex Legends_r0" else None)
    hub2.upload_hub = lambda files: (hub2.upload(files), "Sent to hub: 1 game")[1]
    hub2.hub_blocked = lambda: ""
    r2, s2, ui2 = _upload_recorder(hub2, idx, clock)
    r2.sent = {k: {"hub": "pending", "why": ""} for k in idx}
    r2._retry_hub()
    assert hub2.tries == ["Apex Legends_r0", "Apex Legends_r1"], hub2.tries
    assert r2.sent["r0"]["hub"] == "refused" and r2.sent["r1"]["hub"] == "sent", r2.sent
    assert len(ui2.lines) == 1 and "refused" in ui2.lines[0]
    hub2.tries.clear()
    r2._retry_hub()
    assert hub2.tries == []                                         # refused: waits its 6 h
    clock["t"] += r2.REFUSED_WAIT_S + 1
    hub2.answer = lambda stem: None
    r2._retry_hub()
    assert hub2.tries == ["Apex Legends_r0"] and r2.sent["r0"] == {"hub": "sent", "why": ""}, r2.sent
    assert r2.results_waiting() == set()


def test_retention_size_cap_keeps_waiting_results_last():
    """The size cap removes recordings whose results still wait for the hub last of all (no-game ones first, then
    the rest oldest first), and keeps their entries; the "files already gone" step never forgets them."""
    folder = TMP / f"capwait-{_uniq()}"
    folder.mkdir()
    idx = {}
    for i, (k, status) in enumerate([("waiting", "scanned"), ("done1", "uploaded"), ("done2", "uploaded")]):
        v = make_file(folder, f"{k}.mp4", UNIT)
        idx[k] = retention.Entry(path=str(v), started=time.time() - (10 - i) * 3600, status=status)
    removed = retention.enforce(idx, keep_days=30, max_gb=1.5 * UNIT / GB, keep={"waiting"}, delete=_test_recycle)
    assert [n for n, _ in removed] == ["done1.mp4", "done2.mp4"] and set(idx) == {"waiting"}, removed
    assert Path(idx["waiting"].path).exists()                       # the oldest, but waiting: kept whole
    removed = retention.enforce(idx, keep_days=30, max_gb=0.0, keep={"waiting"}, delete=_test_recycle)
    assert [n for n, _ in removed] == ["waiting.mp4"] and set(idx) == {"waiting"}, removed
    assert not Path(idx["waiting"].path).exists()
    assert retention.enforce(idx, keep_days=0, max_gb=0.0, keep={"waiting"}, delete=_test_recycle) == []
    assert set(idx) == {"waiting"}                                  # files gone, still waiting: the entry stays
    assert retention.enforce(idx, keep_days=30, max_gb=100, delete=_test_recycle) == [] and idx == {}   # sent: goes


def test_upload_other_errors_still_wait_and_back_off():
    """Not a lasting no (hub not reachable, 401, 429, a lost upload): the round stops there as before, and the next
    try follows HUB_BACKOFF: 1, 2, 4, 8, then every 15 min (it was every minute forever). Another hub address = at
    once; Apex starting during a part = 1 min, not counted as a failure."""
    from pcs_recorder import hub as hubmod, runtime
    clock = {"t": 0.0}
    state = {"ex": ConnectionError("the team hub didn't answer")}
    hub = AnswerHub(lambda stem: state["ex"])
    r, s, ui = _upload_recorder(hub, _scanned_recordings(TMP / f"backoff-{_uniq()}", 2), clock)
    gaps = []
    for _ in range(7):
        clock["t"] = r.next_upload
        n = len(hub.tries)
        r._retry_uploads()
        assert len(hub.tries) == n + 1, hub.tries                 # stops at the first: the next would fail the same
        gaps.append(r.next_upload - clock["t"])
        clock["t"] = r.next_upload - 1
        r._retry_uploads()
        assert len(hub.tries) == n + 1                            # not before its time
    assert gaps == [60, 120, 240, 480, 900, 900, 900], gaps
    assert r.HUB_BACKOFF == (60, 120, 240, 480, 900)
    s.hub_url = "http://hub-other.test:8420"                      # another address: now
    n = len(hub.tries)
    r._retry_uploads()
    assert len(hub.tries) == n + 1 and r.upload_fails == 1
    # only 413 / too_large and 400 bad_file / bad_request are about one recording; everything else stops the round
    for e in (hubmod.HubError("refused", "refused", 401), hubmod.HubError("wait", "wait", 429),
              hubmod.HubError("lost", "http", 404, code="restart"), hubmod.HubError("x", "http", 400, code="bad_checksum"),
              hubmod.HubError("busy", "http", 429, code="too_many_uploads"), hubmod.HubError("down", "http", 502),
              hubmod.HubError("x", "network", reach="down"), hubmod.HubError("paused", "paused"),
              hubmod.HubError("cloudflare", "http", 403), hubmod.HubError("no", "http", 403, code="forbidden"),
              hubmod.HubError("no", "http", 404), hubmod.HubError("no", "http", 405), hubmod.HubError("x", "http", 400)):
        assert not hubmod.lasting(e) and not hubmod.lasting(runtime.NotTaken(str(e), e)), (e.kind, e.status, e.code)
    for e in (hubmod.HubError("big", "http", 413), hubmod.HubError("big", "http", 400, code="too_large"),
              hubmod.HubError("no", "http", 400, code="bad_file"), hubmod.HubError("no", "http", 400, code="bad_request")):
        assert hubmod.lasting(runtime.NotTaken(str(e), e)), (e.status, e.code)
    assert hubmod.reason(hubmod.HubError("big", "http", 413)) == "Too big for the hub"
    # Apex starting during a part: 1 min, the count stays
    fails = r.upload_fails
    state["ex"] = runtime.NotTaken(hubmod.PAUSED, hubmod.HubError(hubmod.PAUSED, "paused"))
    clock["t"] = r.next_upload
    r._retry_uploads()
    assert r.next_upload == clock["t"] + 60 and r.upload_fails == fails
    # it works: the count starts again
    state["ex"] = None
    clock["t"] = r.next_upload
    r._retry_uploads()
    assert r.upload_fails == 0 and all(e.status == "uploaded" for e in r.idx.values())
    assert sum("refused" in x for x in ui.lines) == 0


def test_one_shot_never_over_90_mb():
    """A hub without uploads in parts (before 0.6): never one request over ONESHOT_MAX (Cloudflare refuses bodies
    over 100 MB): a lasting 413 instead, nothing sent (all or nothing: never split into several requests)."""
    from pcs_recorder import hub as hubmod
    saved = hubmod.ONESHOT_MAX, hubmod.PART_FILE, hubmod.send_in_parts, hubmod._one_shot
    sent = []
    try:
        hubmod.ONESHOT_MAX, hubmod.PART_FILE = 1000, 500
        hubmod.send_in_parts = lambda *a, **k: None               # the hub has no /api/uploads
        hubmod._one_shot = lambda url, files, player: (sent.append([f.name for f in files]), {"scan_ids": [1]})[1]
        folder = TMP / f"oneshot-{_uniq()}"
        folder.mkdir()
        big = make_file(folder, "rec.mic.m4a", 1500)
        scan, feed = make_file(folder, "rec.scan.json", 300), make_file(folder, "rec.feed.json", 300)
        try:
            hubmod.upload("http://hub.test:8420", [scan, feed, big])
            raise AssertionError("sent")
        except hubmod.HubError as e:
            assert e.status == 413 and e.code == "too_large" and hubmod.lasting(e) and "rec.mic.m4a" in str(e), e
        assert sent == []                                          # nothing sent at all for that recording
        # small files that add up to more: all or nothing, never split into several requests
        track = make_file(folder, "rec2.mic.m4a", 450)
        try:
            hubmod.upload("http://hub.test:8420", [track, scan, feed])
            raise AssertionError("sent")
        except hubmod.HubError as e:
            assert e.status == 413 and hubmod.lasting(e), e
        assert sent == []
        # under the limit: one request, as before
        small = make_file(folder, "rec3.mic.m4a", 300)
        answer = hubmod.upload("http://hub.test:8420", [small, scan, feed])
        assert sent == [["rec3.mic.m4a", "rec.scan.json", "rec.feed.json"]] and answer["scan_ids"] == [1], sent
    finally:
        hubmod.ONESHOT_MAX, hubmod.PART_FILE, hubmod.send_in_parts, hubmod._one_shot = saved


def test_retention_keeps_recordings_waiting_for_results():
    """A recording whose results still wait for the team hub (scanned, not taken; or refused for now) is never
    removed by the keep_days rule: kept, with one Activity line. The size cap still applies; with no hub address the
    rule is as before."""
    folder = TMP / f"keepwait-{_uniq()}"
    idx = _scanned_recordings(folder, 2, age_days=30)
    old_sent = make_file(folder, "Apex Legends_sent.mp4", 10)
    idx["sent"] = retention.Entry(path=str(old_sent), started=time.time() - 31 * 86400, status="uploaded")
    removed = retention.enforce(dict(idx), keep_days=7, max_gb=100, keep={"r0", "r1"}, delete=_test_recycle)
    assert [n for n, _ in removed] == ["Apex Legends_sent.mp4"], removed
    old_sent = make_file(folder, "Apex Legends_sent.mp4", 10)
    clock = {"t": time.time()}
    r, s, ui = _upload_recorder(FakeHub(), idx, clock)
    s.keep_days = 7
    r.sent = {"r1": {"hub": "refused", "why": "Too big for the hub", "at": 0, "url": s.hub_url}}
    r.idx["r1"].status = "scanned"
    r.recycle = _test_recycle
    assert r.results_waiting() == {"r0", "r1"}
    removed = r.cleanup()
    assert [n for n, _ in removed] == ["Apex Legends_sent.mp4"] and set(r.idx) == {"r0", "r1"}, removed
    assert all(Path(e.path).exists() for e in r.idx.values())
    assert len(ui.lines) == 1 and ui.lines[0].startswith("2 recording(s) older than 7 days kept"), ui.lines
    r.cleanup()
    assert len(ui.lines) == 1                                      # told once, not at every clean-up
    # the size cap may remove their videos (last of all), never their entries: the upload still needs them
    s.max_gb = 0.0
    removed = r.cleanup()
    assert sorted(n for n, _ in removed) == ["Apex Legends_r0.mp4", "Apex Legends_r1.mp4"], removed
    assert set(r.idx) == {"r0", "r1"} and not any(Path(e.path).exists() for e in r.idx.values())
    assert all(Path(e.path).with_suffix(".scan").is_dir() for e in r.idx.values())
    assert r.cleanup() == [] and set(r.idx) == {"r0", "r1"}        # files gone: entries stay, nothing told again
    assert len(ui.lines) == 1
    # no hub address: nothing waits for a hub, keep_days as before
    idx2 = _scanned_recordings(TMP / f"keepwait-nohub-{_uniq()}", 1, age_days=30)
    r2, s2, ui2 = _upload_recorder(FakeHub(), idx2, clock, url="")
    s2.keep_days, s2.max_gb = 7, 100
    r2.recycle = _test_recycle
    assert r2.results_waiting() == set() and [n for n, _ in r2.cleanup()] == ["Apex Legends_r0.mp4"]
    for lang in ("en", "fr"):
        table = json.loads((Path(__file__).resolve().parent.parent / "app" / "web" / "i18n" / f"{lang}.json")
                           .read_text(encoding="utf-8"))
        assert table.get("{n} recording(s) older than {days} days kept: their results are not on the team hub yet.")


def run_all(tests):
    """Run every test, even after a failure, and list the failures at the end. -> exit code (1 if any failed)."""
    import traceback
    failed = []
    for name, fn in tests:
        try:
            fn()
        except BaseException as e:
            if isinstance(e, KeyboardInterrupt):
                raise
            failed.append(name)
            print(f"FAIL {name}", flush=True)
            traceback.print_exc()
        else:
            print("ok", name, flush=True)
    print(f"\n{len(tests) - len(failed)} passed, {len(failed)} failed", flush=True)
    for name in failed:
        print("  failed:", name, flush=True)
    return 1 if failed else 0


def test_scanner_speedups_give_the_same_numbers():
    """The faster weapon match, debug overlay glyphs and teammate-card bar runs give exactly the old values
    (checked here on random data; on real recordings: same scan.json / feed.json for 3 recordings)."""
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_hud as H
    import pcs_respawn as R
    rng = np.random.default_rng(7)
    # weapon match: numpy's irfft2 vs its two steps with only the needed rows (bit for bit)
    FH, FW = H.Weapons.FH, H.Weapons.FW
    for h, th, tw in ((44, 29, 80), (64, 13, 88), (36, 32, 40)):
        c = np.zeros((FH, FW)); c[:h, :600] = rng.integers(0, 256, (h, 600))
        t = np.zeros((FH, FW)); t[:th, :tw] = rng.normal(size=(th, tw))
        G, F = np.fft.rfft2(c), np.conj(np.fft.rfft2(t))
        old = np.fft.irfft2(G * F, s=(FH, FW))[:h - th + 1, :600 - tw + 1]
        new = np.fft.irfft(np.fft.ifft(G * F, FH, 0)[:h - th + 1], FW, 1)[:, :600 - tw + 1]
        assert np.array_equal(old, new), (h, th, tw)
    # debug overlay line: every glyph at once vs one at a time
    m = rng.random((70, 300)) > 0.6
    for k, (y, x) in enumerate(((22, 3 + 8 * 8), (50, 3 + 8 * 20))):            # real glyphs in some cells
        m[y:y + 9, x:x + 7] = list(H.DBG_T.values())[k] > 0
    m[22:31, 3 + 8 * 10:3 + 8 * 11] = False                                      # an empty cell
    stack = H._DBG_STACK
    try:
        new = [H._dbg_line(m, y) for y in (22, 50)]
        H._DBG_STACK = None
        old = [H._dbg_line(m, y) for y in (22, 50)]
    finally:
        H._DBG_STACK = stack
    assert new == old and stack is not None, (new, old)
    # teammate cards: white run lengths without the per-row loop
    for _ in range(5):
        a = rng.integers(0, 256, (1440, 2560, 3), dtype=np.uint8)
        a[R.Y0 + 40:R.Y0 + 52, R.NAME_X0 + 5:R.NAME_X0 + 120] = 255                  # a health bar
        white, _ = R.masks(a)
        wl = R._left(white)
        old = np.array([(np.argmin(white[y, wl[y]:]) if not white[y, wl[y]:].all() else white.shape[1] - wl[y])
                        if wl[y] < 999 else 0 for y in range(white.shape[0])])
        after = ~white & (np.arange(white.shape[1])[None, :] >= wl[:, None])
        new = np.where(wl < 999, np.where(after.any(1), after.argmax(1) - wl, white.shape[1] - wl), 0)
        assert np.array_equal(old, new)
        assert R.read_cards(a) is not None



# ------------------------------------------------------------------ clips for Discord (pcs_recorder/clips.py)
def test_clip_size_rules():
    """Discord clips stay under 10 MB: bitrate from the length, picture smaller and 30 fps as the bitrate drops,
    too long refused; H.264 on the card the recorder uses (NVENC / AMF / Quick Sync), else x264."""
    from pcs_recorder import clips
    assert clips.DISCORD_TARGET < clips.DISCORD_BYTES <= 10_000_000
    k30 = clips.discord_video_kbps(30, 1)
    assert 2000 < k30 < 2500 and (k30 + 96) * 30 * 1000 / 8 < clips.DISCORD_TARGET
    assert clips.discord_video_kbps(60, 0) > clips.discord_video_kbps(60, 2)       # no sound = more for the picture
    m = clips.discord_max_s(1)
    assert clips.discord_video_kbps(m, 1) >= clips.MIN_VIDEO_KBPS > clips.discord_video_kbps(m + 5, 1)
    assert clips.out_format(2560, 1440, 60, "discord", 8000) == (1920, 1080, 60)
    assert clips.out_format(2560, 1440, 60, "discord", 2256) == (1280, 720, 30)
    assert clips.out_format(2560, 1440, 60, "discord", 734) == (854, 480, 30)
    assert clips.out_format(1280, 720, 60, "discord", 8000) == (1280, 720, 60)      # never larger than the recording
    assert clips.out_format(1440, 1080, 60, "discord", 2256) == (960, 720, 30)      # 4:3 stays 4:3
    assert clips.out_format(2560, 1440, 60, "full", None) == (2560, 1440, 60)
    assert clips.full_kbps(2560, 1440, 60) == 20000 and 12000 < clips.full_kbps(1920, 1080, 60) < 14000
    assert [clips.hw_encoder(e) for e in ("jim_av1_nvenc", "obs_nvenc_hevc_tex", "av1_texture_amf", "obs_qsv11_v2", "")] == \
        ["h264_nvenc", "h264_nvenc", "h264_amf", "h264_qsv", "libx264"]
    for enc in ("h264_nvenc", "h264_amf", "h264_qsv", "libx264"):
        a = clips.encoder_args(enc, "discord", 2000)
        assert a[a.index("-c:v") + 1] == enc and "-maxrate" in a and "3000k" in a
        assert "-maxrate" in clips.encoder_args(enc, "full", 20000)                 # full quality has a ceiling too


def test_clip_note_spans():
    """Coach notes in clip time, as the review player shows them (t - 0.05 to t + dur); notes without text or
    drawing are skipped; same notes side by side are one picture."""
    from pcs_recorder import clips
    a = {"t": 10, "dur": 5, "text": "Push", "drawings": []}
    b = {"t": 12, "dur": 10, "text": "", "drawings": [{"kind": "pen", "color": "#fff", "pts": [[0, 0]]}]}
    empty = {"t": 11, "dur": 5, "text": " ", "drawings": []}
    far = {"t": 100, "dur": 5, "text": "later"}
    sp = clips.note_spans([a, b, empty, far], 8, 20)
    assert [(round(x, 2), round(y, 2), [n is a for n in on]) for x, y, on in sp] == \
        [(1.95, 3.95, [True]), (3.95, 7.0, [True, False]), (7.0, 12.0, [False])], sp
    assert clips.note_spans([a], 16, 30) == [] and clips.note_spans([], 0, 5) == []
    many = [{"t": i, "dur": 0.5, "text": str(i)} for i in range(100)]
    assert len(clips.note_spans(many, 0, 100)) == clips.MAX_OVERLAYS


def test_clip_teammate_offsets():
    """A teammate's track: their time = this recording's time + off, only inside the game part it belongs to."""
    from pcs_recorder import clips
    parts = [{"start": 50, "end": 1550, "off": 140}, {"start": 1550, "end": None, "off": 140}]
    assert clips.team_inputs(parts, 100, 130) == [(240, 30, 0)]
    assert clips.team_inputs(parts, 1540, 1560) == [(1680, 10, 0), (1690, 10, 10)]       # across two games
    assert clips.team_inputs([{"start": 0, "end": None, "off": -20}], 10, 40) == [(0, 20, 10)]   # they started later
    assert clips.team_inputs([{"start": 0, "end": 30, "off": 5}], 40, 60) == []


def test_clip_ffmpeg_command():
    """One ffmpeg run: video cut at the range, notes laid over for their time, chosen tracks mixed at their levels
    with teammates' tracks delayed to their place; no tracks = no sound."""
    from pcs_recorder import clips
    src = {"codec": "av1", "w": 2560, "h": 1440, "fps": 60}
    cmd = clips.build_cmd("rec.mp4", "out.part", 100, 130, w=1280, h=720, fps=30, src=src, own=[0, 2],
                          team=[("zed.m4a", [{"start": 0, "end": None, "off": -110}])],
                          overlays=[("n0.png", 2, 5)], enc="h264_amf", size="discord", vkbps=2000, hwdec=False)
    s = " ".join(cmd)
    assert "-hwaccel" not in cmd and cmd[cmd.index("-ss") + 1] == "100.000" and cmd[-1] == "out.part"
    fc = cmd[cmd.index("-filter_complex") + 1]
    assert "scale=1280:720" in fc and "fps=30" in fc and "between(t,2.000,5.000)" in fc
    assert "[0:a:0]" in fc and "[0:a:2]" in fc and "[0:a:1]" not in fc                 # track 2 (voice app) not chosen
    assert "adelay=10000|10000" in fc and "amix=inputs=4:duration=first:normalize=0" in fc   # silence + 3 tracks
    assert "-ss 0.000 -t 20.000 -i zed.m4a" in s and "-b:a 96k" in s and "-movflags +faststart" in s
    quiet = clips.build_cmd("rec.mp4", "o", 0, 5, w=2560, h=1440, fps=60, src=src, own=[], team=[], overlays=[],
                            enc="libx264", size="full", vkbps=20000, hwdec=True)
    assert "-an" in quiet and "amix" not in " ".join(quiet)
    fc = quiet[quiet.index("-filter_complex") + 1]
    assert "scale" not in fc and "fps=" not in fc                               # full: the recording's size
    if os.name == "nt":
        i = quiet.index("-hwaccel")
        assert quiet[i + 1:i + 4] == ["d3d11va", "-c:v", "av1"]


def test_clip_note_picture():
    """The coach's drawing and note text drawn at the clip's size: lines where they are, see-through elsewhere."""
    from PIL import Image
    from pcs_recorder import clips
    out = TMP / "clipnote" / "n.png"
    note = {"t": 0, "dur": 5, "text": "Rotate now, ring is closing", "drawings": [
        {"kind": "arrow", "color": "#ff3b30", "pts": [[0.1, 0.5], [0.5, 0.5]]},
        {"kind": "rect", "color": "#0a84ff", "pts": [[0.1, 0.7], [0.3, 0.9]]}]}
    clips.render_notes([note], 640, 360, out)
    im = Image.open(out).convert("RGBA")
    assert im.size == (640, 360)
    r, g, b, a = im.getpixel((192, 180))                  # on the arrow
    assert a == 255 and r > 200 and g < 120, (r, g, b, a)
    assert im.getpixel((5, 350))[3] == 0                  # nothing there
    r, g, b, a = im.getpixel((int(0.1 * 640), 290))      # left side of the box
    assert a == 255 and b > 200, (r, g, b, a)
    top_right = [im.getpixel((x, y)) for x in range(400, 640) for y in range(0, 60)]
    assert any(p[0] > 240 and p[1] > 200 and p[2] < 60 and p[3] == 255 for p in top_right)   # the yellow bar
    clips.render_notes([{"text": "x" * 3000, "drawings": [{"kind": "bogus", "color": "nope", "pts": [[2, 2]]}]}],
                       320, 180, out)                     # odd input doesn't break it


def test_clip_clipboard_data():
    """Copy file: the clipboard gets the file as Explorer copies it (CF_HDROP, wide names, ends with two NULs)."""
    import struct
    from pcs_recorder import clips
    p = str(TMP / "Clips" / "a clip.mp4")
    d = clips.hdrop([p])
    assert struct.unpack("<IiiII", d[:20]) == (20, 0, 0, 0, 1)
    assert d[20:].decode("utf-16-le") == os.path.abspath(p) + "\0\0"
    if os.name == "nt" and os.environ.get("CI"):          # the real clipboard only on CI (not a player's clipboard)
        import ctypes
        Path(p).parent.mkdir(parents=True, exist_ok=True)
        Path(p).write_bytes(b"x")
        clips.copy_files_to_clipboard([p])
        u32, sh = ctypes.windll.user32, ctypes.windll.shell32
        u32.GetClipboardData.restype = ctypes.c_void_p
        sh.DragQueryFileW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_uint]
        assert u32.OpenClipboard(None)
        try:
            h = u32.GetClipboardData(15)
            buf = ctypes.create_unicode_buffer(520)
            assert h and sh.DragQueryFileW(h, 0, buf, 520) and buf.value == os.path.abspath(p)
        finally:
            u32.CloseClipboard()


def _clip_source(folder, secs=8):
    import subprocess
    folder.mkdir(parents=True, exist_ok=True)
    v = folder / "Apex Legends_clip-test.mp4"
    tones = []
    for f in (300, 500, 700):
        tones += ["-f", "lavfi", "-i", f"sine=f={f}:d={secs}"]
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=640x360:r=30:d={secs}"]
                   + tones + ["-map", "0", "-map", "1", "-map", "2", "-map", "3", "-c:v", "libx264", "-preset",
                              "ultrafast", "-c:a", "aac", str(v)], check=True)
    mate = folder / "mate.m4a"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"sine=f=900:d={secs + 5}", "-c:a", "aac",
                    str(mate)], check=True)
    return v, mate


def _clip_wait(c, s=120):
    end = time.time() + s
    while c.state()["running"] and time.time() < end:
        time.sleep(0.05)
    return c.state()


def test_clip_made_with_ffmpeg():
    """A real clip: saved in Clips next to the recording as H.264 + AAC MP4 (plays in Discord), the range's length,
    one mixed sound track, coach note burned in; under 10 MB; no .part or temp files left; Show / Copy only on it."""
    import json as _json
    import shutil
    import subprocess
    from pcs_recorder import clips
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        print("  (skipped: no ffmpeg)")
        return
    v, mate = _clip_source(TMP / "cliprec")
    c = clips.Clipper()
    note = {"t": 3, "dur": 2, "text": "Here", "drawings": [{"kind": "circle", "color": "#ffd60a", "pts": [[.3, .3], [.7, .7]]}]}
    c.start({"video": str(v), "start": 1.5, "end": 6.5, "size": "discord", "own": [0, 2],
             "team": [(str(mate), [{"start": 0, "end": None, "off": 2}], "Zed")], "notes": [note], "obs_encoder": ""})
    st = _clip_wait(c)
    assert st["step"] == "Done" and not st["error"], st
    f = Path(st["file"])
    assert f.parent == v.parent / "Clips" and f.name == "Apex Legends_clip-test clip 0m01s-0m06s.mp4"
    assert f.stat().st_size < clips.DISCORD_BYTES and st["encoder"] == "libx264"
    pr = _json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                     "stream=codec_type,codec_name,pix_fmt,channels:format=duration", "-of", "json",
                                     str(f)], capture_output=True, text=True).stdout)
    kinds = [(x["codec_type"], x["codec_name"]) for x in pr["streams"]]
    assert kinds == [("video", "h264"), ("audio", "aac")], kinds
    assert pr["streams"][0]["pix_fmt"] == "yuv420p" and pr["streams"][1]["channels"] == 2
    assert abs(float(pr["format"]["duration"]) - 5.0) < 0.15, pr["format"]
    frame = subprocess.run(["ffmpeg", "-v", "error", "-ss", "2", "-i", str(f), "-frames:v", "1", "-f", "rawvideo",
                            "-pix_fmt", "rgb24", "-"], capture_output=True).stdout          # clip 2 s = recording 3.5 s

    def px(x, y):
        i = (y * 640 + x) * 3
        return frame[i:i + 3]
    assert any(p[0] > 200 and p[1] > 170 and p[2] < 90 for p in (px(x, 180) for x in range(185, 200))), "no circle"
    assert not list(f.parent.glob("*.part")) and not list(Path(tempfile.gettempdir()).glob("pcs-clip-*"))
    assert c.own_clip(str(f)) == str(f) and c.own_clip(str(v)) is None                 # Show / Copy: only its clips
    # no sound chosen: no sound track; same name again gets (2)
    c.start({"video": str(v), "start": 1.5, "end": 6.5, "size": "full", "own": [], "team": [], "notes": [],
             "obs_encoder": ""})
    st = _clip_wait(c)
    assert st["name"].endswith(" (2).mp4"), st
    pr = _json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json",
                                     st["file"]], capture_output=True, text=True).stdout)
    assert [x["codec_type"] for x in pr["streams"]] == ["video"]


def test_clip_stops_and_falls_back():
    """Apex starting stops the clip (nothing left behind); a graphics card encoder that fails falls back to the CPU;
    a Discord clip that came out too big is made again smaller."""
    from pcs_recorder import clips
    folder = TMP / "clipfake"
    folder.mkdir(parents=True, exist_ok=True)
    v = folder / "rec.mp4"
    v.write_bytes(b"video")
    src = {"codec": "hevc", "w": 2560, "h": 1440, "fps": 60, "dur": 600}
    busy = {"why": None}
    runs = []
    script = {}

    def run(cmd, length):
        runs.append(cmd)
        enc = cmd[cmd.index("-c:v", cmd.index("-filter_complex")) + 1]
        if enc == "h264_nvenc" and "-hwaccel" in cmd:
            return 1, "decoder failed"
        if script.get("apex"):
            busy["why"] = "Apex is running"
        Path(cmd[-1]).write_bytes(b"x" * script["sizes"].pop(0))
        return 0, ""
    c = clips.Clipper(lambda: busy["why"], run=run)
    spec = {"video": str(v), "start": 10, "end": 40, "size": "discord", "src": src, "own": [0], "team": [], "notes": [],
            "obs_encoder": "jim_nvenc"}
    # card encoder with card decoding fails -> same encoder, CPU decoding; first file too big -> made again lower
    script.update(sizes=[12_000_000, 9_000_000])
    c.start(spec)
    st = _clip_wait(c)
    assert st["step"] == "Done" and st["mb"] == 9.0 and not st["over"], st
    rates = [int(r[r.index("-b:v") + 1].rstrip("k")) for r in runs]
    if os.name == "nt":
        assert len(runs) == 3 and "-hwaccel" in runs[0] and "-hwaccel" not in runs[1], runs
    assert rates[2] < rates[1] * 0.8, rates
    # Apex starts during the clip: stopped, no file, no .part
    runs.clear()
    script.update(sizes=[5_000_000], apex=True)
    spec["end"] = 20
    c.start(spec)
    st = _clip_wait(c)
    assert st["step"] == "Stopped" and "Apex" in st["error"] and not st["file"], st
    # the .part is removed before the state says "Stopped" (review 20 Nov 2026, L1): no wait needed
    assert not list((folder / "Clips").glob("*0m10s-0m20s*")) and not list((folder / "Clips").glob("*.part"))
    # Apex running: refused at once
    try:
        c.start(spec)
        raise AssertionError("not refused")
    except RuntimeError as e:
        assert "Apex" in str(e)
    busy["why"] = None
    script["apex"] = False
    # too long for 10 MB: said so, nothing made
    spec.update(start=0, end=500)
    c.start(spec)
    st = _clip_wait(c)
    assert st["step"] == "Failed" and "Too long for 10 MB" in st["error"], st

def test_clip_part_removed_before_not_running():
    """Review 20 Nov 2026 (L1): a clip says Stopped / Failed (and the page may start the same range again, same .part
    name) only once its .part is gone, so the old clip's clean-up can never remove the new clip's .part."""
    from pcs_recorder import clips
    folder = TMP / "clippart"
    folder.mkdir(parents=True, exist_ok=True)
    v = folder / "rec.mp4"
    v.write_bytes(b"video")
    src = {"codec": "h264", "w": 1920, "h": 1080, "fps": 60, "dur": 600}
    busy = {"why": None}
    mode = {}
    seen = []

    class Watched(clips.Clipper):
        def _set(self, **kw):
            if kw.get("running") is False:           # what the page sees: a part still there would be a bug
                seen.append((kw.get("step"), sorted(p.name for p in (folder / "Clips").glob("*.part"))))
            super()._set(**kw)

    def run(cmd, length):
        Path(cmd[-1]).write_bytes(b"x" * 1000)
        if mode["how"] == "stop":
            busy["why"] = "Apex is running"
            return 0, ""
        return 1, "encoder failed"
    c = Watched(lambda: busy["why"], run=run)
    spec = {"video": str(v), "start": 10, "end": 40, "size": "full", "src": src, "own": [0], "team": [], "notes": [],
            "obs_encoder": "obs_x264"}
    for how, step in (("stop", "Stopped"), ("fail", "Failed")):
        busy["why"] = None
        mode["how"] = how
        seen.clear()
        c.start(spec)
        st = _clip_wait(c)
        assert st["step"] == step and not st["running"], st
        assert seen == [(step, [])], seen
        assert not list((folder / "Clips").glob("*.part"))


# ---------------------------------------------------------------- comms transcripts (pcs_recorder/comms.py)

def _comms_setup(name, mic=True, consent=True):
    """A scanned recording with an events.json, settings with the given answers, and a Comms job on it."""
    import json
    from pcs_recorder import comms
    d = TMP / name
    d.mkdir(parents=True, exist_ok=True)
    rec = d / "Apex Legends_2026.11.19-20.00.mp4"
    rec.write_bytes(b"x" * 100)
    rec.with_suffix(".events.json").write_text(json.dumps({"tracks": ["game", "discord", "mic"] if mic else ["game"]}))
    (d / (rec.stem + ".scan")).mkdir(exist_ok=True)
    s = settings.Settings()
    s.player, s.comms_consent, s.mic_audio, s.transcript_consent, s.hub_url = "tester", True, True, consent, "http://hub"
    idx = {"k1": retention.Entry(path=str(rec), started=time.time() - 600, status="uploaded")}
    sent = []
    job = comms.Comms(lambda: s, lambda: idx, lambda: None, lambda files: sent.append([Path(f).name for f in files]))
    job.st = {"recs": {}}
    return comms, job, s, idx, rec, sent


FAKE_WORKER = r'''
import json, sys, time
a = sys.argv[1:]
out = a[a.index("--out") + 1]
if a[0].endswith("sleep.mp4"):
    time.sleep(60)
print(json.dumps({"done": 10, "total": 20}), flush=True)
json.dump({"v": 1, "kind": "comms", "speaker": a[a.index("--speaker") + 1], "audioSeconds": 20, "seconds": 1,
           "language": "fr", "segments": [{"start": 1.5, "end": 3.0, "text": "il est one shot", "speaker":
           a[a.index("--speaker") + 1], "p": -0.2}]}, open(out, "w"))
print(json.dumps({"finished": True}), flush=True)
'''


def _fake_worker(comms, sleep=False):
    w = TMP / "fake_worker.py"
    w.write_text(FAKE_WORKER)
    comms.__dict__.setdefault("_real_get_runtime", comms.get_runtime)
    comms.__dict__.setdefault("_real_get_model", comms.get_model)
    comms.get_runtime = lambda busy=None, component=None, progress=None: [sys.executable, str(w)]
    comms.get_model = lambda busy=None, progress=None: TMP


def test_comms_only_with_the_players_yes():
    """No transcript without the yes (or without the team's comms consent / the mic), and only recordings with a mic
    track; the transcript never goes to Drive with the results."""
    comms, job, s, idx, rec, _ = _comms_setup("comms-consent", consent=False)
    assert not comms.eligible(s) and job.tick() is False and not job.running
    s.transcript_consent = True
    assert comms.eligible(s)
    s.comms_consent = False
    assert not comms.eligible(s)
    s.comms_consent, s.mic_audio = True, False
    assert not comms.eligible(s)
    s.mic_audio = True
    assert job.todo() == [("k1", str(rec))]
    assert comms.mic_stream(rec) == 2
    idx["k1"].status = "recorded"                      # not scanned yet: waits
    assert job.todo() == []
    idx["k1"].status = "scanned"
    idx["k1"].started = time.time() - 5 * 86400        # too old
    assert job.todo() == []
    # the transcript and its kept parts stay out of the scan's results (Drive, re-sends)
    from pcs_recorder.core import result_files
    out = rec.with_suffix(".scan")
    (out / (rec.stem + ".scan.json")).write_text("{}")
    (out / (rec.stem + ".comms.json")).write_text("{}")
    (out / (rec.stem + ".comms.partial.json")).write_text("{}")
    assert [p.name for p in result_files(out)] == [rec.stem + ".scan.json"]


def test_comms_transcribes_and_sends_to_hub():
    comms, job, s, idx, rec, sent = _comms_setup("comms-run")
    _fake_worker(comms)
    out = job.transcribe(str(rec))
    assert out == comms.comms_path(rec) and out.is_file()
    d = comms.transcript_of(rec)
    assert d["speaker"] == "tester" and d["segments"][0]["text"] == "il est one shot" and d["segments"][0]["start"] == 1.5
    r = job.st["recs"][rec.stem]
    assert r["status"] == "done" and r["segments"] == 1 and r["sent"]
    assert sent == [[rec.stem + ".comms.json"]]
    assert job.todo() == []                             # done once
    # no mic track: nothing to transcribe, never asked again
    comms2, job2, *_ , rec2, sent2 = _comms_setup("comms-nomic", mic=False)
    assert job2.transcribe(str(rec2)) is None and job2.st["recs"][rec2.stem]["status"] == "no_mic" and job2.todo() == []
    # said no after it was made: not sent
    comms3, job3, s3, idx3, rec3, sent3 = _comms_setup("comms-no-after")
    _fake_worker(comms3)
    s3.hub_url = ""
    job3.transcribe(str(rec3))
    assert sent3 == [] and job3.unsent() == []
    s3.hub_url, s3.transcript_consent = "http://hub", False
    assert job3._send(comms3.comms_path(rec3)) is False and sent3 == []


def test_comms_made_on_the_team_server():
    """A hub that lists "comms-server" makes the transcripts on its GPU (coach, 20 Nov 2026): nothing runs on this
    PC, the hub is told the yes once, and the hub's transcript of this PC's recording is downloaded for the review
    player. Said no: the downloaded copy is deleted here. No mic sent to the hub = this PC, as before."""
    import json
    comms, job, s, idx, rec, sent = _comms_setup("comms-server")
    s.send_mic = True
    calls, feats = [], {"server": True}
    body = json.dumps({"v": 1, "kind": "comms", "speaker": "tester",
                       "segments": [{"start": 2.0, "end": 3.0, "text": "on push", "speaker": "tester"}]}).encode()

    class R:
        def __init__(self, code=200, data=None, content=b""):
            self.status_code, self._d, self.content = code, data, content
        def json(self): return self._d

    def call(m, path, **kw):
        calls.append((m, path, kw.get("json")))
        if path == "/api/me":
            return R(data={"name": "Tester"})
        if path == "/api/scans":
            return R(data=[{"id": 7, "kind": "comms", "recording": rec.stem, "uploader": "Tester"},
                           {"id": 8, "kind": "comms", "recording": rec.stem, "uploader": "Zed"},
                           {"id": 9, "kind": "scan", "recording": rec.stem, "uploader": "Tester"}])
        if path == "/api/scans/7/file":
            return R(content=body)
        return R()
    job.server_ok, job.hub_call = (lambda: feats["server"]), call
    from pcs_recorder import hub
    old_key = hub.get_key
    hub.get_key = lambda: "pcs_testkey"
    try:
        assert job.where() == "server" and job.public()["where"] == "server"
        _fake_worker(comms)
        job._run_server()                                         # what tick() starts in a thread
        assert ("PUT", "/api/me/transcripts", {"transcripts": True}) in calls
        assert [c for c in calls if c[1].endswith("/file")] == [("GET", "/api/scans/7/file", None)]
        assert comms.transcript_of(rec)["segments"][0]["text"] == "on push"
        assert job.st["recs"][rec.stem]["status"] == "server" and sent == []     # nothing made or sent from here
        assert job.todo() == []
        n = len(calls)
        job._run_server()                                         # yes told once; nothing left to fetch
        assert not [c for c in calls[n:] if c[0] == "PUT"]
        s.transcript_consent = False                              # said no: the copy from the hub goes
        assert job.tick() is False and not comms.comms_path(rec).exists() and rec.stem not in job.st["recs"]
        s.transcript_consent = True
        s.send_mic = False                                        # the mic doesn't go to the hub: this PC
        assert job.where() == "local"
        s.send_mic, feats["server"] = True, False                 # hub without the worker: this PC
        assert job.where() == "local"
        comms2, job2, *_ = _comms_setup("comms-server-none")      # the app without server hooks: this PC
        assert job2.where() == "local"
    finally:
        hub.get_key = old_key


def test_transcribe_worker_finds_pip_cuda_libraries():
    """--device cuda (team server): CTranslate2 needs cuBLAS / cuDNN; pip puts them in site-packages/nvidia/<lib>/bin,
    which the worker adds to the DLL search (no system change)."""
    import site
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
    import pcs_transcribe as T
    sp = TMP / "fake-site"
    for lib in ("cublas", "cudnn"):
        (sp / "nvidia" / lib / "bin").mkdir(parents=True, exist_ok=True)
    old = site.getsitepackages, site.getusersitepackages, os.environ.get("PATH", "")
    try:
        site.getsitepackages, site.getusersitepackages = (lambda: [str(sp)]), (lambda: str(TMP / "none"))
        found = T.cuda_dlls()
        assert sorted(Path(f).parent.name for f in found) == ["cublas", "cudnn"], found
        assert os.environ["PATH"].split(os.pathsep)[0] in found
    finally:
        site.getsitepackages, site.getusersitepackages = old[0], old[1]
        os.environ["PATH"] = old[2]


def test_comms_not_sent_to_a_hub_without_comms():
    """A hub whose /api/me doesn't list "comms" (0.7.0 and older) would keep a transcript as a plain file any teammate
    can download: nothing is sent, the file waits, and goes once the hub says it takes transcripts."""
    comms, job, s, idx, rec, sent = _comms_setup("comms-old-hub")
    _fake_worker(comms)
    ok = [False]
    job.hub_ok = lambda: ok[0]
    job.transcribe(str(rec))
    assert sent == [] and job.st["recs"][rec.stem]["sendNote"] == comms.HUB_TOO_OLD
    assert job.unsent() == [comms.comms_path(rec)]
    ok[0] = True
    assert job._send(comms.comms_path(rec)) is True and sent == [[rec.stem + ".comms.json"]]


def test_hub_has_feature():
    from pcs_recorder import hub
    calls = []

    class R:
        def __init__(self, ok, body): self.ok, self._b = ok, body
        def json(self): return self._b
    answers = {"http://new": R(True, {"features": ["comms"]}), "http://old": R(True, {"name": "x"}),
               "http://down": None}

    def fake(url, method, path, **kw):
        calls.append(url)
        if answers[url] is None:
            raise hub.HubError("no answer", "network")
        return answers[url]
    real, hub.request = hub.request, fake
    try:
        hub._features.clear()
        assert hub.has_feature("http://new", "comms") and hub.has_feature("http://new", "comms")
        assert calls.count("http://new") == 1                      # cached
        assert not hub.has_feature("http://old", "comms") and not hub.has_feature("http://down", "comms")
        assert not hub.has_feature("", "comms")
    finally:
        hub.request = real
        hub._features.clear()


def test_comms_stops_when_apex_starts():
    """Apex starting stops the transcriber within seconds; the stop is not counted as a failed try."""
    comms, job, s, idx, rec, sent = _comms_setup("comms-apex")
    slow = rec.with_name("sleep.mp4")
    rec.rename(slow)
    rec.with_suffix(".events.json").rename(slow.with_suffix(".events.json"))
    _fake_worker(comms, sleep=True)
    comms.BUSY_EVERY_S = 0.2
    t0 = time.time()
    job.busy = lambda: "Apex is running" if time.time() - t0 > 1 else None
    try:
        job.transcribe(str(slow))
        raise AssertionError("not stopped")
    except comms.Busy:
        pass
    finally:
        comms.BUSY_EVERY_S = 3
    assert time.time() - t0 < 20 and job.proc is None
    assert job.st["recs"]["sleep"]["tries"] == 0 and not comms.comms_path(slow).exists()


def test_comms_downloads_are_checked():
    """Model and component: https only, size and SHA-256 must match the pinned values, zip paths stay inside."""
    import hashlib
    import io
    import zipfile
    import requests
    from pcs_recorder import comms
    dest = TMP / "dl" / "model.bin"
    try:
        comms.fetch("http://huggingface.co/x", dest, "0" * 64, 1)
        raise AssertionError("http accepted")
    except comms.Unavailable:
        pass
    try:
        comms.fetch("https://example.com/x", dest, "0" * 64, 1)
        raise AssertionError("other host accepted")
    except comms.Unavailable:
        pass
    body = b"model bytes"

    class R:
        url, history = "https://cdn.example/x", []
        def raise_for_status(self): pass
        def iter_content(self, n): yield body
    orig = requests.Session.get
    requests.Session.get = lambda self, *a, **k: R()
    try:
        try:
            comms.fetch("https://huggingface.co/x", dest, "0" * 64, len(body))
            raise AssertionError("wrong SHA-256 accepted")
        except comms.Unavailable:
            pass
        assert not dest.exists() and not dest.with_name("model.bin.part").exists()
        comms.fetch("https://huggingface.co/x", dest, hashlib.sha256(body).hexdigest(), len(body))
        assert dest.read_bytes() == body
    finally:
        requests.Session.get = orig
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("../evil.txt", "x")
    try:
        comms.safe_extract(zipfile.ZipFile(buf), TMP / "zx")
        raise AssertionError("path outside accepted")
    except comms.Unavailable:
        pass
    assert not (TMP / "evil.txt").exists()
    # no component pinned (an older build): says so, downloads nothing
    if comms.runtime_cmd() is None:
        try:
            getattr(comms, "_real_get_runtime", comms.get_runtime)(component={})
            raise AssertionError("no component, yet it ran")
        except comms.Unavailable as e:
            assert "isn't published" in str(e)
    # the pinned model is the turbo model's five files
    assert [n for n, *_ in comms.MODEL_FILES][-1] == "model.bin" and all(len(h) == 64 for *_, h in comms.MODEL_FILES)
    assert comms.MODEL_URL.startswith("https://huggingface.co/") and comms.MODEL_COMMIT in comms.MODEL_URL


def test_comms_component_pinned():
    """The Transcripts component is pinned to one published zip of this repo: https, a release tag the app updater can
    never take (not v..., a prerelease never "latest"), its SHA-256 and size; downloaded from github.com only."""
    import io
    import json
    import re
    import urllib.request
    from pcs_recorder import comms
    c = comms.COMPONENT
    assert c and set(c) == {"url", "sha256", "size"}
    m = re.fullmatch(r"https://github\.com/BLAKYY5/pcs-scanner/releases/download/([^/]+)/PCS-Transcripts\.zip", c["url"])
    assert m and not m.group(1).startswith("v"), c["url"]          # a v tag would build and publish an app release
    assert re.fullmatch(r"[0-9a-f]{64}", c["sha256"]) and isinstance(c["size"], int) and 10 << 20 < c["size"] < 200 << 20
    assert comms._https_ok(c["url"], ("github.com",))
    # the app's updater reads only the latest release and takes only a v<version> .exe: this release is never offered
    import pcs_core
    calls = []

    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    rel = {"tag_name": "transcripts-1", "prerelease": True, "html_url": "https://github.com/x",
           "assets": [{"name": "PCS-Transcripts.zip", "browser_download_url": c["url"], "size": c["size"]}]}
    real = urllib.request.urlopen, dict(pcs_core.BUILD)
    urllib.request.urlopen = lambda req, timeout=None: (calls.append(req.full_url), Resp(json.dumps(rel).encode()))[1]
    try:
        for b in ({"version": "1.11.0"}, {"version": "dev-5", "base": "1.11.0"}, {"version": "1.10.12"}):
            pcs_core.BUILD.clear()
            pcs_core.BUILD.update(b, repo="BLAKYY5/pcs-scanner")
            assert pcs_core.check_update() is None, b
    finally:
        urllib.request.urlopen = real[0]
        pcs_core.BUILD.clear()
        pcs_core.BUILD.update(real[1])
    assert calls and all(u.endswith("/repos/BLAKYY5/pcs-scanner/releases/latest") for u in calls)


def test_comms_first_download_after_yes_with_progress():
    """Said no: nothing is downloaded. Said yes: the first transcript downloads the component zip (github.com) and
    then the model (Hugging Face), and Settings sees how far (bytes done of the total); nothing left half-way."""
    import io
    import shutil
    import zipfile
    from pcs_recorder import comms
    comms_, job, s, idx, rec, sent = _comms_setup("comms-first-dl", consent=False)
    saved = (comms.get_runtime, comms.get_model, comms.fetch, os.environ.pop("PCS_TRANSCRIBE_PY", None),
             os.environ.pop("PCS_WHISPER_MODEL", None))
    comms.get_runtime = getattr(comms, "_real_get_runtime", comms.get_runtime)
    comms.get_model = getattr(comms, "_real_get_model", comms.get_model)
    shutil.rmtree(comms.base_dir(), ignore_errors=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("pcs-transcribe/pcs-transcribe.exe", b"MZ fake")
    got, seen = [], []

    def fake_fetch(url, dest, sha256, size, busy=None, hosts=comms.MODEL_HOSTS, progress=None):
        got.append((url, hosts))
        if url == comms.COMPONENT["url"]:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(buf.getvalue())
        if progress:
            progress(size // 2)
            seen.append(job.public()["download"])
            progress(size - size // 2)
    comms.fetch = fake_fetch
    total = comms.COMPONENT["size"] + sum(size for _, size, _ in comms.MODEL_FILES)
    try:
        assert comms.missing_bytes() == total
        # said no: the app's minute tick does nothing, nothing downloaded
        assert job.tick() is False and got == [] and job.public()["download"] is None and not job.public()["on"]
        # said yes: component first (github.com only), then the model's five files (Hugging Face)
        s.transcript_consent = True
        stop = [False]
        job.busy = lambda: "test stop" if stop[0] else None
        real_model = comms.get_model

        def model_then_stop(busy=None, progress=None):
            d = real_model(busy, progress=progress)
            stop[0] = True                                    # stop before the (fake) transcriber would start
            return d
        comms.get_model = model_then_stop
        try:
            job.transcribe(str(rec))
            raise AssertionError("should stop")
        except comms.Busy:
            pass
        assert got[0] == (comms.COMPONENT["url"], ("github.com",))
        assert [u for u, _ in got[1:]] == [comms.MODEL_URL + n for n, *_ in comms.MODEL_FILES]
        assert all(h == comms.MODEL_HOSTS for _, h in got[1:])
        assert seen[0] == {"done": comms.COMPONENT["size"] // 2, "total": total}
        assert seen[-1]["done"] < total and all(a["done"] < b["done"] for a, b in zip(seen, seen[1:]))
        assert comms.runtime_cmd() and job.public()["download"] is None and job.public()["available"]
        assert job.st["recs"][rec.stem].get("tries", 0) == 0            # a stop before the transcriber is no try
    finally:
        comms.get_runtime, comms.get_model, comms.fetch = saved[:3]
        for k, v in (("PCS_TRANSCRIBE_PY", saved[3]), ("PCS_WHISPER_MODEL", saved[4])):
            if v is not None:
                os.environ[k] = v
        shutil.rmtree(comms.base_dir(), ignore_errors=True)
    page = (Path(__file__).resolve().parent.parent / "app" / "web" / "app.js").read_text(encoding="utf-8")
    assert "tr.download" in page and "syncTranscript()" in page
    assert "t('Downloading for transcripts (first time only): {pct} % of {gb} GB.'" in page


def test_transcribe_worker_parts_and_clean_text():
    """The worker cuts long tracks at a quiet moment, fixes Apex words and drops Whisper's filler lines."""
    import numpy as np
    import pcs_transcribe as T
    rate = T.RATE
    pcm = (np.random.default_rng(1).normal(0, 3000, rate * 1500)).astype(np.int16)
    pcm[rate * 590:rate * 591] = 0                     # a quiet second inside the last 30 s of part 1
    ps = T.parts(pcm)
    assert ps[0][0] == 0 and ps[-1][1] == len(pcm) and all(a[1] == b[0] for a, b in zip(ps, ps[1:]))
    assert rate * 590 <= ps[0][1] <= rate * 591, ps[0][1] / rate
    assert len(T.parts(pcm[:rate * 200])) == 1
    assert T.fix_text("  le  Watson est a Northpad ") == "le Wattson est a North Pad"
    assert not T.keep_segment("Sous-titrage ST' 501", -0.2, 0.1, [])
    assert not T.keep_segment("Merci d'avoir regardé cette vidéo", -0.2, 0.1, [])
    assert not T.keep_segment("euh", -1.5, 0.9, [])
    assert not T.keep_segment("full", -0.2, 0.1, ["full", "full"])
    assert T.keep_segment("il est one shot", -0.3, 0.1, ["full"])
    from pcs_recorder import comms
    assert comms.is_comms_file("a.comms.json") and comms.is_comms_file("a.comms.partial.json")
    assert not comms.is_comms_file("a.scan.json")


def _fake_detector(procs, registry=None, fg=None, clock=None):
    from pcs_recorder import games
    calls = {"procs": 0, "registry": 0}

    def p():
        calls["procs"] += 1
        return dict(procs)

    def r():
        calls["registry"] += 1
        return dict(registry or {})
    d = games.Detector(procs=p, registry=r, foreground=lambda: fg, clock=clock or (lambda: 0.0))
    return d, calls


def test_games_detection():
    """Any game, not only Apex: the built-in list, Windows' game list (launchers and Java left out), the player's own
    programs, the player's "not a game" list, the full-screen fallback (off by default). One process snapshot per
    2 s for every caller, Windows' list read again only after hours."""
    from pcs_recorder import games
    clock = {"t": 100.0}
    reg = {"deadlock.exe": r"C:\Steam\Deadlock\game\bin\win64\deadlock.exe",
           "javaw.exe": r"C:\Badlion\javaw.exe", "df_launcher.exe": r"D:\Delta Force\Launcher\df_launcher.exe",
           "peak.exe": r"D:\SteamLibrary\steamapps\common\PEAK\PEAK.exe",
           "r5apex_dx12.exe": r"C:\Steam\Apex Legends\r5apex_dx12.exe"}
    procs = {4: "system", 100: "explorer.exe", 200: "chrome.exe"}
    d, calls = _fake_detector(procs, reg, clock=lambda: clock["t"])
    assert d.other() == "" and not d.apex() and d.holding() == ""
    procs[300] = "deadlock.exe"; clock["t"] += 3
    assert d.other() == "Deadlock" and d.holding() == "Deadlock" and d.last == "Deadlock"
    n = calls["procs"]
    for _ in range(5):
        d.other(); d.apex()                                    # within 2 s: the same snapshot, no new read
    assert calls["procs"] == n
    del procs[300]; procs[301] = "discovery-d.exe"; clock["t"] += 3      # The Finals (built in)
    assert d.other() == "The Finals"
    del procs[301]; procs[302] = "javaw.exe"; procs[303] = "df_launcher.exe"; clock["t"] += 3
    assert d.other() == "", "Java and launchers in Windows' list are no game"
    procs[304] = "PEAK.exe".lower(); clock["t"] += 3           # only in Windows' list
    assert d.other() == "PEAK"
    d.ignore = ["peak.exe"]; assert d.other() == ""            # Remove = never a game
    procs[305] = "mygame.exe"; clock["t"] += 3
    assert d.other() == ""
    d.extra = ["mygame.exe"]; assert d.other() == "mygame"     # Add
    d.pause = False; assert d.other() == "" and d.last == ""   # the switch off: no other game counts
    d.pause, d.extra = True, []
    procs[1] = "r5apex_dx12.exe"; clock["t"] += 3
    assert d.apex() and d.other() == "" and d.holding() == games.APEX    # Apex is never "another game"
    del procs[1]
    # full-screen fallback: off by default; never a browser or video player; on = the program in front counts
    procs[400] = "vlc.exe"; procs[401] = "indie.exe"; clock["t"] += 3
    d.foreground = lambda: 401
    assert d.other() == ""
    d.fullscreen = True
    assert d.other() == "indie"
    d.foreground = lambda: 400
    assert d.other() == ""
    d.foreground = lambda: 200                                 # chrome in front, full screen (a video)
    assert d.other() == ""
    # Windows' list: read once, again after REGISTRY_S
    assert calls["registry"] == 1
    clock["t"] += games.REGISTRY_S + 1; d.other()
    assert calls["registry"] == 2
    # a failing read is no game, never an error
    d2 = games.Detector(procs=lambda: 1 / 0, registry=lambda: 1 / 0, foreground=lambda: None)
    assert d2.other() == "" and not d2.apex()
    # program names: file names only, lower case, Apex refused
    assert games.valid_exe("Deadlock.exe") == "deadlock.exe" and games.valid_exe(r"C:\x\Game.exe") == "game.exe"
    assert games.valid_exe("r5apex.exe") is None and games.valid_exe("notepad") is None and games.valid_exe("a;b.exe") is None
    assert games.pretty("Marvel-Win64-Shipping.exe") == "Marvel Rivals"
    assert games.pretty("Strange-Win64-Shipping.exe") == "Strange"
    pub = d.public()
    assert "Deadlock" in pub["builtIn"] and any(g["exe"] == "deadlock.exe" for g in pub["games"]), pub
    assert {"exe": "peak.exe", "name": "PEAK"} in pub["ignored"]


def test_games_process_snapshot_real():
    """The real Windows process snapshot reads names only (no process opened) and finds this test's own Python."""
    from pcs_recorder import games
    if sys.platform != "win32":
        return
    names = games.process_names()
    me = names.get(os.getpid(), "")
    assert me.endswith(".exe") and "python" in me, me
    assert isinstance(games.registry_games(), dict)


def test_games_settings_old_file_loads():
    """Settings saved before Games existed load with the defaults: pause on, full-screen off, empty lists; saved
    lists are cleaned (names only, no repeats, Apex never)."""
    import json
    before = settings.SETTINGS_FILE.read_text(encoding="utf-8") if settings.SETTINGS_FILE.exists() else None
    try:
        settings.SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        settings.SETTINGS_FILE.write_text(json.dumps({"enabled": True, "keep_days": 5}), encoding="utf-8")
        s = settings.load()
        assert s.game_pause is True and s.game_fullscreen is False and s.game_exes == [] and s.game_ignore == []
        assert s.keep_days == 5
        s.game_exes = ["Foo.exe", "foo.exe", "C:/x/bar.exe", "r5apex.exe", "nope"]
        s.game_ignore = ["foo.exe", "Peak.exe"]
        settings.save(s)
        s2 = settings.load()
        assert s2.game_exes == ["foo.exe", "bar.exe"] and s2.game_ignore == ["peak.exe"], (s2.game_exes, s2.game_ignore)
    finally:
        if before is None:
            settings.SETTINGS_FILE.unlink(missing_ok=True)
        else:
            settings.SETTINGS_FILE.write_text(before, encoding="utf-8")


def test_other_game_holds_heavy_work_apex_still_records():
    """Deadlock running: nothing is recorded (only Apex is), the scan prompt doesn't show, the scan waits, nothing
    is uploaded; a running scan is stopped and goes on once the game closes. Apex is still recorded."""
    retention.INDEX_FILE.unlink(missing_ok=True)
    s = settings.load()
    s.folder = str(TMP / f"vids-{_uniq()}")
    s.enabled = True
    apex, other = {"on": False}, {"g": ""}
    hub, ui = FakeHub(), FakeUI(True)
    obs = FakeOBS(s.folder_path)
    r = Recorder(s, obs, hub, ui, fake_scan, is_apex_running=lambda: apex["on"], other_game=lambda: other["g"])
    r._final_file = lambda p, wait_s=0: p
    lines = []
    ui.activity = lines.append
    other["g"] = "Deadlock"; r.tick()
    assert not obs.rec and r.current is None, "only Apex is recorded"
    assert r.game == "Deadlock" and r.hold and "Paused while a game runs (Deadlock)" in lines, lines
    other["g"] = ""; apex["on"] = True; r.tick()
    assert obs.rec and r.status == "Recording Apex", "Apex still records"
    apex["on"] = False; other["g"] = "Deadlock"; r.tick()      # Apex closed, Deadlock opened: no prompt, scan waits
    assert not obs.rec and ui.asked == 0 and r.scan_proc is None and len(r.queue) == 1, (ui.asked, r.queue)
    key = r.queue[0]
    assert r.idx[key].status == "waiting"
    for _ in range(3):
        r.tick()
    assert r.scan_proc is None and hub.uploads == [] and not any(n[0].startswith("Scanning") for n in ui.notes)
    other["g"] = ""; r.tick()                                  # Deadlock closed: the scan starts
    assert r.scan_proc is not None and r.scan_key == key and not r.hold
    time.sleep(0.8)
    other["g"] = "The Finals"; r.tick()                       # another game starts mid-scan: stopped, first in line
    assert r.scan_proc is None and r.queue == [key] and r.status == "Paused while a game runs (The Finals)", r.status
    assert r.idx[key].status == "waiting" and hub.uploads == []
    other["g"] = ""
    for _ in range(120):
        r.tick(); time.sleep(0.5)
        if hub.uploads:
            break
    assert len(hub.uploads) == 1 and r.idx[key].status == "uploaded", (hub.uploads, vars(r.idx[key]))


def test_recorder_default_other_game_and_holding():
    """The app's Recorder asks games.other_game; a test's fake Apex alone never sees a real game. holding() is what
    the hub upload thread and YouTube ask between parts."""
    from pcs_recorder import core, games
    s = settings.Settings(folder=str(TMP / "hold"))
    r = Recorder(s, FakeOBS(Path(s.folder)), FakeHub(), FakeUI(), fake_scan)
    assert r.other_game is games.other_game
    r2 = Recorder(s, FakeOBS(Path(s.folder)), FakeHub(), FakeUI(), fake_scan, is_apex_running=lambda: False)
    assert r2.other_game() == "" and r2.holding() == ""
    r2.other_game = lambda: "Valorant"
    assert r2.holding() == "Valorant"
    r2.is_apex_running = lambda: True
    assert r2.holding() == "Apex"
    # core.game_running: Apex first, then the shared detector
    real = games.DETECTOR
    games.DETECTOR, calls = _fake_detector({7: "cs2.exe"})
    try:
        assert core.game_running() == "Counter-Strike 2" and not core.apex_running()
        games.DETECTOR.pause = False
        assert core.game_running() == ""
        games.DETECTOR, _ = _fake_detector({7: "r5apex.exe"})
        assert core.game_running() == "Apex" and core.apex_running()
    finally:
        games.DETECTOR = real


def test_youtube_and_tracks_wait_for_any_game():
    """YouTube uploads and the review track cuts wait for any game, not only Apex."""
    from pcs_recorder import youtube, tracks
    up = youtube.Uploader.__new__(youtube.Uploader)
    up.is_apex_running = lambda: "Deadlock"
    assert up._game() == "Deadlock"
    up.is_apex_running = lambda: True
    assert up._game() == "Apex"
    up.is_apex_running = lambda: ""
    assert up._game() == ""
    c = tracks.Cutter(is_apex_running=lambda: "Overwatch")
    assert c._apex() is True
    c = tracks.Cutter(is_apex_running=None)                   # default: core.game_running (no game in tests)
    assert c._apex() is False


def test_corner_messages_hidden_during_other_game():
    """While another game runs, a corner message is only written to Activity: nothing appears on the screen."""
    from pcs_recorder import games, runtime
    shown, logged = [], []

    class Root:
        def after(self, ms, fn):
            pass
    ui = runtime.UI(Root(), logged.append)
    ui.on_main = shown.append
    real = games.DETECTOR.last
    try:
        games.DETECTOR.last = "Deadlock"
        ui.notify("Scan finished", "2 games")
        assert shown == [] and logged == ["[Auto-record] Scan finished: 2 games"], (shown, logged)
        games.DETECTOR.last = ""
        ui.notify("Scan finished", "2 games")
        assert len(shown) == 1
    finally:
        games.DETECTOR.last = real


def test_no_voice_track_on_youtube_or_server_copy_without_game_sound():
    """"Game sound" off: the recording's first track is the voice app (teammates' voices). The YouTube video with
    "Game only" gets silence, and the light copy for the team server gets no sound, never that track."""
    import json
    import shutil
    import subprocess
    from pcs_recorder import serverscan, youtube
    # the arguments alone (no ffmpeg needed)
    assert youtube.game_sound_maps(["game", "discord", "mic"], "game")[-1] == "0:a:0?"
    assert youtube.game_sound_maps(["discord", "mic", "game"], "game")[-1] == "0:a:2?"
    no_game = youtube.game_sound_maps(["discord", "mic"], "game")
    assert "anullsrc" in " ".join(no_game) and not any(a.startswith("0:a") for a in no_game), no_game
    assert "amix=inputs=3" in " ".join(youtube.game_sound_maps(["game", "discord", "mic"], "mix"))
    folder = TMP / f"novoice-{_uniq()}"
    folder.mkdir()
    v = folder / "Apex Legends_v.mp4"
    assert serverscan.game_track(str(v)) == 0                                  # no events file: as before
    v.with_suffix(".events.json").write_text(json.dumps({"tracks": ["discord", "mic"]}), encoding="utf-8")
    assert serverscan.game_track(str(v)) is None
    assert not any(a.startswith("0:a") for a in serverscan.light_cmd(str(v), folder / "l.mp4", None))
    v.with_suffix(".events.json").write_text(json.dumps({"tracks": ["game", "mic"]}), encoding="utf-8")
    assert serverscan.game_track(str(v)) == 0
    if shutil.which("ffmpeg") is None:
        print("  (no ffmpeg: files not built)")
        return
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=160x90:d=4",
                    "-f", "lavfi", "-i", "sine=440:d=4", "-f", "lavfi", "-i", "sine=880:d=4",
                    "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "mpeg4", "-g", "30", "-c:a", "aac",
                    "-shortest", str(v)], check=True)

    def loud(f):
        out = subprocess.run(["ffmpeg", "-nostdin", "-i", str(f), "-map", "0:a:0", "-af", "volumedetect", "-f", "null",
                              "-"], capture_output=True, text=True).stderr
        return float(out.split("max_volume:")[1].split("dB")[0])

    def streams(f):
        return [x["codec_type"] for x in json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", str(f)],
            capture_output=True, text=True).stdout)["streams"]]
    out = folder / "yt.mp4"
    youtube.build_video([str(v)], [["discord", "mic"]], "game", out)
    assert streams(out) == ["video", "audio"] and loud(out) < -80, loud(out)   # silence, not the voice app
    youtube.build_video([str(v)], [["game", "mic"]], "game", out)
    assert loud(out) > -30                                                     # the game track as before
    light = folder / "light" / v.name
    light.parent.mkdir()
    subprocess.run(serverscan.light_cmd(str(v), light, None), check=True)
    assert streams(light) == ["video"]


def test_game_sound_off_description_and_scan_sound_check():
    """A recording without a game track: the YouTube description says it has no game sound (not "game only"), and
    the scanner's sound check skips it instead of reading track 1 (the voice app)."""
    import json
    from pcs_recorder import youtube
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_audio
    assert youtube.sound_line("game", [["game", "mic"]]) == "game only"
    assert youtube.sound_line("game", [["discord", "mic"]]).startswith("no game sound")
    assert youtube.sound_line("game", [["game"], ["discord", "mic"]]).startswith("game only (silent")
    assert youtube.sound_line("mix", [["game", "discord", "mic"]]) == "game + team comms"
    assert youtube.sound_line("game", None) == "game only"
    # "Game + comms" without everyone's yes: game + the uploader's own mic (never the call)
    assert youtube.sound_line("mic", [["game", "discord", "mic"]]) == "game + my mic"
    assert youtube.sound_line("mic", None) == "game + my mic"
    assert youtube.sound_line("mic", [["discord", "mic"]]) == "my mic only (game sound was off when recording)"
    assert youtube.sound_line("mic", [["game", "mic"], ["discord", "mic"]]) == \
        "game + my mic (my mic only where game sound was off when recording)"
    assert youtube.sound_line("mic", [["discord"]]).startswith("no game sound")
    assert youtube.sound_line("mic", [["game", "discord"]]) == "game only"                    # mic not recorded
    folder = TMP / f"gso-{_uniq()}"
    folder.mkdir()
    v = folder / "Apex Legends_x.mp4"
    assert pcs_audio.game_stream(str(v)) == 0                           # no events file: as before
    ev = v.with_suffix(".events.json")
    ev.write_text(json.dumps({"tracks": ["mic", "game"]}), encoding="utf-8")
    assert pcs_audio.game_stream(str(v)) == 1
    ev.write_text(json.dumps({"tracks": ["discord", "mic"]}), encoding="utf-8")
    assert pcs_audio.game_stream(str(v)) is None
    called = []
    real = pcs_audio.load
    pcs_audio.load = lambda *a, **k: called.append(1)
    try:
        r = pcs_audio.scan(str(v))
    finally:
        pcs_audio.load = real
    assert called == [] and "skipped" in r["error"]


def test_events_tracks_are_obs_layout_at_start():
    """events.json `tracks` is the layout OBS recorded with (set when it started), not the settings at stop: a
    change in Settings during the game must not shift the indices (the voice app sent as the player's mic, or taken
    for the game sound on YouTube)."""
    import json
    for before, change, layout in (
            ({"game_audio": True, "comms_consent": True, "discord_audio": True}, {"discord_audio": False},
             ["game", "discord", "mic"]),                         # voice app turned off mid-game
            ({"game_audio": False, "comms_consent": True, "discord_audio": True}, {"game_audio": True},
             ["discord", "mic"])):                                # game sound turned on mid-game
        retention.INDEX_FILE.unlink(missing_ok=True)
        s = settings.load()
        s.folder = str(TMP / f"vids-{_uniq()}")
        s.enabled, s.mic_audio, s.record_call = True, True, True     # the call needs its own yes (#167)
        for k, v in before.items():
            setattr(s, k, v)
        apex = {"on": False}
        obs = FakeOBS(s.folder_path)
        obs.tracks = list(layout)                                 # what the real Obs sets when it prepares OBS
        r = Recorder(s, obs, FakeHub(), FakeUI(False), fake_scan, is_apex_running=lambda: apex["on"])
        r._final_file = lambda p, wait_s=0: p
        apex["on"] = True; r.tick()
        for k, v in change.items():
            setattr(s, k, v)
        assert s.tracks() != layout
        apex["on"] = False; r.tick()
        e = list(r.idx.values())[0]
        data = json.loads(Path(e.path).with_suffix(".events.json").read_text(encoding="utf-8"))
        assert data["tracks"] == layout, (data, layout)
        if "discord" in layout:
            assert data["voice"] == "Discord"
    # through the app's real adapter (runtime.ObsAdapter wraps obs.OBS): the voice app turned off while OBS starts
    # (ensure_ready + start take up to ~50 s) must not change the layout OBS prepared with
    import types
    from pcs_recorder import runtime
    retention.INDEX_FILE.unlink(missing_ok=True)
    s = settings.load()
    s.folder = str(TMP / f"vids-{_uniq()}")
    s.enabled, s.game_audio, s.comms_consent, s.discord_audio, s.mic_audio = True, True, True, True, True
    s.record_call = True                                  # the call needs its own yes (#167)
    fake = FakeOBS(s.folder_path)
    adapter = runtime.ObsAdapter.__new__(runtime.ObsAdapter)
    adapter.s, adapter.obs, adapter.ready = s, types.SimpleNamespace(), False

    def ready():
        adapter.obs.tracks = s.tracks()              # what obs.OBS.prepare sets
        s.discord_audio = False                      # the player switches the voice app off meanwhile
    adapter.ensure_ready, adapter.start, adapter.stop = ready, fake.start, fake.stop
    assert adapter.tracks is None
    apex = {"on": False}
    r = Recorder(s, adapter, FakeHub(), FakeUI(False), fake_scan, is_apex_running=lambda: apex["on"])
    r._final_file = lambda p, wait_s=0: p
    apex["on"] = True; r.tick()
    assert adapter.tracks == ["game", "discord", "mic"] and s.tracks() == ["game", "mic"]
    apex["on"] = False; r.tick()
    e = list(r.idx.values())[0]
    assert json.loads(Path(e.path).with_suffix(".events.json").read_text(encoding="utf-8"))["tracks"] == ["game", "discord", "mic"]
    # an OBS without a layout (older stand-ins): the settings at the start, not at the stop
    retention.INDEX_FILE.unlink(missing_ok=True)
    s = settings.load()
    s.folder = str(TMP / f"vids-{_uniq()}")
    s.enabled, s.game_audio, s.comms_consent, s.discord_audio, s.mic_audio = True, True, True, True, True
    s.record_call = True                                  # the call needs its own yes (#167)
    apex = {"on": False}
    r = Recorder(s, FakeOBS(s.folder_path), FakeHub(), FakeUI(False), fake_scan, is_apex_running=lambda: apex["on"])
    r._final_file = lambda p, wait_s=0: p
    apex["on"] = True; r.tick()
    s.discord_audio = False
    apex["on"] = False; r.tick()
    e = list(r.idx.values())[0]
    assert json.loads(Path(e.path).with_suffix(".events.json").read_text(encoding="utf-8"))["tracks"] == ["game", "discord", "mic"]


def test_youtube_comms_need_everyones_yes():
    """Coach's decision 1 (15 Dec 2026): "Game + comms" puts the voice call on YouTube only when the team hub says
    every player of every game of the block said yes to it being recorded (GET /api/comms-consent: `all` for each
    game), and the uploader too. Otherwise game + the uploader's own mic, never the voice app's track: one no, a
    player who never answered, a game the hub doesn't know, an older hub (404) or the hub out of reach. The queue and
    the video description say which one was used."""
    import json
    import shutil
    import subprocess
    from pcs_recorder import youtube as Y
    # the ffmpeg arguments alone: "mic" = game + mic, never the voice app's track
    for tr in (["game", "discord", "mic"], ["discord", "game", "mic"], ["mic", "discord", "game"]):
        a = " ".join(Y.game_sound_maps(tr, "mic"))
        assert "amix=inputs=2" in a and f"[0:a:{tr.index('discord')}]" not in a, (tr, a)
        assert f"[0:a:{tr.index('game')}]" in a and f"[0:a:{tr.index('mic')}]" in a, (tr, a)
    assert Y.game_sound_maps(["game", "discord"], "mic") == ["-map", "0:v:0", "-map", "0:a:0?"]      # no mic track
    assert Y.game_sound_maps(["discord", "mic"], "mic") == ["-map", "0:v:0", "-map", "0:a:1?"]       # no game track
    only_voice = Y.game_sound_maps(["discord"], "mic")
    assert "anullsrc" in " ".join(only_voice) and not any(x.startswith("0:a") for x in only_voice)
    # game keys of the block from the hub's timings: per recording (by file name), every scanned game needs one
    doc = lambda f, who, gk: {"data": {"gameKey": gk, "uploadedBy": who, "recording": {"file": f, "jumpAt": 1.0}}}
    rows = [doc("rec-a", "Moe", "g1"), doc("rec-a", "Moe", "g2"), doc("rec-b", "Moe", "g3"), doc("rec-a", "Zed", "z9"),
            {"data": {"gameKey": "g4"}}, "junk"]
    assert Y.game_keys(rows, ["rec-a", "rec-b"], [2, 1], "Moe") == ["g1", "g2", "g3"]       # Zed's same-named file: not ours
    assert Y.game_keys(rows, ["rec-a", "rec-b"], [2, 2], "Moe") is None                     # a game not on the hub yet
    assert Y.game_keys(rows, ["rec-c"], [0], "Moe") is None and Y.game_keys("bad", ["rec-a"], [1]) is None
    assert Y.game_keys(rows, ["rec-a", "rec-b"], [2, 0], "Moe") is None                     # a recording without games
    # the hub's answers
    yes = lambda gk, *names: {"gameKey": gk, "players": [{"player": n, "record_call": True} for n in names], "all": True}
    assert Y.comms_allowed([yes("g1", "Moe", "Zed"), yes("g2", "Moe")]) == (True, [])
    one_no = {"gameKey": "g2", "players": [{"player": "Moe", "record_call": True}, {"player": "Kai", "record_call": False},
                                           {"player": "Lu", "record_call": None}], "all": False}
    assert Y.comms_allowed([yes("g1", "Moe"), one_no]) == (False, ["Kai", "Lu"])
    assert Y.comms_allowed([yes("g1", "Moe"), None]) == (False, [])                          # unknown game
    # the hub lists every player of the team in that game, both rosters (a sub from the other roster too)
    team = {"gameKey": "g1", "players": [{"player": "Moe", "record_call": True}, {"player": "Zed", "record_call": True},
                                          {"player": "Sub2", "record_call": None}], "all": False}
    assert Y.comms_allowed([team]) == (False, ["Sub2"])
    assert Y.comms_allowed([{**team, "all": True}]) == (False, ["Sub2"])                     # a listed no wins anyway
    # squad members expected in the game but without timings: listed as missing (record_call null) -> no
    gone = {"gameKey": "g1", "players": [{"player": "Moe", "record_call": True},
                                         {"player": "Kai", "record_call": None, "missing": True}], "all": False}
    assert Y.comms_allowed([gone]) == (False, ["Kai"])
    assert Y.comms_allowed([{**gone, "all": True}]) == (False, ["Kai"])
    assert Y.comms_allowed([{"gameKey": "g1", "players": [{"player": "Moe", "record_call": True, "missing": True}],
                             "all": True}]) == (False, ["Moe"])                             # missing wins over a yes
    assert Y.comms_allowed([{**yes("g1", "Moe"), "missing": 1}])[0] is False                # a count of missing ones
    assert Y.comms_allowed([{**yes("g1", "Moe"), "expected": 3}])[0] is False               # more expected than listed
    assert Y.comms_allowed([{**yes("g1", "Moe"), "missing": 0, "expected": 1}]) == (True, [])
    assert Y.comms_allowed([{"gameKey": "g1", "players": [], "all": True}]) == (False, [])   # empty list
    for bad in ("x", [], {"players": "x", "all": True}, {"players": [None], "all": True},
                {"players": [{"player": "Moe", "record_call": "yes"}], "all": True}):
        assert Y.comms_allowed([bad])[0] is False, bad                                      # malformed: a no
    assert Y.comms_allowed([]) == (False, [])
    assert Y.comms_allowed([{"gameKey": "g1", "players": [], "all": True}]) == (False, [])   # nobody listed: not a yes
    assert Y.comms_allowed([{**yes("g1", "Moe"), "all": False}])[0] is False
    # the uploader: a fake hub (timings + comms consent)
    folder = TMP / f"ytcomms-{_uniq()}"
    folder.mkdir()
    idx = {}
    for key in ("a", "b"):
        v = folder / f"rec-{key}.mp4"
        v.write_bytes(b"x")
        v.with_suffix(".scan").mkdir()
        (v.with_suffix(".scan") / (v.stem + ".scan.json")).write_text(json.dumps({"games": [{"map": "WE"}]}))
        v.with_suffix(".events.json").write_text(json.dumps({"tracks": ["game", "discord", "mic"], "events": []}))
        idx[key] = retention.Entry(path=str(v), started=time.time() - 3600, status="scanned")

    class Rec:
        current = None
    rec = Rec()
    rec.idx = idx
    s = settings.Settings(player="Moe", folder=str(folder), yt_enabled=True, yt_wait_eec=False, yt_audio="mix",
                          comms_consent=True, record_call=True, record_call_asked=True, hub_url="http://hub.test")
    up = Y.Uploader(s, rec, FakeUI(), lambda: None, lambda: False)
    hub_rows = [doc("rec-a", "Moe", "g1"), doc("rec-b", "Moe", "g2")]
    answers = {"g1": (200, yes("g1", "Moe", "Zed")), "g2": (200, yes("g2", "Moe", "Zed"))}
    asked, down = [], {"on": False}

    class R:
        def __init__(self, code, body):
            self.status_code, self.body = code, body

        def json(self):
            return self.body

    def get_json(url, path, timeout=None):
        if down["on"]:
            raise Y.hub.HubError("down", "network")
        assert path == "/api/db/timings"
        return hub_rows

    def request(url, method, path, timeout=None, **kw):
        if down["on"]:
            raise Y.hub.HubError("down", "network")
        asked.append(path)
        return R(*answers.get(path.split("gameKey=")[1], (404, {"error": "not_found"})))
    real = (Y.hub.get_json, Y.hub.request, Y.hub.get_key)
    Y.hub.get_json, Y.hub.request, Y.hub.get_key = get_json, request, lambda: "pcs_test"
    try:
        assert up.comms_sound(["a", "b"]) == {"mode": "mix", "missing": []}
        assert asked == ["/api/comms-consent?gameKey=g1", "/api/comms-consent?gameKey=g2"]
        answers["g2"] = (200, one_no)                                                  # one no, one never answered
        assert up.comms_sound(["a", "b"]) == {"mode": "mic", "why": "players", "missing": ["Kai", "Lu"]}
        answers["g2"] = (404, {"error": "not_found"})                                  # older hub / not ours
        assert up.comms_sound(["a", "b"]) == {"mode": "mic", "why": "hub", "missing": []}
        answers["g2"] = (200, yes("g2", "Moe"))
        hub_rows.pop()                                                                 # rec-b's game not on the hub
        assert up.comms_sound(["a", "b"]) == {"mode": "mic", "why": "nokey", "missing": []}
        hub_rows.append(doc("rec-b", "Moe", "g2"))
        down["on"] = True                                                              # hub out of reach
        assert up.comms_sound(["a", "b"]) == {"mode": "mic", "why": "hub", "missing": []}
        down["on"] = False
        s.record_call = False                                                          # the uploader's own no
        n = len(asked)
        assert up.comms_sound(["a", "b"]) == {"mode": "mic", "why": "own", "missing": []} and len(asked) == n
        s.record_call = True
        assert up.comms_sound(["a", "b"])["mode"] == "mix"
        # a recording of the block without a known game (failed scan, lobby only): the call can't be checked
        scan_b = Path(idx["b"].path).with_suffix(".scan") / "rec-b.scan.json"
        scan_b.write_text(json.dumps({"games": []}))
        n = len(asked)
        assert up.comms_sound(["a", "b"]) == {"mode": "mic", "why": "nogames", "missing": []} and len(asked) == n
        scan_b.write_text(json.dumps({"games": [{"map": "WE"}]}))
        # another roster's sub in the game, never answered: the fallback
        answers["g1"] = (200, {"gameKey": "g1", "all": False, "players": [{"player": "Moe", "record_call": True},
                                                                            {"player": "Sub2", "record_call": None}]})
        assert up.comms_sound(["a", "b"]) == {"mode": "mic", "why": "players", "missing": ["Sub2"]}
        # a squad member expected in the game without timings (hub lists him as missing), and an empty list
        answers["g1"] = (200, {"gameKey": "g1", "all": False, "players": [{"player": "Moe", "record_call": True},
                                                                            {"player": "Kai", "record_call": None,
                                                                             "missing": True}]})
        assert up.comms_sound(["a", "b"]) == {"mode": "mic", "why": "players", "missing": ["Kai"]}
        answers["g1"] = (200, {"gameKey": "g1", "all": True, "players": []})
        assert up.comms_sound(["a", "b"]) == {"mode": "mic", "why": "hub", "missing": []}
        answers["g1"] = (200, yes("g1", "Moe", "Zed"))
        # the queue shows it, the description says it
        up.state["a"] = {"keys": ["a", "b"], "status": "done", "sound": {"mode": "mic", "why": "players", "missing": ["Kai"]}}
        assert [b["sound"] for b in up.queue() if b["id"] == "a"] == [{"mode": "mic", "why": "players", "missing": ["Kai"]}]
        for audio, words in (("mix", "Sound: game + team comms."), ("mic", "Sound: game + my mic."), ("game", "Sound: game only.")):
            assert words in Y.describe(s, idx, ["a", "b"], [0.0, 10.0], audio=audio)[1], audio
        # a whole upload: one no -> the video is built with "mic", the state keeps why
        answers["g2"] = (200, one_no)
        built = []
        real_build = Y.build_video
        Y.build_video = lambda paths, tracks, audio, out, pieces=None: (built.append(audio), Path(out).write_bytes(b"v"), None)[2]
        real_dur = Y.duration
        Y.duration = lambda p: 10.0
        sent = []
        up._send = lambda path, title, desc, privacy=None, kind=None: (sent.append(desc), "AbCdEfGhIjK")[1]
        try:
            up.state["a"] = {"keys": ["a", "b"]}
            up._upload_block(["a", "b"])
        finally:
            Y.build_video, Y.duration = real_build, real_dur
        st = up.state["a"]
        assert st["status"] == "done" and built == ["mic"] and "Sound: game + my mic." in sent[0], (st, built)
        assert st["sound"] == {"mode": "mic", "why": "players", "missing": ["Kai", "Lu"]}
    finally:
        Y.hub.get_json, Y.hub.request, Y.hub.get_key = real
        Y.STATE_FILE.unlink(missing_ok=True)
    js = (Path(__file__).resolve().parent.parent / "app" / "web" / "app.js").read_text(encoding="utf-8")
    assert "soundNote(b.sound)" in js and "t('comms: everyone agreed')" in js and "t('your mic only: {why}'" in js
    assert "Guests in the call the hub can\\'t know about must agree too." in js
    if shutil.which("ffmpeg") is None:
        print("  (no ffmpeg: files not built)")
        return
    # the real file: game and mic silent, the voice app loud -> "mic" stays silent, "mix" carries the call
    v = folder / "three.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=160x90:d=3",
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-f", "lavfi", "-i", "sine=440:d=3",
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-map", "0:v", "-map", "1:a", "-map", "2:a",
                    "-map", "3:a", "-c:v", "mpeg4", "-c:a", "aac", "-t", "3", str(v)], check=True)

    def loud(f):
        out = subprocess.run(["ffmpeg", "-nostdin", "-i", str(f), "-map", "0:a:0", "-af", "volumedetect", "-f", "null",
                              "-"], capture_output=True, text=True).stderr
        return float(out.split("max_volume:")[1].split("dB")[0])
    out = folder / "yt.mp4"
    Y.build_video([str(v)], [["game", "discord", "mic"]], "mic", out)
    assert loud(out) < -80, loud(out)                                              # the call is not in it
    Y.build_video([str(v)], [["game", "discord", "mic"]], "mix", out)
    assert loud(out) > -30, loud(out)


def test_security_review_fixes_1_16():
    """Pre-release security review of 1.16.0 (17 Dec 2026): M1 the mic track goes only with the yes at SEND time, and a
    no deletes the tracks not sent yet; M2 hub backup dates; L1 / L2 the cleaner; L3 no error text in the scan; L4 a
    403 on one teammate file is not a refused key."""
    import json
    import re as _re
    from datetime import datetime, timedelta
    from pcs_recorder import core, hubbackup, redaction as R, teamtracks, hub as hubmod
    # M1: consent withdrawn between the scan and the upload: no mic file leaves this PC
    retention.INDEX_FILE.unlink(missing_ok=True)
    s = settings.load()
    s.folder = str(TMP / f"m1-{_uniq()}")
    s.comms_consent = s.send_mic = True
    s.folder_path.mkdir(parents=True, exist_ok=True)

    def rec(name):
        v = s.folder_path / f"Apex Legends_{name}.mp4"
        v.write_bytes(b"x")
        out = v.with_suffix(".scan")
        out.mkdir()
        (out / (v.stem + ".scan.json")).write_text('{"games": [{"map": "SP"}]}')
        (out / (v.stem + ".mic.m4a")).write_bytes(b"mic")
        return v
    v1, v2 = rec("one"), rec("two")
    out1 = v1.with_suffix(".scan")
    assert [p.name for p in core.result_files(out1)] == [v1.stem + ".scan.json"]           # left out unless told
    assert [p.name for p in core.result_files(out1, True)] == [v1.stem + ".mic.m4a", v1.stem + ".scan.json"]
    hub = FakeHub()
    r = Recorder(s, FakeOBS(s.folder_path), hub, FakeUI(), fake_scan, is_apex_running=lambda: False)
    r.idx = {"k1": retention.Entry(path=str(v1), started=time.time(), status="scanned")}
    s.send_mic = False                                                     # the no, after the scan
    r._retry_uploads()
    assert hub.uploads == [[v1.stem + ".scan.json"]], hub.uploads
    s.send_mic = True
    r.idx["k2"] = retention.Entry(path=str(v2), started=time.time(), status="scanned")
    assert r.drop_unsent_mic() == []                                       # still a yes: nothing removed
    s.comms_consent = False
    assert r.drop_unsent_mic() == [v2.stem + ".mic.m4a"]                   # not sent yet: deleted
    assert (out1 / (v1.stem + ".mic.m4a")).exists()                         # already "uploaded": the hub's to delete
    r._retry_uploads()
    assert hub.uploads[-1] == [v2.stem + ".scan.json"], hub.uploads
    # M2: the hub's backup date must be a real date, no later than tomorrow; prune is never fooled by a future name
    today = datetime(2026, 12, 17).date()
    assert hubbackup.backup_date_ok("20261217", today) and hubbackup.backup_date_ok("20261218", today)
    assert not hubbackup.backup_date_ok("20261219", today) and not hubbackup.backup_date_ok("20261399", today)
    assert not hubbackup.backup_date_ok("abcdefgh", today) and not hubbackup.backup_date_ok("", today)
    folder = TMP / f"m2-{_uniq()}"
    folder.mkdir()
    now = datetime.now()
    days = [(now - timedelta(days=d)).strftime("%Y%m%d") for d in (0, 1, 2)]
    for d in days + ["20261399", "29991231"]:
        (folder / f"pcs-hub-{d}.zip").write_bytes(b"z")
    removed = hubbackup.prune(folder, 14)                                    # no ValueError on 20261399
    left = sorted(p.name for p in folder.iterdir())
    assert all(f"pcs-hub-{d}.zip" in left for d in days), (removed, left)  # a 2999 name doesn't make them "old"
    # L1: keys and known values glued to other text are hidden
    key = "pcs_" + "K3yz" * 10 + "abc"
    for text in (f"%22{key}%22", f"{key}x", f"{key}-part", f"url=x%3D{key}"):
        assert key not in R.redact(text, machine=False) and "pcs_<key>" in R.redact(text, machine=False), text
    assert R.redact("module pcs_recorder_teamtracks_download_thing_that_is_long_enough") == \
        "module pcs_recorder_teamtracks_download_thing_that_is_long_enough"            # a name, not a key
    R.remember("ZqxBoxName", "<pc>")
    assert "ZqxBoxName" not in R.redact("host xZqxBoxNamex and ZqxBoxName_2") and "<pc>" in R.redact("aZqxBoxName")
    # L2: a long "a-a-a-...token" line is cleaned in well under 0.1 s (was quadratic)
    t0 = time.perf_counter()
    R.redact("a-" * 8192 + "token", machine=False)
    assert time.perf_counter() - t0 < 0.1, time.perf_counter() - t0
    # L3: a failing summary reader leaves only the error's type in the scan (its text can hold a path)
    src = (Path(__file__).resolve().parent.parent / "scanner" / "pcs_scan.py").read_text(encoding="utf-8")
    assert "perf['recapError'] = type(e).__name__" in src
    # L4: a 403 on one teammate file skips that file; only a 401, or a 403 on the list, is a refused key
    tt = teamtracks.TeamTracks(lambda: s, lambda: {}, lambda: False)
    real = (hubmod.request, hubmod._check)
    calls = []

    class Resp:
        def __init__(self, code, body=None):
            self.status_code, self.body = code, body or {}

        def json(self):
            return self.body
    games = {"games": [{"gameKey": "g", "jumpAt": 0.0, "tracks": [{"scan_id": 7, "player": "Zed", "jumpAt": 0.0, "size": 10}]}]}
    try:
        s.comms_consent = s.send_mic = s.mic_audio = s.share_tracks = True
        hubmod.request = lambda url, method, path, **k: (calls.append(path), Resp(200, games))[1]

        def check(r_):
            if r_.status_code >= 400:
                raise hubmod.HubError("no", "refused", r_.status_code)
        hubmod._check = check
        tt._download = lambda *a: (_ for _ in ()).throw(hubmod.HubError("forbidden", "refused", 403))
        tt.fetch_recording(str(v1))                                         # no exception: that file is skipped
        tt.now = lambda: 1000.0
        hubmod.request = lambda url, method, path, **k: Resp(403)
        refused = []
        tt._no_hub = lambda *a: refused.append(a)
        tt.todo = lambda: [("k1", str(v1))]
        tt.running = True
        tt._run()
        assert refused, "a 403 on the list is a refused key"
        refused.clear()
        hubmod.request = lambda url, method, path, **k: Resp(200, games)
        tt._download = lambda *a: (_ for _ in ()).throw(hubmod.HubError("forbidden", "refused", 403))
        tt.running = True
        tt._run()
        assert not refused, "a 403 on one file is not a refused key"
    finally:
        hubmod.request, hubmod._check = real


if __name__ == "__main__":
    sys.exit(run_all([(n, f) for n, f in list(globals().items()) if n.startswith("test_")]))
