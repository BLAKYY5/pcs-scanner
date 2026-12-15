"""Scrim blocks to the team YouTube channel: one video per player per block.

A block = the player's recordings that follow each other with less than `yt_gap_min` minutes between them
(usually one recording, several if Apex was restarted during the block). Once the block is over (no recording
for that long) and every recording in it is scanned, the recordings are joined into one video (no
re-encoding of the picture), with YouTube chapters for each game from the scan. Uploads only run while Apex
is closed and pause between chunks if it starts.

Sound on YouTube: the game only (default), or "Game + comms" (game + voice app + mic mixed) when the team agreed to
comms recording. The voice app's track (everyone in the call) goes on YouTube only when the team hub says every player
of every game of the block said yes to the call being recorded (`GET /api/comms-consent?gameKey=`, coach's decision 1,
15 Dec 2026) and the uploader said yes too; otherwise the video gets game + the uploader's own mic, never the voice
app's track (hub out of reach, an older hub, a game the hub doesn't know: the same). The other tracks never leave
the PC.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from urllib.parse import quote

from . import eec, hub, labels, retention
from .settings import APP_DIR, Settings

log = logging.getLogger("recorder.youtube")
STATE_FILE = APP_DIR / "youtube.json"
MAP_NAMES = {"WE": "World's Edge", "SP": "Storm Point", "ED": "E-District", "OL": "Olympus",
             "BM": "Broken Moon", "KC": "Kings Canyon"}
DONE_STATES = ("scanned", "uploaded")


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(st: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(st, indent=1), encoding="utf-8")


def end_of(e: retention.Entry) -> float:
    try:
        return Path(e.path).stat().st_mtime
    except OSError:
        return e.started


def blocks(idx: dict[str, retention.Entry], gap_min: int) -> list[list[str]]:
    """Recording keys grouped into blocks, oldest first. A recording of the Firing Range only (no game) is in no block:
    a training ground never goes to YouTube (coach, 26 Nov 2026), also while it waits for its clips around marks."""
    keys = sorted((k for k, e in idx.items() if e.path and not labels.firing_range_only(scan_of(e))),
                  key=lambda k: idx[k].started)
    out: list[list[str]] = []
    for k in keys:
        if out and idx[k].started - end_of(idx[out[-1][-1]]) < gap_min * 60:
            out[-1].append(k)
        else:
            out.append([k])
    return out


def is_scrim(g: dict) -> bool:
    """A scrim game for sure: the scrim drop screen was read and the scan said scrim. Older scans called every
    game without a ranked badge 'scrim' (a whole ranked session once went to YouTube that way)."""
    return g.get("mode") == "scrim" and bool(g.get("drop"))


# Automatic uploads need two proofs (coach, 15 Dec 2026: "only scrim games are published on youtube, after it is
# verified by scan that the game is indeed a scrim game (eec lobby data and matches the scanned recording) to not
# flood the channel"): a game the scan itself saw as a scrim (scrim_proof) AND the block's EEC lobby attached with
# eec.check_block == match. Upload now (by hand) skips both. Ranked can show a 20-team drop screen too, so a scrim =
# the drop screen and no ranked sign in that game (same numbers as pcs_scan.RP_DROP_READS / RP_DROP_SHARE /
# SELECT_DROP_FRAMES); checked again here on the saved scan, so scans made before that rule count the same way.
RP_DROP_READS, RP_DROP_SHARE, SELECT_DROP_FRAMES = 3, 0.05, 2
NOT_UPLOADED = "Not uploaded: "
WHY_NO_SCRIM = "the scan found no scrim game"
WHY_NO_EEC = "no EEC lobby to confirm it's a scrim"
WHY_EEC_DIFFERS = "EEC lobby doesn't match this recording"
WHY_EEC_UNSURE = "EEC lobby couldn't be checked against this recording"


def scrim_proof(g: dict) -> bool:
    """The scan's own proof of a scrim game: the scrim drop screen read, and no ranked sign in that game (RANKED on
    the loading banner, the Ranked drop-point screen, rank badges at legend select, the RP panel at the top right).
    A label set by hand is not proof."""
    if not is_scrim(g):
        return False
    if (g.get("drop") or {}).get("ranked") or g.get("rankedDrop"):
        return False
    sel, ban = g.get("select") or {}, g.get("banner") or {}
    if sel.get("ranked") or sel.get("rankedFrames", 0) >= SELECT_DROP_FRAMES:
        return False
    if ban.get("mode") == "ranked" or ban.get("rankedFrames"):
        return False
    share = g.get("rankedShare") or 0
    rp = (g.get("modeSeen") or {}).get("rpReads")
    if rp is None:
        # scans made before rpReads was saved: the RP reader runs once per HUD sample over the game's window, so
        # rankedShare x hud.samples is its read count (up to rounding). Without the sample count: the old 20 % rule.
        n = (g.get("hud") or {}).get("samples")
        if not isinstance(n, (int, float)) or n <= 0:
            return share < 0.2
        rp = round(share * n)
    if share >= RP_DROP_SHARE and rp >= RP_DROP_READS:
        return False
    return True


def scan_scrim(idx, keys: list[str]) -> bool:
    """At least one game of the block is a scrim by the scan's own proof (scrim_proof)."""
    return any(scrim_proof(g) for k in keys for g in scan_of(idx[k]).get("games", []))


def block_label(idx, keys: list[str], eec_check: dict | None = None) -> tuple[str | None, bool]:
    """(scrims / ranked / pubs / wildcard / None, set by hand?) for a block of recordings."""
    return labels.of_block([idx[k].path for k in keys], [scan_of(idx[k]) for k in keys], eec_check)


def block_games(idx, keys: list[str]) -> list[dict]:
    """The block's scanned games for eec.check_block: clock time = the jump from the dropship when the scan saw it
    (EEC's match start is about then), else the game's start."""
    out = []
    for k in keys:
        for i, g in enumerate(scan_of(idx[k]).get("games", [])):
            ld = g.get("landing") or {}
            t = ld.get("exitAtExact") or ld.get("exitAt")
            t = t if t is not None else g.get("tStart")
            if t is not None:
                out.append({"rec": k, "i": i, "at": idx[k].started + t, "map": g.get("map"), "game": g})
    return out


def check_of(idx, keys: list[str], res: dict | None) -> dict | None:
    """EEC results against the block's scans (eec.check_block), or None without results."""
    return eec.check_block(res, block_games(idx, keys)) if res else None


