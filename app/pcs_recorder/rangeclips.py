"""Firing Range snippets: a short clip around each moment the player marked (coach, 29 Nov 2026: "sometimes
impressive moves happen in 1vs1 in the firing range so yes but specifically only a quick snippet (around 30s before
the key was pressed is kept)").

A recording of the Firing Range only (no game, scan `firingRange` stretches) with hand marks (mark hotkey):
- each mark gives a piece from BEFORE_S before the key press to AFTER_S after it; pieces that overlap are joined;
- each piece is copied out of the recording (picture and sound as they are, no re-encoding): it starts on the
  keyframe at or before its start (the recordings have one every second), so it is never shorter than asked;
- saved in the "Clips" folder next to the recording, like clips made in the review player, so retention never
  touches it. Sound: the recording's own tracks except the voice-app track (teammates' voices, as for clips);
- written as .part, renamed once ffprobe reads a plausible length; then `DONE` (next to the recording, deleted with
  it) lists the clips, and the recording counts as one with no game (`core.no_game`): deleted first, as usual.
Runs in the background at low priority, one recording at a time, never while a game runs, Apex records or a scan
runs (`busy`). A cut that fails leaves the recording kept whole; it is tried again at the next start.

Lobby (coach, 5 Dec 2026, question 117: "clip only"): a recording with no game at all (the scan read it, found no game
and no kill-feed line, no Firing Range either: lobby / menus) with hand marks gets the same clips, named "Lobby clip",
then is deleted as a no-game recording. `kind()` tells the two apart.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from pathlib import Path

from . import labels

log = logging.getLogger("rangeclips")

BEFORE_S = 30.0               # kept before the key press
AFTER_S = 5.0                 # and after it
WAIT_S = 5                    # look again this often while busy
LEFT_OUT = ("discord",)       # the voice-app track: teammates' voices without their own consent (as clips.py)
NAME = "Firing Range clip"
LOBBY_NAME = "Lobby clip"
NAMES = (NAME, LOBBY_NAME)


def _quiet() -> int:
    return 0x08000000 | 0x00004000 if os.name == "nt" else 0       # no window, below-normal priority


def done_file(video: str) -> Path:
    """Written once the clips are saved; same name as the recording, so it is deleted with it."""
    return Path(video).with_suffix(".rangeclips.json")


def done(video: str) -> bool:
    try:
        return isinstance(json.loads(done_file(video).read_text(encoding="utf-8")).get("clips"), list)
    except (OSError, ValueError, AttributeError):
        return False


def events_of(video: str) -> dict:
    try:
        d = json.loads(Path(video).with_suffix(".events.json").read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def marks(events: dict) -> list[float]:
    return sorted(float(m["t"]) for m in events.get("events") or []
                  if isinstance(m, dict) and m.get("kind") == "mark" and isinstance(m.get("t"), (int, float)))


def windows(ts: list[float], dur: float | None = None) -> list[tuple[float, float]]:
    """[(from, to)] in recording seconds: BEFORE_S before each mark to AFTER_S after it, overlapping ones joined."""
    out: list[list[float]] = []
    for t in sorted(ts):
        a, b = max(0.0, t - BEFORE_S), t + AFTER_S
        if dur:
            b = min(b, dur)
        if b <= a:
            continue
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def kind(scan: dict | None) -> str | None:
    """'range' for a recording of the Firing Range only, 'lobby' for one of the lobby / menus only (the scan read
    frames: layout votes; no game, no kill-feed line outside the Firing Range), else None (games, a doubtful feed line,
    or a scan that read nothing: never clipped, kept as it is). Same rule as core.no_game."""
    if not isinstance(scan, dict) or scan.get("games"):
        return None
    perf = scan.get("perf") or {}
    try:
        lines = int(perf.get("feedLines") or 0) - int(perf.get("feedLinesFiringRange") or 0)
        votes = sum(int(v or 0) for v in (perf.get("layoutVotes") or {}).values())
    except (TypeError, ValueError, AttributeError):
        return None
    if lines > 0:
        return None
    if labels.firing_range_only(scan):
        return "range"
    return "lobby" if votes > 0 else None


def scan_of(video: str) -> dict | None:
    try:
        return json.loads((Path(video).with_suffix(".scan") / (Path(video).stem + ".scan.json")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def wanted(scan: dict | None, video: str) -> bool:
    """A recording of the Firing Range only or of the lobby only, with marks, whose clips aren't saved yet."""
    return bool(video) and kind(scan) is not None and bool(marks(events_of(video))) and not done(video)


def clip_name(video: str, a: float, b: float, name: str = NAME) -> str:
    def t(x):
        x = int(x)
        return f"{x // 3600}h{x % 3600 // 60:02d}m{x % 60:02d}s" if x >= 3600 else f"{x // 60}m{x % 60:02d}s"
    return f"{Path(video).stem} {name} {t(a)}-{t(b)}.mp4"


def audio_maps(events: dict) -> list[str]:
    tracks = [str(x) for x in events.get("tracks") or []]
    if not tracks:
        return ["-map", "0:a:0?"]
    out = []
    for i, name in enumerate(tracks):
        if name not in LEFT_OUT:
            out += ["-map", f"0:a:{i}?"]
    return out


