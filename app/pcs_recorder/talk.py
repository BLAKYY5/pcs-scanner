"""Review talk: the coach's microphone and voice app recorded during a Watch together session, on the coach's PC
only, so players can hear the review again over their own recording later.

How it records, and why OBS
- The voice app (Discord, TeamSpeak…) has to be recorded on its own, without the rest of the PC's sound (the
  session's YouTube videos play on this PC). Only Windows' per-program audio capture does that. ffmpeg can't
  (it has no per-program capture: dshow gives microphones, not a program's sound), so the app's own private OBS
  is used: it already captures exactly the voice app (track "discord") and the mic (track "mic") on separate
  tracks, with the devices chosen in Settings.
- It never touches an Apex recording: talk recording refuses to start while Apex runs or is being recorded, and
  the recorder stops it (and keeps what was said) before it starts recording a game.
- OBS always writes a video too: the recording goes to its own folder (`talk/` in the data folder, never the
  recordings folder), the two sound tracks are copied out (no re-encoding) and the temporary video is deleted.
- Only with the team's consent to comms recording (`comms_consent`), and only the tracks switched on in Settings.

Everyone in the session agreed (coach's decision 7, 15 Dec 2026, privacy audit): the voice app's track records the
whole call, so talk is recorded only while every player in the Watch together session said yes to the voice call
being recorded (the hub's `recordOk`, from each one's `record_call` answer; hub with PR "review talk consent"). When
someone without that yes joins, or takes his yes back, OBS's recording is paused (nothing is written meanwhile) and
the coach sees "Talk not recorded: <name> hasn't agreed"; it goes on when he leaves or agrees. Pressing Record while
someone hasn't agreed waits: OBS starts when everyone has. A hub that doesn't say (older) = not recorded. The
coach's own mic still needs his `comms_consent`. The coach's app losing its websocket to the hub pauses talk too (it
can't know who joins meanwhile): it goes on only with the first whole session state after reconnecting that says
everyone agreed. People in the call who are not in the session are not known.

Lining the talk up with game time: a session is paused and seeked while people talk, so the clock time of the
recording is kept with a timeline of the session's state (playing, game time t at hub time at, speed, game);
`segments()` turns them into [{a0, a1, g0, g1, speed, gameKey}] (audio a0..a1 = game time g0..g1; g0 == g1 =
talk while paused at that moment). The hub keeps them with the audio (`POST /api/session-audio`). Time with the
recording paused (`gaps`) is not in the audio: audio time skips it. The upload also says when OBS wrote, in the hub's
clock (`recorded`): the hub refuses a voice track recorded while its consent timeline says someone hadn't agreed
(403 consent_gap: kept here, not sent again).
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

from . import hub
from .settings import APP_DIR

log = logging.getLogger("talk")
TALK_DIR = APP_DIR / "talk"
PENDING = TALK_DIR / "pending.json"
TRACK_KEYS = {"discord": "voice", "mic": "mic"}       # recorder track -> hub track
MIN_SEG_S = 0.3
TALK_FILENAME = "PCS talk %CCYY.%MM.%DD-%hh.%mm.%ss"


def spans(t0: float, t1: float, gaps=()) -> list[tuple[float, float, float]]:
    """The clock times OBS wrote: t0..t1 without the paused gaps [(p0, p1)] -> [(w0, w1, audio time at w0)]."""
    out, a, w = [], 0.0, t0
    for p0, p1 in sorted((max(t0, p0), min(t1, t1 if p1 is None else p1)) for p0, p1 in gaps):
        if p1 <= w:
            continue
        if p0 > w:
            out.append((w, p0, a))
            a += p0 - w
        w = max(w, p1)
    if t1 > w:
        out.append((w, t1, a))
    return out


def segments(timeline: list[dict], t0: float, t1: float, offset: float, gaps=()) -> list[dict]:
    """timeline: [{"w": this PC's clock, "playing", "t", "at" (hub clock), "speed", "gameKey"}] in order; the
    recording ran from t0 to t1 (this PC's clock), paused during `gaps` [(p0, p1)] (not in the audio); offset = hub
    clock - this PC's clock."""
    out: list[dict] = []
    written = spans(t0, t1, gaps)
    for i, e in enumerate(timeline):
        e0 = e["w"]
        e1 = timeline[i + 1]["w"] if i + 1 < len(timeline) else t1
        for s0, s1, a in written:
            w0, w1 = max(e0, s0), min(e1, s1)
            if w1 - w0 < MIN_SEG_S:
                continue
            if e["playing"]:
                g0 = e["t"] + (w0 + offset - e["at"]) * e["speed"]
                g1 = g0 + (w1 - w0) * e["speed"]
            else:
                g0 = g1 = e["t"]
            a0 = a + w0 - s0
            seg = {"a0": round(a0, 3), "a1": round(a0 + w1 - w0, 3), "g0": round(g0, 3), "g1": round(g1, 3),
                   "speed": e["speed"], "gameKey": e["gameKey"]}
            last = out[-1] if out else None
            if last and not e["playing"] and last["g0"] == last["g1"] == seg["g0"] and \
                    last["gameKey"] == seg["gameKey"] and abs(last["a1"] - seg["a0"]) < 0.01:
                last["a1"] = seg["a1"]                 # still paused at the same moment: one segment
            else:
                out.append(seg)
    return out


OLD_HUB = "Talk not recorded: the team hub doesn't say who agreed (update the hub)"
LINK_LOST = "Talk paused: connection to the hub lost"


def hold_reason(st: dict | None) -> str:
    """Why talk must not be recorded now because of who is in the session ("" = everyone there agreed): a player
    in it hasn't said yes to the voice call being recorded (coach's decision 7), or the hub doesn't say."""
    if not isinstance(st, dict) or "recordOk" not in st:
        return OLD_HUB
    if st.get("recordOk") is True:
        return ""
    names = [str(n)[:40] for n in st.get("recordMissing") or [] if n]
    if len(names) == 1:
        return f"Talk not recorded: {names[0]} hasn't agreed"
    if names:
        return f"Talk not recorded: {', '.join(names)} haven't agreed"
    return "Talk not recorded: a player hasn't agreed"


class Talk:
    """Records the review talk of the session that is open in the coach's app (one at a time)."""

    def __init__(self, rec, clock=time.time):
        self.rec, self.clock = rec, clock         # pcs_recorder.core.Recorder (its OBS adapter and settings)
        self.active = False                       # the coach asked for it (OBS may wait or be paused: `held`)
        self.recording = False                    # OBS's output started
        self.paused = False                       # OBS paused: someone in the session hasn't agreed
        self.gaps: list[list] = []                # [paused from, to (None = still)] in this PC's clock
        self.held = ""                            # hold_reason of the session now (or LINK_LOST)
        self.lost = False                         # hub link lost: wait for a whole state with recordOk
        self.sid: str | None = None
        self.t0 = 0.0
        self.timeline: list[dict] = []
        self.offset = 0.0
        self.status = ""
        self.lock = threading.Lock()

    # ------------------------------------------------------------ what can be recorded
    def tracks(self) -> list[str]:
        s = self.rec.s
        return [t for t in s.tracks() if t in TRACK_KEYS]

    def why_not(self) -> str:
        """Why talk can't be recorded now ("" = it can)."""
        s = self.rec.s
        if not s.comms_consent:
            return "Needs your team's agreement to record comms (Settings → Recording)"
        if not self.tracks():
            return "Turn on the mic or the voice app track (Settings → Recording)"
        if self.rec.current is not None or self.rec.is_apex_running():
            return "Close Apex first: talk is never recorded while Apex runs"
        return ""

    def state(self) -> dict:
        return {"active": self.active, "sid": self.sid, "why": "" if self.active else self.why_not(),
                "held": self.held if self.active else "", "recording": self.recording and not self.paused,
                "tracks": [TRACK_KEYS[t] for t in self.tracks()], "status": self.status,
                "since": self.t0 if self.active else None}

    # ------------------------------------------------------------ start / stop
    def start(self, sid: str, st: dict | None) -> dict:
        with self.lock, self.rec.lock:
            if self.active:
                return self.state()
            why = self.why_not()
            if why:
                raise RuntimeError(why)
            held = hold_reason(st)
            if not held:
                self._begin()
            self.sid, self.active, self.timeline, self.gaps, self.paused, self.lost = sid, True, [], [], False, False
            self.held, self.status = held, held or "Recording talk"
            if st:
                self.event(st)
        log.info("review talk %s", "waiting: someone in the session hasn't agreed" if held else "started")
        return self.state()

    def _begin(self) -> None:
        """OBS starts writing the talk (under the locks)."""
        obs = self.rec.obs
        obs.ensure_ready()
        c = obs.obs.c
        if c.get_record_status().output_active:
            raise RuntimeError("OBS is recording something else")
        TALK_DIR.mkdir(parents=True, exist_ok=True)
        c.set_record_directory(str(TALK_DIR))
        c.set_profile_parameter("Output", "FilenameFormatting", TALK_FILENAME)
        c.start_record()
        self.t0, self.recording = self.clock(), True

    def link_lost(self) -> None:
        """The coach's app lost its websocket to the hub: it can no longer know who joins, so talk pauses until the
        first whole session state after reconnecting says everyone agreed (`consent(st, whole=True)`)."""
        if not self.active:
            return
        self.lost = True
        self._hold(LINK_LOST)

    def consent(self, st: dict | None, whole: bool = True) -> None:
        """Who is in the session changed, or someone's answer (from watch.Watch, with each state and members push):
        pause while a player there hasn't agreed to the call being recorded, go on (or start) once everyone has.
        whole: a whole session state (not a members push); after the hub link was lost only such a state counts."""
        if not self.active or not isinstance(st, dict) or st.get("id") != self.sid:
            return
        if self.lost:
            if not whole:
                return
            self.lost = False
        self._hold(hold_reason(st))

    def _hold(self, held: str) -> None:
        """Pause (held = why) or go on / start (held = "")."""
        give_up = ""
        with self.lock, self.rec.lock:
            if not self.active or held == self.held:
                return
            self.held = held
            c = self.rec.obs.obs.c if self.recording else None
            if held:
                self.status = held
                if c is not None and not self.paused:
                    try:
                        c.pause_record()
                        self.paused = True
                        self.gaps.append([self.clock(), None])
                        log.info("review talk paused: %s", "hub link lost" if held == LINK_LOST else
                                 "someone in the session hasn't agreed")
                    except Exception as e:                 # can't pause: stop (keeps what was said with consent)
                        log.warning("review talk can't pause (%s): stopped", e)
                        give_up = held
            elif not self.recording:
                why = self.why_not()
                try:
                    if why:
                        raise RuntimeError(why)
                    self._begin()
                    self.status = "Recording talk"
                    log.info("review talk started: everyone in the session agreed")
                except Exception as e:
                    self.held = self.status = str(e) or "OBS didn't start"
                    if not why:                            # OBS may hold the talk folder: the game's again
                        self._restore(self.rec.obs.obs.c)
            elif self.paused:
                try:
                    c.resume_record()
                    self.paused = False
                    self.gaps[-1][1] = self.clock()
                    self.status = "Recording talk"
                    log.info("review talk goes on: everyone in the session agreed")
                except Exception as e:
                    log.warning("review talk can't resume (%s): stopped", e)
                    give_up = "Talk stopped: OBS didn't go on recording"
        if give_up:
            self.stop(why="consent")
            self.status = give_up

    def event(self, st: dict) -> None:
        """The session's state changed (from watch.Watch): kept to line the talk up with game time."""
        if not self.active or not st:
            return
        e = {"w": self.clock(), "playing": bool(st.get("playing")), "t": float(st.get("t") or 0),
             "at": float(st.get("at") or 0), "speed": float(st.get("speed") or 1), "gameKey": st.get("gameKey")}
        last = self.timeline[-1] if self.timeline else None
        if last and all(last[k] == e[k] for k in ("playing", "t", "at", "speed", "gameKey")):
            return
        self.timeline.append(e)

    def stop(self, offset: float | None = None, why: str = "") -> list[dict]:
        """Stop, copy the tracks out, queue them for the hub. Returns the pending uploads made.
        offset: hub clock - this PC's clock (the session's estimate; the last one known by default)."""
        offset = self.offset if offset is None else offset
        with self.lock, self.rec.lock:
            if not self.active:
                return []
            t1 = self.clock()
            if not self.recording:                    # still waiting for everyone's yes: nothing was recorded
                self.active, self.held, self.status = False, "", ""
                log.info("review talk stopped before it started (%s)", why or "by the coach")
                return []
            if self.paused and self.gaps and self.gaps[-1][1] is None:
                self.gaps[-1][1] = t1
            obs = self.rec.obs
            c = obs.obs.c
            try:
                path = c.stop_record().output_path
            finally:
                self._restore(c)
                self.active = self.recording = self.paused = False
                self.held = ""
            log.info("review talk stopped (%s)", why or "by the coach")
        made = []
        try:
            video = self._final(path)
            gaps = [tuple(g) for g in self.gaps]
            segs = segments(self.timeline, self.t0, t1, offset, gaps)
            # when OBS wrote, in the hub's clock: the hub checks it against its consent timeline (voice track)
            recorded = [[round(a + offset, 3), round(b + offset, 3)] for a, b, _ in spans(self.t0, t1, gaps)]
            order = self.rec.s.tracks()
            for t in self.tracks():
                out = TALK_DIR / f"{self.sid}-{TRACK_KEYS[t]}.m4a"
                from .core import extract_track
                extract_track(str(video), order.index(t), out)
                made.append({"session": self.sid, "track": TRACK_KEYS[t], "file": str(out), "segments": segs,
                             "recorded": recorded})
            for p in {Path(path), video, Path(path).with_suffix(".mp4")}:
                if p.parent == TALK_DIR:                 # only the temporary video this made
                    p.unlink(missing_ok=True)
        except Exception as e:
            log.exception("review talk not saved")
            self.status = f"Review talk not saved: {e}"
            return []
        add_pending(made)
        self.status = "Review talk saved: sending it to the hub" if made else ""
        return made

    def _restore(self, c) -> None:
        """The game recording's own folder and file names, as before."""
        from .obs import FILENAME
        try:
            c.set_record_directory(str(self.rec.s.folder_path))
            c.set_profile_parameter("Output", "FilenameFormatting", FILENAME)
        except Exception:
            log.exception("OBS settings not restored: they are set again when Apex starts")
            self.rec.obs.ready = False               # prepare() runs again before the next game recording

    @staticmethod
    def _final(path: str, wait_s: float = 20) -> Path:
        """The file OBS wrote, once it stopped growing (the mkv; its mp4 copy may come later)."""
        p = Path(path)
        end, last = time.time() + wait_s, -1
        while time.time() < end:
            try:
                n = p.stat().st_size
            except OSError:
                n = -1
            if n > 0 and n == last:
                return p
            last = n
            time.sleep(0.5)
        if p.exists():
            return p
        raise RuntimeError("OBS didn't write the talk recording")


# ------------------------------------------------------------ to the hub (kept until the hub took them)

def load_pending() -> list[dict]:
    try:
        d = json.loads(PENDING.read_text(encoding="utf-8"))
        return d if isinstance(d, list) else []
    except (OSError, ValueError):
        return []


def save_pending(items: list[dict]) -> None:
    TALK_DIR.mkdir(parents=True, exist_ok=True)
    tmp = PENDING.with_suffix(".part")
    tmp.write_text(json.dumps(items), encoding="utf-8")
    os.replace(tmp, PENDING)


def add_pending(items: list[dict]) -> None:
    keep = [p for p in load_pending() if (p["session"], p["track"]) not in {(i["session"], i["track"]) for i in items}]
    save_pending(keep + items)


REFUSED_CODES = (400, 403, 404, 413)


def send_pending(url: str, stop=None) -> int:
    """Upload the review talk waiting here; a file the hub took is deleted. Returns how many were sent. Files over
    50 MB go in parts (hub 0.6; resumable, `stop()` pauses between parts); a hub before 0.6 gets one request."""
    if not url or not hub.get_key():
        return 0
    items, sent = load_pending(), 0
    left = []
    for it in items:
        f = Path(it["file"])
        if not f.exists():
            continue
        if it.get("refused"):
            left.append(it)
            continue
        try:
            done = None
            if f.stat().st_size > hub.PART_FILE:      # big: in parts (Cloudflare's 100 MB limit), resumable
                fields = {"session": it["session"], "track": it["track"], "segments": it["segments"]}
                if it.get("recorded"):
                    fields["recorded"] = it["recorded"]
                done = hub.send_in_parts(url, "session-audio", f, fields, stop=stop)
            if done is None:                         # small, or a hub before 0.6: one request
                with open(f, "rb") as fh:
                    r = hub.request(url, "POST", "/api/session-audio", timeout=600,
                                    data={"session": it["session"], "track": it["track"],
                                          "segments": json.dumps(it["segments"]),
                                          **({"recorded": json.dumps(it["recorded"])} if it.get("recorded") else {})},
                                    files={"file": (f.name, fh, "audio/mp4")})
                if r.status_code in REFUSED_CODES:   # the hub won't take it: kept on this PC, not asked again
                    log.warning("hub refused review talk %s: %s", f.name, r.status_code)
                    it["refused"] = r.status_code
                    left.append(it)
                    continue
                hub._check(r)
            else:
                hub._forget_done(url, "session-audio", [f])
        except hub.HubError as e:
            if e.kind == "http" and e.status in REFUSED_CODES and e.code and e.code != "bad_checksum":
                log.warning("hub refused review talk %s: %s %s", f.name, e.status, e.code)
                it["refused"] = e.status
            else:
                log.info("review talk not sent yet: %s", e)
            left.append(it)
            continue
        f.unlink(missing_ok=True)
        sent += 1
    save_pending(left)
    return sent


def pending_count() -> int:
    return len([p for p in load_pending() if not p.get("refused")])