def scan_of(e: retention.Entry) -> dict:
    f = Path(e.path).with_suffix(".scan") / (Path(e.path).stem + ".scan.json")
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def events_of(e: retention.Entry) -> dict:
    try:
        return json.loads(Path(e.path).with_suffix(".events.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def duration(path: str) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                       capture_output=True, text=True, timeout=60, creationflags=_quiet())
    return float(r.stdout.strip() or 0)


# Firing Range minutes are cut out of the block's video (coach, 27 Nov 2026: "Yes, cut them"), from the scan's
# `firingRange` stretches, when the recording also has games. On the safe side, so no game time is lost: never within
# GAME_MARGIN_S of a game (legend select / waiting screen before it, the end after it) or MARK_MARGIN_S of a moment the
# player marked by hand, never a piece shorter than CUT_MIN_S, and each kept piece starts on the keyframe at or before
# the end of the cut (stream copy can only start on a keyframe), so a cut only ever keeps a little more.
CUT_MIN_S = 60
GAME_MARGIN_S = (150, 30)
MARK_MARGIN_S = 60


def _minus(pieces: list[tuple[float, float]], a: float, b: float) -> list[tuple[float, float]]:
    out = []
    for x, y in pieces:
        if b <= x or a >= y:
            out.append((x, y))
            continue
        if a > x:
            out.append((x, a))
        if b < y:
            out.append((b, y))
    return out


def range_cuts(scan: dict | None, events: dict | None = None) -> list[tuple[float, float]]:
    """The parts of a recording (recording seconds) left out of its YouTube video: its Firing Range stretches, only
    when the recording also has games, minus the margins around games and hand marks. Older scans (no `firingRange`):
    none."""
    scan = scan or {}
    games = [g for g in scan.get("games") or [] if isinstance(g, dict) and isinstance(g.get("tStart"), (int, float))]
    fr = [r for r in scan.get("firingRange") or [] if isinstance(r, dict)
          and isinstance(r.get("t0"), (int, float)) and isinstance(r.get("t1"), (int, float))]
    if not games or not fr:
        return []
    keep = []
    for g in games:
        end = max(float(g.get("tEndGame") or 0), float(g.get("tEnd") or 0), float(g["tStart"]))
        keep.append((float(g["tStart"]) - GAME_MARGIN_S[0], end + GAME_MARGIN_S[1]))
    for m in (events or {}).get("events") or []:
        if isinstance(m, dict) and m.get("kind") == "mark" and isinstance(m.get("t"), (int, float)):
            keep.append((m["t"] - MARK_MARGIN_S, m["t"] + MARK_MARGIN_S))
    cuts: list[tuple[float, float]] = []
    for r in fr:
        pieces = [(float(r["t0"]), float(r["t1"]))]
        for a, b in keep:
            pieces = _minus(pieces, a, b)
        cuts += [p for p in pieces if p[1] - p[0] >= CUT_MIN_S]
    return sorted(cuts)


def keyframes_near(path: str, t: float) -> tuple[float, list[float]]:
    """(the file's start time, keyframe times from 20 s before t to t), from the packets: nothing is decoded."""
    start = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=start_time", "-of", "csv=p=0", path],
                           capture_output=True, text=True, timeout=60, creationflags=_quiet()).stdout.strip()
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals",
                        f"{max(0.0, t - 20):.3f}%{t + 0.01:.3f}", "-show_entries", "packet=pts_time,flags", "-of",
                        "csv=p=0", path], capture_output=True, text=True, timeout=120, creationflags=_quiet())
    kf = []
    for line in r.stdout.splitlines():
        parts = line.strip().split(",")
        if len(parts) >= 2 and "K" in parts[1]:
            try:
                kf.append(float(parts[0]))
            except ValueError:
                pass
    try:
        st = float(start or 0)
    except ValueError:
        st = 0.0
    return st, sorted(kf)


def plan_cuts(path: str, cuts: list[tuple[float, float]], dur: float) -> list[tuple[float, float | None]] | None:
    """The kept pieces [(from, to)] of a recording (positions in the file; to None = up to its end). After each cut
    the next piece starts on the keyframe at or before the cut's end. None = nothing to cut, or no keyframe found:
    then the recording goes in whole, never with a piece missing."""
    if not cuts:
        return None
    pieces: list[tuple[float, float | None]] = []
    at = 0.0
    for a, b in cuts:
        st, kf = keyframes_near(path, b)
        if b < dur - 1:
            k = [x for x in kf if x <= b + 1e-3]
            if not k or k[-1] <= a:
                return None
            nxt = k[-1] - st                           # the keyframe, as a position in the file
        else:
            nxt = None                                 # the cut runs to the end: the recording stops at a
        if a - st - at >= 1:
            pieces.append((at, a - st))
        if nxt is None:
            return pieces or None
        at = nxt
    pieces.append((at, None))
    return pieces


def video_at(segs: list | None, off: float, t: float) -> float:
    """A recording's time t -> the block video's time. segs = [[from, to, at], ...] (the kept pieces and where each
    starts in the video) or None (the whole recording from `off`). A time inside a cut gives where the video goes on."""
    if not segs:
        return off + t
    for a, b, at in segs:
        if t < a:
            return at
        if t < b:
            return at + t - a
    a, b, at = segs[-1]
    return at + b - a


def pl(n: int, word: str) -> str:
    """'1 kill', '3 kills', '1 pt', '5 pts'."""
    plural = {"pt": "pts", "point": "points", "kill": "kills", "game": "games"}[word]
    return f"{n} {word if n == 1 else plural}"


def fmt(t: float) -> str:
    t = int(max(0, t))
    h, m, s = t // 3600, t // 60 % 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


EEC_RE = re.compile(r"^(?:https?://)?(?:www\.)?eternalesports\.club(/[\w\-./?=&%#]*)?$", re.I)


def normalize_eec(link: str) -> str | None:
    """An EEC page link (lobby, usually https://eternalesports.club/lobbies/<n>/<code>), or None."""
    link = (link or "").strip()
    m = EEC_RE.match(link)
    if not m:
        return None
    return "https://eternalesports.club" + (m.group(1) or "/")


def our_drop(g: dict) -> str | None:
    spot = next((x for x in (g.get("drop") or {}).get("spots", []) if x.get("kind") == "ours"), None)
    if not spot or not spot.get("poi"):
        return None
    words = spot["poi"].split("-")[1:] or spot["poi"].split("-")
    return " ".join(w.capitalize() for w in words)


def tags_for(s: Settings, desc: str, kind: str | None = "scrims") -> list[str]:
    tags = ["Apex Legends", kind or "", "EEC" if kind == "scrims" else "", s.yt_team or "PCS", s.player] + [m for m in MAP_NAMES.values() if m in desc]
    return [t for t in dict.fromkeys(tags) if t][:15]


def sound_line(audio: str, tracks: list | None = None) -> str:
    """What the video's description says about its sound. tracks: per recording, its audio tracks (events.json);
    a recording without a game track ("Game sound" off) is silent under "game only" (`game_sound_maps`), and has only
    the uploader's mic under "mic"."""
    if audio == "mix":
        return "game + team comms"
    if audio == "mic":                             # "Game + comms" without everyone's yes: game + the uploader's mic
        tr = [x for x in tracks or [] if x]
        no_game = [x for x in tr if "game" not in x]
        no_mic = [x for x in tr if "mic" not in x]
        if tr and len(no_game) == len(tr):
            return ("no game sound (game sound was off when recording)" if len(no_mic) == len(tr)
                    else "my mic only (game sound was off when recording)")
        if no_game:
            return "game + my mic (my mic only where game sound was off when recording)"
        if tr and len(no_mic) == len(tr):
            return "game only"
        return "game + my mic"
    missing = [t for t in tracks or [] if t and "game" not in t]
    if missing and len(missing) == len(tracks or []):
        return "no game sound (game sound was off when recording)"
    if missing:
        return "game only (silent where game sound was off when recording)"
    return "game only"