def keyframe_at(video: str, t: float, near=None) -> float:
    """The position (file seconds) of the keyframe at or before t; t itself when none is found (ffmpeg then starts
    on the keyframe before it on its own)."""
    if t <= 0:
        return 0.0
    if near is None:
        from .youtube import keyframes_near as near
    try:
        st, kf = near(video, t)
        k = [x - st for x in kf if x - st <= t + 1e-3]
        return max(0.0, k[-1]) if k else t
    except Exception:
        return t


def cut_cmd(video: str, start: float, end: float, out: str, maps: list[str]) -> list[str]:
    cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-to", f"{end:.3f}", "-i", str(video), "-map", "0:v:0", *maps, "-c", "copy",
            "-movflags", "+faststart", "-f", "mp4", str(out)]
    return cmd


def plausible(got: float | None, start: float, end: float) -> bool:
    """ffprobe's length of a saved clip against what was asked (a stream copy may start a little earlier)."""
    want = end - start
    return got is not None and want - 1.5 <= got <= want + 21


def _run(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True, capture_output=True, timeout=600, creationflags=_quiet())


def make(video: str, *, wait_free=lambda: None, run=_run, length=None, near=None) -> list[str]:
    """Saves the clips of one recording, then writes `done_file`. -> the clips' paths. Raises when one failed
    (nothing is marked done then: the recording stays kept whole)."""
    if length is None:
        from .stitch import media_duration as length
    if not Path(video).exists():
        raise FileNotFoundError(video)
    ev = events_of(video)
    what = kind(scan_of(video))
    name = LOBBY_NAME if what == "lobby" else NAME
    dur = length(video)
    folder = Path(video).parent / "Clips"
    saved = []
    for a, b in windows(marks(ev), dur):
        wait_free()
        start = keyframe_at(video, a, near)
        final = folder / clip_name(video, a, b, name)
        if final.exists() and plausible(length(str(final)), start, b):
            saved.append(str(final))                     # made by an earlier run that stopped before the end
            continue
        if final.exists():                               # not ours to overwrite
            from .clips import free_name
            final = free_name(folder, final.name)
        folder.mkdir(parents=True, exist_ok=True)
        part = final.with_name(final.stem + ".part")
        try:
            run(cut_cmd(video, start, b, str(part), audio_maps(ev)))
            if not part.exists() or part.stat().st_size <= 0 or not plausible(length(str(part)), start, b):
                raise RuntimeError(f"the clip {final.name} came out wrong")
            os.replace(part, final)
        finally:
            part.unlink(missing_ok=True)
        saved.append(str(final))
        log.info("%s saved: %s", name, final.name)
    done_file(video).write_text(json.dumps({"clips": [Path(p).name for p in saved], "kind": what or "range",
                                            "before": BEFORE_S, "after": AFTER_S}), encoding="utf-8")
    return saved


def clean_parts(folders) -> int:
    """Unfinished clips of this module left by a stop (app closed mid-cut): only our own names."""
    n = 0
    for d in {Path(f) / "Clips" for f in folders if f}:
        try:
            for p in [q for nm in NAMES for q in d.glob(f"* {nm} *.part")]:
                try:
                    p.unlink()
                    n += 1
                except OSError:
                    pass
        except OSError:
            pass
    return n


class Worker:
    """One recording at a time, in its own thread. busy() -> a reason to wait (a game, a recording, a scan) or "";
    on_done(video, clips) once a recording's clips are saved."""

    def __init__(self, busy, on_done, make_fn=make, wait_s: float = WAIT_S):
        self.busy, self.on_done, self.make, self.wait_s = busy, on_done, make_fn, wait_s
        self.cv = threading.Condition()
        self.jobs: list[str] = []
        self.now: str | None = None
        self.failed: dict[str, str] = {}
        self.thread: threading.Thread | None = None

    def _busy(self) -> bool:
        try:
            return bool(self.busy())
        except Exception:
            return True

    def wait_free(self) -> None:
        with self.cv:
            while self._busy():
                self.cv.wait(self.wait_s)

    def add(self, video: str) -> None:
        key = os.path.normcase(os.path.abspath(video))
        with self.cv:
            if self.now == key or any(os.path.normcase(os.path.abspath(j)) == key for j in self.jobs):
                return
            self.jobs.append(video)
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._loop, daemon=True, name="rangeclips")
                self.thread.start()
            self.cv.notify_all()

    def idle(self) -> bool:
        with self.cv:
            return not self.jobs and self.now is None

    def _loop(self) -> None:
        while True:
            with self.cv:
                if not self.jobs:
                    # said under the lock: an add() right after this starts a new thread. Without it, an add() in
                    # the moment between this return and the thread's end saw a live thread and its job waited
                    # for the next app start.
                    self.thread = None
                    return
                video = self.jobs.pop(0)
                self.now = os.path.normcase(os.path.abspath(video))
            try:
                self.wait_free()
                got = self.make(video, wait_free=self.wait_free)
                self.on_done(video, got)
            except Exception as ex:
                log.warning("Firing Range clips not made for %s: %s", Path(video).name, ex)
                self.failed[self.now] = str(ex)
            finally:
                with self.cv:
                    self.now = None
                    self.cv.notify_all()