def describe(s: Settings, idx, keys: list[str], offsets: list[float], links: list[str] | None = None,
             audio: str = "game", results: dict | None = None, kind: str | None = None,
             check: dict | None = None, segments: list | None = None,
             tracks: list | None = None) -> tuple[str, str, int]:
    """Title, description with chapters, and the number of games. check (eec.check_block): EEC's drop is shown for
    the games it was compared on; where our scan says otherwise, ours follows in brackets. segments: per recording,
    the kept pieces when Firing Range minutes were cut out (`video_at`), else None."""
    games, marks = [], []
    by_game = {(x["rec"], x["i"]): x for x in (check or {}).get("games", [])}
    for ki, (k, off) in enumerate(zip(keys, offsets)):
        segs = segments[ki] if segments and ki < len(segments) else None
        for gi, g in enumerate(scan_of(idx[k]).get("games", [])):
            if g.get("tStart") is not None:
                drop = our_drop(g)
                x = by_game.get((k, gi))
                if x and x.get("eecDrop"):
                    drop = x["eecDrop"] + (f" (scan: {x['ourDrop']})" if x.get("check") == "different" else "")
                games.append((video_at(segs, off, g["tStart"]), g.get("map"), "scrim" if is_scrim(g) else ("ranked" if g.get("mode") == "ranked" else "unknown"), drop,
                              idx[k].started + g["tStart"]))
        for m in events_of(idx[k]).get("events", []):
            if m.get("kind") == "mark":
                marks.append(video_at(segs, off, m["t"]))
    games.sort(key=lambda x: x[0])
    start = dt.datetime.fromtimestamp(idx[keys[0]].started)
    team = s.yt_team or "PCS"
    player = s.player or "Player"
    maps = ", ".join(dict.fromkeys(MAP_NAMES.get(g[1], g[1] or "?") for g in games)) or "no game found"
    scrim = any(g[2] == "scrim" for g in games)
    kind = kind or ("scrims" if scrim else None)            # the label set in the app wins over the scan
    scrim = kind == "scrims"
    word = labels.TITLE.get(kind, "Session")
    standing = f" · {eec.ordinal(results['standing'])}/{results['teams']}, {pl(results['pts'], 'pt')}" if results else ""
    title = (f"{word} {start:%d.%m.%Y %H:%M} · {team} · {player} POV{standing} · "
             f"{len(games)} game{'s' if len(games) != 1 else ''} ({maps})")[:100]

    per_game = {}
    if results:
        for i, g in enumerate(games):
            r = eec.match_game(results, g[4], i)
            if r:
                per_game[i + 1] = r

    def label(i, g):
        r = per_game.get(i)
        return (f"Game {i} · {MAP_NAMES.get(g[1], g[1] or '?')}" + (f" · {g[3]}" if g[3] else "") +
                (f" · {eec.ordinal(r['place'])}, {pl(r['pts'], 'pt')}" if r else ""))
    # YouTube chapters: start at 0:00, ascending, at least 10 s apart, at least 3 of them
    chapters = [(0.0, "Lobby")]
    for i, g in enumerate(games, 1):
        if g[0] - chapters[-1][0] >= 10:
            chapters.append((g[0], label(i, g)))
        elif len(chapters) == 1:
            chapters[0] = (0.0, label(i, g))               # the recording starts right at the game
    lines = [f"{team} · {player} POV · {'EEC scrims' if scrim else (word + ' session' if kind else 'Apex session')} · {start:%A %d %B %Y, %H:%M}"]
    if results:
        n = len(results.get("games", []))
        lines.append(f"Result: {eec.ordinal(results['standing'])}{' (tied)' if results.get('tied') else ''} of "
                     f"{results['teams']} · {pl(results['pts'], 'point')} · "
                     f"{pl(results['kills'], 'kill')} · {pl(n, 'game')} (ALGS scoring)")
        if results.get("standing", 1) > 1 and results.get("leader"):
            lines.append(f"Lobby winner: {results['leader']['team']}, {pl(results['leader']['pts'], 'point')}")
    if links:
        lines += [("EEC lobby: " if len(links) == 1 else "EEC lobbies: ") + "  ".join(links)]
    lines.append("")
    if len(chapters) >= 3:
        lines += [f"{fmt(t)} {name}" for t, name in chapters] + [""]
    elif games:
        lines += [f"{fmt(g[0])} {label(i, g)}" for i, g in enumerate(games, 1)] + [""]
    if results and results.get("games"):
        lines += ["Games: " + " · ".join(f"G{r['game']} {eec.ordinal(r['place'])} ({pl(r['pts'], 'pt')}, {pl(r['kills'], 'kill')})"
                                         for r in results["games"]), ""]
    if marks:
        lines += ["Marked moments: " + ", ".join(fmt(t) for t in sorted(marks)), ""]
    lines.append("Sound: " + sound_line(audio, tracks) + ".")
    lines.append("Recorded and uploaded by PCS Scanner.")
    return title, "\n".join(lines), len(games)


SILENCE = ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]


def game_sound_maps(tr: list[str], audio: str) -> list[str]:
    """ffmpeg arguments after the recording's own `-i`: the picture and the one sound track of the video.
    "game" = the game track only. A recording made with "Game sound" off has no game track: then the sound is
    silence, never another track (track 1 would be the voice app: teammates' voices on YouTube under "game only").
    "mix" = every track mixed (only offered with the team's comms consent, and only used when every player of the
    block's games said yes to the voice call being recorded: `comms_allowed`).
    "mic" = the game and the player's own mic mixed, never the voice app's track ("Game + comms" without everyone's
    yes); no game track = the mic alone, neither = silence."""
    n = max(1, len(tr))
    if audio == "mic":
        pick = [i for i, name in enumerate(tr) if name in ("game", "mic")]
        if not pick:
            return SILENCE + ["-map", "0:v:0", "-map", "1:a:0", "-shortest"]
        if len(pick) == 1:
            return ["-map", "0:v:0", "-map", f"0:a:{pick[0]}?"]
        return ["-map", "0:v:0", "-filter_complex", "".join(f"[0:a:{k}]" for k in pick) +
                f"amix=inputs={len(pick)}:duration=longest:normalize=0[a]", "-map", "[a]"]
    if audio == "mix" and n > 1:
        return ["-map", "0:v:0", "-filter_complex", "".join(f"[0:a:{k}]" for k in range(n)) +
                f"amix=inputs={n}:duration=longest:normalize=0[a]", "-map", "[a]"]
    if tr and "game" not in tr:
        return SILENCE + ["-map", "0:v:0", "-map", "1:a:0", "-shortest"]
    return ["-map", "0:v:0", "-map", f"0:a:{tr.index('game') if 'game' in tr else 0}?"]


def game_keys(rows, stems: list[str], counts: list[int], me: str = "") -> list[str] | None:
    """The team hub's `timings` documents (`GET /api/db/timings`: one per game and player, `gameKey`, `uploadedBy`,
    `recording.file` = the recording's name without extension) -> the game keys of the block's games, or None when a
    scanned game of one of our recordings has none (not on the hub yet: then nobody can say everyone agreed).
    stems: our recordings' file names; counts: their scanned games (0 = failed scan, lobby only...: None, as the call
    in it can't be checked). Two players' recordings with the same name: only the documents of this player (`me`)
    count."""
    from .squadpaths import slug
    docs = []
    for row in rows if isinstance(rows, list) else []:
        d = row.get("data") if isinstance(row, dict) else None
        rec = d.get("recording") if isinstance(d, dict) and isinstance(d.get("recording"), dict) else {}
        if isinstance(d, dict) and d.get("gameKey") and rec.get("file"):
            docs.append((str(rec["file"]), str(d.get("uploadedBy") or ""), str(d["gameKey"])))
    out = []
    for stem, n in zip(stems, counts):
        mine = [x for x in docs if x[0] == stem]
        if len({slug(x[1]) for x in mine}) > 1:
            mine = [x for x in mine if me and slug(x[1]) == slug(me)]
        got = list(dict.fromkeys(x[2] for x in mine))
        if n <= 0 or len(got) < n:                 # a recording without a known game: its call can't be checked
            return None
        out += got
    return list(dict.fromkeys(out)) or None


def comms_allowed(answers: list) -> tuple[bool, list[str]]:
    """The hub's `GET /api/comms-consent` answer for each game of the block (None = not known: hub down, older hub,
    not a game of ours) -> (every player of every game said yes to the voice call being recorded, the names of those
    who said no or never answered). Anything not a clear yes is a no: a listed player whose record_call isn't exactly
    true or who is marked `missing` (expected in the game, no timings), a count of expected players above the list, an
    empty list, a malformed answer. Guests the hub doesn't know about are not in it (the setting's text says so)."""
    ok, missing = bool(answers), []
    for a in answers:
        players = a.get("players") if isinstance(a, dict) and isinstance(a.get("players"), list) else []
        if not isinstance(a, dict) or a.get("all") is not True or not players:
            ok = False
        for k in ("expected", "count", "squad", "squadSize", "missing"):   # more players expected than listed
            n = a.get(k) if isinstance(a, dict) else None
            if (isinstance(n, int) and not isinstance(n, bool) and n > (0 if k == "missing" else len(players))) or \
                    (k == "missing" and n not in (None, 0, False, [])):
                ok = False
        for p in players:
            if not isinstance(p, dict) or p.get("record_call") is not True or p.get("missing"):
                ok = False
                name = str((p or {}).get("player") or "?") if isinstance(p, dict) else "?"
                if name not in missing:
                    missing.append(name)
    return ok, missing


def build_video(paths: list[str], tracks: list[list[str]], audio: str, out: Path,
                pieces: list | None = None) -> list | None:
    """Join the block's recordings into one file with a single sound track (game, or the mix).
    The picture is copied as is; only the sound is encoded (seconds per hour of video).
    pieces (per recording, `plan_cuts`; None = whole): only those parts of a recording go in (Firing Range cut out).
    -> None without pieces, else per recording [[from, to, at], ...] (file positions, and the video time of `from`),
    from the parts' own lengths."""
    tmp_dir = out.parent / (out.stem + ".parts")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    parts, segs, at = [], [], 0.0
    for i, (p, tr) in enumerate(zip(paths, tracks)):
        cut = pieces[i] if pieces and i < len(pieces) else None
        rec_segs = []
        for j, (a, b) in enumerate(cut or [(0.0, None)]):
            part = tmp_dir / f"part{i}-{j}.mp4"
            cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y"]
            if cut:                                    # a is a keyframe (plan_cuts): stream copy starts right there
                cmd += (["-ss", f"{a:.3f}"] if a > 0 else []) + (["-to", f"{b:.3f}"] if b is not None else [])
            cmd += ["-i", p]
            cmd += game_sound_maps(tr, audio)
            cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(part)]
            subprocess.run(cmd, check=True, capture_output=True, timeout=3600, creationflags=_quiet())
            parts.append(part)
            if pieces:
                d = duration(str(part))
                rec_segs.append([round(a, 3), round(a + d, 3), round(at, 3)])
                at += d
        segs.append(rec_segs)
    if len(parts) == 1:
        shutil.move(str(parts[0]), out)
    else:
        lst = tmp_dir / "list.txt"
        lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8")
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
                        "-c", "copy", "-movflags", "+faststart", str(out)], check=True, capture_output=True,
                       timeout=3600, creationflags=_quiet())
    shutil.rmtree(tmp_dir, ignore_errors=True)
    return segs if pieces else None


class Uploader:
    """Called from the recorder loop while Apex is closed; the work itself runs in its own thread."""

    def __init__(self, s: Settings, rec, ui, service, is_apex_running, clock=time.time):
        self.s, self.rec, self.ui = s, rec, ui
        self.service = service                    # () -> YouTube API client, or None when not signed in
        self.is_apex_running, self.clock = is_apex_running, clock
        self.state = load_state()
        # an upload cut by quitting the app: judge that block again (it isn't on YouTube; YouTube drops
        # unfinished uploads), instead of leaving it "uploading" forever
        for st in self.state.values():
            if st.get("status") in ("waiting", "uploading"):
                st["status"] = "requested" if st.get("requested") else None
        self.thread: threading.Thread | None = None
        self.told_signin = False
        self.status = ""
        self.night = None                          # night.Night: when uploads may run, keeps the PC awake

    def _set(self, bid: str, **kw) -> dict:
        """Update a block's state, keeping what the player added (EEC links) and what was already asked."""
        keep = {k: v for k, v in self.state.get(bid, {}).items() if k in ("eec", "eec_res", "eec_rejected", "asked", "hub_tried", "custom_title", "privacy")}
        self.state[bid] = {**keep, **kw}
        return self.state[bid]

    # ---------------------------------------------------------- EEC lobby links
    def set_links(self, key: str, links: list[str]) -> list[str]:
        """The EEC lobby link(s) of the block this recording belongs to (shown in the video description)."""
        good = [normalize_eec(l) for l in links]
        good = [l for l in dict.fromkeys(good) if l]
        for keys in blocks(self.rec.idx, self.s.yt_gap_min):
            if key in keys:
                st = self.state.setdefault(keys[0], {"keys": keys})
                if st.get("status") in ("uploading", "done"):
                    raise RuntimeError("This block is already on YouTube; the link can't be added any more")
                st["eec"] = good
                save_state(self.state)
                return good
        raise RuntimeError("Recording not found")

    def add_results(self, lobby: dict) -> dict:
        """EEC lobby results (export file or hub): attached to the block played at that time."""
        res = eec.results(lobby, self.s.yt_team)
        if not res:
            raise RuntimeError(f"Team \"{self.s.yt_team}\" isn't in this lobby (check the team name in Settings → YouTube)")
        starts = [g["start"] for g in lobby["games"] if g.get("start")]
        idx = self.rec.idx
        refused = []
        for keys in blocks(idx, self.s.yt_gap_min):
            b0, b1 = idx[keys[0]].started, end_of(idx[keys[-1]])
            if not starts or b0 - 1800 <= min(starts) <= b1 + 600:
                chk = check_of(idx, keys, res)
                if chk and chk["verdict"] == "mismatch":       # e.g. a tournament the same evening: not this lobby
                    refused.append(chk["why"])
                    self._reject(keys, res, chk)
                    continue
                st = self.state.setdefault(keys[0], {"keys": keys})
                if st.get("status") in ("uploading", "done"):
                    raise RuntimeError("That block is already on YouTube")
                st["eec_res"] = res
                if res.get("url") and res["url"] not in st.get("eec", []):
                    st["eec"] = st.get("eec", []) + [res["url"]]
                if st.get("status") == "skipped" and not st.get("by_hand"):
                    st["status"] = None                    # skipped for want of EEC proof: judged again with it
                save_state(self.state)
                return {"block": keys, **res, "check": chk}
        if refused:
            raise RuntimeError(f"This lobby doesn't match your games: {refused[0]}")
        raise RuntimeError("None of your recordings was made while this lobby was played")

    def _reject(self, keys: list[str], res: dict, chk: dict) -> None:
        """Keep why a lobby was not taken for this block (shown in the queue, never used for it)."""
        st = self.state.setdefault(keys[0], {"keys": keys})
        rej = [r for r in st.get("eec_rejected", []) if r.get("url") != res.get("url")]
        st["eec_rejected"] = (rej + [{"url": res.get("url", ""), "why": chk["why"]}])[-5:]
        save_state(self.state)

    @staticmethod
    def _eec_why(st: dict, chk: dict | None) -> str:
        """Why the block's EEC lobby doesn't confirm it (plain words for the queue)."""
        if (chk and chk["verdict"] == "mismatch") or st.get("eec_rejected"):
            return WHY_EEC_DIFFERS
        if chk:                                            # lobby attached, nothing to decide on (e.g. no drops)
            return WHY_EEC_UNSURE
        return WHY_NO_EEC

    def usable(self, keys: list[str]) -> tuple[dict | None, dict | None]:
        """(EEC results to use for this block, the check against its scans): no results when the drops say the
        lobby is another one."""
        res = self.state.get(keys[0], {}).get("eec_res")
        chk = check_of(self.rec.idx, keys, res)
        return (None if chk and chk["verdict"] == "mismatch" else res), chk

    def check_of_key(self, key: str) -> dict | None:
        """The EEC check of the block this recording belongs to (None without results)."""
        for keys in blocks(self.rec.idx, self.s.yt_gap_min):
            if key in keys:
                return self.usable(keys)[1]
        return None

    def results_of(self, key: str) -> dict | None:
        for keys in blocks(self.rec.idx, self.s.yt_gap_min):
            if key in keys:
                return self.usable(keys)[0]
        return None

    def _try_hub(self, keys: list[str]) -> None:
        """The coach may already have imported the lobby on the team hub: take the results from there."""
        st = self.state.get(keys[0], {})
        if not self.s.hub_url or st.get("eec_res") or self.clock() - st.get("hub_tried", 0) < 600:
            return
        self.state.setdefault(keys[0], {"keys": keys})["hub_tried"] = self.clock()
        try:
            found = eec.hub_candidates(self.s.hub_url, self.s.yt_team, self.rec.idx[keys[0]].started,
                                       end_of(self.rec.idx[keys[-1]]))
        except Exception as e:
            log.info("hub results not available: %s", e)
            return
        res = None
        for r in found:                    # the first lobby whose drops don't say it's another one
            chk = check_of(self.rec.idx, keys, r)
            if chk and chk["verdict"] == "mismatch":
                self._reject(keys, r, chk)
                continue
            res = r
            break
        if res:
            st = self.state[keys[0]]
            st["eec_res"] = res
            if res.get("url") and res["url"] not in st.get("eec", []):
                st["eec"] = st.get("eec", []) + [res["url"]]
        save_state(self.state)

    def links_of(self, key: str) -> list[str]:
        for keys in blocks(self.rec.idx, self.s.yt_gap_min):
            if key in keys:
                return self.state.get(keys[0], {}).get("eec", [])
        return []

    # blocks still waiting for YouTube: their recordings must not be cleaned up yet
    def protected(self) -> set[str]:
        return {k for b in self.state.values() if b.get("status") in ("waiting", "uploading", "waiting-retry", "requested")
                for k in b.get("keys", [])}

    def ready_blocks(self) -> list[list[str]]:
        idx = self.rec.idx
        out = []
        all_blocks = blocks(idx, self.s.yt_gap_min)
        for i, keys in enumerate(all_blocks):
            bid = keys[0]
            st = self.state.get(bid, {})
            requested = st.get("status") == "requested"
            if st.get("status") in ("done", "skipped", "failed", "waiting", "uploading") and st.get("keys") == keys:
                continue
            if st.get("next", 0) > self.clock():
                continue                                   # failed recently: try again later
            if not requested and idx[keys[0]].started < self.s.yt_since:
                continue                                   # recorded before YouTube upload was turned on
            if self.rec.current is not None and i == len(all_blocks) - 1:
                continue                                   # the block is still being played
            if self.clock() - end_of(idx[keys[-1]]) < self.s.yt_gap_min * 60:
                continue                                   # might still continue
            ok_states = DONE_STATES + (("skipped",) if requested else ())
            if any(idx[k].status not in ok_states for k in keys):
                if all(idx[k].status in ("skipped", "failed") for k in keys):
                    self._set(bid, keys=keys, status="skipped", why="not scanned")
                continue                                   # wait for the scans (they give the chapters)
            kind, by_hand = block_label(idx, keys, self.usable(keys)[1])
            if not requested and self.s.yt_scrims_only and by_hand and kind != "scrims":
                self._set(bid, keys=keys, status="skipped", why=f"labelled {kind}")
                save_state(self.state)
                continue                                   # labelled by hand: no need to ask for EEC results
            verify = self.s.yt_eec_verified and not requested
            if verify and not scan_scrim(idx, keys):       # ranked, pubs, Wildcard: never uploaded by themselves
                self._set(bid, keys=keys, status="skipped", why=NOT_UPLOADED + WHY_NO_SCRIM)
                save_state(self.state)
                continue                                   # no need to ask for EEC results either
            self._try_hub(keys)
            st = self.state.get(bid, {})
            res, chk = self.usable(keys)
            kind, by_hand = block_label(idx, keys, chk)
            matched = bool(chk and chk["verdict"] == "match")
            have = matched if verify else (st.get("eec") or st.get("eec_res"))
            if self.s.yt_wait_eec and not have and not requested:
                waited = self.clock() - end_of(idx[keys[-1]])
                if waited < self.s.yt_wait_eec_h * 3600:
                    if not st.get("asked"):
                        self._set(bid, keys=keys, status=st.get("status"), asked=True)
                        save_state(self.state)
                        self.ui.notify("EEC lobby link for YouTube", "Add your last scrim block's EEC results: drop the "
                                       "lobby's export file (Download button on the EEC lobby page) on the app, or "
                                       "paste the lobby link (Recordings → EEC). The upload waits for it up to "
                                       f"{self.s.yt_wait_eec_h} h.", sticky=True, action="eeclink")
                    continue                               # waiting for the link (at most yt_wait_eec_h)
            if verify and not matched:                     # waited long enough: not proven, not uploaded
                self._set(bid, keys=keys, status="skipped", why=NOT_UPLOADED + self._eec_why(st, chk))
                save_state(self.state)
                continue
            if not requested and self.s.yt_scrims_only and kind != "scrims" and not res:
                self._set(bid, keys=keys, status="skipped", why="no scrim game")
                save_state(self.state)
                continue
            out.append(keys)
        # blocks asked for by hand go first
        out.sort(key=lambda ks: self.state.get(ks[0], {}).get("status") != "requested")
        return out

    # ---------------------------------------------------------- the video's place on the team hub (Watch together)
    HUB_BACKOFF = (60, 120, 240, 480, 900)        # same as the scan results: 1, 2, 4, 8 min, then every 15 min

    def video_mapping(self, bid: str) -> dict | None:
        """What the hub needs to play this block's video for each game: the video, and which recordings it holds
        at what offsets (with each game's jump time from the scans, for reference). None = can't be told."""
        st = self.state.get(bid, {})
        keys, vid = st.get("keys") or [], st.get("video")
        idx = self.rec.idx
        if st.get("status") != "done" or not vid or not keys or any(k not in idx or not idx[k].path for k in keys):
            return None
        offs, durs = st.get("offsets"), st.get("durations")
        if not offs or len(offs) != len(keys) or not durs or len(durs) != len(keys):
            try:                                   # uploaded by an older version: the recordings tell
                durs = [duration(idx[k].path) for k in keys]
            except Exception:
                return None
            offs = [sum(durs[:i]) for i in range(len(keys))]
        segments = st.get("segments") if isinstance(st.get("segments"), list) and len(st["segments"]) == len(keys) else None
        recs, games = [], []
        for ki, (k, off, d) in enumerate(zip(keys, offs, durs)):
            name = Path(idx[k].path).stem
            segs = segments[ki] if segments else None
            r = {"file": name, "offset": round(off, 3), "duration": round(d, 3)}
            if segs:                                   # Firing Range cut out: which parts of the recording, where
                r["offset"] = round(max(0.0, segs[0][2] - segs[0][0]), 3)   # right for the first part (hubs before segments)
                r["segments"] = [[round(a, 3), round(b, 3), round(at, 3)] for a, b, at in segs]
            recs.append(r)
            for g in scan_of(idx[k]).get("games", []):
                ld = g.get("landing") or {}
                jump = ld.get("exitAtExact") or ld.get("exitAt")
                if jump is not None:
                    games.append({"file": name, "jumpAt": round(jump, 3), "videoAt": round(video_at(segs, off, jump), 3)})
        return {"video": vid, "privacy": st.get("privacy_used") or st.get("privacy") or self.s.yt_privacy,
                "title": st.get("title") or "", "duration": round(sum(durs), 3), "recordings": recs, "games": games}

    def send_to_hub(self) -> int:
        """Blocks on YouTube whose video the hub doesn't know yet: told to the hub. No hub (or no key): nothing,
        silently. Refused key: waits for a new key or address; 429: Retry-After; network or hub errors: backoff.
        A hub from before 0.5 (404): asked again after 6 h. Returns how many were sent."""
        from . import hub
        url = self.s.hub_url
        if not url or not hub.get_key():
            return 0
        now = self.clock()
        if url != getattr(self, "hub_url_tried", url):
            self.hub_next, self.hub_fails = 0.0, 0
        if now < getattr(self, "hub_next", 0.0):
            return 0
        sent = 0
        for bid, st in sorted(self.state.items(), key=lambda x: x[1].get("at") or 0):
            if st.get("status") != "done" or not st.get("video") or st.get("hub_video") in ("sent", "gone", "refused") \
                    or st.get("hub_video_next", 0) > now:
                continue
            m = self.video_mapping(bid)
            if m is None:
                st["hub_video"] = "gone"           # recordings deleted: nothing to tell
                save_state(self.state)
                continue
            try:
                r = hub.request(url, "POST", "/api/videos", json=m, timeout=10)
                if r.status_code == 404:          # an older hub: ask again later
                    st["hub_video_next"] = now + 6 * 3600
                    save_state(self.state)
                    continue
                hub._check(r)
            except hub.HubError as e:
                self.hub_url_tried = url
                if e.kind == "http" and 400 <= e.status < 500:
                    st["hub_video"] = "refused"   # the hub said no to this one: not asked again
                    save_state(self.state)
                    log.info("hub refused the video of block %s: %s", bid, e)
                    continue
                if e.kind in ("network", "http"):
                    self.hub_fails = getattr(self, "hub_fails", 0) + 1
                    self.hub_next = now + self.HUB_BACKOFF[min(self.hub_fails, len(self.HUB_BACKOFF)) - 1]
                log.info("video not sent to the hub yet: %s", e)
                return sent
            st["hub_video"] = "sent"
            st.pop("hub_video_next", None)
            save_state(self.state)
            self.hub_fails, self.hub_next = 0, 0.0
            sent += 1
        return sent

    def _game(self) -> str:
        """The game that holds uploads ("" = none): `is_apex_running` may give True (Apex) or a game's name."""
        g = self.is_apex_running()
        return "" if not g else ("Apex" if g is True else str(g))

    def tick(self) -> None:
        if self.is_apex_running():
            return
        try:
            self.send_to_hub()
        except Exception:
            log.exception("sending videos to the hub failed")
        if not self.s.yt_enabled or (self.thread and self.thread.is_alive()):
            return
        ready = self.ready_blocks()
        if not ready:
            return
        if self.night and not self.night.upload_allowed():
            # "Upload now" in the app doesn't wait for the night
            ready = [ks for ks in ready if self.state.get(ks[0], {}).get("status") == "requested"]
            if not ready:
                return
        if self.service() is None:
            if not self.told_signin:
                self.told_signin = True
                self.ui.notify("YouTube upload waiting", "Sign in to the team YouTube channel once (Settings → "
                               "YouTube) and your scrim blocks are uploaded by themselves.", sticky=True, action="ytsignin")
            return
        self.told_signin = False
        keys = ready[0]
        self._set(keys[0], keys=keys, status="waiting")
        save_state(self.state)
        self.thread = threading.Thread(target=self._upload_block, args=(keys,), daemon=True, name="youtube")
        self.thread.start()

    def _upload_block(self, keys: list[str]) -> None:
        bid = keys[0]
        st = self.state[bid]
        idx = self.rec.idx
        out = Path(self.s.folder_path) / f"youtube-{bid}.mp4"
        if self.night:
            self.night.uploading(True)
        try:
            paths = [idx[k].path for k in keys]
            tracks = [events_of(idx[k]).get("tracks") or ["game"] for k in keys]
            audio = self.s.yt_audio if self.s.comms_consent else "game"
            if audio == "mix":                           # the voice call only with everyone's yes (decision 1)
                st["sound"] = self.comms_sound(keys)
                audio = st["sound"]["mode"]
            else:
                st.pop("sound", None)
            self.status = "Preparing the YouTube video"
            offsets, durations, t = [], [], 0.0
            for p in paths:
                offsets.append(t)
                durations.append(duration(p))
                t += durations[-1]
            # Firing Range minutes of recordings that also have games: left out of the video (plan_cuts)
            pieces = [plan_cuts(p, range_cuts(scan_of(idx[k]), events_of(idx[k])), d)
                      for k, p, d in zip(keys, paths, durations)]
            segments = None
            if any(pieces):
                segments = build_video(paths, tracks, audio, out, pieces)
                offsets = [sg[0][2] if sg else 0.0 for sg in segments]
                durations = [sum(b - a for a, b, _ in sg) for sg in segments]
            res, chk = self.usable(keys)
            kind, _ = block_label(idx, keys, chk)
            links = st.get("eec", [])
            if chk and chk["verdict"] == "mismatch":        # the lobby the drops refused isn't linked either
                links = [l for l in links if l != chk.get("lobby")]
            title, desc, n_games = describe(self.s, idx, keys, offsets, links=links, audio=audio,
                                            results=res, kind=kind, check=chk, segments=segments, tracks=tracks)
            title = (st.get("custom_title") or title)[:100]
            if segments is None:
                build_video(paths, tracks, audio, out)
            st.update(status="uploading", title=title)
            save_state(self.state)
            vid = self._send(out, title, desc, privacy=st.get("privacy"), kind=kind)
            st.update(status="done", video=vid, url=f"https://youtu.be/{vid}", at=self.clock(),
                      offsets=offsets, durations=durations, privacy_used=st.get("privacy") or self.s.yt_privacy,
                      hub_video="pending")
            if segments is not None:
                st["segments"] = segments                  # kept pieces per recording (Firing Range cut out)
            save_state(self.state)
            self.ui.notify("Scrim block on YouTube", f"{title}\nhttps://youtu.be/{vid}")
        except Exception as e:
            log.exception("youtube upload failed")
            st.update(status="failed", error=str(e)[:300], tries=st.get("tries", 0) + 1)
            save_state(self.state)
            if st["tries"] >= 3:
                self.ui.notify("YouTube upload failed", f"{e}. The recordings are kept until their usual clean-up; "
                               "press Upload in the app to try again.", sticky=True)
            else:
                st.update(status="waiting-retry", next=self.clock() + 600 * st["tries"])
            save_state(self.state)
        finally:
            out.unlink(missing_ok=True)
            self.status = ""
            if self.night:
                self.night.uploading(False)

    def comms_sound(self, keys: list[str]) -> dict:
        """ "Game + comms" for this block (coach's decision 1, 15 Dec 2026): {"mode": "mix"} when the uploader and,
        per the team hub, every player of every game of the block said yes to the voice call being recorded; else
        {"mode": "mic", "why": own | hub | nogames | nokey | players, "missing": [names]}. Any player the hub lists
        for a game (his team, any roster) without a yes = the fallback.: game + the uploader's own mic."""
        s = self.s
        if not (s.comms_consent and getattr(s, "record_call", False)):
            return {"mode": "mic", "why": "own", "missing": []}
        if not s.hub_url or not hub.get_key():
            return {"mode": "mic", "why": "hub", "missing": []}
        idx = self.rec.idx
        counts = [len(scan_of(idx[k]).get("games") or []) for k in keys]
        if not counts or min(counts) == 0:             # failed scan, lobby / Firing Range only: nobody to ask
            return {"mode": "mic", "why": "nogames", "missing": []}
        try:
            rows = hub.get_json(s.hub_url, "/api/db/timings", timeout=10)
            gks = game_keys(rows, [Path(idx[k].path).stem for k in keys], counts, s.player)
            if not gks:
                return {"mode": "mic", "why": "nokey", "missing": []}
            answers = []
            for gk in gks:
                r = hub.request(s.hub_url, "GET", "/api/comms-consent?gameKey=" + quote(gk, safe=""), timeout=10)
                answers.append(r.json() if r.status_code == 200 else None)   # 404: older hub / not ours = unknown
        except (hub.HubError, ValueError, OSError) as e:
            log.info("comms consent not known (game + own mic): %s", e)
            return {"mode": "mic", "why": "hub", "missing": []}
        ok, missing = comms_allowed(answers)
        if ok:
            return {"mode": "mix", "missing": []}
        return {"mode": "mic", "why": "players" if missing else "hub", "missing": missing}

    def _send(self, path: Path, title: str, desc: str, privacy: str | None = None, kind: str | None = "scrims") -> str:
        from googleapiclient.http import MediaFileUpload
        yt = self.service()
        if yt is None:
            raise ConnectionError("not signed in to YouTube")
        body = {"snippet": {"title": title, "description": desc, "categoryId": "20",           # 20 = Gaming
                            "tags": tags_for(self.s, desc, kind)},
                "status": {"privacyStatus": privacy or self.s.yt_privacy, "selfDeclaredMadeForKids": False}}
        media = MediaFileUpload(str(path), mimetype="video/mp4", chunksize=16 * 1024 * 1024, resumable=True)
        try:
            req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
            resp = None
            while resp is None:
                while True:                                       # never share the connection with a game
                    g = self._game()
                    if not g:
                        break
                    self.status = ("YouTube upload paused while Apex runs" if g == "Apex"
                                   else f"YouTube upload paused while a game runs ({g})")
                    time.sleep(10)
                status, resp = req.next_chunk(num_retries=5)
                if status:
                    self.status = f"Uploading to YouTube: {int(status.progress() * 100)}%"
            return resp["id"]
        finally:
            # MediaFileUpload keeps the file open until it is garbage-collected: close it now, or Windows refuses
            # to delete the joined video afterwards (several GB left in the recordings folder)
            try:
                media.stream().close()
            except Exception:
                pass

    def request(self, key: str) -> list[str] | None:
        """Upload the block this recording belongs to (by hand: also older or non-scrim blocks)."""
        for keys in blocks(self.rec.idx, self.s.yt_gap_min):
            if key in keys:
                if self.state.get(keys[0], {}).get("status") in ("waiting", "uploading"):
                    return keys
                self._set(keys[0], keys=keys, status="requested")
                save_state(self.state)
                return keys
        return None

    def block_of(self, key: str) -> dict | None:
        for bid, b in self.state.items():
            if key in b.get("keys", []):
                return {"id": bid, **b}
        return None

    # ---------------------------------------------------------- the queue in the app
    def _block(self, bid: str) -> list[str]:
        for keys in blocks(self.rec.idx, self.s.yt_gap_min):
            if keys[0] == bid:
                return keys
        raise RuntimeError("This block isn't in your recordings any more")

    def _pending_why(self, i: int, n: int, keys: list[str], st: dict) -> str:
        """Why a block that hasn't been decided yet isn't uploading (no side effects, unlike ready_blocks)."""
        idx = self.rec.idx
        if not self.s.yt_enabled:
            return "YouTube upload is off (Settings → YouTube)"
        if st.get("status") != "requested" and idx[keys[0]].started < self.s.yt_since:
            return "recorded before YouTube upload was turned on"
        if self.rec.current is not None and i == n - 1:
            return "the block is still being played"
        left = self.s.yt_gap_min * 60 - (self.clock() - end_of(idx[keys[-1]]))
        if left > 0:
            return f"waiting {int(left // 60) + 1} min to be sure the block is over"
        if any(idx[k].status not in DONE_STATES + ("skipped",) for k in keys):
            return "waiting for the scans"
        if st.get("status") != "requested" and self.s.yt_scrims_only:
            kind, by_hand = block_label(idx, keys, self.usable(keys)[1])
            if by_hand and kind != "scrims":
                return f"won't upload: labelled {labels.TITLE[kind]} (Scrims only is on)"
        if st.get("status") == "requested":
            g = self._game()
            if g:
                return f"uploads as soon as {g} is closed"
            return "uploads in a moment"
        if self.s.yt_eec_verified:
            if not scan_scrim(idx, keys):
                return NOT_UPLOADED + WHY_NO_SCRIM
            chk = self.usable(keys)[1]
            if not (chk and chk["verdict"] == "match"):
                if not self.s.yt_wait_eec:
                    return NOT_UPLOADED + self._eec_why(st, chk)
                if self._eec_why(st, chk) == WHY_EEC_DIFFERS:
                    return f"EEC lobby doesn't match this recording: waiting for the right one (up to {self.s.yt_wait_eec_h} h)"
                return f"waiting for the EEC lobby to confirm it's a scrim (up to {self.s.yt_wait_eec_h} h)"
        elif self.s.yt_wait_eec and not (st.get("eec") or st.get("eec_res")):
            return f"waiting for the EEC results (up to {self.s.yt_wait_eec_h} h)"
        if self.night and not self.night.upload_allowed():
            return f"waiting for the night ({self.s.night_from}:00 to {self.s.night_to}:00, PC idle)"
        g = self._game()
        if g:
            return f"waiting for {g} to close"
        return "ready"

    def queue(self, limit: int = 40) -> list[dict]:
        """Every block, newest first, with what happens to it: on YouTube, uploading, waiting (and why), skipped."""
        idx = self.rec.idx
        all_blocks = blocks(idx, self.s.yt_gap_min)
        out = []
        for i, keys in enumerate(all_blocks):
            bid = keys[0]
            st = self.state.get(bid, {})
            status = st.get("status")
            if status in ("skipped", "failed") and st.get("keys") != keys:
                status = None                              # the block grew since: judged again
            games = [g for k in keys for g in scan_of(idx[k]).get("games", [])]
            res, chk = self.usable(keys)
            lab = labels.explain_block([idx[k].path for k in keys], [scan_of(idx[k]) for k in keys], chk)
            kind, by_hand = lab["label"], lab["source"] == "hand"
            item = {"id": bid, "keys": keys, "start": idx[keys[0]].started, "end": end_of(idx[keys[-1]]),
                    "recordings": len(keys), "games": len(games),
                    "maps": list(dict.fromkeys(MAP_NAMES.get(g.get("map"), g.get("map") or "?") for g in games)),
                    "label": kind, "label_by_hand": by_hand, "status": status or "pending",
                    "url": st.get("url"), "title": st.get("title"), "custom_title": st.get("custom_title", ""),
                    "privacy": st.get("privacy", ""), "eec": bool(st.get("eec") or st.get("eec_res")),
                    "res": {k: res.get(k) for k in ("standing", "teams", "pts")} if res else None,
                    "label_source": lab["source"], "label_why": lab["why"],
                    "eec_check": {k: chk[k] for k in ("verdict", "why", "lobby", "games")} if chk else None,
                    "eec_rejected": st.get("eec_rejected", []),
                    "sound": st.get("sound"),
                    "why": "", "progress": ""}
            if item["status"] in ("waiting", "uploading"):
                item["progress"] = self.status
            elif item["status"] == "skipped":
                why = st.get("why") or "?"
                item["why"] = ("skipped by you" if st.get("by_hand") else
                               why if why.startswith(NOT_UPLOADED) else f"skipped: {why}")
            elif item["status"] in ("failed", "waiting-retry"):
                item["why"] = f"failed: {st.get('error') or '?'}" + (" (trying again soon)" if item["status"] == "waiting-retry" else "")
            elif item["status"] in ("pending", "requested"):
                item["why"] = self._pending_why(i, len(all_blocks), keys, st)
            out.append(item)
        return out[::-1][:limit]

    def act(self, bid: str, action: str, title: str | None = None, privacy: str | None = None) -> dict:
        """Upload now / skip / put back / edit title and privacy, from the queue page."""
        keys = self._block(bid)
        st = self.state.get(bid, {})
        if st.get("status") in ("waiting", "uploading"):
            raise RuntimeError("This block is uploading right now")
        if action == "upload":
            if st.get("status") == "done":
                raise RuntimeError("This block is already on YouTube")
            self._set(bid, keys=keys, status="requested")
        elif action == "skip":
            if st.get("status") == "done":
                raise RuntimeError("This block is already on YouTube (remove it in YouTube Studio)")
            self._set(bid, keys=keys, status="skipped", why="by you", by_hand=True)
        elif action == "unskip":                       # back to the automatic rules
            self._set(bid, keys=keys, status=None)
        elif action == "edit":
            if st.get("status") == "done":
                raise RuntimeError("This block is already on YouTube: edit it in YouTube Studio")
            if privacy and privacy not in ("private", "unlisted", "public"):
                raise RuntimeError("Privacy must be private, unlisted or public")
            cur = self.state.setdefault(bid, {"keys": keys})
            cur["custom_title"] = (title or "").strip()[:100]
            cur["privacy"] = privacy or ""
        else:
            raise RuntimeError(f"Unknown action: {action}")
        save_state(self.state)
        return {"id": bid, **self.state.get(bid, {})}

    def relabelled(self, key: str) -> None:
        """A recording's label changed: its block is judged again if it had been skipped automatically."""
        for keys in blocks(self.rec.idx, self.s.yt_gap_min):
            if key in keys:
                st = self.state.get(keys[0], {})
                if st.get("status") == "skipped" and not st.get("by_hand"):
                    self._set(keys[0], keys=keys, status=None)
                    save_state(self.state)
                return


def _quiet() -> int:
    import os
    return 0x08000000 | 0x00004000 if os.name == "nt" else 0          # no window, below-normal priority
