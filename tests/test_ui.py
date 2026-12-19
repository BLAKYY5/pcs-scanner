"""Tests for the app's local server (what the window talks to).
Run:  python tests/test_ui.py
"""
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

TMP = Path(tempfile.mkdtemp())
os.environ["PCS_DATA_DIR"] = str(TMP / "appdata")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

try:
    import tkinter  # noqa: F401
except ImportError:                      # Linux without Tk: the recorder's windows aren't used by these tests
    import types
    for m in ("tkinter", "tkinter.filedialog", "tkinter.ttk"):
        sys.modules[m] = types.ModuleType(m)
    sys.modules["tkinter"].filedialog = sys.modules["tkinter.filedialog"]
    sys.modules["tkinter"].ttk = sys.modules["tkinter.ttk"]
import pcs_core as core  # noqa: E402
import pcs_server  # noqa: E402

from pcs_recorder import games as _games  # noqa: E402
# Tests never read this PC's programs or Windows' game list: no game runs unless a test says so (a game the
# developer plays while the tests run must not change their results).
_games.DETECTOR.procs, _games.DETECTOR.registry, _games.DETECTOR.foreground = (lambda: {}), (lambda: {}), (lambda: None)
# Nor its Media Foundation: HEVC plays unless a test says otherwise (a CI runner has no HEVC Video Extensions).
from pcs_recorder import obs as _obs  # noqa: E402
_obs.HEVC_PROBE = lambda: True

VIDEO = TMP / "vods" / "Apex Legends_2026.11.02-09.03.mp4"
DATA = bytes(range(256)) * 4096          # 1 MB with a recognisable pattern


def setup():
    VIDEO.parent.mkdir(parents=True, exist_ok=True)
    VIDEO.write_bytes(DATA)
    scan = VIDEO.with_suffix(".scan")
    scan.mkdir(exist_ok=True)
    game = {"map": "BM", "mode": "ranked", "tStart": 132.0, "tEnd": 135.0,
            "drop": {"spots": [{"poi": "bm-cultivation", "x": 40.8, "y": 76.7, "kind": "ours"}], "err": 0.017},
            "ring": [{"kind": "wait", "round": 1, "appearedAt": 196.0, "firstSeen": 197.0, "endsAt": 271.5, "lastSeen": 261.0}],
            "landing": {"exitAtExact": 180.2, "landedAtExact": 187.05},
            "samples": [[154.0, -1, None, False, 1.0, 2.0, 3.0, 0.0, False, False], [160.0, -1, None, False, None, None, None, 0, False, False]]}
    (scan / (VIDEO.stem + ".scan.json")).write_text(json.dumps({"games": [game], "recStart": "2026-11-02T09:03:00", "perf": {"feedLines": 1},
                                                            "firingRange": [{"t0": 10.0, "t1": 100.0, "reads": 80}]}))
    (scan / (VIDEO.stem + ".feed.json")).write_text(json.dumps({"lines": [{"t": 123.0, "y": 260, "jpg": "AAAA"}]}))
    (TMP / "vods" / "notes.txt").write_text("not a video")


def call(srv, path, body=None, token=True, headers=None, raw=False):
    url = f"http://127.0.0.1:{srv.port}{path}"
    h = dict(headers or {})
    if token:
        h["X-PCS-Token"] = srv.token
    data = json.dumps(body).encode() if body is not None else None
    if data:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            out = r.read()
            return r.status, (out if raw else json.loads(out)), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, (e.read() if raw else json.loads(e.read() or b"{}")), dict(e.headers)


def test_server():
    setup()
    b = pcs_server.Backend()
    srv = pcs_server.Server(b)
    srv.start()
    try:
        # no token / wrong token: refused
        assert call(srv, "/api/state", token=False)[0] == 403
        assert call(srv, "/api/state", headers={"X-PCS-Token": "nope"}, token=False)[0] == 403
        # a page on another site can't reach it (Host check, DNS rebinding)
        assert call(srv, "/api/state", headers={"Host": "evil.example"})[0] == 403
        # the interface itself loads without a token, nothing outside the web folder does
        code, html, _ = call(srv, "/", token=False, raw=True)
        assert code == 200 and b"PCS Scanner" in html
        assert call(srv, "/../pcs_core.py", token=False, raw=True)[0] == 404
        assert call(srv, "/%2e%2e/pcs_core.py", token=False, raw=True)[0] == 404

        code, st, _ = call(srv, "/api/state")
        assert code == 200 and st["recorder"] is None and st["version"]

        b.coach = True                                     # importing by hand is the coach's
        # add a folder: only the video is added, once
        code, r, _ = call(srv, "/api/library/add", {"paths": [str(VIDEO.parent)]})
        assert r["added"] == 1, r
        assert call(srv, "/api/library/add", {"paths": [str(VIDEO)]})[1]["added"] == 0
        code, lib, _ = call(srv, "/api/library")
        assert len(lib) == 1 and lib[0]["status"] == "scanned" and lib[0]["scan"]["games"][0]["map"] == "BM", lib
        vid = lib[0]["id"]

        code, d, _ = call(srv, f"/api/library/{vid}")
        assert code == 200 and d["games"][0]["landing"]["landedAtExact"] == 187.05
        assert d["games"][0]["track"] == [[154.0, 1.0, 2.0, 3.0, 0.0]]          # rows without a position are dropped
        assert d["feed"] == [{"t": 123.0, "jpg": "AAAA"}]
        assert d["firingRange"] == [[10.0, 100.0]] and lib[0]["scan"]["firingRange"] == [[10.0, 100.0]]   # shown, never a game
        assert call(srv, "/api/library/000000000000")[0] == 404

        # video: whole file, a range, an open range, the last bytes, an impossible range
        code, body, h = call(srv, f"/video/{vid}", raw=True)
        assert code == 200 and body == DATA and h["Accept-Ranges"] == "bytes" and h["Content-Type"] == "video/mp4"
        code, body, h = call(srv, f"/video/{vid}", headers={"Range": "bytes=1000-1999"}, raw=True)
        assert code == 206 and body == DATA[1000:2000] and h["Content-Range"] == f"bytes 1000-1999/{len(DATA)}"
        code, body, h = call(srv, f"/video/{vid}", headers={"Range": f"bytes={len(DATA) - 10}-"}, raw=True)
        assert code == 206 and body == DATA[-10:]
        code, body, h = call(srv, f"/video/{vid}", headers={"Range": "bytes=-16"}, raw=True)
        assert code == 206 and body == DATA[-16:]
        code, body, h = call(srv, f"/video/{vid}", headers={"Range": f"bytes={len(DATA) + 5}-"}, raw=True)
        assert code == 416
        # the token can also be in the address (the <video> element can't send headers)
        code, body, _ = call(srv, f"/video/{vid}?t={srv.token}", token=False, headers={"Range": "bytes=0-3"}, raw=True)
        assert code == 206 and body == DATA[:4]
        # only listed recordings can be read
        assert call(srv, "/video/notalistedid", raw=True)[0] == 404

        # settings: name and role are saved
        code, st, _ = call(srv, "/api/settings", {"player": "  Blakey ", "role": "IGL"})
        assert st["player"] == "Blakey" and core.SETTINGS["role"] == "IGL"
        saved = json.loads(Path(core.SETTINGS_F).read_text())
        assert saved["player"] == "Blakey" and str(VIDEO) in saved["library"]

        # forget removes it from the list, the file stays
        call(srv, "/api/library/forget", {"id": vid})
        assert call(srv, "/api/library")[1] == [] and VIDEO.exists()
        assert b.messages is not None
    finally:
        srv.stop()


def test_recording_date_and_game_data_for_review():
    """'Recorded' is when the recording started (file name, else the scan's recStart), not the file's time; the
    review page gets each game's legend select, banner, mode, squads left and the player's own numbers."""
    import datetime
    folder = TMP / "review-vods"
    folder.mkdir(parents=True, exist_ok=True)
    named = folder / "Apex Legends_2026.11.07-21.42.mp4"           # OBS's name: the start time
    by_scan = folder / "scrim game 3.mp4"                            # renamed by hand, scan knows the start
    bare = folder / "clip.mp4"                                       # nothing tells: the file's time
    for v in (named, by_scan, bare):
        v.write_bytes(b"x" * 1000)
        os.utime(v, (1_900_000_000, 1_900_000_000))                  # written much later than recorded
    game = {"map": "SP", "mode": "ranked", "tStart": 541.0, "tEnd": 665.0, "tEndGame": 951.5, "drop": None,
            "ring": [{"kind": "wait", "round": 4, "firstSeen": 900.0, "endsAt": 990.0, "endsAfterGame": True}],
            "landing": None,
            "select": {"tFirst": 516.0, "tLast": 541.0, "ranked": True,
                       "squad": [{"slot": 1, "legend": "bangalore", "self": False, "hue": 77},
                                 {"slot": 2, "legend": "crypto", "self": True, "hue": 39}]},
            "banner": {"t": 461.0, "mode": "ranked", "map": "SP"},
            "squadsLeft": [[579.0, 20], [593.0, 19], [944.0, 5]],
            "own": {"kills": 2, "killsAt": 948.0, "assists": 1, "damage": 695, "damageSingleRead": False},
            "feedStats": {"squadKnocks": 1, "players": [{"slot": 2, "legend": "crypto", "self": True, "kills": 0}]},
            "ownKnocks": [{"t": 900.0, "end": 912.0, "reads": 9, "outcome": "revived"}],
            "shieldTimeline": {"cols": ["t", "tier", "shield", "health"], "self": [[600.0, "blue", 75, 100], [900.0, "knocked"],
                                                                                [912.0, "white", 0, 30]], "mates": [[], []]},
            "heals": [{"t": 610.5, "item": "battery", "done": True, "reads": 5}],
            "abilities": [{"t": 620.0, "kind": "ult", "legend": "crypto"}, {"t": 630.0, "kind": "tactical", "legend": "crypto"}],
            "ammoEvents": [{"t": 700.0, "kind": "lowAmmoFight", "mag": 12, "reserve": 8, "magFull": 28, "fightEnd": 720.0},
                           {"t": 800.0, "kind": "outOfHeals", "end": 850.0}],
            "ammoSummary": {"reads": 300, "healReads": 290, "fightsChecked": 2, "lowAmmoFights": 1, "outOfHeals": 1,
                            "outOfHealsSeconds": 50.0},
            "ammoTimeline": {"cols": ["t", "slot", "mag", "reserve"], "rows": [[600.0, 1, 28, 200]]},
            "recap": {"t": 955.0, "reads": 3, "fields": {"kills": 3, "assists": 1, "knocks": 4, "damage": 812, "survival": 412},
                      "mates": [{}, {}], "banner": "eliminated"},
            "samples": [[550.0, -1, None, False, 1.0, 2.0, 3.0, 0.0, False, False]]}
    old = {"map": "WE", "tStart": 10.0, "drop": {"spots": [], "err": 0}}              # a scan from before 1.10.8
    for v, games, rs in ((named, [game, old], "2026-11-07T21:42:00"), (by_scan, [old], "2026-11-03T22:17:00"), (bare, [old], None)):
        d = v.with_suffix(".scan")
        d.mkdir(exist_ok=True)
        (d / (v.stem + ".scan.json")).write_text(json.dumps({"games": games, "recStart": rs}))
    assert pcs_server.recorded_at(str(named)) == datetime.datetime(2026, 11, 7, 21, 42).timestamp()
    assert pcs_server.recorded_at("Apex Legends_2026.13.40-99.99.mp4") is None           # not a date: no crash
    b = pcs_server.Backend()
    before = list(core.SETTINGS.get("library", []))
    core.SETTINGS["library"] = [str(named), str(by_scan), str(bare)]
    srv = pcs_server.Server(b)
    srv.start()
    try:
        lib = {x["name"]: x for x in call(srv, "/api/library")[1]}
        assert lib[named.name]["recorded"] == datetime.datetime(2026, 11, 7, 21, 42).timestamp()
        assert lib[by_scan.name]["recorded"] == datetime.datetime(2026, 11, 3, 22, 17).timestamp()
        assert lib[bare.name]["recorded"] == lib[bare.name]["mtime"] == 1_900_000_000
        names = [x["name"] for x in call(srv, "/api/library")[1]]
        assert names == [bare.name, named.name, by_scan.name], names                   # newest recording first
        d = call(srv, f"/api/library/{lib[named.name]['id']}")[1]
        g, o = d["games"]
        assert g["select"]["squad"][1] == {"slot": 2, "legend": "crypto", "self": True, "hue": 39}
        assert g["banner"]["mode"] == "ranked" and g["mode"] == "ranked"
        assert g["squadsLeft"][-1] == [944.0, 5]
        assert g["tEndGame"] == 951.5 and g["ring"][0]["endsAfterGame"] is True      # game span; ring after the game
        js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
        assert "g.tEndGame != null ? g.tEndGame" in js and "after your game ended" in js
        assert g["own"]["kills"] == 2 and "knocks" not in g["own"]                     # not read: the page shows "–"
        assert g["feedStats"]["players"][0]["legend"] == "crypto"
        assert g["ownKnocks"][0]["outcome"] == "revived" and o["ownKnocks"] is None          # own knocks reach the page
        # own shield / health (pcs_bars shieldTimeline): a thin lane, shown only when the scan has it, words through t()
        assert g["shieldTimeline"]["self"][1] == [900.0, "knocked"] and o["shieldTimeline"] is None
        assert "shieldRuns(d).length ? '<div class=\"lane shield\" id=\"laneH\">" in js and "t('Your shield · health')" in js
        assert "drawShield();" in js and "t('shield {shield} ({tier}) · health {health}'" in js
        # own knocks: an event and a tick on the kill feed lane, never a marker of the start lane (no letter for them)
        assert "knock: ['', t('Knocked')]" in js and "'respawn', 'knock', 'mark'" in js and "'You were knocked'" in js
        # heals and ability uses reach the page: small marks on the events lane, heals and ults also in Events
        assert g["heals"][0]["item"] == "battery" and g["abilities"][0]["kind"] == "ult" and o["heals"] is None
        assert "battery: 'Shield battery'" in js and "'Ultimate used'" in js and "laneOnly: true" in js and "if (e.laneOnly) return;" in js
        # ammo (pcs_ammo): events and the summary reach the page (Events, events lane, game bar); the timelines stay in the scan
        assert g["ammoEvents"][0]["kind"] == "lowAmmoFight" and g["ammoSummary"]["outOfHeals"] == 1 and "ammoTimeline" not in g
        assert o["ammoEvents"] is None
        assert "'Fight started low on ammo'" in js and "'Out of heals'" in js and "Low-ammo fights" in js
        assert o["select"] is None and o["own"] is None and o["squadsLeft"] is None   # old scans: fields just missing
        # end-of-game summary (pcs_recap): passed whole, its real knocks next to kills / assists; none on older scans
        assert "recap" in pcs_server.GAME_FIELDS
        assert g["recap"]["fields"]["knocks"] == 4 and g["recap"]["fields"]["kills"] == 3 and o["recap"] is None
        assert o["drop"]["spots"] == []
        # a missing file: the player can say so (404), not "format not supported"
        vid = lib[named.name]["id"]
        named.unlink()
        assert call(srv, f"/video/{vid}", raw=True)[0] == 404
    finally:
        srv.stop()
        core.SETTINGS["library"] = before


def test_review_positions_from_minimap():
    """Map panel rows: the debug overlay's positions when the scan has them, else the HUD minimap's reads (map %)
    turned into world x, y with the map's transform, so players without the overlay see their path too."""
    pos = {"map": "ED", "samples": [[10.0, 2, 90, False, 100.0, 200.0, 50.0, 3.0, False, False]],
           "minimapTrack": {"pts": [[10.0, 50.0, 50.0, 80]]}}
    rows, src = pcs_server.seen_rows(pos)
    assert src == "pos" and rows == [[10.0, 2, False, 100.0, 200.0, 50.0, 3.0]]
    mm = {"map": "ED", "samples": [[10.0, 2, 90, False, None, None, None, None, False, False]],
          "minimapTrack": {"pts": [[12.0, 50.0, 50.0, 80], [15.0, 60.0, 25.0, 70]]}}
    rows, src = pcs_server.seen_rows(mm)
    w = 21 * 4096
    assert src == "minimap" and rows == [[12.0, -1, False, 0, 0, None, None],
                                         [15.0, -1, False, round(-43008 + 0.6 * w), round(43008 - 0.25 * w), None, None]]
    assert pcs_server.seen_rows({**mm, "map": "?"})[1] is None                     # unknown map: no transform
    assert pcs_server.seen_rows({"map": "ED"}) == ([], None)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
    import pcs_minimap
    assert pcs_server.MINIMAP_TX == {k: tuple(v[1:]) for k, v in pcs_minimap.MAPS.items()}   # one transform table

def test_review_page_texts():
    """The words the review player and Settings show (no browser in the tests: read from app.js)."""
    js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
    assert "Your microphone is never recorded" not in js                       # Settings offers mic recording
    assert "Changes apply right away" not in js                                # most fields need Save changes
    assert "'Legend select'" in js and "'Game start'" in js and "Unsaved changes" in js
    assert "'banner picked up'" in js and "'banner crafted'" in js and "t('beacon') + at(r.beaconAt)" in js   # respawn steps
    assert "+ 480)" not in js and "r.gbPerHour + ' GB" not in js               # GB per hour: one formula (gbHour)
    assert "File missing" in js and "Video format not supported" in js
    # the Ranked strip's third number: "Team assists" (coach, 15 Dec 2026), only when the scan has it (pubs and scrims
    # show no such plate); older scans carry it as 'participation' or only as 'knocks' (legacy name)
    assert "['teamAssists', 'participation', 'knocks'].find(k => o[k] != null)" in js
    assert "t('Team assists')" in js and "t('Participation')" not in js
    # real knocks: only from the end-of-game summary (recap.fields.knocks), never the strip's legacy 'knocks' (team
    # assists); no summary read = no Knocks column at all (never a "0")
    assert js.count("t('Knocks')") == 1
    assert "if (rc.knocks != null) stats.push(cell(rc.knocks, t('Knocks'), t('Your knocks, from the end-of-game summary')))" in js
    assert "const rc = (g.recap && g.recap.fields) || {};" in js
    # kills / assists / damage: the summary's number when read, else the strip's; the strip's own value in the tooltip
    assert "rc[k] != null" in js and "t('From the end-of-game summary (read during the game: {n})', {n: o[k]})" in js
    assert "cell(o[ta], t('Team assists')" in js
    # legends: the scanner's keys are internal names; the review shows the public ones (nova = Horizon, overdrive = Axle)
    assert "nova: 'Horizon'" in js and "overdrive: 'Axle'" in js and "madmaggie: 'Mad Maggie'" in js


class _S:            # recorder settings stand-in
    enabled, start_with_windows, player, hub_url = True, True, "", ""
    keep_days, max_gb, bitrate_mbps, game_audio, auto_scan, scan_delay_s, capture = 7, 100, 12, True, True, 60, "window"
    encoder, gb_per_hour = "av1_texture_amf", 5.5
    comms_consent, discord_audio, mic_audio, send_mic, hk_sounds = False, True, True, True, True
    mic_device = "default"
    share_tracks, share_asked, transcript_consent, transcript_asked = False, False, False, False
    share_clips = False
    transcripts_withdraw = False
    hk_mark, hk_mute_game, hk_mute_discord, hk_mute_mic = "ctrl+alt+m", "ctrl+alt+1", "ctrl+alt+2", "ctrl+alt+3"
    yt_enabled, yt_privacy, yt_audio, yt_scrims_only, yt_gap_min, yt_since = False, "unlisted", "game", True, 45, 0.0
    yt_eec_verified = True
    yt_when, night_from, night_to, night_idle_min, night_shutdown = "night", 1, 7, 20, False
    yt_team, yt_wait_eec, yt_wait_eec_h = "PCS", True, 12

    def __init__(self, folder):
        self.folder = folder


class _Rec:
    def __init__(self):
        self.idx, self.status, self.current, self.scan_proc, self.queue = {}, "Waiting for Apex", None, None, []
        self.cleaned = 0

    def usage(self):
        return 0, 0

    def cleanup(self):
        self.cleaned += 1
        return []


class _Auto:
    def __init__(self, folder):
        self.s, self.rec = _S(folder), _Rec()


def test_recorder_settings_and_start_with_windows():
    from pcs_recorder import settings as st
    b = pcs_server.Backend(_Auto(str(TMP / "recs")))
    calls = []
    b.set_start_with_windows = calls.append
    st_save = st.save
    st.save = lambda s: None                # the stand-in isn't a real Settings object
    try:
        srv = pcs_server.Server(b)
        srv.start()
        code, state, _ = call(srv, "/api/settings", {"start_with_windows": False, "keep_days": 3, "bogus": 1})
        assert code == 200 and calls == [False] and b.auto.s.keep_days == 3 and not hasattr(b.auto.s, "bogus")
        assert state["recorder"]["settings"]["start_with_windows"] is False
        call(srv, "/api/settings", {"keep_days": 4})                 # unchanged: no second shortcut update
        assert calls == [False] and b.auto.rec.cleaned == 2
        call(srv, "/api/settings", {"start_with_windows": True})
        assert calls == [False, True]
        code, state, _ = call(srv, "/api/settings", {"crash_reports": False})    # Settings > Team hub switch
        assert code == 200 and b.auto.s.crash_reports is False
        assert state["recorder"]["settings"]["crash_reports"] is False
        code, state, _ = call(srv, "/api/settings", {"server_scan": True})      # Settings > Team hub: scan on the server
        assert code == 200 and b.auto.s.server_scan is True and state["recorder"]["settings"]["server_scan"] is True
        srv.stop()
    finally:
        st.save = st_save
    assert st.Settings().start_with_windows is True                  # on by default


def test_bitrate_setting_per_encoder():
    """Settings → Quality shows the encoder's bitrate (AV1 10, HEVC / H.264 12); saving the page unchanged keeps
    it automatic, another value is the player's own."""
    from pcs_recorder import settings as st
    a = _Auto(str(TMP / "recs"))
    a.s = st.Settings(folder=str(TMP / "recs"), encoder="av1_texture_amf").clamp()
    b = pcs_server.Backend(a)
    b.set_start_with_windows = lambda on: None
    st_save = st.save
    st.save = lambda s: s.clamp()                   # no recorder.json written by this test
    srv = pcs_server.Server(b)
    srv.start()
    try:
        code, state, _ = call(srv, "/api/state")
        r = state["recorder"]
        assert code == 200 and r["settings"]["bitrate_mbps"] == 10 and r["bitrateDefault"] == 10 and r["bitrateAuto"]
        code, state, _ = call(srv, "/api/settings", {"bitrate_mbps": 10, "keep_days": 5})
        assert code == 200 and a.s.bitrate_auto and state["recorder"]["settings"]["bitrate_mbps"] == 10
        code, state, _ = call(srv, "/api/settings", {"bitrate_mbps": 15})
        assert code == 200 and not a.s.bitrate_auto and state["recorder"]["bitrateAuto"] is False
        a.s.encoder = "obs_nvenc_hevc_tex"                  # e.g. "Test encoder again" on a new card
        a.s.clamp()
        code, state, _ = call(srv, "/api/state")
        assert state["recorder"]["settings"]["bitrate_mbps"] == 15 and state["recorder"]["bitrateDefault"] == 12
        # NVIDIA HEVC with a hand-picked bitrate: fixed bitrate, but the slider knows 12 means constant quality
        assert state["recorder"]["constantQuality"] is False and state["recorder"]["cqMbps"] == 17
        code, state, _ = call(srv, "/api/settings", {"bitrate_mbps": 12})   # back to the recommendation: automatic
        assert a.s.bitrate_auto and a.s.bitrate_mbps == 12
        r = state["recorder"]
        assert r["constantQuality"] is True and r["cqMbps"] == 17 and 7 < r["gbPerHour"] < 8, r   # ~7.7 GB/h, not 5.4
        assert r["audioKbps"] == 160, r                     # the audio share stays the audio tracks only
        a.s.encoder = "obs_nvenc_av1_tex"                   # AV1 (not on the NVENC ladder test): fixed bitrate
        a.s.clamp()
        code, state, _ = call(srv, "/api/state")
        assert state["recorder"]["constantQuality"] is False and state["recorder"]["cqMbps"] is None
    finally:
        srv.stop()
        st.save = st_save
    js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
    assert "bitrateTip(r)" in js and "AV1 10, HEVC / H.264 12" in js and "12 is recommended." not in js
    assert "qualityShown(r, q.value)" in js and "qualityShown(r, r.settings.bitrate_mbps, true)" in js


NUMBER_FIELDS = ("keep_days", "max_gb", "bitrate_mbps", "scan_delay_s", "yt_gap_min", "night_from", "night_to",
                 "night_idle_min", "yt_wait_eec_h", "nogame_keep_h", "min_record_min", "hl_chain_s", "hl_multi_min",
                 "hl_double_s")


def test_empty_number_box_keeps_the_setting():
    """Review 20 Nov 2026 (L2): an empty number box in Settings arrived as null, was set on the live settings, and
    every later save failed until a restart. Now an empty or odd number keeps the old value, and a value that is
    already broken goes back to its default at the next save."""
    from pcs_recorder import settings as st
    a = _Auto(str(TMP / "recs"))
    a.s = st.Settings(folder=str(TMP / "recs")).clamp()
    b = pcs_server.Backend(a)
    b.set_start_with_windows = lambda on: None
    st_save = st.save
    st.save = lambda s: s.clamp()                   # no recorder.json written by this test
    srv = pcs_server.Server(b)
    srv.start()
    try:
        assert all(f in pcs_server.REC_FIELDS for f in NUMBER_FIELDS)
        call(srv, "/api/settings", {"keep_days": 9, "hl_chain_s": 12, "night_to": 6})
        before = {k: getattr(a.s, k) for k in NUMBER_FIELDS}
        assert before["keep_days"] == 9 and before["hl_chain_s"] == 12
        for bad in (None, "", "abc", True, [], {}):
            code, state, _ = call(srv, "/api/settings", {k: bad for k in NUMBER_FIELDS})
            assert code == 200, (bad, code, state)
            assert {k: getattr(a.s, k) for k in NUMBER_FIELDS} == before, bad
        code, state, _ = call(srv, "/api/settings", {"keep_days": "5", "hl_multi_min": None})   # later saves work
        assert code == 200 and a.s.keep_days == 5 and a.s.hl_multi_min == before["hl_multi_min"]
        assert state["recorder"]["settings"]["keep_days"] == 5
        a.s.keep_days, a.s.hl_double_s = None, None     # left broken by an older version: repaired by the next save
        code, state, _ = call(srv, "/api/settings", {"max_gb": 150})
        assert code == 200 and a.s.max_gb == 150 and a.s.keep_days == st.Settings().keep_days
        assert a.s.hl_double_s == st.Settings().hl_double_s
    finally:
        srv.stop()
        st.save = st_save
    js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
    assert "if (Number.isFinite(n)) body[k] = n;" in js and "if (Number.isFinite(n)) body.hub_backup_keep = n;" in js
    assert "body[k] = parseInt(el.value, 10)" not in js


def test_voice_app_setting():
    """Settings → Voice app: saved through the API; "other" needs a program name, never a path."""
    from pcs_recorder import settings as st
    b = pcs_server.Backend(_Auto(str(TMP / "recs")))
    b.set_start_with_windows = lambda on: None
    st_save = st.save
    st.save = lambda s: None
    srv = pcs_server.Server(b)
    srv.start()
    try:
        code, state, _ = call(srv, "/api/settings", {"voice_app": "teamspeak", "voice_exe": ""})
        assert code == 200 and state["recorder"]["settings"]["voice_app"] == "teamspeak", state
        code, state, _ = call(srv, "/api/settings", {"voice_app": "other", "voice_exe": " Mumble.exe "})
        assert code == 200 and (b.auto.s.voice_app, b.auto.s.voice_exe) == ("other", "Mumble.exe")
        assert state["recorder"]["settings"]["voice_exe"] == "Mumble.exe"
        for bad in ({"voice_app": "other", "voice_exe": "C:\\Tools\\Mumble.exe"},
                    {"voice_app": "other", "voice_exe": "mumble"},
                    {"voice_app": "other", "voice_exe": "x.exe && del *"},
                    {"voice_app": "skype", "voice_exe": ""}):
            code, r, _ = call(srv, "/api/settings", dict(bad, keep_days=9))
            assert code != 200 and r.get("error"), (bad, code, r)
            assert b.auto.s.voice_exe == "Mumble.exe" and b.auto.s.keep_days != 9      # nothing saved
        code, _, _ = call(srv, "/api/settings", {"voice_app": "discord", "voice_exe": "x/y.exe"})
        assert code == 200 and (b.auto.s.voice_app, b.auto.s.voice_exe) == ("discord", "")
        code, v, _ = call(srv, "/api/voiceapps")
        assert code == 200 and v["current"] == "discord" and isinstance(v["running"], list)
        assert all(st.valid_exe(a["exe"]) and "\\" not in a["exe"] for a in v["running"]), v
    finally:
        srv.stop()
        st.save = st_save
    # a recording made with TeamSpeak names its track 2 after it in the review; older ones say Discord
    folder = TMP / "voice"
    folder.mkdir(exist_ok=True)
    rec = folder / "Apex Legends_ts.mp4"
    rec.write_bytes(b"x")
    rec.with_suffix(".events.json").write_text(json.dumps({"tracks": ["game", "discord", "mic"], "voice": "TeamSpeak"}))
    import subprocess
    real = subprocess.run
    subprocess.run = lambda *a, **k: type("R", (), {"stdout": "0\n1\n2\n"})()
    try:
        assert [t["label"] for t in pcs_server.audio_tracks(str(rec))] == ["Game", "TeamSpeak", "Microphone"]
        rec.with_suffix(".events.json").write_text(json.dumps({"tracks": ["game", "discord"]}))
        assert [t["label"] for t in pcs_server.audio_tracks(str(rec))] == ["Game", "Discord", "Audio 3"]
    finally:
        subprocess.run = real


def test_scan_queue_waits_for_apex():
    """A scan asked for by hand never runs while Apex (or the recorder) is busy."""
    from pcs_recorder import core as rcore, runtime
    setup()
    b = pcs_server.Backend()
    b.add_paths([str(VIDEO)])
    vid = b.library()[0]["id"]
    apex = [True]
    started = []

    class P:
        def wait(self, timeout=None):
            return 0
    real_running, real_proc = rcore.apex_running, runtime.scan_process
    rcore.apex_running = lambda: apex[0]
    runtime.scan_process = lambda v, out: (started.append(v), P())[1]
    sent = []

    class Sender:                                            # the recorder's Sender, without a hub
        @staticmethod
        def upload(files):
            sent.append(files)
            raise rcore.NoHub()
    (TMP / "queue-recs").mkdir(exist_ok=True)
    b.auto = _Auto(str(TMP / "queue-recs"))
    b.auto.sender = Sender()
    try:
        assert b.queue_scans([vid]) == 1
        assert b.queue_scans([vid]) == 0                     # already queued
        time.sleep(1.0)
        assert started == [] and b.library()[0]["status"] == "waiting"
        apex[0] = False
        for _ in range(40):
            if sent:
                break
            time.sleep(0.25)
        assert started == [str(VIDEO)] and sent, (started, sent)
        for _ in range(20):
            if any("Not sent: no team hub yet" in m["text"] for m in b.messages):
                break
            time.sleep(0.1)
        assert any("Not sent: no team hub yet" in m["text"] for m in b.messages), list(b.messages)
    finally:
        rcore.apex_running, runtime.scan_process = real_running, real_proc
        b.auto = None


def test_scan_by_hand_stops_when_apex_starts():
    """A scan asked for by hand that is running when Apex starts is stopped (not left running or paused in memory
    during the game) and goes on when Apex closes."""
    import subprocess
    from pcs_recorder import core as rcore
    b = pcs_server.Backend()
    apex = [False]
    stopped = []

    class P:
        def __init__(self):
            self.n = 0

        def wait(self, timeout=None):
            self.n += 1
            if self.n >= 2:
                apex[0] = True                       # Apex starts while it runs
            raise subprocess.TimeoutExpired("scan", timeout)
    real_running, real_stop = rcore.apex_running, rcore.stop_tree
    rcore.apex_running = lambda: apex[0]
    rcore.stop_tree = lambda p, **k: stopped.append(p)
    try:
        p = P()
        assert b._run_scan(p, every_s=0.01) is None and stopped == [p]
        apex[0] = False

        class Done:
            def wait(self, timeout=None):
                return 0
        assert b._run_scan(Done()) == 0 and stopped == [p]
    finally:
        rcore.apex_running, rcore.stop_tree = real_running, real_stop


def test_audio_tracks():
    """A 3-track recording: the review gets each track as its own file, named from the recorder's layout."""
    import subprocess
    if not shutil.which("ffmpeg"):
        print("  (no ffmpeg: audio track test skipped)")
        return
    v = TMP / "multi" / "Apex Legends_2026.11.06-21.00.mp4"
    v.parent.mkdir(parents=True, exist_ok=True)
    tones = []
    for f in (440, 660, 880):
        tones += ["-f", "lavfi", "-i", f"sine=frequency={f}:duration=3"]
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=black:s=160x90:d=3", *tones,
                    "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:a", "-c:v", "mpeg4", "-c:a", "aac",
                    "-shortest", str(v)], check=True)
    v.with_suffix(".events.json").write_text(json.dumps({"tracks": ["game", "discord", "mic"],
                                                         "events": [{"t": 1.5, "kind": "mark"}]}))
    b = pcs_server.Backend()
    b.add_paths([str(v)])
    srv = pcs_server.Server(b)
    srv.start()
    try:
        it = next(x for x in b.library() if x["path"] == str(v))
        d = call(srv, f"/api/library/{it['id']}")[1]
        assert [a["label"] for a in d["audio"]] == ["Game", "Discord", "Microphone"], d["audio"]
        assert d["marks"] == [{"t": 1.5, "kind": "mark"}]
        code, body, h = call(srv, f"/audio/{it['id']}/2", raw=True)
        assert code == 503 and json.loads(body)["preparing"], (code, body)    # cut in the background, not now
        for _ in range(100):
            code, body, h = call(srv, f"/audio/{it['id']}/2", raw=True)
            if code != 503:
                break
            time.sleep(0.1)
        assert code == 200 and h["Content-Type"] == "audio/mp4" and len(body) > 1000
        assert v.with_name(v.stem + ".track3.m4a").exists()          # kept next to the recording, deleted with it
        assert v.with_name(v.stem + ".track1.m4a").exists()          # all tracks in one go
        assert not list(v.parent.glob("*.part.m4a"))
        code, body, h = call(srv, f"/audio/{it['id']}/1", headers={"Range": "bytes=0-99"}, raw=True)
        assert code == 206 and len(body) == 100
        assert call(srv, f"/audio/{it['id']}/7", raw=True)[0] == 404
    finally:
        srv.stop()


def test_delete_and_sound_levels():
    """Delete: app recordings for good (with their files), hand-added ones to the Recycle Bin; busy ones refused.
    Sound levels: one value per half second per track; loud game stretches and loud mic moments found."""
    import subprocess
    from pcs_recorder import retention
    folder = TMP / "del"
    folder.mkdir(exist_ok=True)
    own = folder / "Apex Legends_own.mp4"
    busy = folder / "Apex Legends_busy.mp4"
    mine = folder / "my vod.mp4"
    if shutil.which("ffmpeg"):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=black:s=64x36:d=30",
                        "-f", "lavfi", "-i", "anoisesrc=d=30:a=0.01,volume='if(between(t,10,20),30,1)':eval=frame",
                        "-f", "lavfi", "-i", "anoisesrc=d=30:a=0.005,volume='if(between(t,5,6),80,1)':eval=frame",
                        "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "mpeg4", "-c:a", "aac", "-shortest", str(own)],
                       check=True)
    else:
        own.write_bytes(b"x" * 1000)
    own.with_suffix(".events.json").write_text(json.dumps({"tracks": ["game", "mic"], "events": []}))
    (folder / "Apex Legends_own.track2.m4a").write_bytes(b"a")
    own.with_suffix(".scan").mkdir(exist_ok=True)
    busy.write_bytes(b"y" * 100)
    mine.write_bytes(b"z" * 100)
    auto = _Auto(str(folder))
    auto.rec.idx = {"k1": retention.Entry(path=str(own), started=time.time(), status="scanned"),
                    "k2": retention.Entry(path=str(busy), started=time.time(), status="scanning")}
    auto.rec.scan_key, auto.rec.lock = "k2", __import__("threading").RLock()
    b = pcs_server.Backend(auto)
    b.add_paths([str(mine)])
    lib = {x["name"]: x["id"] for x in b.library()}
    if shutil.which("ffmpeg"):
        lv = b.levels(lib[own.name])
        assert [t["label"] for t in lv["tracks"]] == ["Game", "Microphone"] and len(lv["tracks"][0]["level"]) >= 59
        assert lv["fights"] and 9 <= lv["fights"][0][0] <= 11 and 19 <= lv["fights"][0][1] <= 21.5, lv["fights"]
        assert lv["calls"] and 4.5 <= lv["calls"][0] <= 6, lv["calls"]
        assert own.with_name(own.stem + ".levels.json").exists()           # cached next to the recording
        assert b.levels(lib[own.name]) == lv
    real_save = retention.save_index
    retention.save_index = lambda idx: None
    try:
        r = b.delete([lib[own.name], lib[busy.name], lib[mine.name]])
    finally:
        retention.save_index = real_save
    assert sorted(r["deleted"]) == sorted([own.name, mine.name]) and r["skipped"] == [busy.name], r
    assert not own.exists() and not (folder / "Apex Legends_own.track2.m4a").exists() and not own.with_suffix(".scan").exists()
    assert not mine.exists() and busy.exists() and "k1" not in auto.rec.idx and "k2" in auto.rec.idx
    assert str(mine) not in core.SETTINGS.get("library", [])


def test_coach_role():
    """Coach only for the coach's hub key (the hub's /api/me says coach); importing recordings by hand is the coach's.
    No coach address is built into the app."""
    assert "coach" not in core.BUILD
    hubbackup, hub, fake, b, hb, srv, clock, target = _backup_setup(PLAYER_KEY)
    try:
        code, r, _ = call(srv, "/api/settings", {"role": "Coach", "player": "Xno"})
        assert code == 403 and "coach" in r["error"].lower()
        assert core.SETTINGS["player"] == "Xno" and core.SETTINGS.get("role") != "Coach"   # the rest was saved
        assert call(srv, "/api/library/add", {"paths": []})[0] == 403
        hub.set_key(GOOD_KEY)
        code, st, _ = call(srv, "/api/settings", {"role": "Coach"})
        assert code == 200 and st["coach"] is True and st["role"] == "Coach", st
        assert call(srv, "/api/library/add", {"paths": []})[0] == 200
        code, st, _ = call(srv, "/api/settings", {"role": "IGL"})
        assert st["coach"] is False
        hub.set_key(None)                                    # no key: never the coach
        assert call(srv, "/api/settings", {"role": "Coach"})[0] == 403
    finally:
        core.SETTINGS["role"] = ""
        _backup_done(srv, fake)


def test_coach_email_field_removed():
    """The Settings field "Coach's Google email" is gone (the coach role comes from the hub key): the page has no
    field, the state no coachEmail, an old saved value is kept but never read, an old page sending it is ignored."""
    b = pcs_server.Backend()
    srv = pcs_server.Server(b)
    srv.start()
    try:
        core.SETTINGS["coach_email"], core.SETTINGS["shared_with"] = "old.coach@example.com", "old.coach@example.com"
        code, st, _ = call(srv, "/api/settings", {"coach_email": "new.coach@example.com", "player": "Tester"})
        assert code == 200 and "coachEmail" not in st and st["player"] == "Tester"
        assert core.SETTINGS["coach_email"] == "old.coach@example.com"                  # left alone, not read
        assert call(srv, "/api/settings", {"coach_email": "not an address"})[0] == 200   # no check: ignored
        root = Path(__file__).resolve().parent.parent
        js = (root / "app" / "web" / "app.js").read_text(encoding="utf-8")
        assert "coach_email" not in js and "coachEmail" not in js and "Coach's Google email" not in js
        for name in ("coach_email", "share_folder", "scans_folder", "drive_upload_quiet", "drive_service"):
            assert not hasattr(core, name), name
        for f in ("pcs_server.py", "pcs_app.py", "pcs_core.py"):
            assert "shared_with" not in (root / "app" / f).read_text(encoding="utf-8"), f
    finally:
        core.SETTINGS.pop("coach_email", None); core.SETTINGS.pop("shared_with", None); core.SETTINGS["player"] = ""
        core.save_settings()
        srv.stop()


def test_no_personal_email_in_app():
    """No personal address in what the exe is built from (a security review found the coach's address in the exe):
    app/, scanner/ and the build workflow. Only obviously fake examples are allowed."""
    root = Path(__file__).resolve().parent.parent
    allowed = ("example.com", "example.org", "example.net", "users.noreply.github.com")
    found = []
    files = [p for d in ("app", "scanner") for p in (root / d).rglob("*")
             if p.is_file() and p.suffix.lower() in (".py", ".js", ".html", ".css", ".json", ".txt", ".md", ".yml")]
    files += list((root / ".github").rglob("*.yml"))
    for p in files:
        for m in re.finditer(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})",
                             p.read_text(encoding="utf-8", errors="replace")):
            if not m.group(1).lower().endswith(allowed):
                found.append(f"{p.relative_to(root)}:{m.group(1)}")      # domain only: never print the address
    assert not found, "personal email address in: " + ", ".join(found)
    wf = (root / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8")
    assert "COACH_EMAIL" not in wf and "coach =" not in wf                 # nothing personal written into build.json


def test_no_google_drive_results():
    """Results never go to Google Drive any more: no Drive sign-in route, no Drive upload, no "google" (Drive) state;
    PRIVACY.md says Drive is not used and the mic goes to the hub only."""
    b = pcs_server.Backend()
    srv = pcs_server.Server(b)
    srv.start()
    try:
        code, st, _ = call(srv, "/api/state")
        assert code == 200 and "google" not in st
        assert call(srv, "/api/signin", {})[0] == 404
    finally:
        srv.stop()
    root = Path(__file__).resolve().parent.parent
    for f in ("pcs_core.py", "pcs_server.py", "pcs_app.py", "pcs_recorder/runtime.py", "pcs_recorder/core.py"):
        text = (root / "app" / f).read_text(encoding="utf-8")
        if f == "pcs_core.py":                  # only to recognise and remove the old Drive sign-in file at start
            assert text.count("google_token.json") == 1 and text.count("auth/drive") == 1, f
            text = text.replace("google_token.json", "").replace("auth/drive", "")
        assert "auth/drive" not in text and "'drive', 'v3'" not in text and "drive_upload" not in text, f
        assert "PCS Scans" not in text and "google_token.json" not in text and "Drive only" not in text, f
    privacy = (root / "PRIVACY.md").read_text(encoding="utf-8")
    assert "not used any more" in privacy and "never to Google Drive" in privacy

def test_team_link_weapon_icons():
    """The weapon icons come from the Google Drive link the player pastes in Settings: only Drive links are taken,
    only a real icons file is kept, and a new version of the file replaces the old one."""
    import io
    import numpy as np

    def icons(n):
        b = io.BytesIO()
        np.savez_compressed(b, **{f"gun{i}": np.full((20, 50), 10 * i, np.uint8) for i in range(n)})
        return b.getvalue()
    fid = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345"
    assert core.drive_link_id(f"https://drive.google.com/file/d/{fid}/view?usp=sharing") == fid
    assert core.drive_link_id(f"https://drive.google.com/open?id={fid}") == fid
    assert core.drive_link_id(f"https://evil.example.com/file/d/{fid}/view") is None
    assert core.drive_link_id(f"http://drive.google.com/file/d/{fid}/view") is None
    assert core.icons_valid(icons(3)) and not core.icons_valid(b"<html>Sign in</html>") and not core.icons_valid(b"PK\x03\x04junk")
    big = io.BytesIO(); np.savez_compressed(big, gun=np.zeros((500, 900), np.uint8))
    assert not core.icons_valid(big.getvalue())                      # not an icon: far too large a picture

    served = {"data": icons(3), "urls": []}
    real_get = core.http_get
    core.http_get = lambda url, limit: (served["urls"].append(url), served["data"])[1]
    Path(core.ICONS_F).unlink(missing_ok=True)
    b = pcs_server.Backend()
    srv = pcs_server.Server(b)
    srv.start()
    try:
        assert call(srv, "/api/state")[1]["icons"] is None and b.sync_icons() == "none"
        assert call(srv, "/api/settings", {"team_link": "https://example.com/x"})[0] == 500
        assert core.SETTINGS.get("team_link", "") == ""
        code, st, _ = call(srv, "/api/settings", {"team_link": f"https://drive.google.com/file/d/{fid}/view"})
        assert code == 200 and st["teamLink"].endswith("/view")
        for _ in range(100):                                         # fetched in the background right after saving
            if Path(core.ICONS_F).exists(): break
            time.sleep(0.05)
        assert Path(core.ICONS_F).read_bytes() == served["data"] and fid in served["urls"][0]
        assert call(srv, "/api/state")[1]["icons"] is not None
        assert b.sync_icons() == "same"
        assert b.sync_icons(3600) == "skipped"                       # not asked again within the interval
        served["data"] = icons(5)                                    # the coach replaced the file (new season)
        n = len(b.messages)
        assert b.sync_icons() == "updated" and Path(core.ICONS_F).read_bytes() == served["data"]
        assert any("Weapon icons updated" in m["text"] for m in list(b.messages)[n:])
        served["data"] = b"<html>You need access</html>"             # link no longer public: keep what we have
        assert b.sync_icons() == "error" and core.icons_valid(Path(core.ICONS_F).read_bytes())
    finally:
        core.http_get = real_get
        core.SETTINGS["team_link"] = ""
        Path(core.ICONS_F).unlink(missing_ok=True)
        srv.stop()


def test_update_finisher():
    """The new exe waits for the old app to close, copies itself over it and starts it; if the copy keeps
    failing, the old version is started again (the player is never left without an app)."""
    new, cur = TMP / "PCS-Scanner.update.exe", TMP / "PCS-Scanner.exe"
    new.write_bytes(b"MZ new version")
    cur.write_bytes(b"MZ old version")
    started = []
    real_exe, real_spawn = sys.executable, core.spawn_detached
    sys.executable, core.spawn_detached = str(new), started.append
    try:
        core.finish_update(str(cur), "999999")             # that process doesn't exist: no waiting
    finally:
        sys.executable, core.spawn_detached = real_exe, real_spawn
    # Update pressed in the corner message or the tray (no --show): back in the tray, saying it updated
    assert cur.read_bytes() == b"MZ new version" and started == [[str(cur), "--background", "--updated"]]
    assert "copied, starting the new version (tray)" in Path(core.UPDATE_LOG).read_text()
    # the player pressed Update in the open window: the window comes back
    started.clear()
    sys.executable, core.spawn_detached = str(new), started.append
    try:
        core.finish_update(str(cur), "999999", show=True)
    finally:
        sys.executable, core.spawn_detached = real_exe, real_spawn
    assert started == [[str(cur)]]
    # copy failed: the old version is started again, with its window (it wasn't updated)
    assert core.relaunch_args(str(cur), False, False) == [str(cur)]


def test_update_waits_for_any_game():
    """Coach, 20 Nov 2026: app updates wait while any game runs, not only Apex (with "Pause heavy work while any game
    runs" on, the default). The switch off: only Apex holds the update."""
    from pcs_recorder import games
    real = games.DETECTOR
    procs = {9: "deadlock.exe"}
    games.DETECTOR = games.Detector(procs=lambda: dict(procs), registry=lambda: {}, foreground=lambda: None)
    b = pcs_server.Backend(_Auto(str(TMP / "updgame")))
    b._apex_running = lambda: False
    b.update = ("v9.9.9", "https://x/PCS-Scanner.exe", "https://x", 123)
    try:
        why = b.update_blocked()
        assert why == "Deadlock is running. Update when you're done playing.", why
        assert b.install_update() == why and b.update_state is None and not b.updating()
        b._apex_running = lambda: True
        assert b.update_blocked() == "Apex is running. Update after your games."
        b._apex_running = lambda: False
        b.auto.s.game_pause = False                          # the switch off: other games don't hold the update
        assert b.update_blocked() is None
        b.auto.s.game_pause = True
        procs.clear(); games.DETECTOR._snap_at = float("-inf")
        assert b.update_blocked() is None
    finally:
        games.DETECTOR = real


def test_update_relaunch_arguments():
    """The window's Update button restarts with the window; the corner message's button (window not open) in the
    tray. The finisher is started with --show only in the first case."""
    b = pcs_server.Backend(_Auto(str(TMP / "recs-upd2")))
    b.update = ("v9.9.9", "https://x/PCS-Scanner.exe", "https://x", 123)
    got, spawned = [], []
    real_install, real_blocked = core.install_update, b.update_blocked
    core.install_update = lambda url, log, size=None, show=False, digest=None, step=None: (got.append(show), False)[1]
    b.update_blocked = lambda: None
    srv = pcs_server.Server(b)
    srv.start()
    try:
        assert call(srv, "/api/update", {})[0] == 200
        for _ in range(100):                               # the window's button: the download runs in the background
            if got and not b.updating(): break
            time.sleep(0.02)
        assert got == [True] and b.update_state is None    # run from source: nothing installed, screen gone
        assert b.install_update() is None and got == [True, False]
    finally:
        core.install_update = real_install
        srv.stop()
    # what install_update starts: the downloaded exe with --finish-update, and --show only when asked
    new = TMP / "dl" / "PCS-Scanner.exe"
    new.parent.mkdir(exist_ok=True)
    real = (sys.executable, core.spawn_detached, core.download, getattr(sys, "frozen", None), dict(core.BUILD))
    sys.executable, core.spawn_detached, sys.frozen = str(new), spawned.append, True
    core.BUILD["repo"] = "BLAKYY5/pcs-scanner"
    core.download = lambda url, p, **k: (Path(p).write_bytes(b"MZ" + b"x" * 10), "ab" * 32)[1]
    url = "https://github.com/BLAKYY5/pcs-scanner/releases/download/v9.9.9/PCS-Scanner.exe"
    try:
        assert core.install_update(url, lambda m: None, 12, show=False)
        assert core.install_update(url, lambda m: None, 12, show=True, digest="sha256:" + "ab" * 32)
    finally:
        sys.executable, core.spawn_detached, core.download = real[:3]
        core.BUILD.clear()
        core.BUILD.update(real[4])
        if real[3] is None:
            del sys.frozen
        else:
            sys.frozen = real[3]
    staged = str(new.parent / "PCS-Scanner.update.exe")
    assert spawned[0] == [staged, "--finish-update", str(new), str(os.getpid())], spawned
    assert spawned[1] == [staged, "--finish-update", str(new), str(os.getpid()), "--show"], spawned
    # the app restarted by the updater never closes itself, even with auto-record and start-with-Windows off
    src = (Path(__file__).resolve().parent.parent / "app" / "pcs_app.py").read_text(encoding="utf-8")
    assert "if background and not updated and not" in src and "'--updated' in sys.argv" in src
    assert "show='--show' in sys.argv" in src
    # installed versions (1.10.12+) update to a new release with this same protocol: one .exe per release
    wf = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8")
    assert "files: dist/PCS-Scanner.exe" in wf and "i = sys.argv.index('--finish-update')" in src


def test_update_download_checked():
    """The new exe comes only from this app's GitHub releases over HTTPS, and must match the SHA-256 GitHub lists for
    it: anything else is refused and never started (nothing left next to the app)."""
    folder = TMP / "dl-check"
    folder.mkdir(exist_ok=True)
    cur = folder / "PCS-Scanner.exe"
    staged = Path(core.staged_path(str(cur)))
    real = (sys.executable, core.spawn_detached, core.download, getattr(sys, "frozen", None), dict(core.BUILD))
    spawned, fetched = [], []
    sys.executable, core.spawn_detached, sys.frozen = str(cur), spawned.append, True
    core.BUILD["repo"] = "BLAKYY5/pcs-scanner"
    good = "https://github.com/BLAKYY5/pcs-scanner/releases/download/v9.9.9/PCS-Scanner.exe"
    body = b"MZ" + b"new version" * 10
    import hashlib
    sha = hashlib.sha256(body).hexdigest()

    def fake_download(url, p, **k):
        fetched.append(url)
        Path(p).write_bytes(body)
        return hashlib.sha256(body).hexdigest()
    core.download = fake_download
    try:
        # addresses: only https, only github.com, only this repo's release files
        assert core.update_url_ok(good)
        for bad in ("http://github.com/BLAKYY5/pcs-scanner/releases/download/v9.9.9/PCS-Scanner.exe",
                    "https://github.com.evil.example/BLAKYY5/pcs-scanner/releases/download/v9.9.9/PCS-Scanner.exe",
                    "https://evil.example/BLAKYY5/pcs-scanner/releases/download/v9.9.9/PCS-Scanner.exe",
                    "https://github.com/someone/else/releases/download/v9.9.9/PCS-Scanner.exe",
                    "https://user:pw@github.com/BLAKYY5/pcs-scanner/releases/download/v9.9.9/PCS-Scanner.exe",
                    "", None):
            assert not core.update_url_ok(bad), bad
        # redirects of the download: GitHub's file hosts over https only
        assert core.update_url_ok("https://release-assets.githubusercontent.com/x?y=1", core.UPDATE_REDIRECT_HOSTS)
        assert not core.update_url_ok("http://release-assets.githubusercontent.com/x", core.UPDATE_REDIRECT_HOSTS)
        h = core._HttpsOnlyRedirect()
        try:
            h.redirect_request(urllib.request.Request(good), None, 302, "Found", {}, "http://evil.example/x.exe")
            raise AssertionError("redirect to http accepted")
        except urllib.error.URLError:
            pass
        # a foreign address is refused before anything is downloaded
        try:
            core.install_update("https://evil.example/PCS-Scanner.exe", lambda m: None, len(body), digest="sha256:" + sha)
            raise AssertionError("foreign address accepted")
        except RuntimeError:
            pass
        assert not fetched and not spawned
        # wrong SHA-256: refused, the download removed, nothing started
        try:
            core.install_update(good, lambda m: None, len(body), digest="sha256:" + "0" * 64)
            raise AssertionError("wrong digest accepted")
        except RuntimeError as e:
            assert "doesn't match" in str(e)
        assert not spawned and not staged.exists() and not Path(str(staged) + ".part").exists()
        assert "bad download: SHA-256" in Path(core.UPDATE_LOG).read_text()
        # right SHA-256: started
        assert core.install_update(good, lambda m: None, len(body), digest="SHA256:" + sha.upper())
        assert spawned and spawned[-1][0] == str(staged) and staged.read_bytes() == body
        assert "matches the release" in Path(core.UPDATE_LOG).read_text()
    finally:
        sys.executable, core.spawn_detached, core.download = real[:3]
        core.BUILD.clear()
        core.BUILD.update(real[4])
        if real[3] is None:
            del sys.frozen
        else:
            sys.frozen = real[3]
    # the update check passes GitHub's digest on, and ignores a release file that isn't on this repo's releases
    rel = {"tag_name": "v99.0.0", "html_url": "https://github.com/BLAKYY5/pcs-scanner/releases/tag/v99.0.0",
           "assets": [{"name": "PCS-Scanner.exe", "browser_download_url": good, "size": 5, "digest": "sha256:" + sha}]}
    real_open, real_build = core.urllib.request.urlopen, dict(core.BUILD)

    class _R:
        def __init__(self, d):
            self.d = json.dumps(d).encode()

        def read(self, *a):
            return self.d
    core.urllib.request.urlopen = lambda req, timeout=0: _R(rel)
    core.BUILD.update({"repo": "BLAKYY5/pcs-scanner", "version": "1.0.0"})
    try:
        assert core.check_update() == ("v99.0.0", good, rel["html_url"], 5, "sha256:" + sha)
        rel["assets"][0]["browser_download_url"] = "http://evil.example/PCS-Scanner.exe"
        assert core.check_update() is None
    finally:
        core.urllib.request.urlopen = real_open
        core.BUILD.clear()
        core.BUILD.update(real_build)


def test_sign_in_tokens_encrypted():
    """Google Drive and YouTube sign-ins are kept encrypted for this Windows user; a file in clear from an older
    version is encrypted the first time it is read, and an unreadable file means "sign in again"."""
    f = TMP / "appdata" / "test_token.json"
    info = {"token": "at-123", "refresh_token": "rt-secret-456", "client_id": "cid", "client_secret": "cs",
            "token_uri": "https://oauth2.googleapis.com/token", "scopes": core.YT_SCOPES}
    core.write_token(str(f), json.dumps(info))
    assert core.read_token(str(f)) == info
    if os.name == "nt":
        assert b"rt-secret-456" not in f.read_bytes() and "dpapi" in json.loads(f.read_text())
    # an older version's file in clear: read, then encrypted in place
    f.write_text(json.dumps(info))
    assert core.read_token(str(f)) == info
    if os.name == "nt":
        assert b"rt-secret-456" not in f.read_bytes()
    assert core.read_token(str(f)) == info
    # google-auth reads it back
    creds = core._saved_creds(str(f), core.YT_SCOPES)
    assert creds is not None and creds.refresh_token == "rt-secret-456"
    # unreadable (another user's encryption, damaged): no sign-in, no crash
    f.write_text(json.dumps({"dpapi": "AAAA"}))
    assert core.read_token(str(f)) is None and core._saved_creds(str(f), core.YT_SCOPES) is None
    f.write_text("not json")
    assert core.read_token(str(f)) is None
    assert core.read_token(str(TMP / "appdata" / "missing_token.json")) is None
    # the sign-in code writes through write_token, never in clear
    src = (Path(__file__).resolve().parent.parent / "app" / "pcs_core.py").read_text(encoding="utf-8")
    assert "write_token(YT_TOKEN_F, creds.to_json())" in src
    assert "from_authorized_user_file" not in src and ".write(creds.to_json())" not in src


def test_old_drive_signin_removed():
    """At start the old Drive sign-in (google_token.json, drive.file only) is removed: only that file, only while
    every permission in it is a Drive one. A YouTube or account sign-in in it, a file without permissions, one that
    can't be read here, and youtube_token.json are left alone."""
    base = {"token": "ya29.old", "refresh_token": "1//rt-old", "client_id": "cid", "client_secret": "cs",
            "token_uri": "https://oauth2.googleapis.com/token"}
    drive = ["https://www.googleapis.com/auth/drive.file"]
    f = Path(core.OLD_DRIVE_TOKEN_F)
    assert f.name == "google_token.json" and f.parent == Path(core.YT_TOKEN_F).parent
    yt = Path(core.YT_TOKEN_F)
    yt_before = yt.read_bytes() if yt.exists() else None
    try:
        assert core.remove_old_drive_signin() is False                         # no file: nothing to do
        # the old kind, in clear (1.9 and older) and encrypted (1.10.x): removed
        f.write_text(json.dumps({**base, "scopes": drive}))
        assert core.remove_old_drive_signin() is True and not f.exists()
        core.write_token(str(f), json.dumps({**base, "scopes": drive}))
        assert core.remove_old_drive_signin() is True and not f.exists()
        f.write_text(json.dumps({**base, "scopes": " ".join(drive)}))         # scopes as one string
        assert core.remove_old_drive_signin() is True and not f.exists()
        # anything else in that file stays
        for info in ({**base, "scopes": core.YT_SCOPES},                        # YouTube
                     {**base, "scopes": drive + core.YT_SCOPES},                # Drive and YouTube
                     {**base, "scopes": drive + ["openid", "email"]},           # an account sign-in
                     {**base, "scopes": []}, base):                             # no permissions written
            f.write_text(json.dumps(info))
            assert core.remove_old_drive_signin() is False and f.exists(), info
            f.unlink()
        for raw in (json.dumps({"dpapi": "AAAA"}), "not json"):               # another user's, damaged
            f.write_text(raw)
            assert core.remove_old_drive_signin() is False and f.exists()
            f.unlink()
        # youtube_token.json is never removed, even holding a Drive-only sign-in
        yt.write_text(json.dumps({**base, "scopes": drive}))
        assert core.remove_old_drive_signin(str(yt)) is False and yt.exists()
        assert core.remove_old_drive_signin() is False and yt.exists()
        # the app calls it once at start
        src = (Path(__file__).resolve().parent.parent / "app" / "pcs_app.py").read_text(encoding="utf-8")
        assert "core.remove_old_drive_signin()" in src
    finally:
        f.unlink(missing_ok=True)
        if yt_before is None: yt.unlink(missing_ok=True)
        else: yt.write_bytes(yt_before)


def test_request_body_limit():
    """The page sends small JSON only: a huge request body is refused before it is read."""
    b = pcs_server.Backend()
    srv = pcs_server.Server(b)
    srv.start()
    try:
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
        c.putrequest("POST", "/api/label")
        c.putheader("X-PCS-Token", srv.token)
        c.putheader("Content-Type", "application/json")
        c.putheader("Content-Length", str(pcs_server.MAX_BODY + 1))
        c.endheaders()
        r = c.getresponse()
        assert r.status == 413, r.status
        c.close()
    finally:
        srv.stop()


def test_show_guard_not_blocked_by_a_silent_client():
    """A program that connects to the single-instance port and sends nothing can't stop "show window" requests."""
    import socket
    import threading
    from pcs_recorder import runtime
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    real, runtime.GUARD_PORT = runtime.GUARD_PORT, port
    shown = threading.Event()
    try:
        s = runtime.hold_guard(shown.set)
        assert s is not None
        silent = socket.create_connection(("127.0.0.1", port), timeout=2)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2) as c:
                c.sendall(b"show")
            assert shown.wait(6), "show request blocked"
        finally:
            silent.close()
            s.close()
    finally:
        runtime.GUARD_PORT = real


def test_hub_notes_cleaned_for_the_page():
    """Times and colours from the hub go straight into the page's markup: whatever a hub sends, the page gets
    numbers and plain colours there (text is escaped by the page)."""
    from pcs_recorder import notes
    n = notes.clean_note({"id": "an-1", "t": '1"><img src=x onerror=alert(1)>', "dur": "7",
                          "drawings": [{"kind": "pen", "color": "red;background:url(x)", "pts": [[0.1, "0.2"], ["x", 1]]},
                                       {"kind": "line", "color": "#ffd60a", "pts": [[0, 0], [1, 1]]}, "junk"],
                          "text": "<b>kept as text</b>"})
    assert n["t"] == 0.0 and n["dur"] == 7.0 and n["text"] == "<b>kept as text</b>"
    assert [d["color"] for d in n["drawings"]] == ["#ffd60a", "#ffd60a"]
    assert n["drawings"][0]["pts"] == [[0.1, 0.2], [0.0, 1.0]]
    assert notes.num(float("nan")) == 0.0 and notes.num("12.5") == 12.5 and notes.num(None, 3.0) == 3.0
    # the 2D replay range: two numbers in order, or none at all
    assert notes.clean_note({"t": 1, "replayFrom": "-20", "replayTo": 40})["replayFrom"] == -20.0
    for bad in ({"replayFrom": 10}, {"replayFrom": 50, "replayTo": 40}, {"replayFrom": "x", "replayTo": 4},
                {"replayFrom": None, "replayTo": None}):
        n = notes.clean_note({"t": 1, **bad})
        assert "replayFrom" not in n and "replayTo" not in n, bad
    assert "replayFrom" in notes.FIELDS and "replayTo" in notes.FIELDS


def test_no_password_in_app_log():
    """The OBS library logs its password when it connects: that never reaches app.log, and lines an older version
    wrote are cleaned at start (the file otherwise unchanged; a file held open elsewhere is left for next time)."""
    import logging
    secret = "Zq9-secretPW_4466"
    log_f = Path(core.LOG_F)
    import obsws_python as obsws
    try:
        obsws.ReqClient(host="127.0.0.1", port=1, password=secret, timeout=1)    # nothing listens: fails at once
    except Exception:
        pass
    logging.getLogger("obsws_python.baseclient.ObsClient").warning(
        "Connecting with parameters: host='127.0.0.1' port=4466 password='%s' subs=0 timeout=5", secret)
    logging.getLogger("recorder").info("ReqClient(host='x', port=1, password=%s, timeout=5)", secret)
    for h in logging.getLogger().handlers:
        h.flush()
    text = log_f.read_text(encoding="utf-8", errors="replace")
    assert secret not in text and text.count("password=***") >= 2, text[-600:]
    # an old log
    old = TMP / "old-app.log"
    lines = ["2026-11-15 18:00:01 INFO recorder: Recording started\n",
             f"2026-11-15 18:00:02 INFO obsws_python.baseclient.ObsClient: Connecting with parameters: host='127.0.0.1' "
             f"port=4466 password='{secret}' subs=0 timeout=5\n",
             "2026-11-15 18:00:03 INFO recorder: café → fine\n"]
    old.write_text("".join(lines), encoding="utf-8")
    if os.name == "nt":                                    # held open by another program: left as it is
        with open(old, "a", encoding="utf-8"):
            assert core.scrub_log(str(old)) == 0
        assert secret in old.read_text(encoding="utf-8") and not Path(str(old) + ".scrub").exists()
    assert core.scrub_log(str(old)) == 1
    assert old.read_text(encoding="utf-8") == "".join(lines).replace(f"password='{secret}'", "password=***")
    assert core.scrub_log(str(old)) == 0                   # nothing left to clean
    assert core.scrub_log(str(TMP / "missing.log")) == 0


def test_app_log_tracebacks_redacted():
    """A Python traceback (exc_info) and a stack (stack_info) are cleaned like the message: before, only the message
    was, so an error text holding a key, an invite code, an address or a device name reached app.log as it was."""
    import logging
    from pcs_recorder import redaction
    assert core.redact is not None and core.redact("x pcsi_" + "Ab3" * 14 + "c") == redaction.redact("x pcsi_" + "Ab3" * 14 + "c")
    key, invite = "pcs_" + "Tb9" * 14 + "z", "pcsi_" + "Iv7" * 14 + "q"
    try:
        raise ConnectionError(f"HTTPSConnectionPool(host='hub.trace-example.gg', port=443) key={key} code {invite} "
                              f"from 192.168.7.9 device 'Mic (Trace Yeti)'")
    except ConnectionError:
        logging.getLogger("recorder").exception("hub upload failed for %s", "http://100.99.1.2:8420/api/x")
    logging.getLogger("recorder").warning("stack check 10.1.2.3", stack_info=True)
    for h in logging.getLogger().handlers:
        h.flush()
    assert any(isinstance(h.formatter, core.RedactFormatter) and getattr(h, "baseFilename", "") == os.path.abspath(core.LOG_F)
               for h in logging.getLogger().handlers)
    text = Path(core.LOG_F).read_text(encoding="utf-8", errors="replace")
    assert "Traceback (most recent call last)" in text and "ConnectionError: HTTPSConnectionPool" in text
    assert "Stack (most recent call last)" in text and "stack check lan-ip#" in text
    for bad in (key, invite, "trace-example", "192.168.7.9", "100.99.1.2", "10.1.2.3", "Trace Yeti"):
        assert bad not in text, bad
    assert "pcs_<key>" in text and "pcsi_<code>" in text and "ts-ip#" in text and "dev#" in text, text[-1500:]
    # a record another handler sees is cleaned too (the filter cleans exc_text in place)
    rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "addr %s", ("192.168.7.9",), None)
    try:
        raise ValueError(f"key {key}")
    except ValueError:
        rec.exc_info = sys.exc_info()
    core.RedactFilter().filter(rec)
    assert "192.168.7.9" not in rec.getMessage() and key not in rec.exc_text and "pcs_<key>" in rec.exc_text


def test_scrub_log_cleans_every_secret():
    """An old app.log is cleaned of every secret the cleaner knows (not only lines with "password"): keys, invite
    codes, addresses, hosts, device and Discord names; versions, times and sizes stay; once clean, it is not read
    again at each start (a mark with the cleaner's version), but a newer cleaner cleans it once more."""
    import json
    from pcs_recorder import redaction
    key, invite = "pcs_" + "Sc7" * 14 + "x", "pcsi_" + "Sv3" * 14 + "y"
    keep = ["2026-11-15 18:00:01 INFO recorder: Recording started (1.15.0, 1234.5 MB, 59.94 fps, 12:00:00.000)\n",
            "2026-11-15 18:00:03 INFO recorder: café → fine, OBS 30.2.3, 127.0.0.1:4466\n"]
    dirty = [f"2026-11-15 18:00:02 INFO hub: invite {invite} used, key {key}\n",
             "2026-11-15 18:00:04 WARNING hub: GET https://hub.scrub-example.gg/api/scans failed (192.168.1.50)\n",
             "2026-11-15 18:00:05 INFO obs: WASAPI: Device 'Mic (Scrub Yeti)' [48000 Hz] initialized\n",
             "2026-11-15 18:00:06 INFO obs: window: @scrubby - Discord:Chrome_WidgetWin_1:Discord.exe\n"]
    old = TMP / "old-app-2.log"
    old.write_text(keep[0] + "".join(dirty) + keep[1], encoding="utf-8")
    assert core.scrub_log(str(old)) == len(dirty)
    text = old.read_text(encoding="utf-8")
    for bad in (key, invite, "scrub-example", "192.168.1.50", "Scrub Yeti", "scrubby"):
        assert bad not in text, bad
    assert text.startswith(keep[0]) and text.endswith(keep[1]) and text.count("\n") == 6, text
    mark = Path(str(old) + ".redacted")
    assert json.loads(mark.read_text(encoding="utf-8"))["v"] == redaction.VERSION
    with open(old, "a", encoding="utf-8") as f:                  # lines written since: already clean on their way in
        f.write("2026-11-15 18:01:00 INFO recorder: more\n")
    assert core.scrub_log(str(old)) == 0
    with open(old, "a", encoding="utf-8") as f:                  # (as if an older version had written this)
        f.write(f"2026-11-15 18:02:00 INFO hub: key {key}\n")
    mark.write_text(json.dumps({"v": redaction.VERSION - 1, "size": 1}), encoding="utf-8")
    assert core.scrub_log(str(old)) == 1 and key not in old.read_text(encoding="utf-8")
    old.write_text("short\n", encoding="utf-8")                  # a new, smaller log: read again
    assert core.scrub_log(str(old)) == 0


def test_scrub_log_keeps_every_line_crlf():
    """(review 1) A CRLF log with a quote left open after a secret key: the secret goes, no other line is lost."""
    old = TMP / "old-crlf.log"
    lines = ["l1 start", "l3 auth: 'hello", "l4 keep me", "l5 Apex's thing", "l6 end"] * 300     # over one 400-line piece
    raw = ("\r\n".join(lines) + "\r\n").encode("utf-8")
    old.write_bytes(raw)
    assert core.scrub_log(str(old)) == 300
    out = old.read_bytes().decode("utf-8")
    assert out.count("\r\n") == 1500 and out.count("l4 keep me") == 300 and out.count("l5 Apex's thing") == 300
    assert "hello" not in out and out.count("l3 auth: ***\r\n") == 300


def test_scrub_log_hides_hub_host_and_caps_size():
    """(review 2) The hub's host from recorder.json is known before the old log is cleaned. (review 7) A log over
    SCRUB_MAX is not read whole: its end is kept, cleaned, with a line saying older lines were removed."""
    import json
    folder = TMP / "scrub-hub"
    folder.mkdir(exist_ok=True)
    (folder / "recorder.json").write_text(json.dumps({"hub_url": "https://hub.scrubhost-example.gg"}), encoding="utf-8")
    old_data = core.DATA
    try:
        core.DATA = str(folder)
        core._remember_hub()
    finally:
        core.DATA = old_data
    log = folder / "app.log"
    log.write_text("2026-11-15 18:00:01 WARNING hub: hub.scrubhost-example.gg did not answer\n", encoding="utf-8")
    assert core.scrub_log(str(log)) == 1 and log.read_text(encoding="utf-8").endswith("WARNING hub: <hub> did not answer\n")
    big = folder / "big.log"
    line = "2026-11-15 18:00:01 INFO recorder: line 192.168.1.9 ok\n"
    big.write_text("FIRST " + line * 5000, encoding="utf-8")
    old_max, old_keep = core.SCRUB_MAX, core.SCRUB_KEEP
    try:
        core.SCRUB_MAX, core.SCRUB_KEEP = 100_000, 20_000
        assert core.scrub_log(str(big)) > 1
    finally:
        core.SCRUB_MAX, core.SCRUB_KEEP = old_max, old_keep
    text = big.read_text(encoding="utf-8")
    assert "older lines of this log removed" in text.splitlines()[0] and "FIRST" not in text and "192.168" not in text
    assert len(text.encode()) <= 20_000 + 200 and text.splitlines()[1].startswith("2026-11-15 18:00:01 INFO recorder: line ")
    assert core.scrub_log(str(big)) == 0                        # marked: not read again


class Skipped(Exception):
    """A test that cannot run here: the runner reports it as skipped, not failed."""


def _app_already_running():
    """True when another PCS Scanner holds the single-instance mutex (e.g. the installed app on the coach's PC)."""
    import ctypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenMutexW.restype = ctypes.c_void_p
    h = k32.OpenMutexW(0x00100000, False, "Local\\PCS-Scanner-app")      # SYNCHRONIZE
    if not h:
        return False
    k32.CloseHandle(ctypes.c_void_p(h))
    return True


def test_single_instance():
    """Only one PCS Scanner per Windows session (a second start just shows the first one's window).
    Skipped when a PCS Scanner already runs on this PC (it holds the mutex); CI has none, so it runs there."""
    import pcs_app
    if os.name != "nt":
        raise Skipped("not Windows")
    if _app_already_running():
        raise Skipped("another PCS Scanner is running on this PC (close it to run this test)")
    assert pcs_app.first_instance() is True
    first = pcs_app._MUTEX
    assert pcs_app.first_instance() is False             # a second app in the same session is refused
    pcs_app._MUTEX = first


def test_missing_streams_filled():
    """The windowed exe's processes have no stdout / stderr: they get a stand-in (a worker writing its error there
    must not fail and pop an error box); a real stream (the --scan process's progress pipe) is kept."""
    import io
    import pcs_app
    real_out, real_err = sys.stdout, sys.stderr
    try:
        mine = io.StringIO()
        sys.stdout, sys.stderr = mine, None
        pcs_app.fill_missing_streams()
        assert sys.stdout is mine
        assert sys.stderr is not None
        sys.stderr.write("Traceback ... BrokenPipeError\n"); sys.stderr.flush()
        sys.stderr.close()
        sys.stdout = sys.stderr = None
        pcs_app.fill_missing_streams()
        assert sys.stdout is not None and sys.stderr is not None and sys.stdout is not sys.stderr
        print("worker output goes nowhere", file=sys.stdout)
        sys.stdout.close(); sys.stderr.close()
    finally:
        sys.stdout, sys.stderr = real_out, real_err
    src = (Path(__file__).resolve().parent.parent / "app" / "pcs_app.py").read_text(encoding="utf-8")
    main = src[src.index("if __name__ == '__main__':"):]
    assert main.index("fill_missing_streams()") < main.index("multiprocessing.freeze_support()")



class FakeAppHub:
    """A hub with app builds (hub 0.12+ `/api/app/latest`, `/api/app/download/<v>` with Range). `mode`: "builds",
    "none" (404 no_build), "old" (404 Not Found, no such route), "405". `cut` = the first download stops after that
    many bytes (a lost connection). Every request kept: (method, path, Authorization, Range)."""

    def __init__(self, body, version="99.0.0", mode="builds", cut=0, sha=None):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import hashlib
        self.body, self.version, self.mode, self.cut, self.seen = body, version, mode, cut, []
        self.sha = sha if sha is not None else hashlib.sha256(body).hexdigest()
        hub = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                auth, rng = self.headers.get("Authorization", ""), self.headers.get("Range", "")
                hub.seen.append(("GET", self.path, auth, rng))
                if hub.mode == "old":
                    return self._json(404, {"detail": "Not Found"})
                if hub.mode == "405":
                    return self._json(405, {"detail": "Method Not Allowed"})
                if auth != "Bearer " + GOOD_KEY:
                    return self._json(401, {"detail": "This key is not valid.", "error": "bad_key"})
                if self.path == "/api/app/latest":
                    if hub.mode == "none":
                        return self._json(404, {"detail": "No app build on the hub yet.", "error": "no_build"})
                    return self._json(200, {"version": hub.version, "size": len(hub.body), "sha256": hub.sha,
                                            "notes": "", "uploaded_at": "2026-12-06T12:00:00Z"})
                if self.path != f"/api/app/download/{hub.version}":
                    return self._json(404, {"detail": "No such app build on the hub.", "error": "no_build"})
                start = int(rng[6:-1]) if rng.startswith("bytes=") and rng.endswith("-") else 0
                data = hub.body[start:]
                self.send_response(206 if start else 200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                if start:
                    self.send_header("Content-Range", f"bytes {start}-{len(hub.body) - 1}/{len(hub.body)}")
                self.end_headers()
                if hub.cut:                                # a lost connection part way through
                    self.wfile.write(data[:hub.cut])
                    self.wfile.flush()
                    hub.cut = 0
                    self.close_connection = True
                    import socket
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _no_github():
    """core.check_update's GitHub request, counted and answered with an older release (nothing to offer)."""
    asked = []

    class _R:
        def read(self, *a):
            return json.dumps({"tag_name": "v0.0.1", "assets": []}).encode()
    real = core.urllib.request.urlopen
    core.urllib.request.urlopen = lambda req, timeout=0: (asked.append(req.full_url), _R())[1]
    return asked, real


def test_update_check_asks_the_hub_first():
    """With a hub address and a key, the hub's newest build is the update; an older hub, a hub without builds, no key
    or no answer = GitHub releases as before. A dev build keeps its `base` rule."""
    import hashlib
    hub = _fresh_hub()
    body = b"MZ" + b"hub build" * 50
    real_build = dict(core.BUILD)
    asked, real_open = _no_github()
    fake = FakeAppHub(body)
    try:
        core.BUILD.update({"repo": "BLAKYY5/pcs-scanner", "version": "1.0.0"})
        # no key: GitHub, the hub isn't asked
        assert core.check_update(fake.url) is None and len(asked) == 1 and not fake.seen
        hub.set_key(GOOD_KEY)
        u = core.check_update(fake.url)
        assert u == ("v99.0.0", fake.url + "/api/app/download/99.0.0", fake.url + "/", len(body),
                     "sha256:" + hashlib.sha256(body).hexdigest(), fake.url), u
        assert len(asked) == 1                                    # the hub answered: GitHub not asked
        assert fake.seen[-1][:3] == ("GET", "/api/app/latest", "Bearer " + GOOD_KEY)
        core.BUILD["version"] = "99.0.0"                          # already on the hub's build: nothing, no GitHub
        assert core.check_update(fake.url) is None and len(asked) == 1
        core.BUILD.update({"version": "dev-12", "base": "99.0.0"})   # a test build of the same code: offered it
        assert core.check_update(fake.url)[0] == "v99.0.0"
        core.BUILD.update({"version": "dev-12", "base": "99.0.1"})
        assert core.check_update(fake.url) is None
        core.BUILD.pop("base")                                   # a test build without base: nothing at all
        assert core.check_update(fake.url) is None
        core.BUILD["version"] = "1.0.0"
        for mode in ("none", "old", "405"):                       # no build, older hub: GitHub as before
            fake.mode, n = mode, len(asked)
            assert core.check_update(fake.url) is None and len(asked) == n + 1, mode
        fake.mode = "builds"
        fake.sha = "not a digest"                                 # a build without a usable digest: GitHub
        n = len(asked)
        assert core.check_update(fake.url) is None and len(asked) == n + 1
        n = len(asked)
        assert core.check_update("http://127.0.0.1:9") is None and len(asked) == n + 1   # hub down: GitHub
        assert core.check_update() is None and len(asked) == n + 2                     # no hub: GitHub
    finally:
        fake.stop()
        core.urllib.request.urlopen = real_open
        core.BUILD.clear()
        core.BUILD.update(real_build)
        _fresh_hub()


def test_update_from_the_hub_downloads_resumes_and_checks():
    """A hub update: only that hub's download address, the key in the header (never in the address or update.log),
    a broken download goes on where it stopped (Range), the SHA-256 must match the hub's (none = refused), then the
    same --finish-update command line as a GitHub update."""
    import hashlib
    hub = _fresh_hub()
    hub.set_key(GOOD_KEY)
    folder = TMP / "dl-hub"
    folder.mkdir(exist_ok=True)
    cur = folder / "PCS-Scanner.exe"
    staged = Path(core.staged_path(str(cur)))
    body = b"MZ" + bytes(range(256)) * 4000                       # ~1 MB: more than one chunk
    sha = hashlib.sha256(body).hexdigest()
    fake = FakeAppHub(body, cut=300_000)
    real = (sys.executable, core.spawn_detached, getattr(sys, "frozen", None), dict(core.BUILD))
    spawned, steps = [], []
    sys.executable, core.spawn_detached, sys.frozen = str(cur), spawned.append, True
    core.BUILD.update({"repo": "BLAKYY5/pcs-scanner", "version": "1.0.0"})
    good = fake.url + "/api/app/download/99.0.0"
    try:
        # addresses: only the configured hub's download path (http is fine for a Tailscale / home hub)
        assert core.hub_update_url_ok(good, fake.url)
        port = fake.url.rsplit(":", 1)[1]
        for bad in (f"http://127.0.0.2:{port}/api/app/download/99.0.0", f"https://127.0.0.1:{port}/api/app/download/99.0.0",
                    f"http://127.0.0.1:1/api/app/download/99.0.0", fake.url + "/api/app/download/99.0.0?x=1",
                    fake.url + "/api/app/download/../../x", fake.url + "/_blob/abc", f"http://u:p@127.0.0.1:{port}/api/app/download/99.0.0",
                    "https://github.com/BLAKYY5/pcs-scanner/releases/download/v9.9.9/PCS-Scanner.exe", "", None):
            assert not core.hub_update_url_ok(bad, fake.url), bad
        try:
            core.install_update("https://evil.example/api/app/download/99.0.0", lambda m: None, len(body),
                                digest="sha256:" + sha, hub=fake.url)
            raise AssertionError("foreign address accepted")
        except RuntimeError as e:
            assert "team hub" in str(e)
        try:                                                      # no digest from the hub: refused, nothing fetched
            core.install_update(good, lambda m: None, len(body), digest=None, hub=fake.url)
            raise AssertionError("no digest accepted")
        except RuntimeError as e:
            assert "check the update" in str(e)
        assert not fake.seen and not spawned
        # the download breaks after 300 kB and goes on from there; the key only in the header
        assert core.install_update(good, lambda m: None, len(body), show=True, digest="sha256:" + sha,
                                   step=lambda name, done=0, total=0: steps.append((name, done, total)), hub=fake.url)
        assert staged.read_bytes() == body
        assert spawned == [[str(staged), "--finish-update", str(cur), str(os.getpid()), "--show"]], spawned
        gets = [s for s in fake.seen if s[1].startswith("/api/app/download/")]
        assert len(gets) == 2 and gets[0][3] == "" and gets[1][3].startswith("bytes=") and gets[1][3].endswith("-"), gets
        assert 0 < int(gets[1][3][6:-1]) <= 300_000, gets          # went on from what had arrived
        assert all(s[2] == "Bearer " + GOOD_KEY for s in gets) and all(GOOD_KEY not in s[1] for s in fake.seen)
        assert ("check", len(body), len(body)) in steps and steps[-1][0] == "restart"
        assert any(n == "download" and d == len(body) for n, d, t in steps)
        log = Path(core.UPDATE_LOG).read_text(encoding="utf-8")
        assert "matches the hub" in log and "going on" in log and GOOD_KEY not in log
        assert not list(folder.glob("*.part"))
        # wrong SHA-256 from the hub: refused, removed, nothing started
        staged.unlink()
        fake.sha = "0" * 64
        spawned.clear()
        try:
            core.install_update(good, lambda m: None, len(body), digest="sha256:" + "0" * 64, hub=fake.url)
            raise AssertionError("wrong digest accepted")
        except RuntimeError as e:
            assert "doesn't match" in str(e)
        assert not spawned and not staged.exists() and not list(folder.glob("*.part"))
        # a part left by an earlier try (same build) is carried on; one of another build is removed
        other = Path(f"{staged}.{'1' * 16}.part")
        other.write_bytes(b"MZold")
        mine = Path(f"{staged}.{sha[:16]}.part")
        mine.write_bytes(body[:500_000])
        n = len(fake.seen)
        assert core.install_update(good, lambda m: None, len(body), digest="sha256:" + sha, hub=fake.url)
        assert [s[3] for s in fake.seen[n:]] == ["bytes=500000-"] and staged.read_bytes() == body
        assert not other.exists() and not mine.exists()
    finally:
        fake.stop()
        sys.executable, core.spawn_detached = real[:2]
        core.BUILD.clear()
        core.BUILD.update(real[3])
        if real[2] is None:
            del sys.frozen
        else:
            sys.frozen = real[2]
        _fresh_hub()


def test_backend_updates_from_the_hub():
    """The Backend asks the hub when the recorder has a hub address, and passes the hub on to the download only for
    a hub update (a GitHub update calls install_update exactly as before)."""
    b = pcs_server.Backend(_Auto(str(TMP / "recs-hubupd")))
    b.auto.s.hub_url = "http://127.0.0.1:1"
    got, installs = [], []
    real_check, real_install, real_blocked = core.check_update, core.install_update, b.update_blocked
    core.check_update = lambda *a: (got.append(a), ("v9.9.9", "http://127.0.0.1:1/api/app/download/9.9.9",
                                                    "http://127.0.0.1:1/", 5, "sha256:" + "a" * 64, "http://127.0.0.1:1"))[1]
    core.install_update = lambda url, log, size=None, show=False, digest=None, step=None, **k: (
        installs.append((url, size, digest, k)), False)[1]
    b.update_blocked = lambda: None
    try:
        b.check_update()
        assert got == [("http://127.0.0.1:1",)] and b.update[0] == "v9.9.9"
        assert b.install_update() is None
        assert installs == [("http://127.0.0.1:1/api/app/download/9.9.9", 5, "sha256:" + "a" * 64,
                             {"hub": "http://127.0.0.1:1"})], installs
        b.update = ("v9.9.8", "https://github.com/x", "https://github.com/x", 5, None)   # from GitHub: no hub argument
        assert b.install_update() is None and installs[-1][3] == {}
        b.auto.s.hub_url = ""
        b.update_checked = 0
        b.check_update()
        assert got[-1] == ()                                      # no hub: asked as before (GitHub only)
    finally:
        core.check_update, core.install_update, b.update_blocked = real_check, real_install, real_blocked


def test_update_version_order_with_prereleases():
    """Release tags with a prerelease suffix sort as semver: 1.15.0 < 1.16.0-beta.1 < -beta.2 < -beta.10 < -rc.1 <
    1.16.0 < 1.16.1; other tags (dev-12, transcripts-1) below every version and never taken as an app release."""
    seq = ["dev-12", "v1.15.0", "1.16.0-beta.1", "v1.16.0-beta.2", "1.16.0-beta.10", "v1.16.0-rc.1", "v1.16.0", "1.16.1"]
    for a, b in zip(seq, seq[1:]):
        assert core.vkey(a) < core.vkey(b), (a, b)
    assert core.vkey("v1.16.0") == core.vkey("1.16.0") and core.vkey("1.10") < core.vkey("1.10.0")
    assert core.is_version_tag("v1.16.0-beta.1") and core.is_version_tag("v1.16.0")
    for bad in ("transcripts-1", "1.16.0", "vnext", "v1.16.0-", "v1.16.0-beta..1", "", None):
        assert not core.is_version_tag(bad), bad
    assert core.is_prerelease("v1.16.0-beta.1") and not core.is_prerelease("v1.16.0") and not core.is_prerelease("transcripts-1")
    real = dict(core.BUILD)
    try:                                                        # the "not newer" rule with prereleases
        core.BUILD.clear()
        core.BUILD.update(version="1.16.0-beta.2")
        older = core._older_or_same()
        assert older("v1.15.0") and older("v1.16.0-beta.1") and older("v1.16.0-beta.2")
        assert not older("v1.16.0-beta.3") and not older("v1.16.0")
        core.BUILD.update(version="dev-5", base="1.16.0-beta.2")  # a test build is offered releases >= its base
        older = core._older_or_same()
        assert not older("v1.16.0-beta.2") and older("v1.16.0-beta.1")
    finally:
        core.BUILD.clear()
        core.BUILD.update(real)


def _fake_releases(latest, listed):
    """core.check_update's GitHub requests answered from `latest` (/releases/latest) and `listed` (/releases)."""
    asked = []

    class _R:
        def __init__(self, d):
            self.d = json.dumps(d).encode()

        def read(self, *a):
            return self.d
    real = core.urllib.request.urlopen

    def fake(req, timeout=0):
        asked.append(req.full_url)
        return _R(latest if req.full_url.endswith("/releases/latest") else listed)
    core.urllib.request.urlopen = fake
    return asked, real


def _rel(tag, pre=False, draft=False, url=None, name="PCS-Scanner.exe", digest="sha256:" + "b" * 64):
    url = url or f"https://github.com/BLAKYY5/pcs-scanner/releases/download/{tag}/{name}"
    return {"tag_name": tag, "prerelease": pre, "draft": draft, "html_url": f"https://github.com/BLAKYY5/pcs-scanner/releases/tag/{tag}",
            "assets": [{"name": name, "browser_download_url": url, "size": 7, "digest": digest}]}


def test_experimental_updates_offer_prereleases():
    """Experimental updates off = only GitHub's latest normal release, exactly as before (the release list isn't even
    asked). On = the newest release of the list, prereleases included: never a draft, a non-version tag
    (transcripts-1), a release without the .exe or one whose file isn't on this repo's https releases. Off after a
    test version never goes back: it waits for a normal release newer than what runs. The test version's download
    goes through the same address and SHA-256 checks as a normal release."""
    real_build, real_settings = dict(core.BUILD), dict(core.SETTINGS)
    latest = _rel("v1.15.0")
    listed = [_rel("transcripts-1", pre=True, name="PCS-Transcripts.zip"), _rel("v1.17.0", draft=True),
              _rel("v1.16.0-beta.3", pre=True, url="https://evil.example/BLAKYY5/pcs-scanner/releases/download/v1.16.0-beta.3/PCS-Scanner.exe"),
              _rel("v1.16.0-beta.2", pre=True), _rel("v1.16.0-beta.1", pre=True), latest]
    asked, real_open = _fake_releases(latest, listed)
    try:
        core.BUILD.clear()
        core.BUILD.update(repo="BLAKYY5/pcs-scanner", version="1.14.0")
        core.SETTINGS.pop("experimental_updates", None)
        assert not core.experimental_updates()                  # off by default
        assert core.check_update()[0] == "v1.15.0"
        assert all(u.endswith("/releases/latest") for u in asked), asked
        core.SETTINGS["experimental_updates"] = True
        u = core.check_update()
        assert u == ("v1.16.0-beta.2", listed[3]["assets"][0]["browser_download_url"], listed[3]["html_url"], 7,
                     "sha256:" + "b" * 64), u
        assert asked[-1].endswith("/repos/BLAKYY5/pcs-scanner/releases?per_page=30")
        core.BUILD["version"] = "1.16.0-beta.2"                 # on the newest test version: nothing
        assert core.check_update() is None
        core.SETTINGS["experimental_updates"] = False           # switched off: no going back to 1.15.0
        assert core.check_update() is None
        latest = _rel("v1.16.0")                                # the normal release arrives: offered either way
        listed.insert(0, latest)
        core.urllib.request.urlopen = real_open
        asked, _ = _fake_releases(latest, listed)
        assert core.check_update()[0] == "v1.16.0"
        core.SETTINGS["experimental_updates"] = True
        assert core.check_update()[0] == "v1.16.0"
        core.BUILD.update(version="dev-9", base="1.16.0-beta.2")   # a test build: releases >= its base
        assert core.check_update(experimental=True)[0] == "v1.16.0"
        listed.remove(latest)
        assert core.check_update(experimental=True)[0] == "v1.16.0-beta.2"
        core.BUILD.pop("base")                                  # a test build without base: nothing, even switched on
        assert core.check_update(experimental=True) is None
        # the team hub's build and a GitHub test version: the newer one; switched off, the hub alone as before
        core.BUILD.update(version="1.15.0")
        hub_u = ("v1.15.5", "http://127.0.0.1:1/api/app/download/1.15.5", "http://127.0.0.1:1/", 5, "sha256:" + "a" * 64,
                 "http://127.0.0.1:1")
        real_hub = core.check_update_hub
        try:
            core.check_update_hub = lambda url: hub_u
            assert core.check_update("http://127.0.0.1:1", experimental=True)[0] == "v1.16.0-beta.2"
            n = len(asked)
            assert core.check_update("http://127.0.0.1:1", experimental=False) == hub_u and len(asked) == n
            hub_u = ("v1.18.0",) + hub_u[1:]
            assert core.check_update("http://127.0.0.1:1", experimental=True)[0] == "v1.18.0"
            core.check_update_hub = lambda url: None             # the hub has nothing newer: the test version
            assert core.check_update("http://127.0.0.1:1", experimental=True)[0] == "v1.16.0-beta.2"
        finally:
            core.check_update_hub = real_hub
        # GitHub unreachable: nothing, no error
        core.urllib.request.urlopen = lambda req, timeout=0: (_ for _ in ()).throw(OSError("offline"))
        assert core.check_update(experimental=True) is None
    finally:
        core.urllib.request.urlopen = real_open
        core.BUILD.clear()
        core.BUILD.update(real_build)
        core.SETTINGS.clear()
        core.SETTINGS.update(real_settings)
    # a test version is downloaded with the same checks: a foreign address or a wrong SHA-256 is refused
    real = (sys.executable, core.spawn_detached, core.download, getattr(sys, "frozen", None), dict(core.BUILD))
    folder = TMP / "dl-exp"
    folder.mkdir(exist_ok=True)
    spawned = []
    sys.executable, core.spawn_detached, sys.frozen = str(folder / "PCS-Scanner.exe"), spawned.append, True
    core.BUILD["repo"] = "BLAKYY5/pcs-scanner"
    core.download = lambda url, p, **k: (Path(p).write_bytes(b"MZbeta"), "c" * 64)[1]
    good = "https://github.com/BLAKYY5/pcs-scanner/releases/download/v1.16.0-beta.2/PCS-Scanner.exe"
    try:
        assert core.update_url_ok(good)
        assert not core.update_url_ok(good.replace("https://", "http://"))
        for url, digest in ((good.replace("github.com", "evil.example"), "sha256:" + "c" * 64), (good, "sha256:" + "0" * 64)):
            try:
                core.install_update(url, lambda m: None, 6, digest=digest)
                raise AssertionError("accepted: " + url)
            except RuntimeError:
                pass
        assert not spawned
    finally:
        sys.executable, core.spawn_detached, core.download = real[:3]
        core.BUILD.clear()
        core.BUILD.update(real[4])
        if real[3] is None:
            del sys.frozen
        else:
            sys.frozen = real[3]


def test_experimental_updates_switch():
    """Settings → Experimental updates: off by default, saved in settings.json, in /api/state; switching it asks
    again at once; switching it off takes a test version off the Update button (nothing is uninstalled), a normal
    release on offer stays. The switch is the last thing on the Settings page, EN + FR words."""
    real_check, real_settings = core.check_update, dict(core.SETTINGS)
    checks = []
    core.check_update = lambda *a, **k: (checks.append(core.experimental_updates()), None)[1]
    core.SETTINGS.pop("experimental_updates", None)
    b = pcs_server.Backend(None)
    srv = pcs_server.Server(b)
    srv.start()
    try:
        assert call(srv, "/api/state")[1]["experimentalUpdates"] is False
        code, st, _ = call(srv, "/api/settings", {"player": "P", "role": "", "experimental_updates": True})
        assert code == 200 and st["experimentalUpdates"] is True, st
        assert json.loads(Path(core.SETTINGS_F).read_text())["experimental_updates"] is True
        for _ in range(50):
            if checks:
                break
            time.sleep(0.05)
        assert checks == [True], checks                         # asked again at once, with the switch on
        b.update = ("v1.16.0-beta.2", "https://github.com/x", "https://github.com/x", 5, None)
        code, st, _ = call(srv, "/api/settings", {"player": "P", "role": "", "experimental_updates": False})
        assert st["experimentalUpdates"] is False and st["update"] is None and b.update is None
        b.update = ("v1.16.0", "https://github.com/x", "https://github.com/x", 5, None)
        call(srv, "/api/settings", {"player": "P", "role": "", "experimental_updates": True})
        call(srv, "/api/settings", {"player": "P", "role": "", "experimental_updates": False})
        assert b.update[0] == "v1.16.0"                         # a normal release stays on offer
        call(srv, "/api/settings", {"player": "P", "role": "", "experimental_updates": "yes"})   # only true turns it on
        assert core.experimental_updates() is False
    finally:
        core.check_update = real_check
        core.SETTINGS.clear()
        core.SETTINGS.update(real_settings)
        core.save_settings()
        srv.stop()
    js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
    page = js[js.index("function renderSettings()"):js.index("const q = $('#f-bitrate_mbps');")]
    assert page.index("f-experimental_updates") > page.index("myDataHTML()"), "the switch is the last section"
    assert "body.experimental_updates = xu.checked" in js
    for lang in ("en", "fr"):
        words = json.loads((Path(pcs_server.WEB) / "i18n" / f"{lang}.json").read_text(encoding="utf-8"))
        for k in ("Updates", "Experimental updates", "Get test versions early. They can be unstable."):
            assert words.get(k), (lang, k)


def test_update_button_and_checks():
    """The Update button appears once a newer release is found; installing waits while Apex/recording/scan runs."""
    from pcs_recorder import core as rcore
    b = pcs_server.Backend(_Auto(str(TMP / "recs-upd")))
    calls = []
    real_check, real_running = core.check_update, rcore.apex_running
    core.check_update = lambda: (calls.append(1), ("v9.9.9", "https://x/PCS-Scanner.exe", "https://x", 123))[1]
    rcore.apex_running = lambda: False
    srv = pcs_server.Server(b)
    srv.start()
    try:
        assert call(srv, "/api/state")[1]["update"] is None
        b.check_update()
        assert call(srv, "/api/state")[1]["update"]["tag"] == "v9.9.9" and len(calls) == 1
        b.check_update(pcs_server.UPDATE_ON_OPEN_S)        # window opened right after: no second request
        assert len(calls) == 1
        assert sum("v9.9.9" in m["text"] for m in b.messages) == 1
        b.auto.rec.current = "rec-1"                       # recording: refused, nothing downloaded
        code, r, _ = call(srv, "/api/update", {})
        assert code == 409 and "recording" in r["error"].lower()
        b.auto.rec.current = None
        rcore.apex_running = lambda: True
        assert call(srv, "/api/update", {})[0] == 409
    finally:
        core.check_update, rcore.apex_running = real_check, real_running
        srv.stop()


def test_update_pressed_twice_downloads_once():
    """A second Update press while the first download runs says so and starts nothing (two downloads into the same
    .part file made Windows refuse the file and the update never finished, 18 Nov 2026). After a failed download
    the button works again, and the failure is told to the player instead of being lost."""
    from pcs_recorder import core as rcore
    b = pcs_server.Backend(_Auto(str(TMP / "recs-upd2")))
    b.update = ("v9.9.9", "https://x/PCS-Scanner.exe", "https://x", 123)
    started, go = [], threading.Event()
    real_install, real_running, real_quit = core.install_update, rcore.apex_running, b.quit

    def slow_install(url, log, size=None, show=False, digest=None, step=None):
        started.append(url)
        go.wait(10)
        raise RuntimeError("The download was incomplete. Try Update again.")
    core.install_update, rcore.apex_running, b.quit = slow_install, (lambda: False), (lambda: None)
    try:
        first = []
        th = threading.Thread(target=lambda: first.append(b.install_update()))
        th.start()
        for _ in range(100):
            if started: break
            time.sleep(0.02)
        assert len(started) == 1
        second = b.install_update(show=True)
        assert second and "already downloading" in second, second
        assert len(started) == 1                           # no second download
        go.set(); th.join(5)
        assert first == ["The download was incomplete. Try Update again."], first
        go.clear(); go.set()                               # the button works again after a failure
        assert b.install_update() == "The download was incomplete. Try Update again." and len(started) == 2
        core.install_update = lambda *a, **k: True         # a good download keeps the lock: the app is closing
        assert b.install_update() is None
        assert "already downloading" in (b.install_update() or "")
    finally:
        core.install_update, rcore.apex_running, b.quit = real_install, real_running, real_quit


def test_update_screen_steps():
    """Update pressed in the window: the app keeps the step for the full-window "Updating PCS Scanner" screen (in
    /api/state, so a window opened from the tray or reloaded shows it): downloading with % and MB, checking the file,
    restarting. A second press while it runs is refused and downloads nothing; Back is refused while it runs."""
    from pcs_recorder import core as rcore
    b = pcs_server.Backend(_Auto(str(TMP / "recs-upd3")))
    b.update = ("v9.9.9", "https://x/PCS-Scanner.exe", "https://x", 200 * 1048576, "sha256:" + "ab" * 32)
    gates = {k: threading.Event() for k in ("half", "check", "restart")}
    started, quits, changes = [], [], []
    real = core.install_update, rcore.apex_running, b.quit

    def fake_install(url, log, size=None, show=False, digest=None, step=None):
        started.append(show)
        step("download", 0, size)
        gates["half"].wait(10)
        step("download", size // 2, size)
        gates["check"].wait(10)
        step("check", size, size)
        gates["restart"].wait(10)
        step("restart", size, size)
        return True
    core.install_update, rcore.apex_running, b.quit = fake_install, (lambda: False), (lambda: quits.append(1))
    b.on_update_change = lambda: changes.append((b.update_state or {}).get("step"))
    srv = pcs_server.Server(b)
    srv.start()

    def state():
        return call(srv, "/api/state")[1]["updateState"]

    def wait_for(cond):
        for _ in range(250):
            if cond(): return True
            time.sleep(0.02)
        return False
    try:
        assert state() is None and not b.updating()
        code, r, _ = call(srv, "/api/update", {})
        assert code == 200 and r["updateState"]["step"] == "download" and r["updateState"]["tag"] == "v9.9.9"
        assert wait_for(lambda: started) and started == [True]
        assert b.updating()
        st = state()
        assert st["step"] == "download" and st["total"] == 200 * 1048576 and st["done"] == 0
        # a second press, from the window or the corner message / tray, starts nothing
        code, r, _ = call(srv, "/api/update", {})
        assert code == 409 and "already downloading" in r["error"]
        assert "already downloading" in (b.install_update() or "")
        assert call(srv, "/api/update/back", {})[1]["ok"] is False and b.updating()
        gates["half"].set()
        assert wait_for(lambda: (state() or {}).get("done") == 100 * 1048576)
        gates["check"].set()
        assert wait_for(lambda: (state() or {}).get("step") == "check")
        gates["restart"].set()
        assert wait_for(lambda: (state() or {}).get("step") == "restart")
        assert started == [True]                           # one download in all
        assert wait_for(lambda: quits)                     # the app closes; the finisher starts the new version
        assert b.updating() and "already downloading" in (b.install_update() or "")
        assert changes[:3] == ["download", "check", "restart"], changes   # the tray menu redrew at each step
    finally:
        for g in gates.values(): g.set()
        core.install_update, rcore.apex_running, b.quit = real
        srv.stop()


def test_update_screen_failure_and_back():
    """A failed update shows the reason on the screen, at the step it stopped, until Back: then the window is usable
    again and Update works again. No internet = a plain sentence, not Python's error."""
    from pcs_recorder import core as rcore
    b = pcs_server.Backend(_Auto(str(TMP / "recs-upd4")))
    b.update = ("v9.9.9", "https://x/PCS-Scanner.exe", "https://x", 1000)
    real = core.install_update, rcore.apex_running, b.quit
    tries = []

    def bad_file(url, log, size=None, show=False, digest=None, step=None):
        tries.append(1)
        step("download", 400, size)
        step("check", size, size)
        raise RuntimeError("The download doesn't match the release. Try Update again later.")

    def no_net(url, log, size=None, show=False, digest=None, step=None):
        tries.append(1)
        step("download", 0, size)
        raise OSError("getaddrinfo failed")
    core.install_update, rcore.apex_running, b.quit = bad_file, (lambda: False), (lambda: None)
    srv = pcs_server.Server(b)
    srv.start()
    try:
        assert b.install_update() == "The download doesn't match the release. Try Update again later."
        st = call(srv, "/api/state")[1]["updateState"]
        assert st["step"] == "failed" and st["at"] == "check" and "doesn't match" in st["error"]
        assert not b.updating()                            # the tray item is usable again
        assert call(srv, "/api/update/back", {})[1]["ok"] is True
        assert call(srv, "/api/state")[1]["updateState"] is None
        assert call(srv, "/api/update/back", {})[1]["ok"] is False   # nothing to go back from
        core.install_update = no_net
        assert b.install_update() == b.UPDATE_FAILED_DOWNLOAD
        st = call(srv, "/api/state")[1]["updateState"]
        assert st["at"] == "download" and "internet" in st["error"] and "getaddrinfo" not in st["error"]
        # Update from the failed screen's state works again (the lock was given back)
        core.install_update = lambda *a, **k: False
        assert b.install_update() is None and b.update_state is None and len(tries) == 2
        # refused before it starts (Apex running): no screen at all
        rcore.apex_running = lambda: True
        assert "Apex" in (b.install_update() or "") and b.update_state is None
    finally:
        core.install_update, rcore.apex_running, b.quit = real
        srv.stop()


def test_update_download_progress():
    """core.download reports bytes so far and the total (the server's length, else the release's size)."""
    import hashlib, http.server
    body = b"MZ" + bytes(range(256)) * 9000                  # ~2.2 MB: three chunks

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    httpd = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    seen = []
    dest = TMP / "progress.bin"
    try:
        sha = core.download(f"http://127.0.0.1:{httpd.server_port}/x.exe", str(dest),
                            progress=lambda d, t: seen.append((d, t)))
    finally:
        httpd.shutdown()
    assert sha == hashlib.sha256(body).hexdigest() and dest.read_bytes() == body
    assert seen[0] == (0, len(body)) and seen[-1] == (len(body), len(body)) and len(seen) >= 3
    assert all(a[0] <= b[0] for a, b in zip(seen, seen[1:]))
    dest.unlink()


def test_update_screen_page():
    """The window's screen: covers and locks the page (inert, keys stopped), steps in plain words, Back on failure;
    the tray menu's Update item says "Updating…" and is greyed while it runs."""
    web = Path(pcs_server.WEB)
    html = (web / "index.html").read_text(encoding="utf-8")
    js = (web / "app.js").read_text(encoding="utf-8")
    css = (web / "app.css").read_text(encoding="utf-8")
    for words in ("Updating PCS Scanner", "Downloading the update", "Checking the file", "Restarting PCS Scanner",
                  "The app closes and opens again by itself in a few seconds.", ">Back<"):
        assert words in html, words
    assert "function renderUpdating" in js and "el.inert = !!st" in js and "/api/update/back" in js
    assert "S.updateState" in js and "stopImmediatePropagation" in js
    assert ".updating{position:fixed;inset:0;z-index:100" in css
    app = (Path(__file__).resolve().parent.parent / "app" / "pcs_app.py").read_text(encoding="utf-8")
    assert "'Updating…' if b.updating()" in app and "update_menu()" in app and "b.on_update_change" in app
    rt = (Path(__file__).resolve().parent.parent / "app" / "pcs_recorder" / "runtime.py").read_text(encoding="utf-8")
    assert "enabled=lambda _: can_run()" in rt


def test_labels_queue_and_mics_api():
    """Recordings carry a session label that can be changed; the YouTube queue and the microphone list are served."""
    from pcs_recorder import labels, retention, settings as st, youtube
    labels.FILE.unlink(missing_ok=True)
    youtube.STATE_FILE.unlink(missing_ok=True)
    folder = TMP / "lab"
    folder.mkdir(exist_ok=True)
    v = folder / "Apex Legends_lab.mp4"
    v.write_bytes(b"x" * 100)
    os.utime(v, (time.time() - 7200, time.time() - 7200))
    v.with_suffix(".scan").mkdir(exist_ok=True)
    (v.with_suffix(".scan") / (v.stem + ".scan.json")).write_text(json.dumps({"games": [{"map": "SP", "mode": "ranked"}]}))
    auto = _Auto(str(folder))
    auto.rec.idx = {"k": retention.Entry(path=str(v), started=time.time() - 9000, status="scanned")}
    s = st.Settings(folder=str(folder), yt_enabled=True, yt_wait_eec=False)
    auto.rec.youtube = youtube.Uploader(s, auto.rec, None, lambda: None, lambda: False)
    b = pcs_server.Backend(auto)
    srv = pcs_server.Server(b)
    srv.start()
    try:
        _, lib, _ = call(srv, "/api/library")
        it = next(x for x in lib if x["name"] == v.name)
        assert it["label"] == "ranked" and it["label_by_hand"] is False
        code, r, _ = call(srv, "/api/label", {"id": it["id"], "label": "pubs"})
        assert code == 200 and r["label"] == "pubs"
        it = next(x for x in call(srv, "/api/library")[1] if x["name"] == v.name)
        assert it["label"] == "pubs" and it["label_by_hand"] is True
        assert call(srv, "/api/label", {"id": it["id"], "label": "casual"})[0] == 500
        code, q, _ = call(srv, "/api/youtube/queue")
        assert code == 200 and q["available"] and q["blocks"][0]["id"] == "k" and q["blocks"][0]["label"] == "pubs"
        code, r, _ = call(srv, "/api/youtube/block", {"id": "k", "action": "label", "title": "scrims"})
        assert code == 200 and labels.manual(str(v)) == "scrims"
        code, r, _ = call(srv, "/api/youtube/block", {"id": "k", "action": "upload"})
        assert code == 200 and r["status"] == "requested"
        assert call(srv, "/api/youtube/block", {"id": "nope", "action": "skip"})[0] == 500
        code, m, _ = call(srv, "/api/mics")
        assert code == 200 and m["current"] == "default" and m["devices"][0]["id"] == "default"
        # a scanned recording labelled Wildcard by hand (or back): the hub is told later (hublabels, answer 101);
        # other label changes and recordings without a scan: nothing; without a hub: nothing
        from pcs_recorder import hublabels
        hublabels.FILE.unlink(missing_ok=True)
        auto.s.hub_url = "http://hub.test:8420"
        call(srv, "/api/label", {"id": it["id"], "label": "wildcard"})
        assert hublabels.pending()[v.stem]["label"] == "wildcard"
        call(srv, "/api/label", {"id": it["id"], "label": "ranked"})
        assert hublabels.pending()[v.stem]["label"] is None                     # back: the games come back
        hublabels.FILE.unlink(missing_ok=True)
        call(srv, "/api/label", {"id": it["id"], "label": "pubs"})
        assert hublabels.pending() == {}
        code, r, _ = call(srv, "/api/youtube/block", {"id": "k", "action": "label", "title": "wildcard"})
        assert code == 200 and hublabels.pending()[v.stem]["label"] == "wildcard"
        hublabels.FILE.unlink(missing_ok=True)
        auto.s.hub_url = ""
        call(srv, "/api/label", {"id": it["id"], "label": "ranked"})
        assert hublabels.pending() == {}
    finally:
        srv.stop()
        try:
            from pcs_recorder import hublabels
            hublabels.FILE.unlink(missing_ok=True)
        except Exception:
            pass


# ------------------------------------------------------------------ team hub: key, Test, uploads, Team window
GOOD_KEY = "pcs_" + "A" * 43           # obviously fake keys
BAD_KEY = "pcs_" + "B" * 43


class FakeHub:
    """A hub on localhost. mode "new": keys needed (0.3), "old": no keys, no /api/ping or /api/me (0.2).
    `limit` = answer 429 to everything that needs a key. Every request is kept (method, path, Authorization)."""

    def __init__(self, mode="new"):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        self.mode, self.limit, self.seen, self.bodies = mode, False, [], []
        hub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj, headers=None):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _go(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                auth = self.headers.get("Authorization", "")
                hub.seen.append((self.command, self.path, auth))
                hub.bodies.append(body)
                p = self.path
                if hub.mode == "old":
                    if p == "/api/status":
                        return self._send(200, {"version": "0.2.0"})
                    if p == "/api/scans":
                        return self._send(200, {"scan_ids": [1]})
                    if p in ("/api/recorder/sessions",):
                        return self._send(200, {"ok": True})
                    if p == "/api/db/scrims":
                        return self._send(200, [])
                    return self._send(404, {"detail": "Not Found"})
                if p == "/api/ping":
                    return self._send(200, {"version": "0.3.0"})
                if hub.limit:
                    return self._send(429, {"detail": "Too many", "error": "too_many_attempts"}, {"Retry-After": "120"})
                if not auth:
                    return self._send(401, {"detail": "A key is needed.", "error": "no_key"})
                if auth != "Bearer " + GOOD_KEY:
                    return self._send(401, {"detail": "This key is not valid.", "error": "bad_key"})
                if p == "/api/me":
                    return self._send(200, {"name": "Tester", "role": "player", "via": "header",
                                            "can_edit_lootbook": True, "coach_only_collections": []})
                if p == "/api/scans":
                    return self._send(200, {"scan_ids": [7, 8], "uploader": "Tester",
                                            "imports": [{"scan_id": 7, "status": "imported", "note": "", "games": 11,
                                                         "new": [], "updated": []}]})
                if p == "/api/recorder/sessions":
                    return self._send(200, {"ok": True})
                if p == "/api/db/scrims":
                    return self._send(200, [])
                return self._send(404, {"detail": "Not Found"})

            do_GET = do_POST = _go

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _fresh_hub():
    from pcs_recorder import hub
    hub.set_key(None)
    hub.reset()
    return hub


def test_hub_key_link_parsing():
    from pcs_recorder import hub
    assert hub.parse_key(GOOD_KEY) == (GOOD_KEY, None)
    assert hub.parse_key("  " + GOOD_KEY + "\n") == (GOOD_KEY, None)
    assert hub.parse_key(f"http://100.64.1.2:8420/login#key={GOOD_KEY}") == (GOOD_KEY, "http://100.64.1.2:8420")
    assert hub.parse_key(f"https://pcs-hub.example.ts.net/login#key={GOOD_KEY}&x=1") == (
        GOOD_KEY, "https://pcs-hub.example.ts.net")
    assert hub.parse_key(f"http://pcs-hub:8420/login#key={GOOD_KEY.replace('_', '%5F')}")[0] == GOOD_KEY
    for bad in ("", "pcs_short", GOOD_KEY + "X", f"http://h/login?key={GOOD_KEY}",      # a key in the query: refused
                f"ftp://h/login#key={GOOD_KEY}", f"http://user@h/login#key={GOOD_KEY}", "hello"):
        assert hub.parse_key(bad) == (None, None), bad
    assert hub.mask(GOOD_KEY) == "pcs_…AAAA" and hub.mask(None) == ""
    assert hub.summary({"scan_ids": [1]}) == "Sent to hub"                                       # old hub
    assert hub.summary({"imports": [{"status": "imported", "games": 11}]}) == "Sent to hub: 11 games"
    assert hub.summary({"imports": [{"status": "imported", "games": 1}]}) == "Sent to hub: 1 game"
    assert hub.summary({"imports": [{"status": "failed", "note": "unknown field\nmore"}]}) == \
        "Sent to hub, not imported: unknown field"
    assert hub.summary({"imports": []}) == "Sent to hub"                                        # a feed alone


def test_hub_key_storage():
    """The key file is encrypted for this Windows user: the key's text is not in it; it reads back after a restart."""
    hub = _fresh_hub()
    hub.set_key(GOOD_KEY)
    raw = hub.KEY_FILE.read_bytes()
    assert GOOD_KEY.encode() not in raw and b"A" * 20 not in raw, raw[:80]
    hub.S.loaded = False                                        # as after a restart
    assert hub.get_key() == GOOD_KEY
    try:
        hub.set_key("pcs_nope")
        raise AssertionError("bad key saved")
    except ValueError as e:
        assert "pcs_nope" not in str(e)
    hub.set_key(None)
    assert not hub.KEY_FILE.exists() and hub.get_key() is None


def test_hub_settings_test_button_and_errors():
    """Settings → Team hub: link pasted (key + address), key masked everywhere, Test button against a hub that
    wants keys (good / wrong / no key / too many tries) and an old hub without keys."""
    from pcs_recorder import settings as st
    hub = _fresh_hub()
    fake = FakeHub("new")
    b = pcs_server.Backend(_Auto(str(TMP / "hubrecs")))
    st_save = st.save
    st.save = lambda s: None
    srv = pcs_server.Server(b)
    srv.start()
    try:
        code, state, _ = call(srv, "/api/state")
        assert state["hub"]["url"] == "" and state["hub"]["key"] == ""             # no hub: nothing (no Team tab)
        # a wrong paste: refused, nothing saved, the text pasted is not repeated
        code, r, _ = call(srv, "/api/settings", {"hub_key": "pcs_12345 not a key"})
        assert code == 500 and "12345" not in r["error"] and hub.get_key() is None
        # the coach's sign-in link: key and (empty) address both taken from it
        code, raw, _ = call(srv, "/api/settings", {"hub_url": "", "hub_key": f"{fake.url}/login#key={GOOD_KEY}"}, raw=True)
        assert code == 200 and GOOD_KEY.encode() not in raw
        state = json.loads(raw)
        assert b.auto.s.hub_url == fake.url and state["hub"] == {"url": fake.url, "key": "pcs_…AAAA", "refused": False,
                                                                 "reach": {}, "wait": 0, "last": {}}
        assert hub.get_key() == GOOD_KEY
        # an empty key field = unchanged
        call(srv, "/api/settings", {"hub_key": "", "keep_days": 5})
        assert hub.get_key() == GOOD_KEY
        # Test: connected
        code, raw, _ = call(srv, "/api/hub/test", {}, raw=True)
        assert GOOD_KEY.encode() not in raw
        r = json.loads(raw)
        assert r["ok"] and r["text"] == "Connected as Tester (player)" and r["hub"]["last"]["text"] == r["text"], r
        assert all(a in ("", "Bearer " + GOOD_KEY) for _, _, a in fake.seen)
        assert all(GOOD_KEY not in p for _, p, _ in fake.seen)                          # never in an address
        assert ("GET", "/api/me", "Bearer " + GOOD_KEY) in fake.seen
        # the state page never carries the key
        assert GOOD_KEY.encode() not in call(srv, "/api/state", raw=True)[1]
        # a wrong key: "Key refused", and the hub is marked so
        call(srv, "/api/settings", {"hub_key": BAD_KEY})
        r = call(srv, "/api/hub/test", {})[1]
        assert not r["ok"] and r["text"] == "Key refused" and r["hub"]["refused"] is True, r
        # no key at all
        call(srv, "/api/settings", {"hub_key": None})
        r = call(srv, "/api/hub/test", {})[1]
        assert not r["ok"] and r["text"].startswith("Key needed"), r
        # too many wrong keys: wait
        call(srv, "/api/settings", {"hub_key": GOOD_KEY})
        fake.limit = True
        r = call(srv, "/api/hub/test", {})[1]
        assert not r["ok"] and "wait" in r["text"] and r["hub"]["wait"] > 60, r
        n = len(fake.seen)
        try:
            hub.report(fake.url, {"id": "x"})
            raise AssertionError("sent while waiting")
        except hub.HubError as e:
            assert e.kind == "wait" and len(fake.seen) == n                     # nothing sent before Retry-After
        fake.limit = False
        hub.set_key(GOOD_KEY)                                                   # a new key clears the wait
        # hub not reachable
        b.auto.s.hub_url = "http://127.0.0.1:9"
        assert call(srv, "/api/hub/test", {})[1]["text"].startswith("Hub down")
        # an old hub (no keys): works with or without a key
        old = FakeHub("old")
        try:
            b.auto.s.hub_url = old.url
            for k in (GOOD_KEY, None):
                hub.set_key(k)
                r = call(srv, "/api/hub/test", {})[1]
                assert r["ok"] and r["text"] == "Hub is an older version: no key needed", r
        finally:
            old.stop()
    finally:
        srv.stop()
        fake.stop()
        st.save = st_save
        _fresh_hub()


def test_hub_join_from_setup():
    """Home → Get set up → Join the team hub: one paste of the coach's link saves the address (replacing an old one)
    and the key, and tests at once. Wrong pastes are refused without repeating them; the key is never answered back
    nor written to the log; an unreachable Tailscale hub says what to do."""
    from pcs_recorder import settings as st
    hub = _fresh_hub()
    fake = FakeHub("new")
    b = pcs_server.Backend(_Auto(str(TMP / "joinrecs")))
    b.auto.s.hub_url = "http://old-hub:8420"                       # an old address: the link's address wins
    st_save = st.save
    st.save = lambda s: None
    srv = pcs_server.Server(b)
    srv.start()
    try:
        code, r, _ = call(srv, "/api/hub/join", {"link": "pcs_12345 not a link"})
        assert code == 500 and "12345" not in r["error"] and hub.get_key() is None, r
        code, raw, _ = call(srv, "/api/hub/join", {"link": f"{fake.url}/login#key={GOOD_KEY}"}, raw=True)
        assert code == 200 and GOOD_KEY.encode() not in raw, raw
        r = json.loads(raw)
        assert r["ok"] and r["text"] == "Connected as Tester (player)" and "tailscale" not in r, r
        assert b.auto.s.hub_url == fake.url and hub.get_key() == GOOD_KEY
        assert r["hub"]["key"] == "pcs_…AAAA" and r["hub"]["last"]["name"] == "Tester"
        assert all(GOOD_KEY not in p for _, p, _ in fake.seen)                          # never in an address
        # a key alone works once an address is set
        code, r, _ = call(srv, "/api/hub/join", {"link": GOOD_KEY})
        assert code == 200 and r["ok"], r
        # a key alone with no address: asks for the whole link
        b.auto.s.hub_url = ""
        hub.set_key(None)
        code, r, _ = call(srv, "/api/hub/join", {"link": GOOD_KEY})
        assert code == 500 and "whole link" in r["error"] and GOOD_KEY not in r["error"] and hub.get_key() is None, r
        # a Tailscale address that doesn't answer: the answer says why (Tailscale missing / off / on)
        code, r, _ = call(srv, "/api/hub/join", {"link": f"http://100.127.255.254:9/login#key={GOOD_KEY}"})
        assert code == 200 and not r["ok"] and r["tailscale"] in ("missing", "off", "on"), r
        # a LAN address that doesn't answer: no Tailscale advice
        code, r, _ = call(srv, "/api/hub/join", {"link": f"http://127.0.0.1:9/login#key={GOOD_KEY}"})
        assert code == 200 and not r["ok"] and r["text"].startswith("Hub down") and r["tailscale"] == "", r
        assert GOOD_KEY not in Path(core.LOG_F).read_text(encoding="utf-8", errors="replace")
    finally:
        srv.stop()
        fake.stop()
        st.save = st_save
        _fresh_hub()


INVITE = "pcsi_" + "Q" * 20 + "-_" + "Z" * 21                   # obviously fake invite code (43 chars after pcsi_)


def _icons_file(n):
    import io
    import numpy as np
    b = io.BytesIO()
    np.savez_compressed(b, **{f"gun{i}": np.full((20, 50), 10 * i, np.uint8) for i in range(n)})
    return b.getvalue()


class InviteHub:
    """A hub with invites and weapon icons (hub PR #12), on localhost. `redeem` = what /api/invites/redeem answers:
    "ok" (GOOD_KEY for Tester), "invalid", "taken", "limit". `icons` = None (404) or (asset, bytes). Every request is
    kept (method, path, Authorization, body)."""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        self.redeem, self.icons, self.seen, self.blob_calls = "ok", None, [], 0
        hub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj, headers=None, ctype="application/json"):
                data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _go(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                auth = self.headers.get("Authorization", "")
                hub.seen.append((self.command, self.path, auth, body, self.headers.get("Cookie", "")))
                p = self.path
                if p == "/api/ping":
                    return self._send(200, {"version": "0.6.0"})
                if p == "/api/invites/redeem" and self.command == "POST":
                    if auth:
                        return self._send(400, {"detail": "no key here", "error": "bad_request"})
                    try:
                        code = json.loads(body).get("code")
                    except ValueError:
                        code = None
                    if hub.redeem == "limit":
                        return self._send(429, {"detail": "Too many", "error": "too_many_attempts"}, {"Retry-After": "600"})
                    if hub.redeem == "invalid" or code != INVITE:
                        return self._send(400, {"detail": "This invite link is not valid (used, expired or revoked).",
                                                "error": "invalid_code"})
                    if hub.redeem == "taken":
                        return self._send(409, {"detail": "A key named Tester exists already: ask your coach.",
                                                "error": "name_taken"})
                    return self._send(200, {"key": GOOD_KEY, "name": "Tester", "role": "player", "hub": "http://elsewhere:8420"},
                                      {"Cache-Control": "no-store"})
                if auth != "Bearer " + GOOD_KEY:
                    return self._send(401, {"detail": "This key is not valid.", "error": "bad_key"})
                if p == "/api/me":
                    return self._send(200, {"name": "Tester", "role": "player", "via": "header",
                                            "can_edit_lootbook": True, "coach_only_collections": []})
                if p == "/api/db/weaponicons/current":
                    if not hub.icons:
                        return self._send(404, {"detail": "Not Found", "error": "not_found"})
                    asset, data = hub.icons
                    return self._send(200, {"id": "current", "version": 1, "data": {
                        "asset": asset, "bytes": len(data or b""), "sha256": "x", "count": 3, "source": "test"}})
                if p.startswith("/_blob/"):
                    hub.blob_calls += 1
                    if hub.icons and p[7:] == hub.icons[0] and hub.icons[1] is not None:
                        return self._send(200, hub.icons[1], ctype="application/octet-stream")
                    return self._send(200, b"<svg/>", ctype="image/svg+xml")
                return self._send(404, {"detail": "Not Found"})

            do_GET = do_POST = _go

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_hub_invite_link_parsing():
    from pcs_recorder import hub
    assert hub.parse_invite(f"http://100.64.1.2:8420/join#code={INVITE}") == (INVITE, "http://100.64.1.2:8420")
    assert hub.parse_invite(f"  https://hub.example.ts.net/join#code={INVITE}&x=1\n") == (INVITE, "https://hub.example.ts.net")
    assert hub.parse_invite(f"http://pcs-hub:8420/join#code={INVITE.replace('_', '%5F')}")[0] == INVITE
    for bad in ("", INVITE, f"http://h/join?code={INVITE}", f"ftp://h/join#code={INVITE}",    # code in the query: no
                f"http://user@h/join#code={INVITE}", f"http://h/join#code={INVITE}X", f"http://h/login#key={GOOD_KEY}"):
        assert hub.parse_invite(bad) == (None, None), bad
    assert hub.parse_key(f"http://h:8420/join#code={INVITE}") == (None, None)       # not mistaken for a key
    assert INVITE not in core.redact(f"x {INVITE} y") and GOOD_KEY not in core.redact(GOOD_KEY)


def test_hub_join_with_invite():
    """Home → Join the team hub with a single-use invite link: the code goes to the hub only in the request body (no
    key, no cookie), the key it gives is saved (encrypted) with the link's address, then tested. A used / wrong code,
    a taken name and too many tries say so; the link and code never appear in an answer, an address or app.log.
    Settings → Key takes the invite link too."""
    import logging
    from pcs_recorder import settings as st
    hub = _fresh_hub()
    fake = InviteHub()
    b = pcs_server.Backend(_Auto(str(TMP / "invrecs")))
    b.auto.s.hub_url = "http://old-hub:8420"
    st_save = st.save
    st.save = lambda s: None
    srv = pcs_server.Server(b)
    srv.start()
    link = f"{fake.url}/join#code={INVITE}"
    answers = []
    urllib3_level = logging.getLogger("urllib3").level
    logging.getLogger("urllib3").setLevel(logging.DEBUG)          # even the HTTP library's own lines: no code
    try:
        # used (or opened in a browser first): the hub's words + what to do; nothing saved
        fake.redeem = "invalid"
        code, raw, _ = call(srv, "/api/hub/join", {"link": link}, raw=True)
        answers.append(raw)
        r = json.loads(raw)
        assert code == 200 and not r["ok"] and "not valid" in r["text"] and hub.INVITE_USED in r["text"], r
        assert hub.get_key() is None and b.auto.s.hub_url == "http://old-hub:8420" and "tailscale" not in r
        # a key with that name exists
        fake.redeem = "taken"
        code, raw, _ = call(srv, "/api/hub/join", {"link": link}, raw=True)
        answers.append(raw)
        r = json.loads(raw)
        assert not r["ok"] and r["text"] == "A key named Tester exists already: ask your coach." and hub.get_key() is None, r
        # too many tries
        fake.redeem = "limit"
        code, raw, _ = call(srv, "/api/hub/join", {"link": link}, raw=True)
        answers.append(raw)
        r = json.loads(raw)
        assert not r["ok"] and r["text"] == "Too many tries, try again later." and hub.get_key() is None, r
        # works: key saved encrypted, the link's address (not the hub's "hub" field) replaces the old one, tested
        fake.redeem = "ok"
        code, raw, _ = call(srv, "/api/hub/join", {"link": link}, raw=True)
        answers.append(raw)
        r = json.loads(raw)
        assert code == 200 and r["ok"] and r["text"] == "Connected as Tester (player)", r
        assert hub.get_key() == GOOD_KEY and b.auto.s.hub_url == fake.url and r["hub"]["key"] == "pcs_…AAAA"
        assert GOOD_KEY.encode() not in hub.KEY_FILE.read_bytes()
        redeems = [s for s in fake.seen if s[1] == "/api/invites/redeem"]
        assert len(redeems) == 4 and all(m == "POST" and a == "" and c == "" for m, _, a, _, c in redeems)
        assert all(json.loads(body) == {"code": INVITE} for *_, body, _ in redeems)
        assert not any(INVITE in p or INVITE in a or (INVITE.encode() in body and p != "/api/invites/redeem")
                       for _, p, a, body, _ in fake.seen)
        # Settings → Key: an invite link pasted there (with the Test button's address field) is redeemed the same way
        hub.set_key(None)
        b.auto.s.hub_url = ""
        fake.redeem = "invalid"
        code, raw, _ = call(srv, "/api/settings", {"hub_url": "", "hub_key": link}, raw=True)
        answers.append(raw)
        assert code == 500 and hub.INVITE_USED in json.loads(raw)["error"] and hub.get_key() is None
        fake.redeem = "ok"
        code, raw, _ = call(srv, "/api/settings", {"hub_url": "http://typed:1", "hub_key": link}, raw=True)
        answers.append(raw)
        assert code == 200 and hub.get_key() == GOOD_KEY and b.auto.s.hub_url == fake.url
        assert json.loads(raw)["hub"]["key"] == "pcs_…AAAA"
        answers.append(call(srv, "/api/state", raw=True)[1])
        # a hub that can't be reached: no key, Tailscale advice as for sign-in links
        hub.set_key(None)
        code, r, _ = call(srv, "/api/hub/join", {"link": f"http://127.0.0.1:9/join#code={INVITE}"})
        assert not r["ok"] and r["text"].startswith("Hub down") and r["tailscale"] == "" and hub.get_key() is None, r
        for a in answers:
            assert INVITE.encode() not in a and GOOD_KEY.encode() not in a and b"/join#" not in a, a
        for h in logging.getLogger().handlers:
            h.flush()
        log = Path(core.LOG_F).read_text(encoding="utf-8", errors="replace")
        assert "invite used" in log and INVITE not in log and "#code=" not in log and GOOD_KEY not in log
    finally:
        logging.getLogger("urllib3").setLevel(urllib3_level)
        t = getattr(b, "_icons_thread", None)
        if t:
            t.join(15)                                               # the icons check started by the join
        srv.stop()
        fake.stop()
        st.save = st_save
        _fresh_hub()


def test_weapon_icons_from_hub():
    """The weapon icons come from the hub when it has them: downloaded once per asset id with the key, checked with
    the app's own icons check (a bad file is refused, kept off this PC and not downloaded again), the team link not
    needed then. No icons on the hub (404): the team link still works as before."""
    from pcs_recorder import weaponicons
    hub = _fresh_hub()
    fake = InviteHub()
    auto = _Auto(str(TMP / "iconrecs"))
    auto.s.hub_url = fake.url
    b = pcs_server.Backend(auto)
    real_get = core.http_get
    drive = {"data": _icons_file(2), "calls": 0}

    def fake_drive(url, limit):
        drive["calls"] += 1
        return drive["data"]
    core.http_get = fake_drive
    Path(core.ICONS_F).unlink(missing_ok=True)
    weaponicons.STATE_F.unlink(missing_ok=True)
    fid = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345"
    try:
        # no key: the hub isn't asked; no team link either: nothing
        assert b.sync_icons() == "none" and not fake.seen
        hub.set_key(GOOD_KEY)
        # none on the hub yet (404): the team link is used as before
        core.SETTINGS["team_link"] = f"https://drive.google.com/file/d/{fid}/view"
        assert b.sync_icons() == "updated" and drive["calls"] == 1 and not b.icons_from_hub()
        assert Path(core.ICONS_F).read_bytes() == drive["data"] and fake.blob_calls == 0
        # the coach uploads the icons to the hub: downloaded once, the team link isn't asked any more
        one = _icons_file(3)
        fake.icons = ("a" * 32, one)
        n = len(b.messages)
        assert b.sync_icons() == "hub:updated" and Path(core.ICONS_F).read_bytes() == one and fake.blob_calls == 1
        assert any("from the team hub" in m["text"] for m in list(b.messages)[n:])
        assert b.icons_from_hub() and b.state()["iconsFromHub"] is True and drive["calls"] == 1
        blobs = [s for s in fake.seen if s[1].startswith("/_blob/")]
        assert all(a == "Bearer " + GOOD_KEY for _, _, a, _, _ in blobs) and not any(GOOD_KEY in s[1] for s in fake.seen)
        for _ in range(3):                                          # same asset id: never downloaded again
            assert b.sync_icons() == "hub:same"
        assert fake.blob_calls == 1 and drive["calls"] == 1
        # a new upload (new asset id): downloaded again
        two = _icons_file(5)
        fake.icons = ("b" * 32, two)
        assert b.sync_icons() == "hub:updated" and Path(core.ICONS_F).read_bytes() == two and fake.blob_calls == 2
        # a bad file on the hub: refused, the good copy stays, said once, not downloaded again
        fake.icons = ("c" * 32, b"PK\x03\x04 not icons")
        n = len(b.messages)
        b.sync_icons()
        assert Path(core.ICONS_F).read_bytes() == two and fake.blob_calls == 3
        assert sum("isn't usable" in m["text"] for m in list(b.messages)[n:]) == 1
        b.sync_icons()
        assert fake.blob_calls == 3 and sum("isn't usable" in m["text"] for m in list(b.messages)[n:]) == 1
        assert not list(Path(core.ICONS_F).parent.glob("*.part"))
        # the hub answers a placeholder drawing for a lost file: refused the same way
        fake.icons = ("d" * 32, None)
        b.sync_icons()
        assert Path(core.ICONS_F).read_bytes() == two and fake.blob_calls == 4
        # hub unreachable after icons came from it: the hub's copy stays (team link not used)
        fake.icons = ("e" * 32, one)
        assert b.sync_icons() == "hub:updated"
        calls = drive["calls"]
        fake.stop()
        assert b.sync_icons() == "hub:error" and Path(core.ICONS_F).read_bytes() == one and drive["calls"] == calls
        # page words: the team link is hidden once the hub gives the icons (leaving-Drive plan step 2)
        js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
        for text in ("iconsFromHub", "${S.iconsFromHub ? `<label class=\"field\"><span>${t('Weapon icons')}</span>",
                     "no team link needed", "From the team hub", "invite link"):
            assert text in js, text
    finally:
        core.http_get = real_get
        core.SETTINGS["team_link"] = ""
        Path(core.ICONS_F).unlink(missing_ok=True)
        weaponicons.STATE_F.unlink(missing_ok=True)
        _fresh_hub()


def test_tailscale_state():
    """Tailscale advice is looked up on this PC only: installed? connected (a 100.64.0.0/10 address)?"""
    import psutil
    from types import SimpleNamespace as NS
    pf = TMP / "pf"
    old_env = {k: os.environ.get(k) for k in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")}
    old_addrs = psutil.net_if_addrs
    try:
        for k in old_env:
            os.environ[k] = str(pf)
        assert pcs_server.tailscale_state("http://172.22.22.75:8420") == ""             # LAN: not Tailscale
        assert pcs_server.tailscale_state("http://pcs-hub:8420") == ""
        assert pcs_server.tailscale_state("http://100.74.165.47:8420") == "missing"
        assert pcs_server.tailscale_state("https://hub.tail1234.ts.net") == "missing"
        (pf / "Tailscale").mkdir(parents=True, exist_ok=True)
        (pf / "Tailscale" / "tailscale.exe").write_bytes(b"")
        psutil.net_if_addrs = lambda: {"Ethernet": [NS(address="192.168.1.20")], "lo": [NS(address="127.0.0.1")]}
        assert pcs_server.tailscale_state("http://100.74.165.47:8420") == "off"
        psutil.net_if_addrs = lambda: {"Ethernet": [NS(address="192.168.1.20")], "Tailscale": [NS(address="100.103.1.2")]}
        assert pcs_server.tailscale_state("http://100.74.165.47:8420") == "on"
    finally:
        psutil.net_if_addrs = old_addrs
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_setup_card_page():
    """Home's "Get set up" card: name, the choices (auto-record, mic sharing, voice call, transcripts: one screen, one
    line each), hub; the join call; the choices go through /api/setup/choice. Done once the questions are answered."""
    js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
    setup = js[js.index("function setupHTML"):js.index("function wireSetup")]
    full = setup[setup.index("if (setupHidden() || setupDone(st))"):]       # after the "One new question" card
    order = [full.index(t) for t in ("Your EEC name", "Your choices", "Record Apex by itself",
                                     "Share my mic with my team", "callChoiceHTML(st)", "Comms transcripts",
                                     "Join the team hub")]
    assert order == sorted(order), order
    assert "/api/hub/join" in js and "/api/setup/choice" in js
    share = js[js.index("const SHARE_HINT"):js.index("function setupHTML")]
    assert "Only if your team agreed that comms are recorded" in share and "TRANSCRIPT_HINT" in setup
    hint = js[js.index("const TRANSCRIPT_HINT"):js.index("function transcriptState")]
    assert "own mic" in hint and "Coming later" not in js
    done = js[js.index("function setupDone"):js.index("function choiceHTML")]
    assert "choicesDone(st)" in done and "st.rec" not in done           # auto-record off is a valid answer
    b = pcs_server.Backend(_Auto(str(TMP / "setuprecs")))
    assert b.state()["recorder"]["settingUp"] is False
    b.auto._setting_up = True
    assert b.state()["recorder"]["settingUp"] is True


def test_hub_uploads_refused_key_and_old_hub():
    """Scan + feed go in one request with the key; 401 stops hub uploads until the key changes; an old hub
    keeps working; the answer is summed up for the player."""
    from pcs_recorder import runtime
    hub = _fresh_hub()
    fake = FakeHub("new")
    folder = TMP / "hubup"
    folder.mkdir(exist_ok=True)
    files = [folder / "rec.scan.json", folder / "rec.feed.json"]
    for f in files:
        f.write_text("{}")
    s = _S(str(folder))
    s.hub_url, s.player = fake.url, "Tester"
    sender = runtime.Sender(s)
    try:
        hub.set_key(GOOD_KEY)
        where = sender.upload(files)
        assert where == ["the team hub"] and where.hub_note == "Sent to hub: 11 games", (where, where.hub_note)
        ups = [(m, p, a) for m, p, a in fake.seen if p == "/api/scans"]
        assert len(ups) == 1 and ups[0][2] == "Bearer " + GOOD_KEY                       # one request, with the key
        body = fake.bodies[fake.seen.index(ups[0])]
        assert b"rec.scan.json" in body and b"rec.feed.json" in body
        sender.report({"id": "Tester-rec-1", "status": "uploaded"})
        assert fake.seen[-1] == ("POST", "/api/recorder/sessions", "Bearer " + GOOD_KEY)
        from pcs_recorder import eec
        assert eec.from_hub(fake.url, "PCS", 0, 1) is None and fake.seen[-1][1] == "/api/db/scrims"
        # wrong key: refused once, then no more requests until the key changes
        hub.set_key(BAD_KEY)
        for _ in range(3):
            try:
                sender.upload(files)
                raise AssertionError("upload succeeded with a refused key")
            except ConnectionError as e:
                assert "refused your key" in str(e) and BAD_KEY not in str(e)
        assert len([1 for _, p, a in fake.seen if a == "Bearer " + BAD_KEY]) == 1          # tried once only
        hub.set_key(GOOD_KEY)                                                            # new key: sent again
        assert sender.upload(files) == ["the team hub"]
        # an old hub: same upload, no import answer
        old = FakeHub("old")
        try:
            s.hub_url = old.url
            for k in (GOOD_KEY, None):
                hub.set_key(k)
                where = sender.upload(files)
                assert where == ["the team hub"] and where.hub_note == "Sent to hub"
        finally:
            old.stop()
        # no hub set: nothing goes anywhere, the results stay on this PC (no Google Drive any more)
        s.hub_url = ""
        n = len(fake.seen)
        from pcs_recorder.core import NoHub
        try:
            sender.upload(files)
            raise AssertionError("results sent without a hub")
        except NoHub as e:
            assert "No team hub yet" in str(e)
        assert len(fake.seen) == n
    finally:
        fake.stop()
        _fresh_hub()


def test_hub_only_results_page():
    """No Google Drive on the page any more: Get set up has three steps (name, choices, hub) and is done only with
    the hub; Home and Settings show "Results: Team hub", or "No team hub yet" with the results kept on this PC; no
    Google (Drive) sign-in button or coach's address; saving works without those fields."""
    js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
    assert "function hubSet()" in js and "r.settings.hub_url" in js[js.index("function hubSet()"):][:200]
    assert "driveOff" not in js and "S.google" not in js and "/api/signin" not in js and "su-google" not in js
    assert "function setupDone(st) { return st.name && st.hub && choicesDone(st); }" in js
    setup = js[js.index("function setupHTML"):js.index("function wireSetup")]
    assert "const total = 3;" in setup and "t('{n} of {total} done', {n, total})" in setup and "Google Drive" not in setup
    assert "Until you join, your results stay on this PC." in setup
    home = js[js.index("function renderHome"):js.index("function renderHome") + 6000]
    assert "hubSet() ?" in home and "Sent to the team hub" in home and "No team hub yet" in home
    assert "Kept on this PC until you join the hub" in home
    sett = js[js.index("function renderSettings"):js.index("function settingsBody")]
    assert "${hubSet() ?" in sett and "t('Your results go to the team hub.')}</small>" in sett
    assert "Your results stay on this PC until you join your team\\'s hub" in sett and "f-signin" not in sett
    body = js[js.index("function settingsBody"):js.index("function settingsBody") + 600]
    assert "for (const k of ['team_link']) { const el = $('#f-' + k); if (el)" in body
    assert "$('#f-team_link').value" not in js


def test_team_window_signed_in():
    """Team tab: the hub's pages open in a second app window, signed in through the hub's /login#key=… page
    (the key after '#', never sent to a server); an old hub opens the page itself."""
    hub = _fresh_hub()
    fake = FakeHub("new")
    auto = _Auto(str(TMP / "team"))
    auto.s.hub_url = fake.url
    b = pcs_server.Backend(auto)
    opened = []
    b.open_window = lambda url, title: opened.append(url) or True
    srv = pcs_server.Server(b)
    srv.start()
    try:
        hub.set_key(GOOD_KEY)
        code, raw, _ = call(srv, "/api/hub/open", {"path": "/lootbook/"}, raw=True)
        assert code == 200 and json.loads(raw) == {"window": True} and GOOD_KEY.encode() not in raw
        url = opened[-1]
        before, _, frag = url.partition("#")
        assert before == f"{fake.url}/login?next=/lootbook/" and frag == "key=" + GOOD_KEY, url
        call(srv, "/api/hub/open", {"path": "/#/scanner"})
        assert opened[-1].startswith(f"{fake.url}/login?next=/%23/scanner#key=")
        call(srv, "/api/hub/open", {"path": "//evil.example/"})
        assert opened[-1].startswith(f"{fake.url}/login?next=/#key=")                    # only the hub's own pages
        hub.set_key(None)
        call(srv, "/api/hub/open", {"path": "/lootbook/"})
        assert opened[-1] == f"{fake.url}/lootbook/"
        old = FakeHub("old")
        try:
            auto.s.hub_url = old.url
            hub.set_key(GOOD_KEY)
            call(srv, "/api/hub/open", {"path": "/lootbook/"})
            assert opened[-1] == f"{old.url}/lootbook/"                                  # old hub: no sign-in page
        finally:
            old.stop()
        auto.s.hub_url = ""
        assert call(srv, "/api/hub/open", {"path": "/"})[0] == 500
    finally:
        srv.stop()
        fake.stop()
        _fresh_hub()


PLAYER_KEY = "pcs_" + "C" * 43


class NotesHub:
    """A hub 0.4 with coach notes, on localhost: GOOD_KEY = the coach (Blakey), PLAYER_KEY = the player Moe, who
    recorded and sent the scan of `REC`. Same answers and rules as the real hub (AGENT.md), kept small."""
    REC = "Apex Legends_2026.11.07-21.42"

    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import parse_qs, urlsplit
        import threading
        self.notes, self.seen, self.calls = {}, {}, []
        self.replies, self.with_replies = {}, True        # replies under notes (hub 0.6.x); False = an older hub
        hub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _go(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else {}
                u = urlsplit(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                auth = self.headers.get("Authorization", "")
                hub.calls.append((self.command, u.path, q, body, auth))
                me = {"Bearer " + GOOD_KEY: ("Blakey", "coach"), "Bearer " + PLAYER_KEY: ("Moe", "player")}.get(auth)
                if not me:
                    return self._send(401, {"detail": "bad key", "error": "bad_key"})
                coach, p = me[1] == "coach", u.path
                if p == "/api/annotations" and self.command == "GET":
                    want = q.get("player") or ("Moe" if coach else me[0])
                    if not coach and want != me[0]:
                        return self._send(403, {"detail": "no", "error": "forbidden"})
                    known = q.get("recording") == hub.REC and want == "Moe"
                    notes = [dict(x, seen=me[0] in hub.seen.get(x["id"], []), **({"seenBy": {s: "t" for s in hub.seen.get(x["id"], [])}} if coach else {}),
                                  **({"replies": hub.replies.get(x["id"], [])} if hub.with_replies else {}))
                             for x in hub.notes.values() if known]
                    return self._send(200, {"recording": q.get("recording"), "player": want, "known": known,
                                            "players": ["Moe"] if coach and known else [],
                                            "me": {"name": me[0], "role": me[1]}, "notes": notes})
                if "/replies" in p and hub.with_replies:
                    parts = p.split("/")                 # /api/annotations/<id>/replies[/<rid>]
                    nid = parts[3]
                    if nid not in hub.notes:
                        return self._send(404, {"detail": "No such note.", "error": "not_found"})
                    rs = hub.replies.setdefault(nid, [])
                    if self.command == "DELETE":
                        r = next((x for x in rs if x["id"] == parts[5]), None)
                        if not r:
                            return self._send(404, {"detail": "No such reply.", "error": "not_found"})
                        if not coach and r["by"] != me[0]:
                            return self._send(403, {"detail": "Only your own replies.", "error": "forbidden"})
                        rs.remove(r)
                        return self._send(200, {"deleted": True, "replies": rs})
                    kind = "ack" if body.get("ack") else "text"
                    r = next((x for x in rs if kind == "ack" and x["kind"] == "ack" and x["by"] == me[0]), None)
                    if not r:
                        r = {"id": f"re-{sum(map(len, hub.replies.values())) + 1}", "note": nid, "by": me[0],
                             "role": me[1], "kind": kind, "text": body.get("text", ""), "at": "2026-11-19T20:00:00Z"}
                        rs.append(r)
                    return self._send(200, {"reply": r, "replies": rs})
                if p.endswith("/seen"):
                    hub.seen.setdefault(p.split("/")[3], []).append(me[0])
                    return self._send(200, {"seen": True})
                if not coach:
                    return self._send(403, {"detail": "Your key can't do this. Coach only.", "error": "forbidden"})
                if p == "/api/annotations" and self.command == "POST":
                    if body.get("recording") != hub.REC or body.get("player") != "Moe":
                        return self._send(404, {"detail": "This recording isn't on the hub", "error": "unknown_recording"})
                    nid = f"an-{len(hub.notes) + 1}"
                    hub.notes[nid] = dict(body, id=nid, version=1, by="Blakey")
                    return self._send(200, hub.notes[nid])
                nid = p.split("/")[-1]
                if nid not in hub.notes:
                    return self._send(404, {"detail": "No such note.", "error": "not_found"})
                if self.command == "PUT":
                    if q.get("if_version") and int(q["if_version"]) != hub.notes[nid]["version"]:
                        return self._send(409, {"detail": "The note was changed meanwhile: reload it.", "error": "version_conflict"})
                    hub.notes[nid].update(body, version=hub.notes[nid]["version"] + 1)
                    return self._send(200, hub.notes[nid])
                if self.command == "DELETE":
                    del hub.notes[nid]
                    return self._send(200, {"deleted": True})
                return self._send(404, {"detail": "Not Found"})

            do_GET = do_POST = do_PUT = do_DELETE = _go

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_coach_notes():
    """Review player notes: the coach writes them through the app (hub key with the coach role), the player reads
    them; offline the last ones fetched still show; no hub / no key / a hub without notes: nothing."""
    hub = _fresh_hub()
    fake, old = NotesHub(), FakeHub()
    folder = TMP / "notes"
    folder.mkdir(exist_ok=True)
    rec = folder / (NotesHub.REC + ".mp4")
    rec.write_bytes(b"x" * 100)
    other = folder / "Someone else.mkv"
    other.write_bytes(b"y" * 100)
    auto = _Auto(str(TMP / "notesrecs"))
    auto.s.hub_url = fake.url
    b = pcs_server.Backend(auto)
    b.add_paths([str(rec), str(other)])
    ids = {x["name"]: x["id"] for x in b.library()}
    vid, vother = ids[rec.name], ids[other.name]
    srv = pcs_server.Server(b)
    srv.start()
    pen = {"kind": "pen", "color": "#ff3b30", "pts": [[0.1, 0.2], [0.3, 0.4]]}
    try:
        # no key: nothing, and nothing asked of the hub
        r = call(srv, f"/api/library/{vid}/notes")[1]
        assert r == {"available": False, "notes": []} and not fake.calls
        # the coach: sees whose recording it is, writes a note
        hub.set_key(GOOD_KEY)
        r = call(srv, f"/api/library/{vid}/notes")[1]
        assert r["available"] and not r["offline"] and r["me"]["role"] == "coach" and r["players"] == ["Moe"], r
        assert fake.calls[-1][2] == {"recording": NotesHub.REC} and fake.calls[-1][4] == "Bearer " + GOOD_KEY
        assert GOOD_KEY not in fake.calls[-1][1] and not any(GOOD_KEY in str(v) for v in fake.calls[-1][2].values())
        code, r, _ = call(srv, "/api/notes/save", {"id": vid, "player": "Moe", "note": {
            "t": 61.5, "dur": 5, "text": "Rotate earlier", "scope": "squad", "drawings": [pen], "junk": 1}})
        assert code == 200 and [n["text"] for n in r["notes"]] == ["Rotate earlier"], r
        sent = fake.calls[-2]
        assert sent[0] == "POST" and sent[3] == {"recording": NotesHub.REC, "player": "Moe", "t": 61.5, "dur": 5,
                                                 "text": "Rotate earlier", "scope": "squad", "drawings": [pen]}, sent
        n = r["notes"][0]
        r = call(srv, "/api/notes/save", {"id": vid, "player": "Moe", "note": {**n, "text": "Rotate now"}})[1]
        assert r["notes"][0]["text"] == "Rotate now" and r["notes"][0]["version"] == 2
        assert fake.calls[-2][0] == "PUT" and fake.calls[-2][2] == {"if_version": "1"}
        # a 2D replay range (hub 0.6, seconds after the jump) goes with the note; null / null clears it
        call(srv, "/api/notes/save", {"id": vid, "player": "Moe", "note": {**r["notes"][0], "replayFrom": 30.5, "replayTo": 60}})
        assert fake.calls[-2][0] == "PUT" and fake.calls[-2][3]["replayFrom"] == 30.5 and fake.calls[-2][3]["replayTo"] == 60
        code, r, _ = call(srv, "/api/notes/save", {"id": vid, "player": "Moe", "note": {**n, "text": "stale"}})
        assert code == 500 and "409" in r["error"] and "reload" in r["error"], r                # someone changed it
        # a recording the hub doesn't know: said so, and saving is refused with the hub's words
        r = call(srv, f"/api/library/{vother}/notes")[1]
        assert r["available"] and r["known"] is False and fake.calls[-1][2] == {"recording": "Someone else"}
        code, r, _ = call(srv, "/api/notes/save", {"id": vother, "player": "Moe", "note": {"t": 1, "text": "x"}})
        assert code == 500 and "isn't on the hub" in r["error"]
        # the player: reads the note (with the drawing), can't write, marks it seen
        hub.set_key(PLAYER_KEY)
        r = call(srv, f"/api/library/{vid}/notes")[1]
        assert r["me"]["role"] == "player" and r["notes"][0]["drawings"] == [pen] and r["notes"][0]["seen"] is False
        code, r, _ = call(srv, "/api/notes/save", {"id": vid, "note": {"t": 1, "text": "mine"}})
        assert code == 500 and "403" in r["error"] and len(fake.notes) == 1
        assert call(srv, "/api/notes/seen", {"id": vid, "note_ids": [n["id"], "../../evil"]})[0] == 500   # bad id refused
        assert fake.seen == {n["id"]: ["Moe"]}
        # offline: the last answer for this recording, saved in the data folder
        fake.stop()
        r = call(srv, f"/api/library/{vid}/notes")[1]
        assert r["available"] and r["offline"] and r["notes"][0]["text"] == "Rotate now", r
        assert list((Path(os.environ["PCS_DATA_DIR"]) / "notes-cache").glob("*.json"))
        # a hub from before notes (0.3: no /api/annotations): nothing changes in the review
        auto.s.hub_url = old.url
        hub.set_key(GOOD_KEY)
        assert call(srv, f"/api/library/{vid}/notes")[1] == {"available": False, "notes": []}
        # no hub address: nothing
        auto.s.hub_url = ""
        assert call(srv, f"/api/library/{vid}/notes")[1]["available"] is False
        assert call(srv, "/api/notes/save", {"id": vid, "note": {}})[0] == 500
        assert call(srv, "/api/library/000000000000/notes")[0] == 500
    finally:
        srv.stop()
        old.stop()
        _fresh_hub()
        core.SETTINGS["library"] = [p for p in core.SETTINGS.get("library", []) if not p.startswith(str(folder))]


def test_note_replies():
    """Under a note: the player sends "Got it" (once) or a short reply, the coach answers back; the replies come
    with the notes and stay readable offline; a hub from before replies: no reply box (no `replies` field)."""
    hub = _fresh_hub()
    fake = NotesHub()
    rec = TMP / "notes3" / (NotesHub.REC + ".mp4")
    rec.parent.mkdir(exist_ok=True)
    rec.write_bytes(b"x")
    auto = _Auto(str(TMP / "notesrecs3"))
    auto.s.hub_url = fake.url
    b = pcs_server.Backend(auto)
    b.add_paths([str(rec)])
    vid = next(x["id"] for x in b.library() if x["path"] == str(rec))
    srv = pcs_server.Server(b)
    srv.start()
    try:
        hub.set_key(GOOD_KEY)
        nid = b.note_change(vid, "save", {"player": "Moe", "note": {"t": 3, "text": "Rotate earlier"}})["notes"][0]["id"]
        hub.set_key(PLAYER_KEY)
        r = call(srv, f"/api/library/{vid}/notes")[1]
        assert r["notes"][0]["replies"] == []
        code, r, _ = call(srv, "/api/notes/reply", {"id": vid, "note_id": nid, "ack": True})
        assert code == 200 and [(x["kind"], x["by"]) for x in r["notes"][0]["replies"]] == [("ack", "Moe")], r
        assert fake.calls[-2][:4] == ("POST", f"/api/annotations/{nid}/replies", {}, {"ack": True})
        call(srv, "/api/notes/reply", {"id": vid, "note_id": nid, "ack": True})          # "Got it" twice: one
        r = call(srv, "/api/notes/reply", {"id": vid, "note_id": nid, "text": "  On it  "})[1]
        assert [x["text"] for x in r["notes"][0]["replies"]] == ["", "On it"]
        assert fake.calls[-2][3] == {"text": "On it"}
        # empty, too long, a bad id: refused before anything reaches the hub
        n = len(fake.calls)
        for bad in ({"note_id": nid, "text": "  "}, {"note_id": nid, "text": "x" * 501}, {"note_id": "../x", "ack": True}):
            assert call(srv, "/api/notes/reply", {"id": vid, **bad})[0] == 500
        assert len(fake.calls) == n
        # the coach answers back; the player removes his text reply
        hub.set_key(GOOD_KEY)
        r = call(srv, "/api/notes/reply", {"id": vid, "player": "Moe", "note_id": nid, "text": "Good"})[1]
        assert [(x["by"], x["role"]) for x in r["notes"][0]["replies"]][-1] == ("Blakey", "coach")
        hub.set_key(PLAYER_KEY)
        rid = r["notes"][0]["replies"][1]["id"]
        r = call(srv, "/api/notes/unreply", {"id": vid, "note_id": nid, "reply_id": rid})[1]
        assert [x["text"] for x in r["notes"][0]["replies"]] == ["", "Good"]
        assert call(srv, "/api/notes/unreply", {"id": vid, "note_id": nid, "reply_id": r["notes"][0]["replies"][1]["id"]})[0] == 500
        # offline: the replies saved with the notes still show; sending one says why it failed
        fake.stop()
        r = call(srv, f"/api/library/{vid}/notes")[1]
        assert r["offline"] and [x["text"] for x in r["notes"][0]["replies"]] == ["", "Good"]
        code, r, _ = call(srv, "/api/notes/reply", {"id": vid, "note_id": nid, "ack": True})
        assert code == 500 and r["error"]
    finally:
        srv.stop()
        _fresh_hub()
        core.SETTINGS["library"] = [p for p in core.SETTINGS.get("library", []) if p != str(rec)]
    # a hub from before replies: notes come without the field, the page then shows no reply box
    from pcs_recorder import notes
    assert "replies" not in notes.clean_note({"id": "an-1", "t": 1})
    n = notes.clean_note({"id": "an-1", "t": 1, "replies": [{"id": "re-1", "by": "<b>Moe</b>", "role": "admin",
                                                              "kind": "x", "text": 5, "at": None, "junk": 1}, "bad"]})
    assert n["replies"] == [{"id": "re-1", "by": "<b>Moe</b>", "role": "player", "kind": "text", "text": "5", "at": ""}]
    assert notes.clean_note({"id": "an-1", "replies": "nope"})["replies"] == []


def test_review_reply_box_in_page():
    """The review player draws replies, a "Got it" button and a reply box under each note (only when the hub sends
    replies), and a reply draft survives the notes list being drawn again."""
    js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
    for s in ("function repliesHTML", 'data-a="ack"', "'/api/notes/reply'", "'/api/notes/unreply'",
              "if (!Array.isArray(n.replies)) return ''", "replyDrafts[inp.dataset.reply]", "Replies need the team hub."):
        assert s in js, s
    css = (Path(pcs_server.WEB) / "app.css").read_text(encoding="utf-8")
    assert ".nreply{" in css and ".nreplies{" in css


def test_coach_notes_delete():
    hub = _fresh_hub()
    fake = NotesHub()
    rec = TMP / "notes2" / (NotesHub.REC + ".mp4")
    rec.parent.mkdir(exist_ok=True)
    rec.write_bytes(b"x")
    auto = _Auto(str(TMP / "notesrecs2"))
    auto.s.hub_url = fake.url
    b = pcs_server.Backend(auto)
    b.add_paths([str(rec)])
    vid = next(x["id"] for x in b.library() if x["path"] == str(rec))
    try:
        hub.set_key(GOOD_KEY)
        r = b.note_change(vid, "save", {"player": "Moe", "note": {"t": 3, "text": "a"}})
        assert len(r["notes"]) == 1
        r = b.note_change(vid, "delete", {"player": "Moe", "note_id": r["notes"][0]["id"]})
        assert r["notes"] == [] and fake.calls[-2][0] == "DELETE"
    finally:
        fake.stop()
        _fresh_hub()
        core.SETTINGS["library"] = [p for p in core.SETTINGS.get("library", []) if p != str(rec)]


def test_hub_key_never_in_logs_or_data_files():
    """After everything above: the key's text is in no file of the data folder (app.log, recorder.json…)."""
    import logging
    for h in logging.getLogger().handlers:
        h.flush()
    hits = []
    for p in Path(os.environ["PCS_DATA_DIR"]).rglob("*"):
        if p.is_file():
            data = p.read_bytes()
            if GOOD_KEY.encode() in data or BAD_KEY.encode() in data:
                hits.append(p.name)
    assert not hits, hits


def test_hub_retry_with_real_hub_requests():
    """Recorder + Sender + hub.py against a hub on localhost. Hub not reachable: the results wait (Drive is not used
    on the hub). A recording an older version sent to Drive only, then a refused key: the Recordings list says
    "Not on hub yet" and why; once the hub is reachable and the key is fixed, it goes to the hub by itself, once."""
    from pcs_recorder import retention, runtime, settings as st
    from pcs_recorder.core import Recorder
    hub = _fresh_hub()
    fake = FakeHub("new")
    folder = TMP / "hubretry"
    folder.mkdir(exist_ok=True)
    v = folder / "Apex Legends_retry.mp4"
    v.write_bytes(DATA)
    out = v.with_suffix(".scan")
    out.mkdir(exist_ok=True)
    (out / (v.stem + ".scan.json")).write_text('{"games": [{"map": "SP"}]}')
    (out / (v.stem + ".feed.json")).write_text("{}")
    retention.SENT_FILE.unlink(missing_ok=True)
    s = st.Settings(folder=str(folder), player="Tester", hub_url="http://127.0.0.1:9")      # nothing listens there
    notes = []

    class UI:
        def notify(self, t, m, sticky=False, action=None):
            notes.append((t, m))
    sender = runtime.Sender(s)
    rec = Recorder(s, None, sender, UI(), None, is_apex_running=lambda: False)
    rec.idx = {"k": retention.Entry(path=str(v), started=time.time(), status="scanned")}

    class Auto:
        pass
    auto = Auto()
    auto.s, auto.rec, auto.sender = s, rec, sender
    b = pcs_server.Backend(auto)
    srv = pcs_server.Server(b)
    srv.start()
    try:
        hub.set_key(BAD_KEY)
        rec._retry_uploads()
        assert rec.idx["k"].status == "scanned" and "not sent yet" in rec.idx["k"].note    # waits on this PC
        # what an older version left: results on Drive only, hub pending
        rec.idx["k"].status, rec.idx["k"].note = "uploaded", ""
        rec.sent["k"] = {"hub": "pending", "why": "Hub not reachable", "drive": "sent"}
        it = next(x for x in call(srv, "/api/library")[1] if x["name"] == v.name)
        assert it["hub"] == {"hub": "pending", "why": "Hub not reachable"}, it
        rec._retry_hub()                                                               # still down
        assert rec.hub_state("k")["why"] == "Hub down" and rec.hub_next > time.time()     # nothing listens there
        s.hub_url = fake.url                                                           # hub reachable (new address)
        rec._retry_hub()
        assert rec.hub_state("k") == {"hub": "pending", "why": "Key refused"}
        n = len(fake.seen)
        for _ in range(3):
            rec._retry_hub()
        assert len(fake.seen) == n                                                     # nothing asked with that key
        hub.set_key(GOOD_KEY)                                                          # key fixed: goes out by itself
        rec._retry_hub()
        assert rec.hub_state("k") == {"hub": "sent", "why": ""}
        ups = [a for m, p, a in fake.seen if p == "/api/scans" and a == "Bearer " + GOOD_KEY]
        assert len(ups) == 1 and rec.idx["k"].note == "Sent to hub: 11 games"
        assert ("Sent to hub", "1 game: Storm Point: now on the team hub.") in notes, notes
        it = next(x for x in call(srv, "/api/library")[1] if x["name"] == v.name)
        assert it["hub"]["hub"] == "sent" and it["note"] == "Sent to hub: 11 games"
        rec._retry_hub(); rec._retry_uploads()
        assert len([1 for m, p, a in fake.seen if p == "/api/scans"]) == 2             # 1 refused + 1 taken: no more
    finally:
        srv.stop()
        fake.stop()
        _fresh_hub()


class SessionHub:
    """A hub 0.5 with Watch together, on localhost, kept small: GOOD_KEY = the coach (Blakey), PLAYER_KEY = Moe.
    HTTP as the real hub (AGENT.md) and a hand-made websocket (handshake + text frames) for the pushes."""

    def __init__(self, clock_ahead=5.0):
        import base64
        import hashlib
        import socket
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import urlsplit
        self.calls, self.ws_auth, self.socks, self.reports = [], [], [], []
        self.audio_gets, self.uploads, self.upload_code = [], [], 200
        self.ahead, self.state = clock_ahead, None
        self.has_plans, self.extras_more = True, {}
        hub = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _go(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                multipart = "multipart/form-data" in self.headers.get("Content-Type", "")
                body = {"_multipart": raw} if multipart else (json.loads(raw) if raw else {})
                p = urlsplit(self.path).path
                auth = self.headers.get("Authorization", "")
                hub.calls.append((self.command, self.path, body, auth))
                me = {"Bearer " + GOOD_KEY: ("Blakey", "coach"), "Bearer " + PLAYER_KEY: ("Moe", "player")}.get(auth)
                if not me:
                    return self._send(401, {"detail": "bad key", "error": "bad_key"})
                if p.endswith("/ws") and self.headers.get("Upgrade", "").lower() == "websocket":
                    hub.ws_auth.append((self.path, auth))
                    acc = base64.b64encode(hashlib.sha1((self.headers["Sec-WebSocket-Key"] +
                                                         "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
                    self.send_response(101)
                    self.send_header("Upgrade", "websocket")
                    self.send_header("Connection", "Upgrade")
                    self.send_header("Sec-WebSocket-Accept", acc)
                    self.end_headers()
                    self.wfile.flush()
                    sock = self.connection
                    hub.socks.append(sock)
                    hub.push({"type": "state", "state": hub.state, "me": {"name": me[0], "role": me[1]}}, [sock])
                    try:
                        while True:
                            m = hub.read_frame(sock)
                            if m is None:
                                break
                            m = json.loads(m)
                            if m["type"] == "ping":
                                hub.push({"type": "pong", "c": m["c"], "s": m["c"] + hub.ahead}, [sock])
                            elif m["type"] == "report":
                                hub.reports.append((me[0], m))
                    except OSError:
                        pass
                    self.close_connection = True
                    return
                coach = me[1] == "coach"
                if p == "/api/me":
                    return self._send(200, {"name": me[0], "role": me[1]})
                if p == "/api/sessions" and self.command == "GET":
                    return self._send(200, {"sessions": [{"id": "s-1", "coach": "Blakey", "game": {"map": "SP"},
                                                          "members": ["Blakey"], "canJoin": True}] if hub.state else []})
                if p == "/api/coach/plans":
                    if not hub.has_plans:
                        return self._send(404, {"detail": "Not Found"})
                    if not coach:
                        return self._send(403, {"detail": "Your key can't do this. Coach only.", "error": "forbidden"})
                    return self._send(200, {"plans": [{"id": "pl-1", "title": "Tuesday", "moments": 3, "games": 2},
                                                      {"id": "pl-2", "title": "Empty", "moments": 0, "games": 0}, "junk"]})
                if p == "/api/videos":
                    return self._send(200, {"games": [{"gameKey": "g-1", "map": "SP", "players": ["Moe"], "videos": ["Moe"]}]})
                if p == "/api/sessions" and self.command == "POST":
                    if not coach:
                        return self._send(403, {"detail": "Your key can't do this. Coach only.", "error": "forbidden"})
                    hub.state = {"id": "s-1", "coach": "Blakey", "gameKey": body["gameKey"] or "g-1", "povs": [],
                                 "focus": "Moe", "playing": False, "t": 0, "at": 0, "speed": 1, "strokes": [], "members": {},
                                 "rev": 0, "range": [-150, 600]}
                    if body.get("plan"):
                        hub.state["plan"] = {"id": body["plan"], "title": "Tuesday", "at": 0, "covered": {"m-1": 1},
                                             "items": [{"id": "m-1", "gameKey": "g-1", "t": 45, "note": "drop"},
                                                       {"id": "m-2", "gameKey": "g-2", "t": 300, "note": "fight"}]}
                    return self._send(200, hub.state)
                if p == "/api/sessions/s-1" and self.command == "GET":
                    return self._send(200, hub.state)
                if p == "/api/sessions/s-1/join":
                    return self._send(200, hub.state)
                if p == "/api/sessions/s-1/leave":
                    return self._send(200, {"left": True})
                if p == "/api/sessions/s-1/flag":
                    return self._send(200, {"id": "f-1", "player": me[0], "t": body.get("t")})
                if p == "/api/review-extras":
                    return self._send(200, {"recording": "x", "player": me[0], "games": [
                        {"gameKey": "g-1", "jumpAt": 200.0, "bookmarks": [{"t": 75.0, "text": "Rotate here"}],
                         "talk": [{"id": "ta-0123456789ab", "track": "mic", "segments": [
                             {"a0": 0, "a1": 10, "g0": 70, "g1": 80, "speed": 1, "gameKey": "g-1"}]}],
                         **hub.extras_more}]})
                if p.startswith("/api/session-audio/"):
                    data = b"TALK" * 1000
                    hub.audio_gets.append(p)
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/mp4")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if not coach:
                    return self._send(403, {"detail": "Your key can't do this. Coach only.", "error": "forbidden"})
                if p == "/api/sessions/s-1/control":
                    hub.state = dict(hub.state, playing=body["action"] == "play", t=body.get("t", 0), rev=hub.state["rev"] + 1)
                    hub.push({"type": "state", "state": hub.state})
                    return self._send(200, hub.state)
                if p == "/api/sessions/s-1/draw":
                    hub.state = dict(hub.state, strokes=hub.state["strokes"] + [body["stroke"]], rev=hub.state["rev"] + 1)
                    hub.push({"type": "stroke", "op": "put", "stroke": body["stroke"], "rev": hub.state["rev"]})
                    return self._send(200, {"rev": hub.state["rev"]})
                if p == "/api/sessions/s-1/end":
                    hub.push({"type": "ended", "reason": "ended"})
                    hub.state = None
                    return self._send(200, {"ended": True})
                if p == "/api/sessions/s-1/pointer":
                    hub.push({"type": "pointer", **body})
                    return self._send(200, {"ok": True})
                if p == "/api/sessions/s-1/bookmark":
                    return self._send(200, {"id": "b-1", "t": body.get("t"), "text": body.get("text")})
                if p == "/api/session-audio" and self.command == "POST":
                    hub.uploads.append(body["_multipart"])
                    return self._send(hub.upload_code, {"id": "ta-1"})
                return self._send(404, {"detail": "Not Found"})

            do_GET = do_POST = _go

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self._socket = socket
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @staticmethod
    def read_frame(sock):
        def exact(n):
            b = b""
            while len(b) < n:
                c = sock.recv(n - len(b))
                if not c:
                    raise OSError("closed")
                b += c
            return b
        b0, b1 = exact(2)
        n = b1 & 0x7F
        if n == 126:
            n = int.from_bytes(exact(2), "big")
        elif n == 127:
            n = int.from_bytes(exact(8), "big")
        mask = exact(4) if b1 & 0x80 else b"\0\0\0\0"
        data = bytes(c ^ mask[i % 4] for i, c in enumerate(exact(n)))
        return None if b0 & 0x0F == 8 else data.decode()

    def push(self, msg, socks=None):
        data = json.dumps(msg).encode()
        n = len(data)
        head = bytes([0x81, n]) if n < 126 else bytes([0x81, 126]) + n.to_bytes(2, "big") if n < 65536 else \
            bytes([0x81, 127]) + n.to_bytes(8, "big")
        for s in list(socks or self.socks):
            try:
                s.sendall(head + data)
            except OSError:
                pass

    def stop(self):
        for s in self.socks:
            try:
                s.close()
            except OSError:
                pass
        self.httpd.shutdown()
        self.httpd.server_close()


def test_watch_together():
    """Watch together through the app: the window talks to the app only, the app talks to the hub with the key in
    the header (HTTP and websocket), keeps the session state from the pushes, estimates the hub's clock."""
    hub = _fresh_hub()
    fake = SessionHub(clock_ahead=5.0)
    auto = _Auto(str(TMP / "watchrecs"))
    auto.s.hub_url = fake.url
    b = pcs_server.Backend(auto)
    srv = pcs_server.Server(b)
    srv.start()

    def wait_for(cond, s=5):
        end = time.time() + s
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.05)
        return False
    try:
        assert call(srv, "/api/watch/list")[1] == {"available": False, "sessions": [], "games": [], "role": ""}
        assert call(srv, "/api/watch/list", token=False)[0] == 403
        assert not fake.calls                                               # no key: nothing asked of the hub
        hub.set_key(GOOD_KEY)
        r = call(srv, "/api/watch/list?fresh=1")[1]
        assert r["available"] and r["role"] == "coach" and r["games"][0]["gameKey"] == "g-1" and r["sessions"] == []
        code, snap, _ = call(srv, "/api/watch/start", {"gameKey": "g-1"})
        assert code == 200 and snap["sid"] == "s-1" and snap["state"]["gameKey"] == "g-1", snap
        assert fake.calls[-1][:3] == ("POST", "/api/sessions", {"gameKey": "g-1"})
        assert wait_for(lambda: b.watch.connected and len(b.watch.samples) >= 3)
        assert fake.ws_auth == [("/api/sessions/s-1/ws", "Bearer " + GOOD_KEY)]
        assert all(GOOD_KEY not in c[1] for c in fake.calls)                 # never in an address
        snap = call(srv, f"/api/watch/poll?seq={snap['seq']}&wait=2")[1]
        assert snap["connected"] and snap["me"] == {"name": "Blakey", "role": "coach"}
        assert abs(snap["offset"] - 5.0) < 0.2 and snap["rtt"] is not None   # the hub's clock, 5 s ahead here
        # the coach plays: the answer and the push both carry the new state
        code, snap, _ = call(srv, "/api/watch/control", {"action": "play", "t": 12.5, "junk": 1})
        assert code == 200 and snap["state"]["playing"] and snap["state"]["rev"] == 1
        assert fake.calls[-1][2] == {"action": "play", "t": 12.5}
        # a drawing: pushed as a stroke, applied to the state the window reads
        seq = snap["seq"]
        stroke = {"id": "k1", "kind": "arrow", "color": "#ffd60a", "pts": [[0.1, 0.1], [0.5, 0.5]]}
        assert call(srv, "/api/watch/draw", {"op": "put", "stroke": stroke})[0] == 200
        snap = call(srv, f"/api/watch/poll?seq={seq}&wait=3")[1]
        assert wait_for(lambda: b.watch.state["strokes"] == [stroke]) and b.watch.state["rev"] == 2
        # a push that skips a revision: the app asks for the whole state
        fake.state = dict(fake.state, rev=9, focus="Zed")
        fake.push({"type": "stroke", "op": "clear", "rev": 9})
        assert wait_for(lambda: b.watch.state["focus"] == "Zed" and b.watch.state["rev"] == 9)
        assert ("GET", "/api/sessions/s-1", {}, "Bearer " + GOOD_KEY) in fake.calls
        # presence and positions, and this app's own report over the websocket
        fake.push({"type": "members", "members": {"Moe": {"t": 3.0, "connected": True}}})
        assert wait_for(lambda: b.watch.state["members"].get("Moe", {}).get("t") == 3.0)
        assert call(srv, "/api/watch/report", {"t": 14.25, "buffering": True})[1] == {"ok": True}
        assert wait_for(lambda: fake.reports == [("Blakey", {"type": "report", "t": 14.25, "buffering": True, "browsing": False})])
        # the window's long poll returns at once on a change, else after the wait
        t0 = time.time()
        s2 = call(srv, f"/api/watch/poll?seq={b.watch.seq}&wait=0.5")[1]
        assert 0.4 < time.time() - t0 < 3 and s2["seq"] == b.watch.seq
        # the coach ends it: ended for the window, websocket closed
        snap = call(srv, "/api/watch/end", {})[1]
        assert snap["ended"] == "ended" and not snap["connected"]
        assert call(srv, "/api/watch/control", {"action": "play"})[0] == 500   # not in a session any more
        # a player: joins a running session, can't control it (the hub's words come back)
        call(srv, "/api/watch/start", {"gameKey": "g-2"})
        hub.set_key(PLAYER_KEY)
        r = call(srv, "/api/watch/list?fresh=1")[1]
        assert r["role"] == "player" and r["games"] == [] and r["sessions"][0]["id"] == "s-1"
        snap = call(srv, "/api/watch/join", {"id": "s-1"})[1]
        assert snap["sid"] == "s-1" and wait_for(lambda: b.watch.connected)
        code, r, _ = call(srv, "/api/watch/control", {"action": "pause"})
        assert code == 500 and "403" in r["error"] and "Coach only" in r["error"], r
        assert call(srv, "/api/watch/join", {"id": "../evil"})[0] == 500
        snap = call(srv, "/api/watch/leave", {})[1]
        assert snap["ended"] == "left" and fake.calls[-1][1] == "/api/sessions/s-1/leave"
    finally:
        srv.stop()
        fake.stop()
        b.watch.leave()
        _fresh_hub()


def test_watch_together_never_during_a_game():
    """While Apex runs a session can't be started or joined (nothing asked of the hub). When Apex starts during a
    session, this app leaves it (the hub session goes on for the others, it is not ended), the window hears it at
    once and the session page stops its players."""
    from pcs_recorder import core as rcore
    from pcs_recorder import watch as watchmod
    hub = _fresh_hub()
    fake = SessionHub()
    auto = _Auto(str(TMP / "watchrecs-apex"))
    auto.s.hub_url = fake.url
    b = pcs_server.Backend(auto)
    srv = pcs_server.Server(b)
    srv.start()
    apex, after = [True], []
    real_running, real_every = rcore.apex_running, watchmod.APEX_CHECK_S
    rcore.apex_running, watchmod.APEX_CHECK_S = (lambda: apex[0]), 0.2

    def wait_for(cond, s=5):
        end = time.time() + s
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.05)
        return False
    try:
        hub.set_key(GOOD_KEY)
        for path, body in (("/api/watch/start", {"gameKey": "g-1"}), ("/api/watch/join", {"id": "s-1"})):
            code, r, _ = call(srv, path, body)
            assert code == 500 and r["error"] == "Close Apex to watch together", r
        assert not [c for c in fake.calls if c[1].startswith("/api/sessions")], fake.calls
        apex[0] = False
        code, snap, _ = call(srv, "/api/watch/start", {"gameKey": "g-1"})
        assert code == 200 and snap["sid"] == "s-1"
        b.watch.on_apex_left = lambda: after.append("talk stopped")
        assert wait_for(lambda: b.watch.connected)
        time.sleep(0.5)
        assert b.watch.ended is None                       # no game: the session stays
        apex[0] = True                                     # the player starts Apex
        assert wait_for(lambda: b.watch.ended == "apex", 3)
        snap = call(srv, "/api/watch/poll?seq=-1&wait=0")[1]  # what the window's long poll hears
        assert snap["ended"] == "apex" and not snap["connected"], snap
        assert wait_for(lambda: fake.calls[-1][1] == "/api/sessions/s-1/leave")
        assert not any(c[1].endswith("/end") for c in fake.calls)              # left, not ended for the others
        assert after == ["talk stopped"]
    finally:
        rcore.apex_running, watchmod.APEX_CHECK_S = real_running, real_every
        srv.stop()
        fake.stop()
        b.watch.leave()
        _fresh_hub()
    js = (Path(pcs_server.WEB) / "session.js").read_text(encoding="utf-8")
    assert "apex: t('Apex started, so you left the session. The others keep watching.')" in js
    assert "stopPlayers();" in js


def test_watch_session_plan_through_the_app():
    """Session plans: the coach's list (hub with plans; none from an older hub), a session started on a plan,
    Next / Previous as control action `item`, another plan picked; afterwards the review player gets each session's
    summary and the plan's moments, numbers checked."""
    hub = _fresh_hub()
    fake = SessionHub()
    folder = TMP / "planrx"
    folder.mkdir(exist_ok=True)
    rec = folder / "Apex Legends_2026.11.07-21.42.mp4"
    rec.write_bytes(b"x" * 100)
    auto = _Auto(str(TMP / "planrecs"))
    auto.s.hub_url = fake.url
    b = pcs_server.Backend(auto)
    b.add_paths([str(rec)])
    vid = next(x["id"] for x in b.library() if x["path"] == str(rec))
    srv = pcs_server.Server(b)
    srv.start()

    def wait_for(cond, s=5):
        end = time.time() + s
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.05)
        return False
    try:
        hub.set_key(GOOD_KEY)
        r = call(srv, "/api/watch/list?fresh=1")[1]
        assert [(p["id"], p["moments"]) for p in r["plans"]] == [("pl-1", 3), ("pl-2", 0)]
        def last(path):                    # the session's websocket connects in its own thread: skip its calls
            return next((c[1:3] for c in reversed(fake.calls) if c[0] == "POST" and c[1] == path), None)
        code, snap, _ = call(srv, "/api/watch/start", {"gameKey": "", "plan": "pl-1"})
        assert code == 200 and snap["state"]["plan"]["at"] == 0 and snap["state"]["gameKey"] == "g-1"
        assert last("/api/sessions") == ("/api/sessions", {"gameKey": "", "plan": "pl-1"})
        assert wait_for(lambda: b.watch.connected)
        call(srv, "/api/watch/control", {"action": "item", "index": 1, "junk": 2})
        assert last("/api/sessions/s-1/control") == ("/api/sessions/s-1/control", {"action": "item", "index": 1})
        call(srv, "/api/watch/control", {"action": "plan", "plan": "pl-1"})
        assert last("/api/sessions/s-1/control")[1] == {"action": "plan", "plan": "pl-1"}
        call(srv, "/api/watch/end", {})
        # a plain start sends no plan (as before)
        call(srv, "/api/watch/start", {"gameKey": "g-2"})
        assert last("/api/sessions") == ("/api/sessions", {"gameKey": "g-2"})
        call(srv, "/api/watch/end", {})
        # a hub without plans: the list still works, with none
        fake.has_plans = False
        r = call(srv, "/api/watch/list?fresh=1")[1]
        assert r["available"] and r["plans"] == [] and r["games"]
        # a player never asks for plans
        hub.set_key(PLAYER_KEY)
        n = len(fake.calls)
        r = call(srv, "/api/watch/list?fresh=1")[1]
        assert "plans" not in r and not any(c[1] == "/api/coach/plans" for c in fake.calls[n:])
        # the review player: session summaries and the plan's moments of this recording's games
        fake.extras_more = {
            "sessions": [{"id": "s-9", "started": 1795000000.5, "length": 1830.4,
                          "attendance": [{"name": "Blakey", "seconds": 1830}, {"name": "Moe<b>", "seconds": "x"}],
                          "bookmarks": 2, "flags": 1, "notes": 1, "drawings": 3, "talk": 0,
                          "plan": {"title": "Tuesday", "total": 3, "covered": 2, "skipped": 1}}, "junk"],
            "plan": [{"t": 45, "note": "drop", "covered": True}, {"t": "x", "note": "bad time"},
                     {"t": 300, "note": "fight", "covered": False, "player": "Moe"}]}
        g = call(srv, f"/api/library/{vid}/extras")[1]["games"][0]
        s0 = g["sessions"][0]
        assert len(g["sessions"]) == 1 and s0["started"] == 1795000000.5 and s0["length"] == 1830
        assert s0["attendance"] == [{"name": "Blakey", "seconds": 1830}, {"name": "Moe<b>", "seconds": None}]
        assert s0["plan"] == {"title": "Tuesday", "total": 3, "covered": 2, "skipped": 1} and s0["drawings"] == 3
        assert [(m["t"], m["note"], m["covered"]) for m in g["plan"]] == [(45.0, "drop", True), (300.0, "fight", False)]
        # an older hub's extras (no sessions, no plan) still read
        fake.extras_more = {}
        g = call(srv, f"/api/library/{vid}/extras")[1]["games"][0]
        assert g["sessions"] == [] and g["plan"] == [] and g["bookmarks"][0]["text"] == "Rotate here"
    finally:
        srv.stop()
        fake.stop()
        b.watch.leave()
        _fresh_hub()
        core.SETTINGS["library"] = [p for p in core.SETTINGS.get("library", []) if p != str(rec)]
    web = Path(pcs_server.WEB)
    js = (web / "session.js").read_text(encoding="utf-8")
    for text in ("Start with plan", "Session plans", "Previous", "'Next'", "t('Moment {n} of {total}', {n: at + 1, total: items.length})",
                 "N / P = next / previous moment", "control('item', {index: i})", "Use a plan…"):
        assert text in js, text
    rx = (web / "review-extras.js").read_text(encoding="utf-8")
    for text in ("Session plan", "planned moments", "skipped", "sessionLine"):
        assert text in rx, text


def test_watch_page_files():
    """The session page is its own files, loaded by the window's page; YouTube's player API is the only outside
    script, and app.js only routes to it."""
    web = Path(pcs_server.WEB)
    html = (web / "index.html").read_text(encoding="utf-8")
    assert '<script src="session.js"></script>' in html and 'href="session.css"' in html
    assert html.index("app.js") < html.index("session.js")
    js = (web / "session.js").read_text(encoding="utf-8")
    assert "https://www.youtube.com/iframe_api" in js
    assert [u for u in __import__("re").findall(r"https?://[^\s'\"`)]+", js) if "youtube.com" not in u] == []
    for text in ("No video for", "Start session", "Join", "End session", "Leave", "Sound on", "Paused by you",
                 "Back to coach", "Look at this", "Bookmark", "Record talk", "agreement to record comms", "1 frame",
                 "browsing", "FADE_MS = 300", "FRAME_S = 1 / 60"):
        assert text in js, text
    app = (web / "app.js").read_text(encoding="utf-8")
    assert "drawShapes(" in app and "reviewExtras(d, v)" in app
    # the review player's part: own file, after app.js, no outside address, talk read from the app only
    assert html.index("app.js") < html.index("review-extras.js")
    rx = (web / "review-extras.js").read_text(encoding="utf-8")
    assert __import__("re").findall(r"https?://", rx) == [] and "/talk/" in rx
    for text in ("Session bookmarks", "Review talk"):
        assert text in rx, text


def test_audio_track_never_blocks_the_review():
    """A track that isn't cut yet: the server answers at once ("preparing", 503), the cut runs in the background
    (the review page asks again), and a later request gets the file. Background cuts (after a recording) never run
    while Apex runs; a track the review waits for does. A stopped cut leaves no broken track file."""
    import subprocess
    import threading
    from pcs_recorder import tracks
    folder = TMP / "cutq"
    folder.mkdir(parents=True, exist_ok=True)
    v = folder / "Apex Legends_2026.11.17-15.27.mp4"
    v.write_bytes(b"v" * 1000)
    v.with_suffix(".events.json").write_text(json.dumps({"tracks": ["game", "discord", "mic"]}))
    apex, cuts, gate = [False], [], threading.Event()

    def slow_cut(video, outs):                        # stands in for ffmpeg on a 3-hour recording
        cuts.append([n for n, _ in outs])
        gate.wait(10)
        for _, out in outs:                           # written whole, then renamed, like the real cut (.part)
            tmp = out.with_name(out.name + ".tmp")
            tmp.write_bytes(b"m4a-track-" + out.name.encode())
            os.replace(tmp, out)
    c = tracks.Cutter(is_apex_running=lambda: apex[0], cut=slow_cut, count=lambda video: 3, wait_s=0.05)
    b = pcs_server.Backend()
    b.cutter = c
    b.add_paths([str(v)])
    srv = pcs_server.Server(b)
    srv.start()
    try:
        vid = next(x["id"] for x in b.library() if x["path"] == str(v))
        t0 = time.time()
        code, body, h = call(srv, f"/audio/{vid}/0", raw=True)
        assert code == 503 and json.loads(body)["preparing"] and h.get("Retry-After") == "3", (code, body)
        assert time.time() - t0 < 1.0
        req = urllib.request.Request(f"http://127.0.0.1:{srv.port}/audio/{vid}/1", method="HEAD",
                                     headers={"X-PCS-Token": srv.token})
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("HEAD should say 503 while the track is cut")
        except urllib.error.HTTPError as e:
            assert e.code == 503 and e.read() == b""                 # HEAD: headers only
        gate.set()
        for _ in range(100):
            code, body, h = call(srv, f"/audio/{vid}/1", raw=True)
            if code != 503:
                break
            time.sleep(0.05)
        assert code == 200 and body == b"m4a-track-" + (v.stem + ".track2.m4a").encode(), (code, body)
        assert cuts == [[0, 1, 2]], cuts                               # one cut for all tracks, once
        assert call(srv, f"/audio/{vid}/5", raw=True)[0] == 404        # no such track: not "preparing" forever
    finally:
        srv.stop()
    # background cuts wait while Apex runs, then go; a cut the review waits for goes even during a game
    for f in folder.glob("*.m4a"):
        f.unlink()
    cuts.clear()
    apex[0] = True
    c.add(str(v))
    time.sleep(0.4)
    assert cuts == [] and c.busy()
    w = folder / "Apex Legends_2026.11.17-18.00.mp4"
    w.write_bytes(b"w" * 1000)
    w.with_suffix(".events.json").write_text("{}")
    assert c.state(str(w), 0)[0] == "preparing"
    for _ in range(100):
        if cuts and c.state(str(w), 0)[0] == "ready":
            break
        time.sleep(0.02)
    assert len(cuts) == 1 and c.state(str(w), 0)[0] == "ready", cuts
    time.sleep(0.2)
    assert len(cuts) == 1                                              # v still waits: Apex is running
    apex[0] = False
    for _ in range(100):
        if not c.busy():
            break
        time.sleep(0.05)
    assert len(cuts) == 2 and c.state(str(v), 2)[0] == "ready", cuts
    # a cut stopped halfway (ffmpeg fails, the app closes): no .m4a, no .part left behind
    if shutil.which("ffmpeg"):
        bad = folder / "Apex Legends_bad.mp4"
        bad.write_bytes(b"not a video")
        out = folder / "Apex Legends_bad.track1.m4a"
        try:
            tracks.cut_tracks(str(bad), [(0, out)])
            raise AssertionError("ffmpeg should fail on a broken file")
        except subprocess.CalledProcessError:
            pass
        assert not out.exists() and not tracks.part_of(out).exists()
    stale = folder / "Apex Legends_2026.11.17-15.27.track1.part.m4a"
    stale.write_bytes(b"half")
    c2 = tracks.Cutter(is_apex_running=lambda: False)
    c2.clean([folder])
    assert not stale.exists() and (folder / "Apex Legends_2026.11.17-15.27.track1.m4a").exists()


def test_review_kill_feed_our_squad():
    """Kill feed in the review: each line carries what the scan read (knock / kill, sides, weapon, headshot);
    repeats of a squad line are marked once; older scans say they have no sides. The page's words."""
    sig_a, sig_b = "f" * 36, "0" * 36
    lines = [
        {"t": 10.0, "jpg": "A", "event": "knock", "weapon": "r97", "weaponName": "R-99", "arrow": True,
         "killer": {"side": "squad", "hue": 40, "color": "orange"}, "victim": {"side": "other"},
         "killerSig": sig_a, "victimSig": sig_b},
        {"t": 11.0, "jpg": "B", "event": "knock", "weapon": "r97", "weaponName": "R-99",    # same line, captured again
         "killer": {"side": "squad", "hue": 41, "color": "orange"}, "victim": {"side": "other"},
         "killerSig": sig_a, "victimSig": sig_b},
        {"t": 20.0, "jpg": "C", "event": "kill", "weaponName": "Wingman", "headshot": True,
         "killer": {"side": "other"}, "victim": {"side": "squad", "hue": 179, "color": "teal"}},
        {"t": 30.0, "jpg": "D", "event": "kill", "killer": {"side": "other"}, "victim": {"side": "other"}},
        {"t": 40.0, "jpg": "E"},
    ]
    out, sides = pcs_server.feed_lines(lines)
    assert sides and len(out) == 5 and [x.get("dup", False) for x in out] == [False, True, False, False, False]
    assert out[0]["killer"] == {"side": "squad", "hue": 40, "color": "orange"} and "killerSig" not in out[0]
    assert out[2]["headshot"] is True and out[2]["victim"]["side"] == "squad"
    old, sides = pcs_server.feed_lines([{"t": 5.0, "jpg": "X"}])
    assert not sides and old == [{"t": 5.0, "jpg": "X"}]
    js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
    for text in ("Only our squad", "Kill feed sides not read in this scan", "x.t.key === 'game' ? t('Preparing game sound…')",
                 "'We knocked'", "'You got knocked'", "'{who} died'", ">${t('Theatre')}</button>", "pcs-theatre"):
        assert text in js, text


RESPAWN_GAME = {"map": "ED", "mode": "ranked", "tStart": 100.0, "tEndGame": 900.0, "drop": None, "ring": [], "landing": None,
                "select": {"tFirst": 80.0, "tLast": 100.0, "ranked": True,
                           "squad": [{"slot": 1, "legend": "wraith", "self": False, "hue": 77},
                                     {"slot": 2, "legend": "crypto", "self": True, "hue": 39},
                                     {"slot": 3, "legend": "bangalore", "self": False, "hue": 179}]},
                # scanner PR #52: a teammate named by the card colour, one whose colour matches no slot, the player
                "respawns": [{"t": 400.0, "who": "teammate", "slot": 1, "hue": 80, "color": "yellow", "how": "card",
                              "deadSince": 328.0, "lastDeadRead": 395.0},
                             {"t": 500.0, "who": "teammate", "slot": 2, "hue": 300, "color": "purple", "how": "card",
                              "deadSince": 470.0},
                             {"t": 650.5, "who": "self", "how": "dropship", "deadSince": 560.0}],
                "ownDeaths": [560.0],
                "samples": []}


def test_review_respawns_like_kills():
    """Respawns from the scan (PR #52) reach the review page, and the page shows each one like a kill: a marker on the
    kill feed lane and a line in the events, its own colour, '<who> respawned', a click seeks there."""
    folder = TMP / "respawn-vods"
    folder.mkdir(parents=True, exist_ok=True)
    rec = folder / "Apex Legends_2026.11.17-20.10.mp4"
    rec.write_bytes(b"x" * 1000)
    old = {"map": "WE", "tStart": 1000.0, "drop": {"spots": [], "err": 0}}              # a game scanned before PR #52
    (rec.with_suffix(".scan")).mkdir(exist_ok=True)
    (rec.with_suffix(".scan") / (rec.stem + ".scan.json")).write_text(json.dumps({"games": [RESPAWN_GAME, old]}))
    feed = {"lines": [{"t": 380.0, "jpg": "", "event": "kill", "killer": {"side": "squad", "hue": 39}, "victim": {"side": "other"}}]}
    (rec.with_suffix(".scan") / (rec.stem + ".feed.json")).write_text(json.dumps(feed))
    before = list(core.SETTINGS.get("library", []))
    core.SETTINGS["library"] = [str(rec)]
    b = pcs_server.Backend()
    srv = pcs_server.Server(b)
    srv.start()
    try:
        vid = call(srv, "/api/library")[1][0]["id"]
        d = call(srv, f"/api/library/{vid}")[1]
        assert d["games"][0]["respawns"] == RESPAWN_GAME["respawns"]                     # passed through untouched
        assert d["games"][1]["respawns"] is None                                           # older scan: just missing
        js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
        css = (Path(pcs_server.WEB) / "app.css").read_text(encoding="utf-8")
        assert "t('{who} respawned', {who})" in js and "${t('Respawned')}</span>" in js and ".tick.respawn" in css
        page = _Page(srv.url + f"#review/{vid}")               # skipped without Edge
        try:
            end = time.time() + 15
            while time.time() < end and not page.js("!!(window.RV && RV.ev && document.querySelector('#laneF .tick'))"):
                time.sleep(0.2)
            ev = page.js("RV.ev.filter(e => e.k === 'respawn').map(e => [e.t, e.title, e.sub, e.g])")
            assert ev == [[400, "Wraith respawned", "back after 1:12", 0], [500, "Teammate respawned", "back after 0:30", 0],
                          [650.5, "You respawned", "back after 1:30 · dropship", 0]], ev
            # on the kill feed lane beside the kill tick, not on the start / rings lane
            assert page.js("[...document.querySelectorAll('#laneF .tick.respawn')].map(x => +x.dataset.t)") == [400, 500, 650.5]
            assert page.js("document.querySelectorAll('#laneF .tick:not(.respawn)').length") == 1
            assert page.js("document.querySelectorAll('#laneE [data-t=\"400\"]').length") == 0
            assert "respawns" in page.js("document.querySelector('#laneF .lane-label').textContent")
            # in the events list, in order with the kill, own style; a click seeks the video there
            rows = page.js("[...document.querySelectorAll('#rvBody .ev')].map(x => [x.classList.contains('respawn'), x.querySelector('b').textContent])")
            assert [r for r in rows if r[0]] == [[True, "Wraith respawned"], [True, "Teammate respawned"], [True, "You respawned"]], rows
            names = [r[1] for r in rows]
            assert "You killed" in names and names.index("You killed") < names.index("Wraith respawned"), \
                (names, page.js("JSON.stringify([RV.d.feed, RV.d.feedSides, RV.d.games[0].select])"))
            page.js("window.__seeks = []; window.seek = t => __seeks.push(t); 1")
            page.js("document.querySelector('#rvBody .ev.respawn').click(); document.querySelector('#laneF .tick.respawn[data-t=\"650.5\"]').click(); 1")
            assert page.js("__seeks") == [400, 650.5], page.js("__seeks")
        finally:
            page.close()
    finally:
        srv.stop()
        core.SETTINGS["library"] = before



def test_review_shows_firing_range():
    """Firing Range time the scan left out (coach, 26 Nov 2026) shows in the review as a "Firing Range" band on the
    Games lane (never as a game) and in the scanner box, at 1320 and 900 px wide without a sideways scroll; a
    recording of the Firing Range only gets a "Firing Range" chip in the list."""
    folder = TMP / "range-vods"
    folder.mkdir(parents=True, exist_ok=True)
    rec = folder / "Apex Legends_2026.11.26-20.10.mp4"
    rec.write_bytes(b"x" * 1000)
    only = folder / "Apex Legends_2026.11.26-19.00.mp4"
    only.write_bytes(b"x" * 1000)
    game = {"map": "WE", "mode": "ranked", "tStart": 1500.0, "tEnd": 1500.0, "tEndGame": 2400.0,
            "drop": {"spots": [], "err": 0}, "samples": []}
    for v, scan in ((rec, {"games": [game], "firingRange": [{"t0": 100.0, "t1": 900.0, "reads": 700}]}),
                    (only, {"games": [], "firingRange": [{"t0": 20.0, "t1": 600.0, "reads": 500}]})):
        (v.with_suffix(".scan")).mkdir(exist_ok=True)
        (v.with_suffix(".scan") / (v.stem + ".scan.json")).write_text(json.dumps(scan))
    before = list(core.SETTINGS.get("library", []))
    core.SETTINGS["library"] = [str(rec), str(only)]
    b = pcs_server.Backend()
    srv = pcs_server.Server(b)
    srv.start()
    try:
        lib = {Path(x["path"]).name: x for x in call(srv, "/api/library")[1]}
        assert lib[only.name]["scan"]["firingRange"] == [[20.0, 600.0]] and lib[only.name]["scan"]["games"] == []
        vid = lib[rec.name]["id"]
        d = call(srv, f"/api/library/{vid}")[1]
        assert d["firingRange"] == [[100.0, 900.0]] and len(d["games"]) == 1
        page = _Page(srv.url + f"#review/{vid}")               # skipped without Edge
        try:
            for width in (1320, 900):
                page.send("Emulation.setDeviceMetricsOverride", {"width": width, "height": 860, "deviceScaleFactor": 1, "mobile": False})
                page.js("typeof drawTimeline === 'function' && window.RV && drawTimeline(); 1")
                end = time.time() + 15
                while time.time() < end and not page.js("!!document.querySelector('#laneG .segm.range')"):
                    time.sleep(0.2)
                bands = page.js("[...document.querySelectorAll('#laneG .segm')].map(x => [x.classList.contains('range'), x.textContent.trim(), +x.dataset.t])")
                assert bands == [[True, "Firing Range", 100], [False, "World's Edge · ranked", 1500]] or \
                       (bands[0] == [True, "Firing Range", 100] and len(bands) == 2 and not bands[1][0]), bands
                box = page.js("(() => { const r = document.querySelector('#laneG .segm.range').getBoundingClientRect(), "
                              "l = document.querySelector('#laneG').getBoundingClientRect(); return [r.left >= l.left - 1, r.right <= l.right + 1, r.width > 20]; })()")
                assert box == [True, True, True], (width, box)
                assert page.js("document.documentElement.scrollWidth <= window.innerWidth + 1"), width
            seen = page.js("(() => { const o = document.querySelector('#seen'); if (!o) return null; o.hidden = false; drawSeen(500); "
                           "const a = o.textContent; drawSeen(1200); return [a, o.textContent]; })()")
            if seen is not None:
                assert "Firing Range" in seen[0] and "Firing Range" not in seen[1], seen
        finally:
            page.close()
    finally:
        srv.stop()
        core.SETTINGS["library"] = before


HL_TAKEDOWNS = [{"t": 300.0, "kind": "knock", "sources": ["feed", "fight"]}, {"t": 303.0, "kind": "knock", "sources": ["feed", "fight"]},
                {"t": 307.0, "kind": "kill", "sources": ["counter", "feed"]}, {"t": 308.0, "kind": "kill", "sources": ["counter", "feed"]},
                {"t": 600.0, "kind": "kill", "sources": ["counter", "damage"]}, {"t": 601.0, "kind": "kill", "sources": ["counter", "damage"]},
                {"t": 602.0, "kind": "kill", "sources": ["counter", "damage"]}]


def test_scan_mode_from_label_set_by_hand():
    """A label set by hand wins over the scan (coach, 21 Nov 2026): the scanner is told the mode (--mode, before the
    highlight rules), and a scan with a mode never goes to the team server (it can't be told)."""
    import pcs_scan
    seen = []
    real = pcs_scan.main
    pcs_scan.main = lambda: seen.append(list(sys.argv))
    try:
        core.run_scan(["x.mp4"], print, str(TMP / "mode-out"), mode="ranked")
        core.run_scan(["x.mp4"], print, str(TMP / "mode-out"))
    finally:
        pcs_scan.main = real
    a, b = seen
    assert a[a.index("--mode") + 1] == "ranked" and a.index("--mode") < a.index("--highlights"), a
    assert "--mode" not in b, b
    src = (Path(__file__).resolve().parent.parent / "app" / "pcs_app.py").read_text(encoding="utf-8")
    assert "if len(args) == 1 and not mode:" in src and "mode=mode" in src


def test_highlight_settings_and_scan_rules():
    """Settings -> Highlights: three numbers, clamped, saved, sent to the scanner as --highlights; the scan process
    only reads them (never writes recorder.json)."""
    from pcs_recorder import settings as st
    s = st.Settings(hl_chain_s=99, hl_multi_min=1, hl_double_s=50).clamp()
    assert (s.hl_chain_s, s.hl_multi_min, s.hl_double_s) == (30, 2, 30) and s.highlight_rules() == "30,2,30"
    assert st.Settings().highlight_rules() == "8,3,5"
    old = st.SETTINGS_FILE.read_text(encoding="utf-8") if st.SETTINGS_FILE.exists() else None
    try:
        st.SETTINGS_FILE.write_text(json.dumps({"hl_chain_s": 10, "hl_multi_min": 4, "hl_double_s": 3}), encoding="utf-8")
        before = st.SETTINGS_FILE.stat().st_mtime_ns
        assert st.saved_highlight_rules() == "10,4,3" and st.SETTINGS_FILE.stat().st_mtime_ns == before
        st.SETTINGS_FILE.write_text("{broken", encoding="utf-8")
        assert st.saved_highlight_rules() == "8,3,5"
        st.SETTINGS_FILE.write_text(json.dumps({"hl_chain_s": 6}), encoding="utf-8")
        import pcs_scan
        seen = []
        real = pcs_scan.main
        pcs_scan.main = lambda: seen.append(list(sys.argv))
        try:
            core.run_scan(["x.mp4"], print, str(TMP / "hl-out"))
        finally:
            pcs_scan.main = real
        assert seen and seen[0][-2:] == ["--highlights", "6,3,5"], seen
    finally:
        if old is None:
            st.SETTINGS_FILE.unlink(missing_ok=True)
        else:
            st.SETTINGS_FILE.write_text(old, encoding="utf-8")
    for k in ("hl_chain_s", "hl_multi_min", "hl_double_s"):
        assert k in pcs_server.REC_FIELDS
    js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
    for text in ("<h2>${t('Highlights')}</h2>", 'id="f-hl_chain_s"', 'id="f-hl_multi_min"', 'id="f-hl_double_s"', "'hl_chain_s', 'hl_multi_min', 'hl_double_s'"):
        assert text in js, text
    root = Path(pcs_server.WEB).parent.parent                 # the new scanner module is in the exe
    assert '"--hidden-import", "pcs_highlights"' in (root / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8")
    assert "pcs_ranked, pcs_highlights," in (root / "app" / "pcs_app.py").read_text(encoding="utf-8")


def test_review_highlights_list_star_and_clip():
    """The review page gets the scan's highlights regrouped with the player's rules; the Events tab lists them best
    first above the events, a gold star marks each on the kill feed lane, a click seeks 30 s before it (never before the
    game's start; coach, 16 Dec 2026), and Clip it opens the clip bar from 5 s before to 3 s after. Older scans: nothing."""
    import pcs_highlights
    from pcs_recorder import settings as st
    game = dict(RESPAWN_GAME, takedowns=HL_TAKEDOWNS, lastAlive=[], fights=[],
                highlights=pcs_highlights.find(HL_TAKEDOWNS, [], []))
    assert [h["kind"] for h in game["highlights"]] == ["wipe", "double"]
    out = [dict(game)]
    pcs_server.regroup_highlights([game], out, st.Settings(hl_double_s=2))
    assert [h["kind"] for h in out[0]["highlights"]] == ["wipe"]                         # stricter double: gone
    out = [{"highlights": "kept"}]
    pcs_server.regroup_highlights([{"highlights": "kept"}], out, None)                   # no takedowns: as scanned
    assert out[0]["highlights"] == "kept"
    folder = TMP / "highlight-vods"
    folder.mkdir(parents=True, exist_ok=True)
    rec = folder / "Apex Legends_2026.11.18-20.10.mp4"
    rec.write_bytes(b"x" * 1000)
    old = {"map": "WE", "tStart": 1000.0, "drop": {"spots": [], "err": 0}}
    (rec.with_suffix(".scan")).mkdir(exist_ok=True)
    (rec.with_suffix(".scan") / (rec.stem + ".scan.json")).write_text(json.dumps({"games": [game, old]}))
    before = list(core.SETTINGS.get("library", []))
    core.SETTINGS["library"] = [str(rec)]
    b = pcs_server.Backend()
    srv = pcs_server.Server(b)
    srv.start()
    try:
        vid = call(srv, "/api/library")[1][0]["id"]
        d = call(srv, f"/api/library/{vid}")[1]
        assert [h["kind"] for h in d["games"][0]["highlights"]] == ["wipe", "double"]
        assert d["games"][1]["highlights"] is None
        js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
        assert "t('Highlights ({n})', {n: L.length})" in js and ">${t('Clip it')}</button>" in js and "HL_BEFORE = 5, HL_AFTER = 3" in js
        assert "function clipOpenRange(a, b)" in (Path(pcs_server.WEB) / "clip.js").read_text(encoding="utf-8")
        page = _Page(srv.url + f"#review/{vid}")               # skipped without Edge
        try:
            end = time.time() + 15
            while time.time() < end and not page.js("!!document.querySelector('#rvBody .ev.hl')"):
                time.sleep(0.2)
            rows = page.js("[...document.querySelectorAll('#rvBody .ev.hl b')].map(x => x.textContent)")
            assert rows == ["Squad wipe · 3 enemies", "Quick double · 2 enemies"], rows
            assert page.js("document.querySelector('#rvBody .hlhead').textContent") == "Highlights (2)"
            assert page.js("[...document.querySelectorAll('#laneF .mk.hl')].map(x => +x.dataset.t)") == [600, 300]
            assert page.js("[...document.querySelectorAll('#laneF .mk.hl')].map(x => +x.dataset.seek)") == [570, 270]
            assert "highlights" in page.js("document.querySelector('#laneF .lane-label').textContent")
            page.js("window.__seeks = []; window.seek = t => __seeks.push(t); 1")
            page.js("document.querySelectorAll('#rvBody .ev.hl')[1].click(); document.querySelector('#laneF .mk.hl[data-t=\"600\"]').click(); 1")
            assert page.js("__seeks") == [270, 570], page.js("__seeks")     # 30 s before: the play building up
            page.js("document.querySelector('#rvBody [data-hlclip=\"1\"]').click(); 1")
            assert page.js("CLIP.open") is True and page.js("[CLIP.a, CLIP.b]") == [295, 311], page.js("[CLIP.a, CLIP.b]")
            assert page.js("__seeks") == [270, 570]                          # Clip it does not seek like the row
        finally:
            page.close()
    finally:
        srv.stop()
        core.SETTINGS["library"] = before


class MinimapHub:
    """A hub 0.5.2 with the `minimaps` collection: the list and the pictures need a key (any role). `docs` and `blobs`
    can be changed by the test; `blob_calls` counts picture downloads."""
    JPEG = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 8
    PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 50

    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        self.docs = {"SP": {"name": "Storm Point", "asset": "a" * 32, "pos_x": -50606, "pos_y": 52139, "scale": 25, "size": 4096},
                     "BAD": {"asset": "../../x", "pos_x": 0, "pos_y": 0, "scale": 1, "size": 1}}
        self.blobs = {"a" * 32: self.JPEG}
        self.calls, self.blob_calls = [], 0
        hub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, data, ctype="application/json"):
                data = data if isinstance(data, bytes) else json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                auth = self.headers.get("Authorization", "")
                hub.calls.append((self.path, auth))
                if auth != "Bearer " + GOOD_KEY:
                    return self._send(401, {"detail": "This key is not valid.", "error": "bad_key"})
                if self.path == "/api/db/minimaps":
                    return self._send(200, [{"id": k, "data": v, "version": 1} for k, v in hub.docs.items()])
                if self.path.startswith("/_blob/"):
                    hub.blob_calls += 1
                    b = hub.blobs.get(self.path[7:])
                    # the real hub answers a placeholder drawing (200) for a picture it doesn't have
                    return self._send(200, b, "image/jpeg") if b else self._send(200, b"<svg/>", "image/svg+xml")
                return self._send(404, {"detail": "Not Found"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _age_minimap_list(data, seconds):
    idx = json.loads((data / "index.json").read_text())
    idx["at"] -= seconds
    (data / "index.json").write_text(json.dumps(idx))


def test_minimap_download_and_cache():
    """Map panel pictures: downloaded once from the hub with the key, kept in the data folder (never next to the
    app), served to the page with the page's token; offline the copy still shows; no key / no hub / no picture for
    the map: said so, nothing downloaded."""
    from pcs_recorder import minimaps
    hub = _fresh_hub()
    fake = MinimapHub()
    auto = _Auto(str(TMP / "mmrecs"))
    auto.s.hub_url = fake.url
    b = pcs_server.Backend(auto)
    srv = pcs_server.Server(b)
    srv.start()
    data = Path(os.environ["PCS_DATA_DIR"]) / "minimaps"
    try:
        # no key: needs the hub, nothing asked
        r = call(srv, "/api/minimap/SP")[1]
        assert r == {"available": False, "reason": "hub", "text": "Minimap needs the team hub"} and not fake.calls, r
        hub.set_key(GOOD_KEY)
        r = call(srv, "/api/minimap/SP")[1]
        assert r["available"] and r["asset"] == "a" * 32, r
        assert (r["pos_x"], r["pos_y"], r["scale"], r["size"]) == (-50606, 52139, 25, 4096), r
        assert [p for p, _ in fake.calls] == ["/api/db/minimaps", "/_blob/" + "a" * 32]
        assert all(a == "Bearer " + GOOD_KEY for _, a in fake.calls) and not any(GOOD_KEY in p for p, _ in fake.calls)
        files = sorted(f.name for f in data.iterdir())
        assert files == ["SP-" + "a" * 32 + ".img", "index.json"], files
        assert not list(Path(pcs_server.WEB).rglob("*.img")) and GOOD_KEY not in (data / "index.json").read_text()
        # the page gets the picture with its token only
        code, body, h = call(srv, "/minimap/SP", raw=True)
        assert code == 200 and body == MinimapHub.JPEG and h["Content-Type"] == "image/jpeg"
        assert call(srv, "/minimap/SP", token=False, raw=True)[0] == 403
        assert call(srv, "/minimap/WE", raw=True)[0] == 404 and call(srv, "/minimap/..%2F..%2Fx", raw=True)[0] == 404
        # asked again: no new download, no new list (kept for hours)
        call(srv, "/api/minimap/SP")
        assert fake.blob_calls == 1 and len(fake.calls) == 2
        # a map without a picture (Olympus), a game whose map wasn't read, a bad document: "no minimap yet"
        for code in ("OL", "?", "BAD", "x"):
            r = call(srv, "/api/minimap/" + urllib.request.quote(code))[1]
            assert r == {"available": False, "reason": "map", "text": "No minimap for this map yet"}, (code, r)
        # the coach uploads a new picture: the next list read downloads it, the old copy goes
        fake.docs["SP"] = dict(fake.docs["SP"], asset="b" * 32)
        fake.blobs["b" * 32] = MinimapHub.PNG
        _age_minimap_list(data, minimaps.INDEX_TTL + 1)
        r = call(srv, "/api/minimap/SP")[1]
        assert r["asset"] == "b" * 32 and sorted(f.name for f in data.glob("*.img")) == ["SP-" + "b" * 32 + ".img"]
        assert call(srv, "/minimap/SP", raw=True)[2]["Content-Type"] == "image/png"
        # a picture the hub lost (it answers a drawing instead): nothing written, the panel says it needs the hub
        fake.docs["WE"] = dict(fake.docs["SP"], asset="c" * 32)
        _age_minimap_list(data, minimaps.MISS_TTL + 1)
        r = call(srv, "/api/minimap/WE")[1]
        assert r["available"] is False and r["reason"] == "hub" and not list(data.glob("WE-*")), r
        # offline: the copy already here still shows
        fake.stop()
        _age_minimap_list(data, minimaps.INDEX_TTL + 1)
        r = call(srv, "/api/minimap/SP")[1]
        assert r["available"] and r["asset"] == "b" * 32
        # no hub address: needs the hub
        auto.s.hub_url = ""
        assert call(srv, "/api/minimap/SP")[1]["reason"] == "hub"
    finally:
        srv.stop()
        _fresh_hub()
        shutil.rmtree(data, ignore_errors=True)


def test_minimap_transform_and_page():
    """World -> picture with the game's transform (exact on its 4096 px minimap), and the panel's texts and hooks."""
    from pcs_recorder import minimaps
    tx = {"pos_x": -43008, "pos_y": 43008, "scale": 21, "size": 4096}        # E-District
    assert minimaps.to_picture(tx, 0, 0) == (0.5, 0.5)
    assert minimaps.to_picture(tx, -43008, 43008) == (0, 0)
    fx, fy = minimaps.to_picture(tx, -23252.34, -8508.78)                    # a landing in Neon Square (4 Nov scan)
    assert abs(fx * 4096 - 940.75) < 0.01 and abs(fy * 4096 - 2453.2) < 0.1
    we = {"pos_x": -45056, "pos_y": 45055, "scale": 22, "size": 4096}       # the hub's World's Edge formula
    assert minimaps.to_picture(we, 45056, -45057) == (1.0, 1.0)
    web = Path(pcs_server.WEB)
    js = (web / "minimap.js").read_text(encoding="utf-8")
    for text in ("Minimap needs the team hub", "No minimap for this map yet", "(x - info.pos_x) / info.scale / info.size",
                 "(info.pos_y - y) / info.scale / info.size", "/api/minimap/", "pcs-map", "ResizeObserver"):
        assert text in js, text
    assert "requestAnimationFrame" not in js and "setInterval" not in js          # drawn on changes only
    html = (web / "index.html").read_text(encoding="utf-8")
    assert '<script src="minimap.js"></script>' in html and 'href="minimap.css"' in html
    app = (web / "app.js").read_text(encoding="utf-8")
    assert "minimapSetup(d, v)" in app and "minimapToggle()" in app and "<kbd>M</kbd> ${t('map')}" in app
    # nothing of EA's in the app: no picture files next to the page
    assert not [f for f in web.rglob("*") if f.suffix.lower() in (".jpg", ".jpeg", ".img")]


class SquadHub:
    """A hub with two players' scans of one game (gameKey g-1): `timings` documents and the scan files, as any key
    reads them (hub 0.5). `calls` lists the paths asked; `down` makes it answer nothing."""
    REC_ME, REC_MOE = "Apex Legends_2026.11.17-20.00", "Apex Legends_2026.11.17-19.58"

    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        self.calls, self.down = [], False
        me_scan = {"games": [{"landing": {"exitAtExact": 100.0}, "samples": [[101, 0, None, False, 10, 20, 0, 0]]}]}
        # Moe jumped 220 s into his recording: game time = t - 220. A spectating row, a row before the jump, a gap.
        moe_scan = {"games": [
            {"landing": {"exitAtExact": 40.0}, "samples": [[41, 0, None, False, 1, 1, 0, 0]]},                       # an earlier game
            {"landing": {"exitAtExact": 220.0, "x": 1000.4, "y": -2000.6}, "tEndGame": 400.0,
             "samples": [[150, 0, None, False, 5, 5, 0, 0], [221, 0, None, False, 1000, -2000, 0, 0], [222, 0, None, False, 1010, -2010, 0, 0],
                      [223, 0, None, True, 0, 0, 0, 0], [240, 0, None, False, 1100, -2100, 0, 0], [500, 0, None, False, 9, 9, 0, 0]]}]}
        self.files = {"7": me_scan, "9": moe_scan}
        self.replay = {}            # gameKey -> /api/replay answer (comms lines in game time)
        self.timings = [
            {"id": "tm-a", "data": {"gameKey": "g-1", "uploadedBy": "Blakey", "map": "SP", "recording": {"file": self.REC_ME, "jumpAt": 100.0}}},
            {"id": "tm-b", "data": {"gameKey": "g-1", "uploadedBy": "Moe", "map": "SP", "recording": {"file": self.REC_MOE, "jumpAt": 220.0}}},
            {"id": "tm-c", "data": {"gameKey": "g-2", "uploadedBy": "Moe", "map": "WE", "recording": {"file": "x", "jumpAt": 5.0}}},
            {"id": "tm-d", "data": {"title": "a Loot Book document by hand"}}]
        self.scans = [{"id": 9, "uploader": "moe", "name": self.REC_MOE + ".scan.json", "kind": "scan", "recording": self.REC_MOE},
                      {"id": 8, "uploader": "moe", "name": self.REC_MOE + ".feed.json", "kind": "feed", "recording": self.REC_MOE},
                      {"id": 7, "uploader": "Blakey", "name": self.REC_ME + ".scan.json", "kind": "scan", "recording": self.REC_ME}]
        hub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, data):
                data = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                hub.calls.append(self.path)
                if hub.down:
                    return self._send(503, {"detail": "down"})
                if self.headers.get("Authorization", "") != "Bearer " + GOOD_KEY:
                    return self._send(401, {"detail": "This key is not valid.", "error": "bad_key"})
                if self.path == "/api/db/timings":
                    return self._send(200, hub.timings)
                if self.path.startswith("/api/scans?"):
                    return self._send(200, hub.scans)
                parts = self.path.split("/")
                if len(parts) == 5 and parts[:3] == ["", "api", "scans"] and parts[4] == "file" and parts[3] in hub.files:
                    return self._send(200, hub.files[parts[3]])
                if len(parts) == 4 and parts[:3] == ["", "api", "replay"] and parts[3] in hub.replay:
                    return self._send(200, hub.replay[parts[3]])
                return self._send(404, {"detail": "Not Found"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_squad_paths_from_the_hub():
    """Map panel Squad switch / Watch together map: teammates' paths of the same game, read from what the hub already
    gives any key (timings + scan files), lined up in game time (0 = the jump), our own recording left out; kept in the
    data folder so they show offline; no key: nothing asked."""
    from pcs_recorder import squadpaths
    hub = _fresh_hub()
    fake = SquadHub()
    folder = TMP / "squad"
    folder.mkdir(exist_ok=True)
    rec = folder / (SquadHub.REC_ME + ".mp4")
    rec.write_bytes(b"x" * 10)
    auto = _Auto(str(TMP / "squadrecs"))
    auto.s.hub_url = fake.url
    b = pcs_server.Backend(auto)
    b.add_paths([str(rec)])
    vid = next(x["id"] for x in b.library() if x["name"] == rec.name)
    srv = pcs_server.Server(b)
    srv.start()
    data = Path(os.environ["PCS_DATA_DIR"]) / "squad-cache"
    try:
        r = call(srv, f"/api/squadpaths?id={vid}&jump=100")[1]
        assert r == {"available": False, "text": "Squad paths need the team hub"} and not fake.calls, r
        assert call(srv, f"/api/squadpaths?id={vid}&jump=100", token=False)[0] == 403
        hub.set_key(GOOD_KEY)
        # review player: our game found by recording name + jump; only Moe comes back (not our own recording)
        r = call(srv, f"/api/squadpaths?id={vid}&jump=100.8")[1]
        assert r["available"] and r["gameKey"] == "g-1" and r["map"] == "SP" and not r["offline"], r
        assert [p["player"] for p in r["players"]] == ["Moe"], r
        moe = r["players"][0]
        # game time, not while spectating, nothing before the jump or after the game, a gap (None) after 17 s unread
        assert moe["path"] == [[1.0, 1000, -2000], [2.0, 1010, -2010], None, [20.0, 1100, -2100]], moe
        assert moe["land"] == [1000, -2001] and moe["recording"] == SquadHub.REC_MOE
        assert "/api/scans/9/file" in fake.calls and "/api/scans/7/file" not in fake.calls
        assert not any(GOOD_KEY in c for c in fake.calls)
        # a jump that isn't on the hub: said so
        assert call(srv, f"/api/squadpaths?id={vid}&jump=300")[1]["text"] == "This game isn't on the hub yet"
        assert call(srv, "/api/squadpaths?id=nope&jump=1")[0] >= 400
        # Watch together: the whole game by its key, both players
        r = call(srv, "/api/squadpaths?gameKey=g-1")[1]
        assert [p["player"] for p in r["players"]] == ["Blakey", "Moe"] and r["players"][0]["path"] == [[1.0, 10, 20]], r
        # kept: asked again = no new request; the hub down = the copies, marked offline
        n = len(fake.calls)
        call(srv, "/api/squadpaths?gameKey=g-1")
        assert len(fake.calls) == n
        fake.down = True
        lists = json.loads((data / "lists.json").read_text())
        lists["at"] -= squadpaths.LIST_TTL + 1
        (data / "lists.json").write_text(json.dumps(lists))
        r = call(srv, f"/api/squadpaths?id={vid}&jump=100")[1]
        assert r["available"] and r["offline"] and r["players"][0]["path"][0] == [1.0, 1000, -2000], r
        assert GOOD_KEY not in "".join(f.read_text() for f in data.iterdir())
        # no hub address: needs the hub
        auto.s.hub_url = ""
        assert call(srv, "/api/squadpaths?gameKey=g-1")[1]["available"] is False
    finally:
        srv.stop()
        fake.stop()
        _fresh_hub()
        shutil.rmtree(data, ignore_errors=True)


def test_squad_paths_from_a_scan():
    """Only the positions a path needs are kept from a scan file: per game with a jump, in game time, thinned out."""
    from pcs_recorder import squadpaths
    seen = [[100 + i, 0, None, False, i, -i, 0, 0] for i in range(squadpaths.MAX_POINTS + 500)]
    out = squadpaths.paths_of_scan({"games": [{"landing": {}}, {"landing": {"exitAt": 100}, "samples": seen + [[1, 0, None, False, None, 3, 0, 0], "x"]}]})
    assert len(out) == 1 and out[0]["jump"] == 100 and out[0]["land"] is None
    assert len(out[0]["path"]) == squadpaths.MAX_POINTS and out[0]["path"][0] == [0.0, 0, 0]
    assert squadpaths.slug("Moe X!") == "moe-x" and squadpaths.slug("") == "unknown"


def test_squad_paths_keep_to_the_roster():
    """Two rosters of one team in the same lobby (hub with rosters, Dec 2026): a player's squad paths show his own
    roster only; the coach (roster 0), an older hub (no /api/rosters) or an unknown uploader: everyone."""
    from pcs_recorder import hub, squadpaths
    docs = [{"data": {"gameKey": "g-1", "uploadedBy": "Moe", "recording": {"file": "a", "jumpAt": 1}, "roster": 1}},
            {"data": {"gameKey": "g-1", "uploadedBy": "Zed", "recording": {"file": "b", "jumpAt": 1}}},
            {"data": {"gameKey": "g-1", "uploadedBy": "Kai", "recording": {"file": "c", "jumpAt": 1}, "roster": 2}},
            {"data": {"gameKey": "g-1", "uploadedBy": "Old", "recording": {"file": "d", "jumpAt": 1}}}]
    games = squadpaths._games(docs)
    assert games[0]["roster"] == 1 and "roster" not in games[1]
    ro = squadpaths._roster_list({"me": {"roster": 1}, "members": [{"name": "Moe", "roster": 1}, {"name": "Zed", "roster": 2},
                                                                    {"name": "Kai", "roster": 2}, {"name": "x", "roster": "?"}]})
    assert ro == {"me": 1, "members": {"moe": 1, "zed": 2, "kai": 2, "x": 0}, "own_only": False}
    keep = lambda lists: [g["player"] for g in games if squadpaths.same_squad(lists, g)]
    assert keep({"rosters": ro}) == ["Moe", "Old"]                     # Zed by the member list, Kai by his document
    assert keep({"rosters": {**ro, "me": 2}}) == ["Zed", "Kai", "Old"]
    assert keep({"rosters": {**ro, "me": 0}}) == ["Moe", "Zed", "Kai", "Old"]      # the coach
    assert keep({}) == keep({"rosters": {}}) == ["Moe", "Zed", "Kai", "Old"]       # an older hub, an old cache
    assert squadpaths._roster_list(None) == {} and squadpaths._roster_list({"rosters": []}) == {}
    # a player's list (hub: scope "roster"): his own roster's players only; an uploader not in it is another roster
    own = squadpaths._roster_list({"me": {"roster": 1}, "members": [{"name": "Moe", "roster": 1}], "scope": "roster"})
    assert keep({"rosters": own}) == ["Moe"]                          # Zed and Old unknown, Kai by his document
    # the hub's /api/me: the key's roster for Settings and the Team tab; an older hub: nothing
    assert hub.roster_of_me({"name": "Moe", "roster": 2, "roster_name": "PCS B", "rosters": [{}, {}]}) == \
        {"roster": 2, "roster_name": "PCS B", "rosters": 2}
    assert hub.roster_of_me({"name": "Moe"}) == {} and hub.roster_of_me({"roster": "x"}) == {}
    web = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
    assert "function rosterHTML" in web and "rosterHTML(l)" in web and "!(l.rosters > 1)" in web


def test_minimap_layers_and_quiet_drawing():
    """Map panel: rings (when the scan has `ringCircles`), kill feed and coach notes placed on the path, teammates'
    paths, Watch together's map; drawn at most 4 times a second, nothing while the window is hidden, no loop."""
    web = Path(pcs_server.WEB)
    js = (web / "minimap.js").read_text(encoding="utf-8")
    for text in ("ringCircles", "/api/squadpaths?id=", "/api/squadpaths?gameKey=", "MM_EVERY_MS = 250", "document.hidden",
                 "'visibilitychange'", "feedEvent(l, g)", "RV.notes.notes", ">${t('Squad')}</button>", "pcs-map-squad",
                 "No teammate\\'s recording of this game on the hub", "Squad paths need the team hub",
                 "function wtMapSetup", "function wtMapTick", "pcs-wt-map", "Click the path or a mark to go there"):
        assert text in js, text
    assert "requestAnimationFrame" not in js and "setInterval" not in js
    assert "ringCircles" in pcs_server.GAME_FIELDS                                   # passed to the page when the scan has it
    assert "ownDeaths" in pcs_server.GAME_FIELDS and "respawns" in pcs_server.GAME_FIELDS   # lives / dead time in the game bar
    app = (web / "app.js").read_text(encoding="utf-8")
    assert "function livesOf(g)" in app and "<small>${t('Dead')}</small>" in app and "<small>${t('Lives')}</small>" in app
    assert "if (!Array.isArray(g.respawns) || g.tEndGame == null) return null;" in app   # older scans: nothing, never 0
    ses = (web / "session.js").read_text(encoding="utf-8")
    assert 'id="wtMap"' in ses and "wtMapSetup($('#wtMap'), st," in ses
    tick = ses[ses.index("function syncTick"):]
    tick = tick[:tick.index("\n}\n")] if "\n}\n" in tick else tick[:tick.index("\r\n}\r\n")]
    assert "document.hidden" in tick.split("wtMapTick")[0] and "wtMapTick(T)" in tick   # the map follows the hidden-safe tick
    css = (web / "minimap.css").read_text(encoding="utf-8")
    assert ".mm-k.note" in css and ".wt-map" in css and "@keyframes" not in css and "animation" not in css

def test_minimap_revealed_ring():
    """Map panel: the ring a ring console revealed (scan `games[].ringReveals`, map %) is drawn in green from the moment
    the scanner first saw it, only the latest one (coach, 5 Dec 2026, question 98); older scans have none: nothing drawn.
    Checked in the page itself: the parsed circles, which one shows at a moment, and the pixels painted on the canvas."""
    web = Path(pcs_server.WEB)
    js = (web / "minimap.js").read_text(encoding="utf-8")
    assert "g.ringReveals" in js and "reveals: mmRevealAt(game.reveals, t)" in js and "t('Ring scanned')" in js
    assert ".mm-k.reveal" in (web / "minimap.css").read_text(encoding="utf-8")
    assert "ringReveals" in pcs_server.GAME_FIELDS                                   # passed to the page
    b = pcs_server.Backend()
    srv = pcs_server.Server(b)
    srv.start()
    try:
        page = _Page(srv.url)                                  # skipped without Edge
        try:
            g = {"ringReveals": [
                {"t": 900.0, "tLast": 930.0, "reads": 3, "cx": 40.0, "cy": 60.0, "r": 7.5, "mapX": 40.0, "mapY": 60.0,
                 "mapR": 7.5, "ring": 3},
                {"t": 500.0, "tLast": 520.0, "reads": 2, "cx": 45.0, "cy": 55.0, "r": 15.0, "mapX": 45.0, "mapY": 55.0,
                 "mapR": 15.0, "rUnits": 6912, "ring": 2, "feedAt": 498.0},
                {"t": 600.0, "mapX": None, "mapY": 1, "mapR": 1}, {"mapX": 1, "mapY": 1, "mapR": 1}, "junk", None]}
            got = page.js(f"JSON.stringify(mmReveals({json.dumps(g)}))")
            assert json.loads(got) == [{"t": 500, "fx": 0.45, "fy": 0.55, "fr": 0.15, "ring": 2},
                                       {"t": 900, "fx": 0.4, "fy": 0.6, "fr": 0.075, "ring": 3}], got
            assert page.js("mmReveals({}).length") == 0 and page.js("mmReveals({ringReveals: null}).length") == 0
            at = lambda t: json.loads(page.js(f"JSON.stringify(mmRevealAt(mmReveals({json.dumps(g)}), {t}))"))
            assert at(400) == [] and [c["ring"] for c in at(500)] == [2] and [c["ring"] for c in at(899)] == [2]
            assert [c["ring"] for c in at(1500)] == [3]                                     # the latest one only
            # painted: a 200 x 200 canvas, the whole map in view, a plain grey picture; the ring 2 circle at (90, 110)
            # with radius 30 px: its edge green, its centre a light green over the grey, far outside unchanged
            px = json.loads(page.js("""(() => {
              const box = document.createElement('div'); box.style.cssText = 'position:fixed;left:0;top:0;width:200px;height:200px';
              const cv = document.createElement('canvas'); box.appendChild(cv); document.body.appendChild(box);
              const img = document.createElement('canvas'); img.width = img.height = 64;
              const c2 = img.getContext('2d'); c2.fillStyle = '#808080'; c2.fillRect(0, 0, 64, 64);
              const dpr = window.devicePixelRatio || 1;
              const sc = {img, view: {cx: 0.5, cy: 0.5, z: 1}, t: 600, main: {pts: [], color: '#ffd60a'}, land: null, harv: [],
                          rings: [], reveals: [{t: 500, fx: 0.45, fy: 0.55, fr: 0.15}], others: [], marks: [], hover: null};
              mmPaint(cv, box, sc);
              const ctx = cv.getContext('2d'), at = (x, y) => Array.from(ctx.getImageData(Math.round(x * dpr), Math.round(y * dpr), 1, 1).data);
              const out = {edge: at(120, 110), centre: at(90, 110), outside: at(190, 10)};
              mmPaint(cv, box, Object.assign(sc, {reveals: []}));
              out.none = at(90, 110); out.noneEdge = at(120, 110);
              box.remove(); return JSON.stringify(out);
            })()"""))
            e, c, o = px["edge"], px["centre"], px["outside"]
            assert e[1] > e[0] + 60 and e[1] > e[2] + 40, px                                 # green line on the edge
            assert c[1] > c[0] and c[1] > c[2] and o[0] == o[1] == o[2], px                  # light green inside, grey out
            assert px["none"] == px["noneEdge"] == o, px                                    # no reveal: nothing drawn
        finally:
            page.close()
    finally:
        srv.stop()


def test_review_map_ring_list():
    """Review player: map and inventory opens and the ring data in a list and a lane of their own (coach, 19 Dec 2026:
    "a separate list than the killfeed and fight UI"), each entry seeks; a flash seen on one keyframe stays a thin mark;
    no animation. Checked in the page: what the list holds for a game, in time order, and the lane only with opens."""
    web = Path(pcs_server.WEB)
    js = (web / "app.js").read_text(encoding="utf-8")
    css = (web / "app.css").read_text(encoding="utf-8")
    assert 'data-t="opens"' in js and 'id="laneO"' in js and "function opensHTML" in js
    opn = "".join(l for l in css.splitlines() if l.startswith(".open"))           # the lane's marks: thin, never animated
    assert "min-width:2px" in opn and "animation" not in opn and "transition" not in opn, opn
    for k in ("mapOpens", "inventoryOpens", "ring", "ringCircles", "ringEnds", "ringDamage"):
        assert k in pcs_server.GAME_FIELDS, k
    b = pcs_server.Backend()
    srv = pcs_server.Server(b)
    srv.start()
    try:
        page = _Page(srv.url)                                  # skipped without Edge
        try:
            g = {"map": "BM", "mapOpens": [[662.0, 662.0], [684.0, 690.0]], "inventoryOpens": [[594.0, 597.0, "inventory"]],
                 "ring": [{"kind": "wait", "round": 1, "appearedAt": 589.5, "firstSeen": 590.0, "endsAt": 664.5},
                          {"kind": "closing", "round": 1, "firstSeen": 747.0, "endsAt": 935.5}],
                 "ringCircles": [{"stage": 2, "phase": "wait", "t": 938.0, "reads": 2, "cx": 40, "cy": 48, "r": 33},
                                 {"stage": 1, "phase": "wait", "t": 662.0, "reads": 1, "next": {"cx": 40, "cy": 48, "r": 33}},
                                 {"stage": 3, "phase": "closing", "t": 640.0, "reads": 1, "cx": 20, "cy": 30, "r": 15}],
                 # ring 1 at its earliest read (not the first in the list); a renumbered end at its old stage's read;
                 # ring 2's end only from a current circle in a wait (as pcs_ring.ring_ends), so none here
                 "ringEnds": [{"ring": 1, "from": ["current", "next"], "reads": 15}, {"ring": 3, "renumberedFrom": 1, "reads": 2},
                              {"ring": 2, "from": ["current"], "reads": 1}],
                 "ringDamage": {"segments": [{"t0": 912.5, "t1": 918.75, "damage": 10}, "junk"]}}
            got = json.loads(page.js(f"JSON.stringify(opensList({json.dumps(g)}).map(e => [e.t, e.k]))"))
            assert got == [[589.5, "ring"], [594, "inv"], [640, "ringread"], [662, "map"], [662, "ringread"], [662, "ringend"],
                           [662, "ringend"], [664.5, "ringclose"], [684, "map"], [912.5, "ringout"], [935.5, "ringclose"],
                           [938, "ringread"]], got
            sub = page.js(f"opensList({json.dumps(g)}).find(e => e.k === 'ringread' && e.t === 662).sub")
            assert "11:02" in sub, sub                                                     # tied to the map open it came from
            assert page.js(f"openFor(662, 662)") != page.js(f"openFor(684, 690)")          # a flash says so
            assert page.js("opensOn({games: [{}]})") is False and page.js(f"opensOn({{games: [{json.dumps(g)}]}})") is True
            assert page.js("opensList({}).length") == 0
        finally:
            page.close()
    finally:
        srv.stop()


def _edge():
    for base in (os.environ.get("ProgramFiles(x86)", ""), os.environ.get("ProgramFiles", ""), os.environ.get("LOCALAPPDATA", "")):
        p = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if base and p.exists():
            return p
    return None


class _Page:
    """The app's page in a headless Edge, driven over the DevTools protocol (no extra library: websocket-client
    comes with the OBS library). Skipped where Edge isn't installed."""

    def __init__(self, url):
        import subprocess
        import websocket
        self.proc = None
        port = int(os.environ.get("PCS_TEST_CDP_PORT") or 0)   # a browser already open with remote debugging
        if not port:
            edge = _edge()
            if os.name != "nt" or not edge:
                raise Skipped("no Microsoft Edge on this PC")
            self.prof = Path(tempfile.mkdtemp(dir=TMP))
            self.proc = subprocess.Popen([str(edge), "--headless=new", "--remote-debugging-port=0", "--no-first-run",
                                          f"--user-data-dir={self.prof}", "--window-size=1320,860", "about:blank"])
            port_f, end, port = self.prof / "DevToolsActivePort", time.time() + 60, 0
            while not port:
                try:                               # Edge holds the file while it writes it: Permission denied
                    port = int(port_f.read_text().split()[0])
                except (OSError, ValueError, IndexError):
                    if time.time() > end:
                        raise
                    time.sleep(0.2)
        end = time.time() + 20
        while True:
            try:
                tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=5))
                page = next(t for t in tabs if t.get("type") == "page")
                break
            except Exception:
                if time.time() > end:
                    raise
                time.sleep(0.3)
        self.ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=60, suppress_origin=True)
        self.n = 1
        # not waiting for Page.navigate's own answer (slow on a busy runner: "timed out"): the loop below waits for
        # the page itself, and send() skips answers that aren't its own
        self.ws.send(json.dumps({"id": self.n, "method": "Page.navigate", "params": {"url": url}}))
        end = time.time() + 45
        while self.js("typeof PCS_POLL") != "object":
            if time.time() > end:
                raise AssertionError("the page didn't load")
            time.sleep(0.2)
        # document.hidden is set by the test (headless Edge has no window to hide); the page reads it at each step
        self.js("let __h = false; Object.defineProperty(document, 'hidden', {configurable: true, get: () => __h});"
                "Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => __h ? 'hidden' : 'visible'});"
                "window.__setHidden = v => { __h = v; document.dispatchEvent(new Event('visibilitychange')); }; 1")

    def send(self, method, params=None):
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params or {}}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") == self.n:
                return m.get("result", {})

    def js(self, expr):
        r = self.send("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        return r.get("result", {}).get("value")

    def close(self):
        try:
            self.ws.close()
        finally:
            if self.proc:
                if os.name == "nt":                # Edge's own child processes too, or they keep the runner busy
                    import subprocess
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], capture_output=True,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=30)
                self.proc.kill()
                self.proc.wait(10)


def test_window_polls_only_when_seen():
    """The page asks the app for its state every 2 s while it is seen, not at all while hidden (tray, minimized),
    every 10 s while Apex runs unless the player is using the window; shown again = asked at once.
    And no endless animation in the page's style (it made the window draw at the screen's refresh rate)."""
    css = (Path(pcs_server.WEB) / "app.css").read_text(encoding="utf-8")
    import re
    for rule in re.findall(r"[^{}]*\{[^{}]*animation:[^}]*infinite[^}]*\}", css):
        assert "spin" in rule, rule                        # only the scanning spinner (paused while Apex runs)
    assert "@keyframes pulse" not in css and "@keyframes glow" not in css
    assert ".quiet *{animation-play-state:paused" in css
    for extra in ("session.css",):                         # Watch together's style: no endless animation either
        assert not re.search(r"animation:[^;}]*infinite", (Path(pcs_server.WEB) / extra).read_text(encoding="utf-8"))
    wt = (Path(pcs_server.WEB) / "session.js").read_text(encoding="utf-8")
    assert "if (document.hidden) return;" in wt                                   # Join bar: not while hidden…
    assert "(S && S.apex) ||" in wt                                               # …nor asks the hub while Apex runs
    assert "page !== 'watch' || document.hidden) return;" in wt                   # session sync idles while hidden
    assert "wait=${document.hidden ? 25 : 15}" in wt         # hidden: a long poll on this PC only (hears an end at once)
    b = pcs_server.Backend()
    calls, apex = [], [False]
    real = b.state
    b.state = lambda: (calls.append(time.time()), {**real(), "apex": apex[0]})[1]
    srv = pcs_server.Server(b)
    srv.start()
    page = _Page(srv.url)
    try:
        def wait(cond, s):
            end = time.time() + s
            while time.time() < end and not cond():
                time.sleep(0.1)
            return cond()
        assert wait(lambda: len(calls) >= 3, 15), calls          # seen: every 2 s
        page.js("__setHidden(true)")
        time.sleep(0.5)
        n = len(calls)
        time.sleep(5)
        assert len(calls) == n, len(calls) - n                    # hidden: nothing at all
        assert page.js("PCS_POLL.active()") is False
        t = time.time()
        page.js("__setHidden(false)")
        assert wait(lambda: len(calls) > n, 2) and calls[n] - t < 1.5   # shown: asked at once
        apex[0] = True
        assert wait(lambda: page.js("PCS_POLL.delay()") == 10000, 5)
        assert page.js("document.body.classList.contains('quiet')") is True
        time.sleep(1)
        n = len(calls)
        time.sleep(6)
        assert len(calls) - n <= 1, len(calls) - n                 # Apex running: every 10 s
        n = len(calls)
        page.js("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'a'}))")
        assert wait(lambda: len(calls) > n, 2)               # the player uses the window: fresh at once…
        assert page.js("PCS_POLL.delay()") == 2000                # …and every 2 s while they do
    finally:
        page.close()
        srv.stop()


def test_recording_check_on_home():
    """Home → Recording check: in /api/state, Check again runs it (not during the encoder test), the page's words."""
    from pcs_recorder import precheck as pc
    from pcs_recorder import settings as st
    a = _Auto(str(TMP / "recs"))
    s = st.Settings(folder=str(TMP / "recs"), encoder="av1_texture_amf", comms_consent=True).clamp()
    c = pc.RecCheck(s, None, a.rec)
    c.threaded = False
    runs = []
    c._run = lambda manual=False: (runs.append(manual), c._set({"apps": pc.apps_item([("Medal.exe", "")]),
                                             "disk": pc.item("disk", "ok", "500 GB free")}),
                      setattr(c, "running", False))
    a.check = c
    b = pcs_server.Backend(a)
    srv = pcs_server.Server(b)
    srv.start()
    try:
        code, state, _ = call(srv, "/api/state")
        assert code == 200 and state["recorder"]["check"] == {"running": False, "at": None, "items": [], "red": 0}
        code, r, _ = call(srv, "/api/reccheck", {})
        assert code == 200 and runs == [True] and r["check"]["red"] == 1, r         # Check again = manual
        assert [i["id"] for i in r["check"]["items"]] == ["disk", "apps"]           # shown in a fixed order
        apps = r["check"]["items"][1]
        assert apps["state"] == "bad" and apps["label"] == "Other capture apps" and apps["fix"].startswith("Close Medal")
        a._setting_up = True                                                        # encoder test running: refused
        code, r, _ = call(srv, "/api/reccheck", {})
        assert code == 500 and "set-up" in r["error"] and runs == [True]
        a._setting_up = False
        b2 = pcs_server.Backend(_Auto(str(TMP / "recs")))                         # no check (older stand-in): None
        assert b2.rec_check() is None
    finally:
        srv.stop()
    js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
    for words in ("Recording check", "Check again", "How to fix: ", "/api/reccheck", "Ready to record", "say something"):
        assert words in js, words
    css = (Path(pcs_server.WEB) / "app.css").read_text(encoding="utf-8")
    assert ".reccheck .checks" in css and "animation" not in css.split("/* recording check")[1]


def run_all(tests):
    """Run every test, even after a failure, and list the failures at the end. -> exit code (1 if any failed)."""
    import traceback
    failed, skipped = [], []
    for name, fn in tests:
        try:
            fn()
        except Skipped as e:
            skipped.append(name)
            print(f"skip {name}: {e}", flush=True)
        except BaseException as e:
            if isinstance(e, KeyboardInterrupt):
                raise
            failed.append(name)
            print(f"FAIL {name}", flush=True)
            traceback.print_exc()
        else:
            print("ok", name, flush=True)
    print(f"\n{len(tests) - len(failed) - len(skipped)} passed, {len(failed)} failed, {len(skipped)} skipped", flush=True)
    for name in failed:
        print("  failed:", name, flush=True)
    return 1 if failed else 0


def test_watch_extras_through_the_app():
    """Pointer, "Look at this", bookmarks, a player browsing, and afterwards the review player's session bookmarks
    and review talk: all through the app, key only in the header."""
    hub = _fresh_hub()
    fake = SessionHub()
    folder = TMP / "extras"
    folder.mkdir(exist_ok=True)
    rec = folder / "Apex Legends_2026.11.07-21.42.mp4"
    rec.write_bytes(b"x" * 100)
    auto = _Auto(str(TMP / "extrasrecs"))
    auto.s.hub_url = fake.url
    b = pcs_server.Backend(auto)
    b.add_paths([str(rec)])
    vid = next(x["id"] for x in b.library() if x["path"] == str(rec))
    srv = pcs_server.Server(b)
    srv.start()

    def wait_for(cond, s=5):
        end = time.time() + s
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.05)
        return False
    try:
        assert call(srv, f"/api/library/{vid}/extras")[1] == {"available": False, "games": []}      # no key yet
        hub.set_key(GOOD_KEY)
        call(srv, "/api/watch/start", {"gameKey": "g-1"})
        assert wait_for(lambda: b.watch.connected)
        # the coach's pointer: sent, pushed back, in what the window reads (with when it came)
        assert call(srv, "/api/watch/pointer", {"x": 0.25, "y": 0.5, "junk": 1})[0] == 200
        assert fake.calls[-1][1:3] == ("/api/sessions/s-1/pointer", {"x": 0.25, "y": 0.5})
        assert wait_for(lambda: (b.watch.pointer_at or {}).get("x") == 0.25)
        snap = call(srv, "/api/watch/poll?seq=-1&wait=0")[1]
        assert snap["pointer"]["y"] == 0.5 and snap["pointer"]["at"] > 0
        call(srv, "/api/watch/pointer", {"hide": True})
        assert wait_for(lambda: (b.watch.pointer_at or {}).get("hide") is True)
        # a bookmark with its note and moment
        r = call(srv, "/api/watch/bookmark", {"text": "Rotate here", "t": 75.5})[1]
        assert r["id"] == "b-1" and fake.calls[-1][2] == {"text": "Rotate here", "t": 75.5}
        # a player: "Look at this" at their own moment, and browsing in their report
        hub.set_key(PLAYER_KEY)
        call(srv, "/api/watch/join", {"id": "s-1"})
        assert wait_for(lambda: b.watch.connected)
        r = call(srv, "/api/watch/flag", {"t": 101.25})[1]
        assert r["player"] == "Moe" and fake.calls[-1][2] == {"t": 101.25}
        call(srv, "/api/watch/report", {"t": 30, "buffering": False, "browsing": True})
        assert wait_for(lambda: any(m.get("browsing") for _, m in fake.reports))
        assert call(srv, "/api/watch/bookmark", {"text": "x"})[0] == 500               # the hub: coach only
        # afterwards, in the review player: bookmarks and the review talk of this recording's games
        r = call(srv, f"/api/library/{vid}/extras")[1]
        assert r["available"] and r["games"][0]["bookmarks"][0]["text"] == "Rotate here"
        assert ("GET", "/api/review-extras?recording=Apex+Legends_2026.11.07-21.42", {}, "Bearer " + PLAYER_KEY) in fake.calls
        code, data, h = call(srv, "/talk/ta-0123456789ab", raw=True, headers={"Range": "bytes=0-7"})
        assert code == 206 and data == b"TALKTALK" and h["Content-Type"] == "audio/mp4"
        assert call(srv, "/talk/ta-0123456789ab", raw=True)[1] == b"TALK" * 1000
        assert fake.audio_gets == ["/api/session-audio/ta-0123456789ab"]                    # downloaded once
        assert call(srv, "/talk/ta-0123456789ab", raw=True, token=False)[0] == 403
        assert call(srv, "/talk/..%2f..%2fhub_key.dat", raw=True)[0] == 500
        assert all(GOOD_KEY not in c[1] and PLAYER_KEY not in c[1] for c in fake.calls)
    finally:
        srv.stop()
        fake.stop()
        b.watch.leave()
        _fresh_hub()
        core.SETTINGS["library"] = [p for p in core.SETTINGS.get("library", []) if p != str(rec)]


def test_review_talk_lined_up_with_game_time():
    """Talk recorded in clock time, a session paused and seeked: segments say which audio goes with which game time."""
    from pcs_recorder.talk import segments
    tl = [{"w": 100.0, "playing": False, "t": 10.0, "at": 90.0, "speed": 1, "gameKey": "g"},
          {"w": 103.0, "playing": False, "t": 10.0, "at": 91.0, "speed": 1, "gameKey": "g"},     # same moment: merged
          {"w": 105.0, "playing": True, "t": 10.0, "at": 107.0, "speed": 1, "gameKey": "g"},     # hub clock = PC + 2
          {"w": 115.0, "playing": False, "t": 50.0, "at": 117.0, "speed": 1, "gameKey": "g"},    # seek, paused
          {"w": 118.0, "playing": True, "t": 50.0, "at": 120.0, "speed": 0.5, "gameKey": "g"},   # half speed
          {"w": 118.1, "playing": True, "t": 50.05, "at": 120.1, "speed": 0.5, "gameKey": "g"}]  # too short: dropped
    assert segments(tl, 100.0, 124.0, 2.0) == [
        {"a0": 0.0, "a1": 5.0, "g0": 10.0, "g1": 10.0, "speed": 1, "gameKey": "g"},
        {"a0": 5.0, "a1": 15.0, "g0": 10.0, "g1": 20.0, "speed": 1, "gameKey": "g"},
        {"a0": 15.0, "a1": 18.0, "g0": 50.0, "g1": 50.0, "speed": 1, "gameKey": "g"},
        {"a0": 18.1, "a1": 24.0, "g0": 50.05, "g1": 53.0, "speed": 0.5, "gameKey": "g"}]
    # the recording started after the session's last change: from its own start
    assert segments(tl[:1], 102.0, 104.0, 0) == [{"a0": 0.0, "a1": 2.0, "g0": 10.0, "g1": 10.0, "speed": 1, "gameKey": "g"}]


def test_review_talk_recording():
    """Review talk: only with comms consent, never while Apex runs or records; OBS records into its own folder and is
    set back for game recording; the two sound tracks are copied out, the temporary video deleted, then sent to the
    hub (coach only) and kept here until the hub took them."""
    import threading
    from pcs_recorder import core as reccore, settings as st, talk as talkmod
    hub = _fresh_hub()
    fake = SessionHub()
    folder = TMP / "talkrecs"
    s = st.Settings(folder=str(folder), comms_consent=False, discord_audio=True, mic_audio=True, hub_url=fake.url)

    class Status:
        def __init__(self, active):
            self.output_active = active

    class Client:
        def __init__(self):
            self.active, self.calls = False, []

        def get_record_status(self):
            return Status(self.active)

        def set_record_directory(self, d):
            self.calls.append(("dir", d))

        def set_profile_parameter(self, *a):
            self.calls.append(("param",) + a)

        def start_record(self):
            self.active = True
            self.calls.append(("start",))

        def stop_record(self):
            self.active = False
            f = talkmod.TALK_DIR / "PCS talk 2026.11.17-20.00.00.mkv"
            f.write_bytes(b"v" * 500)
            self.calls.append(("stop",))

            class R:
                output_path = str(f)
            return R()

    class Obs:
        def __init__(self):
            self.obs, self.ready, self.readied = type("I", (), {})(), True, 0
            self.obs.c = Client()

        def ensure_ready(self):
            self.readied += 1

    class Rec:
        current, lock = None, threading.RLock()
        apex = False

        def is_apex_running(self):
            return self.apex
    r = Rec()
    r.s, r.obs = s, Obs()
    clock = [1000.0]
    t = talkmod.Talk(r, clock=lambda: clock[0])
    copied = []

    def fake_extract(video, index, out):
        copied.append((Path(video).name, index, Path(out).name))
        Path(out).write_bytes(b"a" * (100 + index))
        return Path(out)
    real_extract = reccore.extract_track
    reccore.extract_track = fake_extract
    try:
        assert "agreement" in t.why_not()
        try:
            t.start("s-1", None)
            raise AssertionError("started without consent")
        except RuntimeError:
            pass
        s.comms_consent = s.record_call = True
        r.apex = True
        assert "Close Apex" in t.why_not() and not r.obs.obs.c.calls
        r.apex, r.current = False, "k"                                          # Apex being recorded
        assert "Close Apex" in t.why_not()
        r.current = None
        assert t.state()["tracks"] == ["voice", "mic"] and t.why_not() == ""
        st0 = {"id": "s-1", "playing": False, "t": 10.0, "at": 999.0, "speed": 1, "gameKey": "g-1", "recordOk": True,
               "recordMissing": []}
        assert t.start("s-1", st0)["active"] and r.obs.readied == 1
        c = r.obs.obs.c
        assert c.calls[:3] == [("dir", str(talkmod.TALK_DIR)), ("param", "Output", "FilenameFormatting", talkmod.TALK_FILENAME), ("start",)]
        clock[0] = 1004.0
        t.event(dict(st0, playing=True, at=1004.0))
        clock[0] = 1010.0
        made = t.stop(0.0)
        # OBS set back for game recording; tracks copied out (track order game, discord, mic); video deleted
        from pcs_recorder.obs import FILENAME
        assert c.calls[-2:] == [("dir", str(s.folder_path)), ("param", "Output", "FilenameFormatting", FILENAME)]
        assert copied == [("PCS talk 2026.11.17-20.00.00.mkv", 1, "s-1-voice.m4a"), ("PCS talk 2026.11.17-20.00.00.mkv", 2, "s-1-mic.m4a")]
        assert not list(talkmod.TALK_DIR.glob("*.mkv"))
        assert [m["track"] for m in made] == ["voice", "mic"] and made[0]["segments"] == [
            {"a0": 0.0, "a1": 4.0, "g0": 10.0, "g1": 10.0, "speed": 1.0, "gameKey": "g-1"},
            {"a0": 4.0, "a1": 10.0, "g0": 10.0, "g1": 16.0, "speed": 1.0, "gameKey": "g-1"}]
        assert talkmod.pending_count() == 2 and not t.active and t.stop() == []
        # to the hub: coach key in the header, multipart with the segments; files gone once taken
        assert talkmod.send_pending(fake.url) == 0                              # no key: nothing
        hub.set_key(GOOD_KEY)
        fake.upload_code = 500
        assert talkmod.send_pending(fake.url) == 0 and talkmod.pending_count() == 2
        fake.upload_code = 200
        assert talkmod.send_pending(fake.url) == 2 and talkmod.pending_count() == 0
        assert b'name="track"' in fake.uploads[-1] and b"s-1" in fake.uploads[-1] and b'"g1": 16.0' in fake.uploads[-1]
        assert b'name="recorded"' in fake.uploads[-1] and b"[[1000.0, 1010.0]]" in fake.uploads[-1]
        assert fake.calls[-1][3] == "Bearer " + GOOD_KEY and not list(talkmod.TALK_DIR.glob("*.m4a"))
        # refused by the hub (e.g. a player's key): kept here, not sent again and again
        t.start("s-1", st0)
        clock[0] = 1020.0
        t.stop(0.0)
        fake.upload_code = 403
        n = len(fake.uploads)
        talkmod.send_pending(fake.url)
        talkmod.send_pending(fake.url)
        assert len(fake.uploads) == n + 2 and talkmod.pending_count() == 0 and len(talkmod.load_pending()) == 2
        # Apex starts while talk records: the recorder stops it first (keeps what was said)
        stops = []

        class FakeTalk:
            active = True

            def stop(self, offset=None, why=""):
                stops.append(why)
        rr = reccore.Recorder.__new__(reccore.Recorder)
        rr.lock, rr.talk, rr.current = threading.RLock(), FakeTalk(), None
        rr.is_apex_running = lambda: True
        started = []
        rr._start = lambda: started.append(stops[:])
        rr._manage_scan = rr._next_in_queue = lambda *a: None
        rr.scan_proc, rr.night = None, None
        rr.tick()
        assert started == [["Apex started"]]
    finally:
        reccore.extract_track = real_extract
        fake.stop()
        _fresh_hub()
        talkmod.save_pending([])


def test_review_talk_only_while_everyone_agreed():
    """Coach's decision 7 (15 Dec 2026): review talk is recorded only while every player in the session said yes to
    the voice call being recorded (the hub's recordOk). Record pressed while someone hasn't: OBS waits; someone
    without a yes joins: OBS pauses and the coach reads "Talk not recorded: <name> hasn't agreed"; he leaves or
    agrees: it goes on. Paused time is not in the audio and the segments skip it. A hub that doesn't say = not
    recorded. The app hears it from the hub's members pushes, at once."""
    import threading
    from pcs_recorder import core as reccore, settings as st, talk as talkmod
    folder = TMP / "talkconsent"
    s = st.Settings(folder=str(folder), comms_consent=True, discord_audio=True, mic_audio=True)

    class Status:
        def __init__(self, active):
            self.output_active = active

    class Client:
        def __init__(self):
            self.active, self.calls, self.cant_pause = False, [], False

        def get_record_status(self):
            return Status(self.active)

        def set_record_directory(self, d):
            pass

        def set_profile_parameter(self, *a):
            pass

        def start_record(self):
            self.active = True
            self.calls.append("start")

        def pause_record(self):
            if self.cant_pause:
                raise RuntimeError("pause not supported")
            self.calls.append("pause")

        def resume_record(self):
            self.calls.append("resume")

        def stop_record(self):
            self.active = False
            f = talkmod.TALK_DIR / "PCS talk 2026.12.15-20.00.00.mkv"
            f.write_bytes(b"v" * 500)
            self.calls.append("stop")

            class R:
                output_path = str(f)
            return R()

    class Obs:
        def __init__(self):
            self.obs, self.ready = type("I", (), {})(), True
            self.obs.c = Client()

        def ensure_ready(self):
            pass

    class Rec:
        current, lock = None, threading.RLock()

        def is_apex_running(self):
            return False
    r = Rec()
    r.s, r.obs = s, Obs()
    c = r.obs.obs.c
    clock = [1000.0]
    t = talkmod.Talk(r, clock=lambda: clock[0])
    real_extract = reccore.extract_track
    reccore.extract_track = lambda video, index, out: Path(out).write_bytes(b"a" * 100) and Path(out)
    base = {"id": "s-1", "playing": True, "t": 0.0, "at": 1000.0, "speed": 1, "gameKey": "g-1"}

    def st_(ok, missing=()):
        return dict(base, recordOk=ok, recordMissing=list(missing))
    try:
        # the words the coach reads
        assert talkmod.hold_reason(st_(True)) == ""
        assert talkmod.hold_reason(st_(False, ["Zed"])) == "Talk not recorded: Zed hasn't agreed"
        assert talkmod.hold_reason(st_(False, ["Moe", "Zed"])) == "Talk not recorded: Moe, Zed haven't agreed"
        assert talkmod.hold_reason(base) == talkmod.OLD_HUB and talkmod.hold_reason(None) == talkmod.OLD_HUB
        # Record pressed while Zed hasn't agreed: nothing recorded, OBS not even started
        out = t.start("s-1", st_(False, ["Zed"]))
        assert out["active"] and out["held"] == "Talk not recorded: Zed hasn't agreed" and not out["recording"]
        assert c.calls == [] and t.status == out["held"]
        t.consent(dict(st_(True), id="s-other"))                    # another session's news: ignored
        assert c.calls == []
        # Zed agrees (or leaves): OBS starts now
        clock[0] = 1010.0
        t.consent(st_(True))
        assert c.calls == ["start"] and t.state()["recording"] and t.state()["held"] == "" and t.t0 == 1010.0
        # Kai joins without a yes: paused; members pushes saying the same change nothing
        clock[0] = 1020.0
        t.consent(st_(False, ["Kai"]))
        t.consent(st_(False, ["Kai"]))
        assert c.calls == ["start", "pause"] and not t.state()["recording"]
        assert t.state()["held"] == "Talk not recorded: Kai hasn't agreed"
        # Kai leaves: goes on
        clock[0] = 1050.0
        t.consent(st_(True))
        assert c.calls == ["start", "pause", "resume"] and t.state()["recording"] and t.status == "Recording talk"
        clock[0] = 1060.0
        made = t.stop(0.0)
        # audio: 1010..1020 then 1050..1060 (the 30 s paused are not in it); game time follows the session's clock
        assert made and made[0]["segments"] == [
            {"a0": 0.0, "a1": 10.0, "g0": 10.0, "g1": 20.0, "speed": 1.0, "gameKey": "g-1"},
            {"a0": 10.0, "a1": 20.0, "g0": 50.0, "g1": 60.0, "speed": 1.0, "gameKey": "g-1"}]
        # when OBS wrote, in the hub's clock (offset 0 here): the hub checks it against its consent timeline
        assert made[0]["recorded"] == [[1010.0, 1020.0], [1050.0, 1060.0]]
        assert not t.active and t.state()["held"] == ""
        talkmod.save_pending([])
        # stopped while still waiting: nothing recorded, nothing sent
        c.calls.clear()
        t.start("s-1", st_(False, ["Zed"]))
        assert t.stop(0.0) == [] and c.calls == [] and not t.active and talkmod.pending_count() == 0
        # a hub that doesn't say who agreed: not recorded
        t.start("s-1", base)
        assert t.state()["held"] == talkmod.OLD_HUB and c.calls == []
        t.stop(0.0)
        # OBS can't pause: talk stops at once (what was said with everyone's yes is kept)
        c.cant_pause = True
        clock[0] = 2000.0
        t.start("s-1", st_(True))
        clock[0] = 2010.0
        t.consent(st_(False, ["Zed"]))
        assert c.calls == ["start", "stop"] and not t.active and t.status == "Talk not recorded: Zed hasn't agreed"
        talkmod.save_pending([])

        # the app hears it from the hub's members pushes: they reach the review talk at once
        b = pcs_server.Backend(_Auto(str(TMP / "talkconsent-b")))

        class FakeTalk:
            active, sid, seen = True, "s-1", []

            def consent(self, st, whole=True):
                self.seen.append(("consent", st.get("recordOk"), st.get("recordMissing")))

            def event(self, st):
                self.seen.append(("event",))
        ft = FakeTalk()
        b.auto.rec.talk = ft
        w = b.watch
        w.sid, w.state = "s-1", st_(True)
        w._apply({"type": "members", "members": {"Zed": {"recordCall": None}}, "recordOk": False, "recordMissing": ["Zed"]})
        assert w.state["recordOk"] is False and w.state["recordMissing"] == ["Zed"] and w.state["members"]["Zed"]
        assert ft.seen[0] == ("consent", False, ["Zed"])
        w._apply({"type": "members", "members": {}, "recordOk": True, "recordMissing": []})
        assert ("consent", True, []) in ft.seen and w.state["recordOk"] is True
        w._apply({"type": "members", "members": {}})                # an older hub's push: last answer kept
        assert w.state["recordOk"] is True
    finally:
        reccore.extract_track = real_extract
        talkmod.save_pending([])


def test_review_talk_pauses_when_the_hub_link_is_lost():
    """The coach's websocket to the hub drops: his app can't know who joins meanwhile, so review talk pauses ("Talk
    paused: connection to the hub lost"). Reconnecting alone doesn't resume it: the first session state after the
    reconnect decides (someone hasn't agreed = stays paused with his name; everyone agreed = goes on)."""
    import threading
    from pcs_recorder import core as reccore, settings as st, talk as talkmod
    hub = _fresh_hub()
    fake = SessionHub()
    auto = _Auto(str(TMP / "talklink"))
    auto.s.hub_url = fake.url
    b = pcs_server.Backend(auto)
    srv = pcs_server.Server(b)
    srv.start()

    class Status:
        def __init__(self, active):
            self.output_active = active

    class Client:
        def __init__(self):
            self.active, self.calls = False, []

        def get_record_status(self):
            return Status(self.active)

        def set_record_directory(self, d):
            pass

        def set_profile_parameter(self, *a):
            pass

        def start_record(self):
            self.active = True
            self.calls.append("start")

        def pause_record(self):
            self.calls.append("pause")

        def resume_record(self):
            self.calls.append("resume")

        def stop_record(self):
            self.active = False
            f = talkmod.TALK_DIR / "PCS talk 2026.12.15-21.00.00.mkv"
            f.write_bytes(b"v" * 500)
            self.calls.append("stop")

            class R:
                output_path = str(f)
            return R()

    class Obs:
        def __init__(self):
            self.obs, self.ready = type("I", (), {})(), True
            self.obs.c = Client()

        def ensure_ready(self):
            pass

    class Rec:
        current, lock = None, threading.RLock()

        def is_apex_running(self):
            return False
    r = Rec()
    r.s = st.Settings(folder=str(TMP / "talklink"), comms_consent=True, discord_audio=True, mic_audio=True)
    r.obs = Obs()
    c = r.obs.obs.c
    t = talkmod.Talk(r)
    auto.rec.talk = t
    real_extract = reccore.extract_track
    reccore.extract_track = lambda video, index, out: Path(out).write_bytes(b"a" * 100) and Path(out)

    def wait_for(cond, s=10):
        end = time.time() + s
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.05)
        return False
    try:
        hub.set_key(GOOD_KEY)
        assert call(srv, "/api/watch/start", {"gameKey": "g-1"})[0] == 200
        w = b.watch
        assert wait_for(lambda: w.connected and w.me.get("role") == "coach")
        fake.state = dict(fake.state, recordOk=True, recordMissing=[], rev=1)
        fake.push({"type": "state", "state": fake.state})
        assert wait_for(lambda: (w.state or {}).get("recordOk") is True)
        code, ts, _ = call(srv, "/api/watch/talk", {"on": True})
        assert code == 200 and ts["active"] and ts["recording"] and c.calls == ["start"], ts
        # the hub link drops (Zed joins meanwhile, without a yes): paused at once
        fake.state = dict(fake.state, recordOk=False, recordMissing=["Zed"], rev=2)
        import socket
        for s_ in list(fake.socks):
            try:
                s_.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s_.close()
        assert wait_for(lambda: c.calls == ["start", "pause"])
        assert t.held == talkmod.LINK_LOST and call(srv, "/api/watch/talk")[1]["held"] == talkmod.LINK_LOST
        # reconnected: the first state says Zed hasn't agreed: still paused, now with his name
        assert wait_for(lambda: w.connected and t.held == "Talk not recorded: Zed hasn't agreed", 20)
        assert c.calls == ["start", "pause"] and t.paused
        # everyone agreed: goes on
        fake.state = dict(fake.state, recordOk=True, recordMissing=[], rev=3)
        fake.push({"type": "state", "state": fake.state})
        assert wait_for(lambda: c.calls == ["start", "pause", "resume"]) and t.held == "" and not t.paused
        t.stop(0.0)
    finally:
        reccore.extract_track = real_extract
        srv.stop()
        fake.stop()
        b.watch.leave()
        _fresh_hub()
        talkmod.save_pending([])


# ------------------------------------------------------------------ hub backup copy (coach's hub key only)
PLAYER_KEY = "pcs_" + "P" * 43


def _zip_bytes(tag: str, pad: int = 0) -> bytes:
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("data/hub.db", tag.encode() + os.urandom(pad))
        zf.writestr("backup-info.json", json.dumps({"hub_version": "0.5.4"}))
    return buf.getvalue()


class BackupHub:
    """A hub 0.5.4: /api/me (GOOD_KEY = coach, PLAYER_KEY = player) and the coach-only /api/backup/latest (GET, HEAD,
    ?date=). `zips` = {yyyymmdd: bytes}; `fail` = status to answer on the backup route; `lie` = bytes added to the
    size header. Every request is kept (method, path)."""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        self.zips, self.fail, self.lie, self.calls = {}, 0, 0, []
        self.fail_code, self.ping_ok = "x", False      # the error code with `fail`; /api/ping answered without a key
        self.hub_id, self.status_port = "h-" + "ab" * 16, 0    # /api/status (keyed): this hub's id and LAN port
        hub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

            def _go(self):
                hub.calls.append((self.command, self.path))
                if hub.ping_ok and self.path == "/api/ping":
                    return self._json(200, {"ok": True, "version": "0.7.0", "hub_id": hub.hub_id})
                auth = self.headers.get("Authorization", "")
                role = {"Bearer " + GOOD_KEY: "coach", "Bearer " + PLAYER_KEY: "player"}.get(auth)
                if not role:
                    return self._json(401, {"error": "bad_key"})
                if self.path == "/api/me":
                    return self._json(200, {"name": "Blakey" if role == "coach" else "Moe", "role": role})
                if self.path == "/api/status":
                    return self._json(200, {"version": "0.7.0", "hub_id": hub.hub_id, "http_port": hub.status_port})
                if self.path.startswith("/api/backup/latest"):
                    if role != "coach":
                        return self._json(403, {"error": "coach_only"})
                    if hub.fail:
                        return self._json(hub.fail, {"error": hub.fail_code})
                    q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                    days = sorted(hub.zips, reverse=True)
                    if q.get("date"):
                        days = [d for d in days if d == q["date"][0]]
                    if not days:
                        return self._json(404, {"error": "none"})
                    data = hub.zips[days[0]]
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("X-Backup-Date", days[0])
                    self.send_header("X-Backup-Bytes", str(len(data) + hub.lie))
                    self.end_headers()
                    if self.command == "GET":
                        self.wfile.write(data)
                    return
                return self._json(404, {"error": "not found"})

            do_GET = do_HEAD = do_POST = _go

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def backup_calls(self):
        return [c for c in self.calls if c[1].startswith("/api/backup")]

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _backup_setup(key=GOOD_KEY):
    """App server + fake hub + a scratch target folder (standing in for E:). The test PC's own drives are never
    used: the Windows drive is pretended to be Q:, the E: drive check answers what the test says."""
    from pcs_recorder import hubbackup, settings as st
    hub = _fresh_hub()
    hub.set_key(key)
    hubbackup.STATE_FILE.unlink(missing_ok=True)
    if not hasattr(_backup_setup, "real_save"):
        _backup_setup.real_save = st.save
    st.save = lambda s: None                # the stand-in isn't a real Settings object (restored by _backup_done)
    fake = BackupHub()
    auto = _Auto(str(TMP / "bkrecs"))
    auto.s.hub_url = fake.url
    b = pcs_server.Backend(auto)
    hb = b.hubbackup
    hb.drive_exists = lambda p: False
    hb.busy = lambda: None
    clock = {"t": time.mktime((2026, 11, 18, 5, 0, 0, 0, 0, -1))}       # 05:00, after the hub's nightly zip
    hb.now = lambda: clock["t"]
    target = TMP / "E-drive" / "PCS Hub backups"
    shutil.rmtree(target.parent, ignore_errors=True)
    srv = pcs_server.Server(b)
    srv.start()
    return hubbackup, hub, fake, b, hb, srv, clock, target


def _backup_done(srv, fake):
    from pcs_recorder import settings as st
    st.save = _backup_setup.real_save
    srv.stop()
    fake.stop()
    _fresh_hub()


def _backup_wait(hb, s=10):
    end = time.time() + s
    while hb.running and time.time() < end:
        time.sleep(0.02)
    assert not hb.running


def test_hub_backup_folder_rules():
    """Default E:\\PCS Hub backups only when there is an E: drive (never C:); C: refused; bad paths refused."""
    from pcs_recorder import hubbackup
    real = hubbackup.system_drive
    try:
        hubbackup.system_drive = lambda: "C:"
        assert hubbackup.default_folder(lambda p: p == "E:\\") == "E:\\PCS Hub backups"
        assert hubbackup.default_folder(lambda p: False) == ""
        for bad in ("C:\\PCS Hub backups", "c:/x", "relative\\folder", "\\\\server\\share\\x", "E:"):
            try:
                hubbackup.check_folder(bad)
            except ValueError:
                pass
            else:
                raise AssertionError(bad)
        assert hubbackup.check_folder("  ") == "" and hubbackup.check_folder("E:\\PCS Hub backups") == "E:\\PCS Hub backups"
        hubbackup.system_drive = lambda: "E:"                  # Windows on E: -> no default there either
        assert hubbackup.default_folder(lambda p: True) == ""
        for k in (0, 15, 366, "x"):
            try:
                hubbackup.validate(None, k)
            except ValueError:
                pass
            else:
                raise AssertionError(k)
    finally:
        hubbackup.system_drive = real


def test_hub_backup_copies_kept_14_days_at_most():
    """Coach's decision 8 (15 Dec 2026): deleted data leaves backups within 14 days. At most 14 copies, none dated 14
    or more days before the newest; a higher "keep" saved by an older version counts as 14. Only pcs-hub-<8>.zip."""
    from pcs_recorder import hubbackup
    import tempfile
    folder = Path(tempfile.mkdtemp(prefix="hb14-", dir=TMP))
    for d in range(1, 31):                                        # 1..30 Nov 2026, one a day
        (folder / f"pcs-hub-202611{d:02d}.zip").write_text("copy")
    (folder / "pcs-hub-20260101.zip.bak").write_text("mine")
    hubbackup.prune(folder, 30)
    left = sorted(p.name for p in hubbackup.own_zips(folder))
    assert left == [f"pcs-hub-202611{d:02d}.zip" for d in range(17, 31)], left
    assert (folder / "pcs-hub-20260101.zip.bak").exists()
    for p in folder.glob("pcs-hub-2026*.zip"):                     # gaps: the PC was off for weeks
        p.unlink()
    for d in ("20261001", "20261020", "20261125", "20261130"):
        (folder / f"pcs-hub-{d}.zip").write_text("copy")
    hubbackup.prune(folder, 14)
    assert sorted(p.name for p in hubbackup.own_zips(folder)) == ["pcs-hub-20261125.zip", "pcs-hub-20261130.zip"]
    b = hubbackup.HubBackup.__new__(hubbackup.HubBackup)
    b.st = {"keep": 60}
    assert b.keep == 14


def test_hub_backup_download_skip_and_keep():
    """Coach: Settings block, folder + keep saved, the daily copy downloads the newest zip (.partial, then renamed),
    the same date again is skipped, only pcs-hub-<8 digits>.zip files beyond `keep` are removed, Copy now works."""
    hubbackup, hub, fake, b, hb, srv, clock, target = _backup_setup()
    real_sd = hubbackup.system_drive
    hubbackup.system_drive = lambda: "Q:"                      # the scratch folder may be on this PC's C:
    try:
        fake.zips = {"20261117": _zip_bytes("old"), "20261118": _zip_bytes("new", 3 << 20)}   # 3 MB: several chunks
        assert call(srv, "/api/state")[1]["hubBackup"] is None       # role not known yet: no block
        assert hb.role() == "coach" and fake.calls == [("GET", "/api/me")]
        st = call(srv, "/api/state")[1]["hubBackup"]
        assert st["folder"] == "" and st["keep"] == 14 and st["last"] == {}, st   # no E: here: off
        assert not hb.tick() and not fake.backup_calls()                         # off: nothing asked
        # settings: folder and keep, through the normal Save
        code, r, _ = call(srv, "/api/settings", {"hub_backup_dir": str(target), "hub_backup_keep": 3})
        assert code == 200 and r["hubBackup"]["folder"] == str(target) and r["hubBackup"]["keep"] == 3, r
        code, r, _ = call(srv, "/api/settings", {"hub_backup_dir": "Q:\\backups", "player": "changed?"})
        assert code == 500 and "another drive" in r["error"] and core.SETTINGS.get("player") != "changed?"
        assert hb.folder == str(target)
        # files that aren't the copy's own, and older copies
        target.mkdir(parents=True)
        others = ["holiday.jpg", "pcs-hub-notes.zip", "pcs-hub-2026111.zip", "PCS-HUB-20261101.zip.bak",
                  "pcs-hub-20261101.zip.txt", "my pcs-hub-20261101.zip"]
        for o in others:
            (target / o).write_text("mine")
        (target / "sub").mkdir()
        (target / "sub" / "pcs-hub-20261101.zip").write_text("mine")
        for d in ("20261110", "20261111", "20261112", "20261113"):
            (target / f"pcs-hub-{d}.zip").write_text("old copy")
        (target / "pcs-hub-20261112.zip.partial").write_text("left over")
        # 03:00: not yet
        clock["t"] -= 2 * 3600
        assert not hb.due() and not hb.tick()
        clock["t"] += 2 * 3600
        assert hb.tick()
        _backup_wait(hb)
        z = target / "pcs-hub-20261118.zip"
        assert z.read_bytes() == fake.zips["20261118"] and not list(target.glob("*.partial"))
        assert fake.backup_calls() == [("HEAD", "/api/backup/latest"), ("GET", "/api/backup/latest?date=20261118")]
        own = sorted(p.name for p in target.iterdir() if hubbackup.NAME_RE.fullmatch(p.name))
        assert own == ["pcs-hub-20261112.zip", "pcs-hub-20261113.zip", "pcs-hub-20261118.zip"], own
        for o in others:
            assert (target / o).read_text() == "mine"
        assert (target / "sub" / "pcs-hub-20261101.zip").exists()
        last = call(srv, "/api/state")[1]["hubBackup"]["last"]
        assert last["ok"] and last["result"] == "Copied" and last["date"] == "20261118" and last["bytes"] == z.stat().st_size
        assert not any("Hub backup" in m["text"] for m in b.messages)          # no message when it works
        # same day: not again; next day, same zip on the hub: HEAD only, skipped
        assert not hb.due() and not hb.tick()
        clock["t"] += 86400
        n = len(fake.backup_calls())
        assert hb.tick()
        _backup_wait(hb)
        assert fake.backup_calls()[n:] == [("HEAD", "/api/backup/latest")]
        assert call(srv, "/api/state")[1]["hubBackup"]["last"]["result"] == "Already copied"
        # Copy now (the button): a new zip on the hub
        fake.zips["20261119"] = _zip_bytes("newer")
        code, r, _ = call(srv, "/api/hubbackup/copy", {})
        assert code == 200 and r["started"], r
        _backup_wait(hb)
        assert (target / "pcs-hub-20261119.zip").read_bytes() == fake.zips["20261119"]
        assert not (target / "pcs-hub-20261112.zip").exists() and (target / "holiday.jpg").exists()
        # an incomplete download: nothing kept, the previous copies stay
        fake.zips["20261120"], fake.lie = _zip_bytes("bad"), 5
        res = hb.copy_once()
        assert not res["ok"] and "incomplete" in res["error"] and not (target / "pcs-hub-20261120.zip").exists()
        assert not list(target.glob("*.partial")) and (target / "pcs-hub-20261119.zip").exists()
        # the key is never in the state file
        assert GOOD_KEY not in hubbackup.STATE_FILE.read_text()
    finally:
        hubbackup.system_drive = real_sd
        _backup_done(srv, fake)


def test_hub_backup_never_during_apex():
    """Apex running (or a recording, a scan): no request at all, Copy now refused; Apex starting during a download
    stops it (partial removed, not counted as a failure) and it is tried again later."""
    hubbackup, hub, fake, b, hb, srv, clock, target = _backup_setup()
    real_sd, real_every = hubbackup.system_drive, hubbackup.BUSY_EVERY_S
    hubbackup.system_drive = lambda: "Q:"
    try:
        fake.zips = {"20261118": _zip_bytes("big", 4 << 20)}
        hb.role()
        hb.set(str(target), 14)
        fake.calls.clear()
        hb.busy = lambda: "Apex is running"
        assert not hb.tick() and fake.calls == []
        code, r, _ = call(srv, "/api/hubbackup/copy", {})
        assert code == 500 and r["error"] == "Close Apex first." and fake.calls == []
        # the real check: Apex, the recorder, a scan
        b2 = pcs_server.Backend(_Auto(str(TMP / "bkrecs2")))
        b2._apex_running = lambda: True
        assert b2._backup_busy() == "Apex is running"
        b2._apex_running = lambda: False
        assert b2._backup_busy() is None
        b2.auto.rec.current = object()
        assert b2._backup_busy() == "the auto-recorder is busy"
        b2.auto.rec.current, b2.scan_now = None, "x.mp4"
        assert b2._backup_busy() == "a scan is running"
        # Apex starts after the download began
        looks = []
        hb.busy = lambda: (looks.append(1), None if len(looks) <= 2 else "Apex is running")[1]
        hubbackup.BUSY_EVERY_S = 0
        assert hb.tick()
        _backup_wait(hb)
        assert ("GET", "/api/backup/latest?date=20261118") in fake.calls
        assert not list(target.glob("pcs-hub-*")), list(target.iterdir())
        assert hb.st.get("fail_days", []) == [] and hb.st.get("last") is None and hb.next_try > clock["t"]
        # later, Apex closed: done
        hb.busy = lambda: None
        clock["t"] = hb.next_try + 1
        assert hb.tick()
        _backup_wait(hb)
        assert (target / "pcs-hub-20261118.zip").read_bytes() == fake.zips["20261118"]
    finally:
        hubbackup.system_drive, hubbackup.BUSY_EVERY_S = real_sd, real_every
        _backup_done(srv, fake)


def test_hub_backup_not_for_players():
    """A player's key: no Settings block, settings ignored, Copy now refused, the backup route never asked."""
    hubbackup, hub, fake, b, hb, srv, clock, target = _backup_setup(PLAYER_KEY)
    try:
        fake.zips = {"20261118": _zip_bytes("x")}
        hb.drive_exists = lambda p: True                       # even with an E: drive
        assert not hb.tick()
        assert hb.role() == "player" and fake.backup_calls() == []
        assert call(srv, "/api/state")[1]["hubBackup"] is None
        code, r, _ = call(srv, "/api/settings", {"hub_backup_dir": str(target), "hub_backup_keep": 3})
        assert code == 200 and r["hubBackup"] is None and not hubbackup.STATE_FILE.exists()
        code, r, _ = call(srv, "/api/hubbackup/copy", {})
        assert code == 403 and "coach" in r["error"] and fake.backup_calls() == []
        assert not target.exists()
        # the page's code: the block only when the state has it
        js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
        assert "S.hubBackup ? hubBackupHTML(S.hubBackup) : ''" in js and "Copy now" in js and "Hub backup copy" in js
        # no hub address: nothing
        b.auto.s.hub_url = ""
        assert call(srv, "/api/state")[1]["hubBackup"] is None
    finally:
        _backup_done(srv, fake)


def test_hub_backup_failure_message_rule():
    """One short line in Activity only when copies failed 3 days in a row; once; a working copy resets it."""
    hubbackup, hub, fake, b, hb, srv, clock, target = _backup_setup()
    real_sd = hubbackup.system_drive
    hubbackup.system_drive = lambda: "Q:"
    try:
        hb.role()
        hb.set(str(target), 14)
        fake.fail = 500
        said = lambda: [m["text"] for m in b.messages if "Hub backup" in m["text"]]
        for day in range(2):                                   # day 1 twice (retry), day 2
            hb._run("daily")
            hb._run("daily")
            assert said() == [] and hb.next_try > clock["t"]
            clock["t"] += 86400
        hb._run("daily")                                       # day 3
        assert said() == ["Hub backup copy failed: hub error 500"], said()
        assert call(srv, "/api/state")[1]["hubBackup"]["last"]["error"] == "hub error 500"
        clock["t"] += 86400
        hb._run("daily")                                       # day 4: told already
        assert len(said()) == 1
        # it works again: reset; then two failed days, a day off, one more: not 3 in a row
        fake.fail, fake.zips = 0, {"20261122": _zip_bytes("ok")}
        hb._run("daily")
        assert hb.st["fail_days"] == [] and "told" not in hb.st
        fake.fail = 500
        for gap in (1, 1, 2):
            clock["t"] += gap * 86400
            hb._run("daily")
        assert len(said()) == 1
        clock["t"] += 86400                                    # now 2 in a row... and a third
        hb._run("daily")
        hb._run("daily")
        assert len(said()) == 1
        clock["t"] += 86400
        hb._run("daily")
        assert len(said()) == 2 and said()[-1] == "Hub backup copy failed: hub error 500"
        # the hub writing tonight's zip (409): waits, not a failure day
        n = len(hb.st["fail_days"])
        fake.fail = 409
        clock["t"] += 86400
        hb._run("daily")
        assert len(hb.st["fail_days"]) == n and hb.next_try == clock["t"] + 900
        assert "Hub backup copy failed: " == hubbackup.FAILED
    finally:
        hubbackup.system_drive = real_sd
        _backup_done(srv, fake)


# ---------------------------------------------------------------- setup choices, teammates' mic tracks

def test_setup_choices():
    """The setup step's three choices, applied at once. Mic sharing yes = comms consent, mic recorded and sent, shared;
    no = only the answer kept (nothing switched on). Transcripts: only the answer. Auto-record: on / off."""
    from pcs_recorder import settings as st
    st_save = st.save
    st.save = lambda s: None
    b = pcs_server.Backend(_Auto(str(TMP / "choicerecs")))
    b._sync_sharing = lambda: None
    srv = pcs_server.Server(b)
    srv.start()
    try:
        s = b.auto.s
        s.send_mic, s.mic_audio = False, False                  # turned off earlier by the player
        code, r, _ = call(srv, "/api/setup/choice", {"choice": "share", "on": False})
        assert code == 200 and s.share_asked and not s.share_tracks and not s.comms_consent and not s.send_mic
        assert r["recorder"]["settings"]["share_asked"] is True
        code, r, _ = call(srv, "/api/setup/choice", {"choice": "share", "on": True})
        assert code == 200 and s.share_tracks and s.comms_consent and s.mic_audio and s.send_mic   # Send my mic: on
        assert s.transcript_asked is False and s.transcript_consent is False
        call(srv, "/api/setup/choice", {"choice": "transcripts", "on": True})
        assert s.transcript_asked and s.transcript_consent
        call(srv, "/api/setup/choice", {"choice": "transcripts", "on": False})
        assert s.transcript_asked and not s.transcript_consent
        assert s.transcripts_withdraw is True                    # yes -> no: the hub must be told (decision 21)
        said = []
        b.say = said.append
        call(srv, "/api/setup/choice", {"choice": "autorecord", "on": False})
        assert s.enabled is False and said == ["Auto-record is off."]
        assert call(srv, "/api/setup/choice", {"choice": "bogus", "on": True})[0] == 500
        # Settings: changing a switch counts as an answer too
        s2 = pcs_server.Backend(_Auto(str(TMP / "choicerecs2")))
        s2._sync_sharing = lambda: None
        s2.save_settings({"transcript_consent": True})
        assert s2.auto.s.transcript_asked and not s2.auto.s.share_asked
        assert not s2.auto.s.transcripts_withdraw
        s2.save_settings({"transcript_consent": False})
        assert s2.auto.s.transcripts_withdraw is True
    finally:
        srv.stop()
        st.save = st_save
    assert st.Settings().transcript_consent is False and st.Settings().share_tracks is False   # off until yes


def test_setup_no_on_a_new_pc_and_mic_withdrawn():
    """Security review of 1.16.0 (17 Dec 2026). L5: on a PC whose mic was never sent (a second PC), "No" to sharing
    sends no voice no to the hub (it would delete the mic tracks his main PC sent); a no on a PC that did send it is
    still told. M1: switching comms consent or "Send my mic track" off in Settings deletes the mic tracks cut but not
    sent yet."""
    from pcs_recorder import settings as st
    st_save = st.save
    st.save = lambda s: None
    a = _Auto(str(TMP / "l5recs"))
    a.s = st.Settings(folder=str(TMP / "l5recs"))
    dropped = []
    a.rec.drop_unsent_mic = lambda: dropped.append(1) or []
    b = pcs_server.Backend(a)
    b._sync_sharing = lambda: None
    try:
        assert not a.s.comms_consent
        b.setup_choice("share", False)
        assert a.s.share_asked and not a.s.voice_asked and dropped == []
        from pcs_recorder import teamtracks
        assert teamtracks.voice_answer(a.s) is None                                      # nothing said to the hub
        a.s = st.Settings(folder=str(TMP / "l5recs"), comms_consent=True, send_mic=True)
        b.setup_choice("share", False)
        assert a.s.voice_asked                                                           # this PC did send it
        b.save_settings({"send_mic": False})
        assert a.s.voice_asked and dropped == [1] and teamtracks.voice_answer(a.s) is False
        b.save_settings({"keep_days": 5})                                                # other settings: nothing
        assert dropped == [1]
    finally:
        st.save = st_save


def test_setup_call_question():
    """Coach's decision 2 (15 Dec 2026, "split"): sharing the mic and recording the voice call are two questions.
    Mic yes no longer records the voice app; call yes records it (comms consent on, a mic not recorded before stays
    off); call no stops it. Settings: the switch counts as an answer and turns the voice app's track back on. The
    page: both questions in the setup step, the call question alone once the rest is done or hidden."""
    from pcs_recorder import settings as st
    st_save = st.save
    st.save = lambda s: None
    a = _Auto(str(TMP / "callrecs"))
    a.s = st.Settings(folder=str(TMP / "callrecs"))
    b = pcs_server.Backend(a)
    b._sync_sharing = lambda: None
    srv = pcs_server.Server(b)
    srv.start()
    try:
        s = a.s
        assert not s.record_call and not s.record_call_asked and "discord" not in s.tracks()
        code, r, _ = call(srv, "/api/setup/choice", {"choice": "share", "on": True})
        assert code == 200 and s.comms_consent and s.mic_audio and s.voice_asked
        assert s.tracks() == ["game", "mic"] and not s.record_call_asked              # mic only: no voice call
        code, r, _ = call(srv, "/api/setup/choice", {"choice": "call", "on": True})
        assert code == 200 and s.record_call and s.record_call_asked and s.tracks() == ["game", "discord", "mic"]
        assert r["recorder"]["settings"]["record_call_asked"] is True and r["recorder"]["settings"]["record_call"] is True
        call(srv, "/api/setup/choice", {"choice": "call", "on": False})
        assert not s.record_call and s.record_call_asked and s.tracks() == ["game", "mic"]
        # call yes from a fresh start: comms consent on, but the mic isn't recorded by that yes
        a.s = s2 = st.Settings(folder=str(TMP / "callrecs"))
        call(srv, "/api/setup/choice", {"choice": "call", "on": True})
        assert s2.comms_consent and s2.record_call and s2.tracks() == ["game", "discord"]
        # Settings: switching the call off and on counts as an answer; on brings the voice app's track back
        a.s = s3 = st.Settings(folder=str(TMP / "callrecs"), comms_consent=True, discord_audio=False)
        b.save_settings({"record_call": True})
        assert s3.record_call_asked and s3.discord_audio and "discord" in s3.tracks()
        assert not s3.voice_asked                                                     # consent / send mic unchanged
        b.save_settings({"comms_consent": False})
        assert s3.voice_asked and s3.tracks() == ["game"]                             # a real no: told to the hub
    finally:
        srv.stop()
        st.save = st_save
    js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
    assert "choiceHTML('call'" in js and "st.call !== null" in js and "(setupHidden() || rest) && st.call === null" in js
    assert "'f-record_call'" in js and "'record_call', 'mic_audio'" in js and "'f-discord_audio'" not in js
    assert js.count("t('Turning this off deletes your mic tracks from the team hub.')") == 2   # consent + send mic
    assert "guests too" in js


def test_voice_and_call_answers_to_hub():
    """With the sharing answer the hub gets `voice` (his mic recorded and sent) and `record_call` (his yes to the
    voice call). voice false deletes his mic tracks on the hub, so it goes only after a real no (`voice_asked`);
    record_call only once answered. Each change is sent once."""
    from pcs_recorder import settings as st, teamtracks
    hub = _fresh_hub()
    hub.set_key(GOOD_KEY)
    real_up = hub.internet_up
    hub.internet_up = lambda: True
    fake = TeamHub("none")
    s = st.Settings()
    s.hub_url = fake.url
    saved, real_save = [], st.save
    st.save = lambda x: saved.append(x.voice_told_no)
    tt = teamtracks.TeamTracks(lambda: s, lambda: {}, lambda: None)
    try:
        assert teamtracks.voice_answer(s) is None and teamtracks.call_answer(s) is None
        tt.sync_sharing()
        assert fake.bodies[-1] == {"share_tracks": False, "share_clips": False}           # never answered: nothing
        s.comms_consent = True                                                          # mic recorded and sent
        tt.sync_sharing()
        assert fake.bodies[-1] == {"share_tracks": False, "share_clips": False, "voice": True}
        n = len(fake.bodies)
        tt.sync_sharing()
        assert len(fake.bodies) == n                                                    # unchanged: not sent again
        s.comms_consent = False                                                         # not a said no: no voice false
        tt.sync_sharing()
        assert "voice" not in fake.bodies[-1]
        s.voice_asked = True                                                            # switched off by the player
        tt.sync_sharing()
        assert fake.bodies[-1]["voice"] is False
        s.comms_consent, s.send_mic = True, False                                       # "Send my mic track" off: no
        assert teamtracks.voice_answer(s) is False
        s.send_mic = True
        s.record_call_asked, s.record_call = True, True
        tt.sync_sharing()
        assert fake.bodies[-1]["record_call"] is True and fake.bodies[-1]["voice"] is True
        s.record_call = False
        tt.sync_sharing()
        assert fake.bodies[-1]["record_call"] is False
        s.record_call, s.comms_consent = True, False                                    # no team consent: a no
        assert teamtracks.call_answer(s) is False
        # a no goes once: kept as told only when the hub answers it back (an older hub ignores it: told again later)
        assert not s.voice_told_no
        fake.echo_voice = True
        tt.sync_sharing()
        assert fake.bodies[-1]["voice"] is False and s.voice_told_no and saved
        tt.synced = None                                                                # next start
        tt.sync_sharing()
        assert "voice" not in fake.bodies[-1]                                           # not sent (and erased) again
        s.comms_consent = True                                                          # yes again: told, and a later
        tt.sync_sharing()                                                               # no goes again
        assert fake.bodies[-1]["voice"] is True and not s.voice_told_no
        s.comms_consent = False
        tt.sync_sharing()
        assert fake.bodies[-1]["voice"] is False and s.voice_told_no
    finally:
        st.save = real_save
        fake.stop()
        hub.internet_up = real_up
        _fresh_hub()


def test_new_install_autorecord_on():
    """Auto-record is on for a new install (no recorder.json yet); an existing install keeps its own choice."""
    from pcs_recorder import settings as st
    real = st.SETTINGS_FILE
    try:
        st.SETTINGS_FILE = TMP / "newinstall" / "recorder.json"
        st.SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        st.SETTINGS_FILE.unlink(missing_ok=True)
        assert st.load().enabled is True
        s = st.load()
        s.enabled = False
        st.save(s)
        assert st.load().enabled is False
        assert st.Settings().enabled is False                   # the dataclass default is unchanged
    finally:
        st.SETTINGS_FILE = real
    app = (Path(pcs_server.WEB).parent / "pcs_app.py").read_text(encoding="utf-8")
    assert "b.auto.s.enabled and not b.auto.s.encoder" in app and "b.auto.enable()" in app   # first start: setup


MIC_BYTES = b"\x00\x00\x00\x18ftypM4A " + bytes(range(256)) * 2000


class TeamHub:
    """A hub with mic track sharing: PUT /api/me/sharing, GET /api/team-tracks, GET /api/scans/<id>/file.
    One teammate (Zed) shares his track (scan id 7) for both games of `rec`."""

    def __init__(self, rec):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        self.calls, self.shared, self.rec = [], [], rec
        self.bodies = []                 # what PUT /api/me/sharing got
        self.echo_voice = False          # answers `voice` back (hub #129); False = an older hub that ignores it
        self.clips = None                # share_clips per track: None = an older hub without the field
        self.features = ["comms"]        # GET /api/me features ("transcripts": takes PUT /api/me/transcripts)
        self.transcripts = []            # what PUT /api/me/transcripts got
        self.withdrawn = False           # Zed stopped sharing: "not_shared" (or a reason like "no_track")
        self.unlisted = False            # the hub lists none of the recording's games (e.g. scans re-imported)
        hub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _go(self):
                hub.calls.append((self.command, urllib.parse.unquote(self.path)))
                if self.headers.get("Authorization") != "Bearer " + GOOD_KEY:
                    return self._json(401, {"error": "bad_key"})
                if self.path == "/api/me/sharing" and self.command == "PUT":
                    n = int(self.headers.get("Content-Length") or 0)
                    hub.bodies.append(json.loads(self.rfile.read(n)))
                    hub.shared.append(hub.bodies[-1]["share_tracks"])
                    echo = {"voice": hub.bodies[-1]["voice"]} if hub.echo_voice and "voice" in hub.bodies[-1] else {}
                    return self._json(200, {"share_tracks": hub.shared[-1], **echo})
                if self.path == "/api/me" and self.command == "GET":
                    return self._json(200, {"name": "Moe", "role": "player", "features": hub.features})
                if self.path == "/api/me/transcripts" and self.command == "PUT":
                    if "transcripts" not in hub.features:
                        return self._json(404, {"error": "not_found"})
                    n = int(self.headers.get("Content-Length") or 0)
                    hub.transcripts.append(json.loads(self.rfile.read(n)))
                    return self._json(200, {"transcripts": hub.transcripts[-1]["transcripts"]})
                if self.path.startswith("/api/team-tracks"):
                    q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                    if q["recording"][0] != hub.rec:
                        return self._json(200, {"recording": q["recording"][0], "games": []})
                    if hub.unlisted:
                        return self._json(200, {"recording": hub.rec, "player": "Moe", "games": []})
                    if hub.withdrawn:
                        why = hub.withdrawn if isinstance(hub.withdrawn, str) else "not_shared"
                        return self._json(200, {"recording": hub.rec, "player": "Moe", "games": [
                            {"gameKey": "g-1", "jumpAt": 200.0, "start": 50.0, "end": None, "tracks": [],
                             "skipped": [{"player": "Zed", "reason": why}]}]})
                    t = {"player": "Zed", "recording": "zed-rec", "scan_id": 7, "name": "zed-rec.mic.m4a",
                         "size": len(MIC_BYTES)}
                    if hub.clips is not None:
                        t["share_clips"] = hub.clips
                    return self._json(200, {"recording": hub.rec, "player": "Moe", "games": [
                        {"gameKey": "g-1", "jumpAt": 200.0, "start": 50.0, "end": 1550.0,
                         "tracks": [{**t, "jumpAt": 340.0}], "skipped": [{"player": "Kai", "reason": "not_shared"}]},
                        {"gameKey": "g-2", "jumpAt": 1700.0, "start": 1550.0, "end": None,
                         "tracks": [{**t, "jumpAt": 1840.0}], "skipped": []}]})
                if self.path == "/api/scans/7/file":
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/mp4")
                    self.send_header("Content-Length", str(len(MIC_BYTES)))
                    self.end_headers()
                    self.wfile.write(MIC_BYTES)
                    return
                return self._json(404, {"error": "not_found"})

            do_GET = do_PUT = _go

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_transcripts_no_tells_the_hub():
    """Decision 21: a player who switches comms transcripts from yes to no has the hub told with his own key
    (PUT /api/me/transcripts {"transcripts": false}; the hub deletes his transcripts). Only when GET /api/me lists the
    feature "transcripts": an older hub gets nothing (asked again 6 h later). Hub out of reach: tried again later.
    Said yes again before it was sent: nothing sent."""
    from pcs_recorder import settings as st, teamtracks
    hub = _fresh_hub()
    hub.set_key(GOOD_KEY)
    real_up = hub.internet_up
    hub.internet_up = lambda: True                           # no look at the outside world in tests
    fake = TeamHub("none")
    s = st.Settings()
    s.hub_url = fake.url
    saved = []
    real_save = st.save
    st.save = lambda x: saved.append(x.transcripts_withdraw)
    clock = {"t": 1000.0}
    tt = teamtracks.TeamTracks(lambda: s, lambda: {}, lambda: None, now=lambda: clock["t"])
    try:
        assert tt.sync_transcripts() is None and fake.calls == []            # nothing to withdraw: no request
        s.transcripts_withdraw = True
        assert tt.sync_transcripts() is None                                   # older hub: no feature, nothing sent
        assert fake.calls == [("GET", "/api/me")] and fake.transcripts == [] and s.transcripts_withdraw
        assert tt.sync_transcripts() is None and len(fake.calls) == 1        # not asked again at once
        fake.features = ["comms", "transcripts"]                              # the hub updated
        clock["t"] += teamtracks.OLD_HUB_RETRY_S + 1
        assert tt.sync_transcripts() is True
        assert fake.transcripts == [{"transcripts": False}] and fake.calls[-1] == ("PUT", "/api/me/transcripts")
        assert s.transcripts_withdraw is False and saved[-1] is False
        n = len(fake.calls)
        assert tt.sync_transcripts() is None and len(fake.calls) == n        # sent once
        # hub out of reach: kept, sent at a later try
        s.transcripts_withdraw = True
        url = s.hub_url
        s.hub_url = "http://127.0.0.1:9"
        assert tt.sync_transcripts() is None and s.transcripts_withdraw
        s.hub_url = url
        assert tt.sync_transcripts() is True and len(fake.transcripts) == 2
        # said yes again before it went out: nothing sent, the flag dropped
        s.transcripts_withdraw, s.transcript_consent = True, True
        n = len(fake.calls)
        assert tt.sync_transcripts() is None and not s.transcripts_withdraw and len(fake.calls) == n
        # the minute tick sends it too (never during a game: tick does nothing then)
        s.transcripts_withdraw, s.transcript_consent = True, False
        tt.busy = lambda: "Apex is running"
        assert not tt.tick() and s.transcripts_withdraw
        tt.busy = lambda: None
        tt.tick()
        _tt_wait(tt)
        assert not s.transcripts_withdraw and len(fake.transcripts) == 3
    finally:
        st.save = real_save
        fake.stop()
        _fresh_hub().internet_up = real_up


def _tt_wait(tt, s=10):
    end = time.time() + s
    while tt.running and time.time() < end:
        time.sleep(0.02)
    assert not tt.running


def test_team_tracks_download():
    """Agreed: the answer goes to the hub, teammates' shared tracks of the app's own uploaded recordings come into the
    app's folder (team-tracks/), once; the review gets them with their time offset. Never during Apex (no request at
    all); stopped when Apex starts mid-download (no partial file left). A player who said no or never answered gets
    nothing; "no" is told to the hub, also when the player never answered (coach, 21 Nov 2026: no answer = no).
    Removed with the recording; nothing else in the folder is touched."""
    from pcs_recorder import retention, teamtracks
    hub = _fresh_hub()
    hub.set_key(GOOD_KEY)
    shutil.rmtree(teamtracks.base_dir(), ignore_errors=True)
    teamtracks.state_file().unlink(missing_ok=True)
    folder = TMP / "ttrecs"
    folder.mkdir(exist_ok=True)
    rec = folder / "Apex Legends_2026.11.07-21.42.mp4"
    rec.write_bytes(b"video")
    old = folder / "Apex Legends_2026.11.01-20.00.mp4"
    old.write_bytes(b"video")
    fake = TeamHub(rec.stem)
    s = _S(str(folder))
    s.hub_url = fake.url
    now = time.time()
    idx = {"a": retention.Entry(str(rec), now - 3600, "uploaded"),
           "b": retention.Entry(str(old), now - 10 * 86400, "uploaded"),       # too old: never asked
           "c": retention.Entry(str(folder / "missing.mp4"), now, "uploaded")}  # not on disk
    busy = {"why": None}
    clock = {"t": now}
    tt = teamtracks.TeamTracks(lambda: s, lambda: idx, lambda: busy["why"], now=lambda: clock["t"])
    try:
        # never answered = no: the hub is told no, nothing is fetched
        assert not s.share_asked and teamtracks.sharing_answer(s) is False and not teamtracks.active(s)
        assert not tt.tick() and fake.shared == [False] and fake.bodies[-1] == {"share_tracks": False, "share_clips": False}
        assert not any(c[1].startswith("/api/team-tracks") for c in fake.calls)
        # said no: same answer, not sent again; nothing is fetched
        s.share_asked = True
        assert not tt.tick() and fake.shared == [False]
        assert not any(c[1].startswith("/api/team-tracks") for c in fake.calls)
        # a yes without the mic going to the team (no comms consent) is still a no
        s.share_tracks = True
        assert teamtracks.sharing_answer(s) is False and not tt.tick() and fake.shared == [False]
        s.share_tracks = False
        # agreed (setup step): told once, the teammate's track downloaded for the recording
        s.share_tracks = s.comms_consent = s.mic_audio = s.send_mic = True
        busy["why"] = "Apex is running"
        n = len(fake.calls)
        assert not tt.tick() and len(fake.calls) == n                # during Apex: not even a request
        busy["why"] = None
        assert tt.tick()
        _tt_wait(tt)
        assert fake.shared == [False, True]
        assert fake.bodies[-1] == {"share_tracks": True, "share_clips": False, "voice": True}   # clips: a separate yes
        asked = [c[1] for c in fake.calls if c[1].startswith("/api/team-tracks")]
        assert asked == ["/api/team-tracks?recording=" + rec.stem], asked   # not the old one, not the missing one
        got = teamtracks.base_dir() / rec.stem / "Zed-7.mic.m4a"
        assert got.read_bytes() == MIC_BYTES and not list(got.parent.glob("*.part"))
        assert [c for c in fake.calls if c[1] == "/api/scans/7/file"] == [("GET", "/api/scans/7/file")]   # once
        # what the review player gets: the teammate's time = this recording's time + off, per game
        tr = tt.for_recording(str(rec))
        assert [(t["id"], t["player"]) for t in tr] == [("7", "Zed")], tr
        assert tr[0]["parts"] == [{"start": 50.0, "end": 1550.0, "off": 140.0},
                                  {"start": 1550.0, "end": None, "off": 140.0}], tr
        assert tt.file(str(rec), "7") == got and tt.file(str(rec), "8") is None
        # asked again only after an hour; the file isn't downloaded twice
        assert not tt.tick()
        clock["t"] += 3700
        assert tt.tick()
        _tt_wait(tt)
        assert len([c for c in fake.calls if c[1] == "/api/scans/7/file"]) == 1
        # "Allow my voice in teammates' clips" on: the hub is told again, with the clips answer
        s.share_clips = True
        assert tt.sync_sharing() is True and fake.bodies[-1] == {"share_tracks": True, "share_clips": True, "voice": True}
        n = len(fake.bodies)
        assert tt.sync_sharing() is True and len(fake.bodies) == n             # unchanged: not sent again
        s.share_clips = False
        assert tt.sync_sharing() is True and fake.bodies[-1]["share_clips"] is False
        # Apex starting during a download: stopped, no partial file, tried again later
        got.unlink()
        tt.st["recs"][rec.stem]["checked"] = 0
        real_every, teamtracks.BUSY_EVERY_S = teamtracks.BUSY_EVERY_S, 0
        looks = []
        tt.busy = lambda: (looks.append(1), None if len(looks) <= 3 else "Apex is running")[1]
        try:
            assert tt.tick()
            _tt_wait(tt)
        finally:
            teamtracks.BUSY_EVERY_S = real_every
        assert not got.exists() and not list(got.parent.glob("*.part")) and tt.next_try > clock["t"]
        tt.busy = lambda: busy["why"]
        # recording gone (retention): its tracks go; a file the player put there stays, with its folder
        (got.parent / "my notes.txt").write_text("mine")
        got.write_bytes(MIC_BYTES)
        del idx["a"]
        assert tt.cleanup() == ["Zed-7.mic.m4a"]
        assert (got.parent / "my notes.txt").read_text() == "mine" and rec.stem not in tt.st["recs"]
        assert GOOD_KEY not in teamtracks.state_file().read_text()
    finally:
        fake.stop()
        _fresh_hub()


def test_team_tracks_withdrawn_copy_removed():
    """A teammate who stops sharing his mic track: the copy downloaded here is removed at the next daily look, only
    when the hub names him as not sharing ("not_shared") or without a track ("no_track") in a game the copy covers;
    a game the hub doesn't list leaves it alone. Also after the 3 days of new-track checks, whatever the recording's
    status, and when this player stopped sharing (privacy audit, 15 Dec 2026). A copy in use is tried again at the
    next look. No hub for 7 days: every copy goes. Without copies here and without sharing, nothing is asked."""
    from pcs_recorder import retention, teamtracks
    hub = _fresh_hub()
    hub.set_key(GOOD_KEY)
    shutil.rmtree(teamtracks.base_dir(), ignore_errors=True)
    teamtracks.state_file().unlink(missing_ok=True)
    folder = TMP / "ttwithdrawn"
    folder.mkdir(exist_ok=True)
    rec = folder / "Apex Legends_2026.11.08-21.42.mp4"
    rec.write_bytes(b"video")
    fake = TeamHub(rec.stem)
    s = _S(str(folder))
    s.hub_url = fake.url
    s.share_asked = s.share_tracks = s.comms_consent = s.mic_audio = s.send_mic = True
    now = time.time()
    idx = {"a": retention.Entry(str(rec), now - 3600, "uploaded")}
    clock = {"t": now}
    tt = teamtracks.TeamTracks(lambda: s, lambda: idx, lambda: None, now=lambda: clock["t"])

    def look(days):
        clock["t"] += days * 86400
        assert tt.tick()
        _tt_wait(tt)
    try:
        assert tt.tick()
        _tt_wait(tt)
        got = teamtracks.base_dir() / rec.stem / "Zed-7.mic.m4a"
        assert got.is_file() and tt.for_recording(str(rec))
        # the hub lists none of its games: kept
        fake.unlisted = True
        look(1)
        assert got.is_file()
        fake.unlisted = False
        # 5 days later, recording no longer "uploaded" (re-scanned), this player stopped sharing, Zed withdrew
        idx["a"].status = "scanned"
        s.share_tracks = False
        fake.withdrawn = True
        real_delete = teamtracks.TeamTracks._delete_copy
        teamtracks.TeamTracks._delete_copy = staticmethod(lambda folder, t: False)   # in use: the review is open
        try:
            look(5)
        finally:
            teamtracks.TeamTracks._delete_copy = staticmethod(real_delete)
        assert got.is_file()
        clock["t"] += 60                                                 # next look, not a day later
        assert tt.tick()
        _tt_wait(tt)
        assert not got.exists() and tt.for_recording(str(rec)) == [] and tt.file(str(rec), "7") is None
        assert not [c for c in fake.calls if c[1] == "/api/scans/7/file"][1:]       # nothing downloaded again
        # nothing held, not sharing: not asked any more
        n = len(fake.calls)
        clock["t"] += 2 * 86400
        assert not tt.tick() and not any(c[1].startswith("/api/team-tracks") for c in fake.calls[n:])
        # "no_track" (the hub's retention removed it) removes a copy too
        s.share_tracks = True
        idx["a"].status = "uploaded"
        fake.withdrawn = False
        tt.st["recs"][rec.stem]["checked"] = 0
        idx["a"].started = clock["t"] - 3600
        assert tt.tick()
        _tt_wait(tt)
        assert got.is_file()
        fake.withdrawn = "no_track"
        look(1)
        assert not got.exists()
        # no hub for 7 days: every teammate's copy here goes
        fake.withdrawn = False
        tt.st["recs"][rec.stem]["checked"] = 0
        idx["a"].started = clock["t"] - 3600
        assert tt.tick()
        _tt_wait(tt)
        assert got.is_file()
        s.hub_url = ""
        assert not tt.tick() and got.is_file()
        clock["t"] += 6 * 86400
        assert not tt.tick() and got.is_file()
        clock["t"] += 2 * 86400
        assert not tt.tick() and not got.exists() and tt.for_recording(str(rec)) == []
    finally:
        fake.stop()
        _fresh_hub()


def test_team_tracks_refused_key_and_safe_delete():
    """A key the hub keeps refusing (revoked) for NO_HUB_DAYS counts as no key: teammates' copies here are removed.
    A state entry whose file name isn't one this module writes is dropped, never followed outside its folder."""
    from pcs_recorder import retention, teamtracks
    hub = _fresh_hub()
    hub.set_key(GOOD_KEY)
    shutil.rmtree(teamtracks.base_dir(), ignore_errors=True)
    teamtracks.state_file().unlink(missing_ok=True)
    folder = TMP / "ttrefused"
    folder.mkdir(exist_ok=True)
    rec = folder / "Apex Legends_2026.11.09-21.42.mp4"
    rec.write_bytes(b"video")
    fake = TeamHub(rec.stem)
    s = _S(str(folder))
    s.hub_url = fake.url
    s.share_asked = s.share_tracks = s.comms_consent = s.mic_audio = s.send_mic = True
    now = time.time()
    idx = {"a": retention.Entry(str(rec), now - 3600, "uploaded")}
    clock = {"t": now}
    tt = teamtracks.TeamTracks(lambda: s, lambda: idx, lambda: None, now=lambda: clock["t"])
    try:
        assert tt.tick()
        _tt_wait(tt)
        got = teamtracks.base_dir() / rec.stem / "Zed-7.mic.m4a"
        assert got.is_file()
        # a crafted entry pointing outside: dropped, the outside file untouched
        outside = TMP / "Zed-9.mic.m4a"
        outside.write_bytes(b"mine")
        assert tt._delete_copy(got.parent, {"file": "../../Zed-9.mic.m4a"}) and outside.read_bytes() == b"mine"
        hub.set_key(BAD_KEY)                                              # the coach revoked the key
        clock["t"] += 86400
        assert tt.tick()
        _tt_wait(tt)
        assert got.is_file() and tt.st.get("refused_since")              # refused once: kept for now
        clock["t"] += 5 * 86400
        tt.tick()
        _tt_wait(tt)
        assert got.is_file()
        clock["t"] += 3 * 86400                                           # refused for more than 7 days
        tt.tick()
        _tt_wait(tt)
        assert not got.exists() and tt.for_recording(str(rec)) == []
    finally:
        fake.stop()
        _fresh_hub()


def test_team_tracks_in_review_page():
    """The review player plays teammates' tracks (from /teamtrack/) next to the recording's own, in their game only."""
    js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
    audio = js[js.index("function setupAudio"):js.index("function applyMix")]
    assert "d.teamAudio" in audio and "/teamtrack/" in audio and "x.t.parts" in audio and "p.off" in audio
    srv_py = (Path(pcs_server.WEB).parent / "pcs_server.py").read_text(encoding="utf-8")
    assert '"/teamtrack/"' in srv_py and 'it["teamAudio"]' in srv_py
    build = (Path(pcs_server.WEB).parent.parent / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8")
    assert "pcs_recorder.teamtracks" in build


def test_ring_calls_rules():
    """pcs_recorder.ringcalls: a ring console scan is 'called out' when the one who scanned said a ring / zone word (EN or
    FR) from 10 s before the feed line to 30 s after; 'not called out' only when that player's transcript is there;
    a teammate's scan needs every teammate's transcript to say no; "You" on a spectated teammate's feed is theirs."""
    from pcs_recorder import ringcalls as R
    assert R.RING_WORDS.search("next Ring is north") and R.RING_WORDS.search("la zone est à l'est")
    assert R.RING_WORDS.search("le cercle se ferme") and R.RING_WORDS.search("end zone Lotus")
    assert not R.RING_WORDS.search("bring the shields") and not R.RING_WORDS.search("ringing") and not R.RING_WORDS.search("ozone")
    sq3 = {"squad": [{"slot": 1}, {"slot": 2}, {"slot": 3}]}
    g = {"select": sq3, "ringIntel": [
        {"t": 100.0, "by": "self", "mapCheck": "opened", "mapOpenAt": 104.0},
        {"t": 300.0, "by": "self", "mapCheck": "notOpened", "mapOpenAt": None},
        {"t": 500.0, "by": "mate"}, {"t": 700.0}, {"t": 900.0, "by": "self", "spectatedYou": True}]}
    own = [{"start": 95.0, "end": 97.0, "text": "I scan the ring"},            # said while scanning: 5 s before
           {"start": 340.0, "end": 342.0, "text": "zone north"},               # 40 s after: too late
           {"start": 705.0, "end": 707.0, "text": "nothing"}]
    mates = [{"start": 520.0, "end": 522.0, "text": "La zone est au sud", "player": "Moe"},
             {"start": 905.0, "end": 906.0, "text": "go go", "player": "Ana"}]
    c = R.check(g, own, mates, 0, 2000)
    assert [(x["t"], x["called"]) for x in c] == [(100.0, True), (300.0, False), (500.0, True), (700.0, False), (900.0, False)], c
    assert c[0]["who"] == "self" and c[0]["text"] == "I scan the ring" and c[2]["player"] == "Moe"
    assert c[4]["by"] == "mate" and c[1]["mapCheck"] == "notOpened"
    # a teammate's scan with only one teammate's text (squad of 3): can't say no
    c = R.check(g, own, [mates[0] | {"text": "go"}], 0, 2000)
    assert [x["called"] for x in c][2:] == [None, None, None], c
    # no transcripts at all: nothing known, nothing marked
    assert [x["called"] for x in R.check(g, None, None, 0, 2000)] == [None] * 5
    # lines of another game are not this game's
    assert R.check(g, own, mates, 1000, 2000)[0]["called"] is False
    games = [{"tStart": 50.0, **g}, {"tStart": 3000.0, "ringIntel": []}]
    r = R.check_recording(games, own, {0: mates})
    assert [x["g"] for x in r] == [0] and len(r[0]["calls"]) == 5
    assert R.jump_of({"landing": {"exitAtExact": 12.5, "exitAt": 12}}) == 12.5 and R.jump_of({}) is None


def test_ring_calls_from_the_hub():
    """/api/ringcalls: the scan's ring console scans with the callout check: own transcript from this PC, teammates'
    lines from the hub's replay of the same game (game time -> our recording's time), our own hub lines left out;
    the review page shows the misses (map not opened, not called out) in Events and on the rings lane."""
    from pcs_recorder import comms
    hub = _fresh_hub()
    fake = SquadHub()
    # game time = our recording time - 100 (our jump); Blakey's own lines on the hub are ours: never a teammate's
    fake.replay["g-1"] = {"comms": [{"t": 52.0, "end": 54.0, "player": "Moe", "text": "ring is north"},
                                    {"t": 205.0, "end": 206.0, "player": "Blakey", "text": "zone zone"},
                                    {"t": 210.0, "end": 211.0, "player": "Ana", "text": "rotate"}]}
    folder = TMP / "ringcalls"
    sd = folder / (SquadHub.REC_ME + ".scan")
    sd.mkdir(parents=True, exist_ok=True)
    rec = folder / (SquadHub.REC_ME + ".mp4")
    rec.write_bytes(b"x" * 10)
    (sd / (SquadHub.REC_ME + ".scan.json")).write_text(json.dumps({"games": [
        {"tStart": 40.0, "landing": {"exitAtExact": 100.0}, "select": {"squad": [{}, {}, {}]},
         "ringIntel": [{"t": 150.0, "by": "mate", "mapCheck": "opened", "mapOpenAt": 151.0},
                       {"t": 305.0, "by": "mate", "mapCheck": "notOpened", "mapOpenAt": 340.0},
                       {"t": 400.0, "by": "self", "mapCheck": "notOpened", "mapOpenAt": None}]}]}), encoding="utf-8")
    comms.comms_path(rec).write_text(json.dumps({"kind": "comms", "speaker": "Blakey", "segments": [
        {"start": 380.0, "end": 382.0, "text": "loot here"}]}), encoding="utf-8")
    auto = _Auto(str(TMP / "ringcallrecs"))
    auto.s.hub_url = fake.url
    auto.s.player = "Blakey"
    b = pcs_server.Backend(auto)
    b._game_running = lambda: ""
    b.add_paths([str(rec)])
    vid = next(x["id"] for x in b.library() if os.path.normpath(x["path"]) == os.path.normpath(str(rec)))
    srv = pcs_server.Server(b)
    srv.start()
    data = Path(os.environ["PCS_DATA_DIR"]) / "squad-cache"
    try:
        r = call(srv, f"/api/ringcalls?id={vid}")[1]               # no key yet: own transcript only
        calls = r["games"][0]["calls"]
        assert [x["called"] for x in calls] == [None, None, False] and not fake.calls, r
        hub.set_key(GOOD_KEY)
        calls = call(srv, f"/api/ringcalls?id={vid}")[1]["games"][0]["calls"]
        # 150: Moe said "ring" 2 s after; 305: Ana and Moe have text (both teammates), no ring word -> no;
        # 400: our own scan, our transcript has no ring word -> no (Blakey's hub line "zone zone" at 305 is ours)
        assert [x["called"] for x in calls] == [True, False, False], calls
        assert calls[0]["player"] == "Moe" and calls[0]["at"] == 152.0 and calls[1]["mapCheck"] == "notOpened"
        assert "/api/replay/g-1" in fake.calls and not any(GOOD_KEY in c for c in fake.calls)
        n = len(fake.calls)
        call(srv, f"/api/ringcalls?id={vid}")                       # kept: not asked again at once
        assert len(fake.calls) == n
        # the coach reviewing Moe's recording (imported by hand, no transcript on this PC): Moe's own words come from
        # the hub (Moe sent that recording's scan); Moe jumped at 220 s, his line at game time 52 = 272 s there
        moe_rec = folder / (SquadHub.REC_MOE + ".mp4")
        moe_rec.write_bytes(b"x" * 10)
        msd = folder / (SquadHub.REC_MOE + ".scan")
        msd.mkdir(exist_ok=True)
        (msd / (SquadHub.REC_MOE + ".scan.json")).write_text(json.dumps({"games": [
            {"tStart": 160.0, "landing": {"exitAtExact": 220.0}, "select": {"squad": [{}, {}, {}]},
             "ringIntel": [{"t": 270.0, "by": "self", "mapCheck": "opened", "mapOpenAt": 271.0}]}]}), encoding="utf-8")
        b.add_paths([str(moe_rec)])
        mid = next(x["id"] for x in b.library() if os.path.normpath(x["path"]) == os.path.normpath(str(moe_rec)))
        c = call(srv, f"/api/ringcalls?id={mid}")[1]["games"][0]["calls"]
        assert c[0]["called"] is True and c[0]["who"] == "self" and c[0]["at"] == 272.0, c
        b._game_running = lambda: "Apex"                            # a game runs: the hub is not asked
        assert [x["called"] for x in call(srv, f"/api/ringcalls?id={vid}")[1]["games"][0]["calls"]] == [None, None, False]
        assert call(srv, "/api/ringcalls?id=nope")[0] >= 400
        assert call(srv, f"/api/ringcalls?id={vid}", token=False)[0] == 403
    finally:
        srv.stop()
        fake.stop()
        _fresh_hub()
        shutil.rmtree(data, ignore_errors=True)
    assert "ringIntel" in pcs_server.GAME_FIELDS and "ringReveals" in pcs_server.GAME_FIELDS
    assert "mapOpens" in pcs_server.GAME_FIELDS and "inventoryOpens" in pcs_server.GAME_FIELDS   # for the review player later
    js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
    assert "function ringScanEvents" in js and "/api/ringcalls?id=" in js and "ringCalls(d);" in js
    # question 96: 15 s; older scans judged with 20 s are judged again from mapOpenAt
    assert "const RING_MAP_OPEN_S = 15;" in js and "opened > RING_MAP_OPEN_S ? 'notOpened' : x.mapCheck" in js
    assert "t('Ring scanned · map not opened')" in js and "t('Ring scanned · not called out')" in js
    css = (Path(pcs_server.WEB) / "app.css").read_text(encoding="utf-8")
    assert ".tick.ringmiss" in css and ".tick.ringscan" in css
    build = (Path(pcs_server.WEB).parent.parent / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8")
    app_py = (Path(pcs_server.WEB).parent / "pcs_app.py").read_text(encoding="utf-8")
    assert "pcs_recorder.ringcalls" in build and "pcs_recorder.ringcalls" in app_py


def test_comms_in_review_page():
    """The review player shows the player's own comms transcript: a lane under the timeline, a Comms tab with a word
    filter, click = seek; the library item carries it; Settings says where it stands."""
    js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
    assert "laneC" in js and "function drawComms" in js and "seek(+el.dataset.t)" in js[js.index("function drawComms"):]
    assert "transcriptState()" in js
    srv_py = (Path(pcs_server.WEB).parent / "pcs_server.py").read_text(encoding="utf-8")
    assert 'it["comms"] = comms.transcript_of' in srv_py and '"transcripts": self.comms.public()' in srv_py
    build = (Path(pcs_server.WEB).parent.parent / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8")
    assert "pcs_recorder.comms" in build and "pcs_transcribe" in build and "PCS-Transcripts.zip" in build
    app_py = (Path(pcs_server.WEB).parent / "pcs_app.py").read_text(encoding="utf-8")
    assert "pcs_recorder.comms, pcs_transcribe" in app_py and "b.comms_tick()" in app_py
    from pcs_recorder import comms
    rec = TMP / "commsrev" / "Apex Legends_2026.11.19-21.00.mp4"
    (rec.parent / (rec.stem + ".scan")).mkdir(parents=True, exist_ok=True)
    comms.comms_path(rec).write_text(json.dumps({"kind": "comms", "speaker": "me", "language": "fr", "segments": [
        {"start": 12.5, "end": 14, "text": "full", "speaker": "me"}, {"start": "bad", "text": "x"}]}), encoding="utf-8")
    t = comms.transcript_of(rec)
    assert t["segments"] == [{"start": 12.5, "end": 14, "text": "full", "speaker": "me"}] and t["language"] == "fr"
    assert comms.transcript_of(rec.with_name("none.mp4")) is None


# ------------------------------------------------------------------ public hub: uploads in parts, https, reachability
class PartsHub:
    """A hub on localhost speaking the 0.6 uploads contract (`mode` "new") or a 0.5 hub without it ("old": 404 to
    /api/uploads, one-shot routes only). Stores what it got per file name. Knobs: `drop_puts` = PUTs whose
    connection is cut before any answer; `force` = (status, body, headers) answered to everything; `part_max`."""

    def __init__(self, mode="new", part_max=1024 * 1024):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import hashlib
        import threading
        from urllib.parse import parse_qs, urlsplit
        self.mode, self.part_max, self.drop_puts, self.force = mode, part_max, 0, None
        self.ups, self.got, self.oneshot, self.audio, self.seen = {}, {}, [], [], []
        self.lock = threading.Lock()
        hub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj, headers=None):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _view(self, u):
                return {"id": u["id"], "kind": u["kind"], "name": u["name"], "size": u["size"],
                        "received": len(u["data"]), "complete": len(u["data"]) == u["size"],
                        "part_max": hub.part_max, "expires_at": time.time() + 86400}

            def _go(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                u = urlsplit(self.path)
                p, q = u.path, parse_qs(u.query)
                with hub.lock:
                    hub.seen.append((self.command, p, len(body)))
                if hub.force:
                    return self._send(*hub.force)
                if self.headers.get("Authorization", "") != "Bearer " + GOOD_KEY and p != "/api/ping":
                    return self._send(401, {"detail": "This key is not valid.", "error": "bad_key"})
                if p == "/api/ping":
                    return self._send(200, {"ok": True})
                if p == "/api/me":
                    return self._send(200, {"name": "Tester", "role": "coach"})
                if p == "/api/scans" and self.command == "POST":
                    names = re.findall(rb'filename="([^"]+)"', body)
                    hub.oneshot.append(([x.decode() for x in names], len(body)))
                    return self._send(200, {"scan_ids": [len(hub.oneshot)], "imports": [
                        {"scan_id": len(hub.oneshot), "status": "imported", "games": 3}] if any(
                            x.endswith(b".scan.json") for x in names) else []})
                if p == "/api/session-audio" and self.command == "POST":
                    hub.audio.append(("oneshot", len(body)))
                    return self._send(200, {"id": "ta-1"})
                if p.startswith("/api/uploads"):
                    if hub.mode == "old":
                        return self._send(404, {"detail": "Not Found"})
                    parts = p.split("/")
                    if p == "/api/uploads" and self.command == "POST":
                        d = json.loads(body)
                        if d["kind"] == "session-audio" and d.get("session") != "s-1":
                            return self._send(404, {"detail": "No such session", "error": "not_found"})
                        uid = "up-" + os.urandom(16).hex()
                        hub.ups[uid] = {"id": uid, "kind": d["kind"], "name": d["name"], "size": d["size"],
                                        "sha": d.get("sha256"), "data": b"", "fields": d}
                        return self._send(200, self._view(hub.ups[uid]))
                    up = hub.ups.get(parts[3]) if len(parts) > 3 else None
                    if up is None:
                        return self._send(404, {"detail": "No such upload", "error": "not_found"})
                    if self.command == "GET":
                        return self._send(200, self._view(up))
                    if self.command == "PUT":
                        off = int(q["offset"][0])
                        if hub.drop_puts > 0:            # the part arrives, the answer is lost
                            hub.drop_puts -= 1
                            if off == len(up["data"]):
                                up["data"] += body
                            self.close_connection = True
                            self.connection.shutdown(2)
                            return
                        if len(body) > hub.part_max:
                            return self._send(413, {"detail": "part too big", "error": "too_large"})
                        if off != len(up["data"]):
                            return self._send(409, {"detail": "offset", "error": "offset_mismatch",
                                                    "received": len(up["data"])})
                        up["data"] += body
                        return self._send(200, self._view(up))
                    if self.command == "POST" and parts[-1] == "finish":
                        if len(up["data"]) != up["size"]:
                            return self._send(409, {"error": "incomplete", "received": len(up["data"]),
                                                    "size": up["size"]})
                        del hub.ups[up["id"]]
                        if up["sha"] and hashlib.sha256(up["data"]).hexdigest() != up["sha"]:
                            return self._send(400, {"detail": "checksum", "error": "bad_checksum"})
                        hub.got[up["name"]] = up["data"]
                        if up["kind"] == "session-audio":
                            hub.audio.append(("parts", up["fields"]))
                            return self._send(200, {"id": "ta-2"})
                        return self._send(200, {"scan_ids": [99], "imports": []})
                    if self.command == "DELETE":
                        hub.ups.pop(up["id"], None)
                        return self._send(200, {"deleted": True})
                return self._send(404, {"detail": "Not Found"})

            do_GET = do_POST = do_PUT = do_DELETE = _go

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def puts(self):
        return [s for s in self.seen if s[0] == "PUT"]

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _parts_files(folder: str, mic_mb: float):
    d = TMP / folder
    d.mkdir(exist_ok=True)
    scan, feed, mic = d / "rec.scan.json", d / "rec.feed.json", d / "rec.mic.m4a"
    scan.write_text('{"games": [{"map": "SP"}]}')
    feed.write_text("{}")
    mic.write_bytes(os.urandom(int(mic_mb * 1024 * 1024)))
    return scan, feed, mic


def _small_parts(hub):
    """Test sizes: a file over 1 MB goes in parts of 1 MB; one request at most 1.5 MB."""
    old = (hub.PART_FILE, hub.PART_MAX, hub.ONESHOT_MAX)
    hub.PART_FILE, hub.PART_MAX, hub.ONESHOT_MAX = 1024 * 1024, 1024 * 1024, int(1.5 * 1024 * 1024)
    return old


def test_hub_uploads_in_parts():
    """A mic track over the part size goes through /api/uploads in parts (the scan and feed stay one request); the
    hub gets the same bytes; the answer is the two merged. A hub without /api/uploads gets everything one-shot."""
    hub = _fresh_hub()
    hub.set_key(GOOD_KEY)
    old = _small_parts(hub)
    fake, older = PartsHub("new"), PartsHub("old")
    try:
        scan, feed, mic = _parts_files("parts1", 2.5)
        answer = hub.upload(fake.url, [scan, feed, mic], "Tester")
        assert fake.got["rec.mic.m4a"] == mic.read_bytes()
        assert [names for names, _ in fake.oneshot] == [["rec.scan.json", "rec.feed.json"]], fake.oneshot
        assert len(fake.puts()) == 3 and all(n <= 1024 * 1024 for _, _, n in fake.puts())     # 1 + 1 + 0.5 MB
        assert sorted(answer["scan_ids"]) == [1, 99] and hub.summary(answer) == "Sent to hub: 3 games"
        assert not hub._load_ups(), hub._load_ups()                     # nothing left to resume
        # small files over one request's limit together: each goes in parts
        a, b = TMP / "parts1" / "a.feed.json", TMP / "parts1" / "a.scan.json"
        a.write_bytes(b"x" * 900_000); b.write_bytes(b"y" * 900_000)
        hub.upload(fake.url, [a, b])
        assert fake.got["a.feed.json"] == a.read_bytes() and fake.got["a.scan.json"] == b.read_bytes()
        # hub before 0.6: one request, as before, while it stays under ONESHOT_MAX (Cloudflare refuses bodies over
        # 100 MB; 19 Dec 2026); over it, nothing is sent (all or nothing) and the hub's no is a lasting 413
        _, _, mic_small = _parts_files("parts1b", 1.2)
        hub.upload(older.url, [scan, feed, mic_small], "Tester")
        assert len(older.oneshot) == 1 and sorted(older.oneshot[0][0]) == ["rec.feed.json", "rec.mic.m4a",
                                                                         "rec.scan.json"]
        assert not older.puts()
        try:
            hub.upload(older.url, [scan, feed, mic], "Tester")
            raise AssertionError("a 2.5 MB body went in one request")
        except hub.HubError as e:
            assert e.status == 413 and e.code == "too_large" and hub.lasting(e) and "rec.mic.m4a" in str(e), e
        assert len(older.oneshot) == 1 and not older.puts()
        # hub 0.6, small files only: one request, /api/uploads never asked
        n = len(fake.seen)
        hub.upload(fake.url, [scan, feed])
        assert [s[1] for s in fake.seen[n:]] == ["/api/scans"]
    finally:
        hub.PART_FILE, hub.PART_MAX, hub.ONESHOT_MAX = old
        fake.stop(); older.stop()
        _fresh_hub()


def test_hub_uploads_resume():
    """A lost answer: the app asks the hub where it is and goes on (no part sent twice). Apex starting between two
    parts pauses the upload; the next try (even after a restart: the id is in hub-uploads.json, never the key)
    carries on from the hub's count. An upload the hub forgot starts again."""
    hub = _fresh_hub()
    hub.set_key(GOOD_KEY)
    old = _small_parts(hub)
    fake = PartsHub("new")
    sleep = hub.time.sleep
    hub.time.sleep = lambda s: None
    try:
        scan, feed, mic = _parts_files("parts2", 3.5)
        fake.drop_puts = 1
        hub.upload(fake.url, [scan, feed, mic])
        assert fake.got["rec.mic.m4a"] == mic.read_bytes()
        assert sum(n for _, _, n in fake.puts()) == mic.stat().st_size      # the lost part was not sent again
        # Apex starts after the first part
        mic.write_bytes(os.urandom(int(3.5 * 1024 * 1024)))
        fake.seen.clear()
        def apex():
            return len(fake.puts()) >= 1              # Apex starts once the first part arrived
        try:
            hub.upload(fake.url, [scan, feed, mic], stop=apex)
            raise AssertionError("not paused")
        except hub.HubError as e:
            assert e.kind == "paused" and hub.reason(e) == "Waits for the game to close", e
        assert len(fake.puts()) == 1 and not fake.oneshot[1:]           # scan and feed wait for the mic track
        kept = hub.UPLOADS_FILE.read_text(encoding="utf-8")
        assert "up-" in kept and GOOD_KEY not in kept
        hub.S.loaded = False                                            # "restart": state read from disk again
        hub.upload(fake.url, [scan, feed, mic])
        assert fake.got["rec.mic.m4a"] == mic.read_bytes()
        assert sum(n for _, _, n in fake.puts()) == mic.stat().st_size, fake.puts()   # nothing sent twice
        assert [s for s in fake.seen if s[0] == "GET" and s[1].startswith("/api/uploads/")]
        # the hub forgot it (expired): starts again from 0
        mic.write_bytes(os.urandom(int(2.5 * 1024 * 1024)))
        try:
            hub.upload(fake.url, [scan, feed, mic], stop=lambda: len(fake.puts()) >= 1 and fake.ups != {} and
                       any(len(u["data"]) for u in fake.ups.values()))
        except hub.HubError as e:
            assert e.kind == "paused"
        fake.ups.clear()
        hub.upload(fake.url, [scan, feed, mic])
        assert fake.got["rec.mic.m4a"] == mic.read_bytes()
    finally:
        hub.time.sleep = sleep
        hub.PART_FILE, hub.PART_MAX, hub.ONESHOT_MAX = old
        fake.stop()
        _fresh_hub()


def test_review_talk_in_parts():
    """Review talk audio over the part size goes in parts with its session, track and segments; a hub before 0.6
    gets one request; a session the hub doesn't know is refused once and kept on this PC (not asked again)."""
    from pcs_recorder import talk
    hub = _fresh_hub()
    hub.set_key(GOOD_KEY)
    old = _small_parts(hub)
    fake, older = PartsHub("new"), PartsHub("old")
    try:
        talk.TALK_DIR.mkdir(parents=True, exist_ok=True)
        f = talk.TALK_DIR / "s-1-mic.m4a"
        f.write_bytes(os.urandom(int(2.2 * 1024 * 1024)))
        seg = [{"at": 1.0, "t": 0.0, "rate": 1}]
        talk.save_pending([{"session": "s-1", "track": "mic", "segments": seg, "file": str(f)}])
        assert talk.send_pending(fake.url) == 1 and not f.exists()
        kind, fields = fake.audio[-1]
        assert kind == "parts" and fields["session"] == "s-1" and fields["track"] == "mic" and fields["segments"] == seg
        f.write_bytes(os.urandom(int(2.2 * 1024 * 1024)))
        talk.save_pending([{"session": "s-1", "track": "mic", "segments": seg, "file": str(f)}])
        assert talk.send_pending(older.url) == 1 and older.audio[-1][0] == "oneshot"
        f.write_bytes(os.urandom(int(2.2 * 1024 * 1024)))
        talk.save_pending([{"session": "s-9", "track": "voice", "segments": seg, "file": str(f)}])
        assert talk.send_pending(fake.url) == 0 and f.exists() and talk.load_pending()[0]["refused"] == 404
        n = len(fake.seen)
        talk.send_pending(fake.url)
        assert len(fake.seen) == n                                       # refused: not asked again
    finally:
        hub.PART_FILE, hub.PART_MAX, hub.ONESHOT_MAX = old
        talk.save_pending([])
        fake.stop(); older.stop()
        _fresh_hub()


def test_hub_address_https_and_lan():
    """Typed without http(s)://: a public name gets https (the public hub), the home network and Tailscale keep
    http. A pasted page address keeps the hub's address only. Watch together uses wss:// for an https hub, with
    the certificate always checked."""
    from pcs_recorder import settings as st, watch
    cases = {"hub.example.com": "https://hub.example.com", "hub.example.com/coach/": "https://hub.example.com",
             "https://hub.example.com/join": "https://hub.example.com", "pcs-hub:8420": "http://pcs-hub:8420",
             "pcs-hub": "http://pcs-hub", "192.168.1.20:8420": "http://192.168.1.20:8420",
             "100.103.156.7:8420": "http://100.103.156.7:8420", "laptop.tail1234.ts.net": "http://laptop.tail1234.ts.net",
             "hub.example.com:8443": "http://hub.example.com:8443", "http://hub.example.com": "http://hub.example.com",
             " https://hub.example.com/ ": "https://hub.example.com", "": "", "localhost:8420": "http://localhost:8420"}
    for typed, want in cases.items():
        assert st.hub_address(typed) == want, (typed, st.hub_address(typed))
        assert st.Settings(hub_url=typed).clamp().hub_url == want
    assert watch.ws_address("https://hub.example.com") == "wss://hub.example.com"
    assert watch.ws_address("http://192.168.1.20:8420") == "ws://192.168.1.20:8420"
    import ssl
    o = watch.sslopt()
    assert o["cert_reqs"] == ssl.CERT_REQUIRED and o["check_hostname"] is True and os.path.exists(o["ca_certs"])
    # nothing in the app turns certificate checks off
    app_dir = Path(pcs_server.WEB).parent
    for p in list(app_dir.glob("*.py")) + list((app_dir / "pcs_recorder").glob("*.py")):
        src = p.read_text(encoding="utf-8")
        assert "verify=False" not in src and "CERT_NONE" not in src and "_create_unverified" not in src, p
    # an invite link on the public address: the https address is kept with the key
    hub = _fresh_hub()
    code = "pcsi_" + "C" * 43
    assert hub.parse_invite(f"https://hub.example.com/join#code={code}") == (code, "https://hub.example.com")
    assert hub.parse_key(f"https://hub.example.com/login#key={GOOD_KEY}") == (GOOD_KEY, "https://hub.example.com")


def test_hub_unreachable_reasons():
    """Why the hub can't be reached, in the player's words: no internet, address wrong (name not found, not a
    valid certificate), hub down (nothing answers, Cloudflare says the hub is off), key refused. Settings shows
    the latest; an http:// address of a hub that only answers https:// is switched by Test."""
    import socket
    hub = _fresh_hub()
    hub.set_key(GOOD_KEY)
    up = hub.internet_up
    fake = PartsHub("new")
    try:
        hub.internet_up = lambda: False
        r = hub.test("http://pcs-hub-not-here.invalid:8420")
        assert not r["ok"] and r["reach"] == "offline" and r["text"] == "No internet connection", r
        hub.internet_up = lambda: True
        r = hub.test("http://pcs-hub-not-here.invalid:8420")
        assert r["reach"] == "address" and "address not found" in r["text"], r
        assert hub.public_state("http://pcs-hub-not-here.invalid:8420")["reach"]["state"] == "address"
        # nothing listens at that port: hub down (no internet check needed: the PC answered "nobody here")
        hub.internet_up = lambda: (_ for _ in ()).throw(AssertionError("asked"))
        r = hub.test("http://127.0.0.1:9")
        assert r["reach"] == "down" and r["text"].startswith("Hub down"), r
        hub.internet_up = lambda: True
        # https to something that isn't the hub's certificate (here: plain http): address wrong, check never off
        r = hub.test(fake.url.replace("http://", "https://"))
        assert r["reach"] == "address" and "certificate" in r["text"], r
        # Cloudflare in front, hub off: 530 / 502
        fake.force = (530, {"detail": "tunnel"}, None)
        r = hub.test(fake.url)
        assert r["reach"] == "down" and hub.public_state(fake.url)["reach"]["state"] == "down", r
        try:
            hub.upload(fake.url, [_parts_files("parts3", 0.01)[0]])
            raise AssertionError("no error")
        except hub.HubError as e:
            assert e.reach == "down" and hub.reason(e) == "Hub down"
        # http:// of a hub only on https://: Test says which address to use
        fake.force = (301, {}, {"Location": fake.url.replace("http://", "https://") + "/api/ping"})
        r = hub.test(fake.url)
        assert r["https"] == fake.url.replace("http://", "https://") and "Use https://" in r["text"], r
        # key refused
        fake.force = None
        hub.set_key(BAD_KEY)
        r = hub.test(fake.url)
        assert not r["ok"] and hub.public_state(fake.url)["reach"]["state"] == "refused"
        hub.set_key(GOOD_KEY)
        r = hub.test(fake.url)
        assert r["ok"] and hub.public_state(fake.url)["reach"]["state"] == "ok", r
        # the name lookup that tells "no internet" from "address wrong" is a lookup only, cached
        hub.internet_up = up
        hub._probe.update(at=0.0)
        looked = []
        real = socket.getaddrinfo
        socket.getaddrinfo = lambda *a, **k: (looked.append(a[0]), [])[1]
        try:
            assert hub.internet_up() and hub.internet_up() and looked == [hub.PROBE_HOST]
        finally:
            socket.getaddrinfo = real
    finally:
        hub.internet_up = up
        fake.stop()
        _fresh_hub()


def test_hub_unreachable_told_once_in_activity():
    """Results that can't reach the hub: one Activity line per reason (no corner message), the reason on the
    recording, Settings' hub status; told again only when the reason changes; sent by themselves when it works."""
    from pcs_recorder import retention, runtime, settings as st
    from pcs_recorder.core import Recorder
    hub = _fresh_hub()
    hub.set_key(GOOD_KEY)
    up = hub.internet_up
    hub.internet_up = lambda: True
    fake = PartsHub("new")
    folder = TMP / "reach"
    folder.mkdir(exist_ok=True)
    v = folder / "Apex Legends_reach.mp4"
    v.write_bytes(DATA)
    out = v.with_suffix(".scan")
    out.mkdir(exist_ok=True)
    (out / (v.stem + ".scan.json")).write_text('{"games": [{"map": "SP"}]}')
    (out / (v.stem + ".feed.json")).write_text("{}")
    s = st.Settings(folder=str(folder), player="Tester", hub_url="http://127.0.0.1:9")
    toasts, lines = [], []

    class UI:
        def notify(self, t, m, sticky=False, action=None):
            toasts.append((t, m))

        def activity(self, text):
            lines.append(text)
    sender = runtime.Sender(s)
    clock = {"t": 1000.0}
    rec = Recorder(s, None, sender, UI(), None, is_apex_running=lambda: False, clock=lambda: clock["t"])
    rec.idx = {"k": retention.Entry(path=str(v), started=time.time(), status="scanned")}
    try:
        for _ in range(3):
            clock["t"] += 61
            rec._retry_uploads()
        assert not toasts and len(lines) == 1 and "Hub down" in lines[0], (toasts, lines)
        assert rec.idx["k"].status == "scanned" and rec.idx["k"].note == "not sent yet: Hub down"
        s.hub_url = "http://pcs-hub-not-here.invalid:8420"
        clock["t"] += 61
        rec._retry_uploads()
        assert len(lines) == 2 and "address not found" in lines[1] and rec.idx["k"].note.endswith("Hub address wrong")
        s.hub_url = fake.url
        clock["t"] += 61
        rec._retry_uploads()
        assert rec.idx["k"].status == "uploaded" and toasts and toasts[-1][0] == "Results sent", toasts
        assert rec.hub_told == ""
    finally:
        hub.internet_up = up
        fake.stop()
        _fresh_hub()


def test_hub_status_in_settings_page():
    """Settings → Team hub shows the latest reason the hub can't be reached (newer than the last Test)."""
    js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
    fn = js[js.index("function hubStatusHTML"):js.index("function wireHubKey")]
    assert "h.reach" in fn and "re.state !== 'ok'" in fn



# ------------------------------------------------------------------ clips for Discord (review player)
class _ClipAuto:
    """Just enough of the auto-recorder for the clip routes: settings, nothing recording."""

    def __init__(self, folder, hub_url):
        self.s = _S(str(folder))
        self.s.hub_url = hub_url
        self.s.encoder = "jim_nvenc"
        self.s.share_tracks = self.s.comms_consent = self.s.mic_audio = self.s.send_mic = True
        self.rec = _Rec()


class _ClipTT:
    """Teammates' tracks downloaded for the recording: Zed (scan 7, still shared) and Kai (scan 9, said no since)."""

    def __init__(self, folder):
        self.folder = folder
        for i in ("7", "9"):
            (folder / f"t{i}.mic.m4a").write_bytes(b"mic")

    def for_recording(self, path):
        return [{"id": "7", "player": "Zed", "parts": [{"start": 0, "end": None, "off": 1.0}]},
                {"id": "9", "player": "Kai", "parts": [{"start": 0, "end": None, "off": 2.0}]}]

    def file(self, path, sid):
        f = self.folder / f"t{sid}.mic.m4a"
        return f if f.is_file() else None


def _clip_server(tmpname):
    import subprocess
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        raise Skipped("no ffmpeg")
    folder = TMP / tmpname
    folder.mkdir(exist_ok=True)
    v = folder / "Apex Legends_2026.11.07-21.42.mp4"
    tones = []
    for f in (300, 500, 700):
        tones += ["-f", "lavfi", "-i", f"sine=f={f}:d=600"]
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=320x180:r=10:d=600"]
                   + tones + ["-map", "0", "-map", "1", "-map", "2", "-map", "3", "-c:v", "libx264", "-preset",
                              "ultrafast", "-c:a", "aac", "-b:a", "16k", str(v)], check=True)
    v.with_suffix(".events.json").write_text(json.dumps({"tracks": ["game", "discord", "mic"], "events": []}))
    fake = TeamHub(v.stem)
    hubm = _fresh_hub()
    hubm.set_key(GOOD_KEY)
    _clip_server.internet_up = hubm.internet_up
    hubm.internet_up = lambda: True                          # no name lookup of the outside world in tests
    b = pcs_server.Backend(_ClipAuto(folder, fake.url))
    b._clip_busy = lambda: b.busy_why                        # no real Apex look in tests
    b.busy_why = None
    b._teamtracks = _ClipTT(folder)
    started = []

    class FakeClipper:
        made = set()

        def start(self, spec):
            started.append(spec)
            return {"running": True, "step": "Starting"}

        def state(self):
            return {"running": False}

        def stop(self):
            started.append("stop")

        own_clip = __import__("pcs_recorder.clips", fromlist=["Clipper"]).Clipper.own_clip
        lock = threading.Lock()
    b._clipper = FakeClipper()
    srv = pcs_server.Server(b)
    srv.start()
    vid = next(x["id"] for x in b.library() if x["path"] == str(v))
    return b, srv, fake, v, vid, started


def test_clip_routes_and_privacy():
    """Make clip: the recording's own tracks but never the voice-app track (teammates' voices without their own
    consent); a teammate's mic only when the team hub says right now that they still share it (hub out of reach or
    own sharing off = left out, said so); refused while Apex runs; too long for 10 MB refused with the limit."""
    b, srv, fake, v, vid, started = _clip_server("clipapi")
    fake.clips = True                                        # Zed allows his voice in teammates' clips
    try:
        body = {"id": vid, "start": 10, "end": 40, "size": "discord", "tracks": [0, 2], "team": ["7", "9"], "notes": False}
        code, r, _ = call(srv, "/api/clips/make", body)
        assert code == 200, r
        spec = started[-1]
        assert spec["own"] == [0, 2] and spec["obs_encoder"] == "jim_nvenc" and spec["video"] == str(v)
        assert [(Path(f).name, p) for f, _, p in spec["team"]] == [("t7.mic.m4a", "Zed")], spec["team"]
        assert spec["leftOut"] == ["Kai's mic: not shared any more"], spec["leftOut"]
        assert ("GET", "/api/team-tracks?recording=" + v.stem) in fake.calls
        # the voice app's track: refused, nothing started
        n = len(started)
        code, r, _ = call(srv, "/api/clips/make", {**body, "tracks": [0, 1]})
        assert code == 400 and "voice app" in r["error"] and len(started) == n, r
        # own sharing off: no teammate tracks at all (no hub request needed)
        b.auto.s.share_tracks = False
        calls = len(fake.calls)
        code, r, _ = call(srv, "/api/clips/make", body)
        assert code == 200 and started[-1]["team"] == [] and len(fake.calls) == calls
        assert all("your own mic sharing is off" in x for x in started[-1]["leftOut"])
        b.auto.s.share_tracks = True
        # hub out of reach: teammates left out, the clip still made
        fake.stop()
        code, r, _ = call(srv, "/api/clips/make", body)
        assert code == 200 and started[-1]["team"] == [], r
        assert all("could not confirm" in x for x in started[-1]["leftOut"]) and len(started[-1]["leftOut"]) == 2
        # too long for Discord, too short, Apex running
        code, r, _ = call(srv, "/api/clips/make", {**body, "team": [], "end": 400})
        assert code == 400 and "Too long for 10 MB" in r["error"], r
        code, r, _ = call(srv, "/api/clips/make", {**body, "team": [], "size": "full", "end": 400})
        assert code == 200 and started[-1]["size"] == "full"
        code, r, _ = call(srv, "/api/clips/make", {**body, "team": [], "end": 10.5})
        assert code == 400 and "at least 1 second" in r["error"]
        b.busy_why = "Apex is running. Close Apex to make a clip"
        code, r, _ = call(srv, "/api/clips/make", {**body, "team": []})
        assert code == 400 and "Close Apex" in r["error"], r
        b.busy_why = None
        assert call(srv, "/api/clips/state")[1] == {"running": False}
        assert call(srv, "/api/clips/stop", {})[0] == 200 and started[-1] == "stop"
        # coach notes: the hub's (or cached) notes of the player asked for
        b.notes = lambda i, p=None: {"notes": [{"t": 12, "dur": 5, "text": f"for {p}"}]}
        code, r, _ = call(srv, "/api/clips/make", {**body, "team": [], "notes": True, "player": "Moe"})
        assert code == 200 and started[-1]["notes"] == [{"t": 12, "dur": 5, "text": "for Moe"}]
    finally:
        srv.stop()
        _fresh_hub().internet_up = _clip_server.internet_up


def test_clip_teammate_voice_needs_their_clips_yes():
    """Coach, 20 Nov 2026: a teammate's voice goes into a clip only when they said yes to clips (a separate answer,
    off by default); sharing the mic with the team doesn't cover it. Said no, no answer, or an older hub without the
    field = left out, and said so. The player's own answer: in Settings, saved, sent to the hub with the sharing one."""
    from pcs_recorder import settings as st, teamtracks
    b, srv, fake, v, vid, started = _clip_server("clipvoice")
    try:
        body = {"id": vid, "start": 10, "end": 40, "size": "discord", "tracks": [0, 2], "team": ["7"], "notes": False}
        for clips in (None, False):                          # an older hub (no field), then Zed said no
            fake.clips = clips
            code, r, _ = call(srv, "/api/clips/make", body)
            assert code == 200 and started[-1]["team"] == [], r
            assert started[-1]["leftOut"] == ["Zed's mic: they haven't allowed their voice in clips"], started[-1]
        fake.clips = True
        code, r, _ = call(srv, "/api/clips/make", body)
        assert code == 200 and [p for _, _, p in started[-1]["team"]] == ["Zed"] and started[-1]["leftOut"] == []
        # the player's own answer: off by default, a Settings field, needs the mic shared to count
        assert st.Settings().share_clips is False and "share_clips" in pcs_server.REC_FIELDS
        s = _S(str(TMP))
        s.comms_consent = s.share_tracks = True
        s.share_clips = True
        assert teamtracks.clips_answer(s) is True
        s.share_tracks = False
        assert teamtracks.clips_answer(s) is False
        js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
        assert "f-share_clips" in js and "'share_clips'" in js
        fr = _i18n_tables()["fr"]
        assert fr["Allow my voice in teammates' clips"] != "Allow my voice in teammates' clips"
    finally:
        fake.stop()
        srv.stop()
        _fresh_hub().internet_up = _clip_server.internet_up


def test_clip_show_and_copy_only_own_clips():
    """Show in folder / Copy file act only on a clip the app made in this run, never on any path the page sends."""
    b, srv, fake, v, vid, started = _clip_server("clipshow")
    shown, copied = [], []
    b.reveal_file, b.copy_file = shown.append, copied.append
    try:
        clip = v.parent / "Clips" / "x clip.mp4"
        clip.parent.mkdir(exist_ok=True)
        clip.write_bytes(b"clip")
        for what in ("show", "copy"):
            assert call(srv, f"/api/clips/{what}", {"file": str(clip)})[0] == 404       # not made by the app
            assert call(srv, f"/api/clips/{what}", {"file": str(v)})[0] == 404
        b.clipper.made = {os.path.normcase(os.path.abspath(str(clip)))}
        assert call(srv, "/api/clips/show", {"file": str(clip)})[0] == 200 and shown == [str(clip)]
        assert call(srv, "/api/clips/copy", {"file": str(clip)})[0] == 200 and copied == [str(clip)]
        clip.unlink()
        assert call(srv, "/api/clips/copy", {"file": str(clip)})[0] == 404             # gone: nothing to copy
    finally:
        fake.stop()
        srv.stop()
        _fresh_hub().internet_up = _clip_server.internet_up


def test_clip_in_review_page():
    """The review player has the Clip bar; the page never offers the voice app's track and uses the server's
    numbers for the 10 MB limit; the module is in the exe."""
    from pcs_recorder import clips
    web = Path(pcs_server.WEB)
    js = (web / "clip.js").read_text(encoding="utf-8")
    html = (web / "index.html").read_text(encoding="utf-8")
    assert '<script src="clip.js"></script>' in html and 'href="clip.css"' in html
    assert "clipSetup(d, v)" in (web / "app.js").read_text(encoding="utf-8")
    assert "x.key !== 'discord'" in js and "/api/clips/make" in js and "'/api/clips/' + b.dataset.act" in js
    assert 'data-act="show"' in js and 'data-act="copy"' in js
    nums = dict(re.findall(r"(CLIP_TARGET|CLIP_MIN_KBPS|CLIP_AUDIO_KBPS) = (\d+)", js))
    assert int(nums["CLIP_TARGET"]) == clips.DISCORD_TARGET and int(nums["CLIP_MIN_KBPS"]) == clips.MIN_VIDEO_KBPS
    assert int(nums["CLIP_AUDIO_KBPS"]) == clips.audio_kbps(1, "discord")
    assert "@keyframes" not in (web / "clip.css").read_text(encoding="utf-8")       # no endless animation
    root = web.parent.parent
    assert "pcs_recorder.clips" in (root / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8")
    assert "import pcs_recorder.clips" in (root / "app" / "pcs_app.py").read_text(encoding="utf-8")


# ------------------------------------------------------------------ my data (Settings → Download my data)

class MyDataHub:
    """A hub with GET /api/me/export (GOOD_KEY and PLAYER_KEY): `answer` = (status, headers, body) to give, else the
    zip `data`. Every request is kept (method, path, Authorization)."""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.data, self.answer, self.calls = _zip_bytes("mine", 2 << 20), None, []
        hub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, headers, body):
                self.send_response(code)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                hub.calls.append((self.command, self.path, self.headers.get("Authorization", "")))
                if self.headers.get("Authorization", "") not in ("Bearer " + GOOD_KEY, "Bearer " + PLAYER_KEY):
                    return self._send(401, {"Content-Type": "application/json"}, b'{"error": "bad_key"}')
                if self.path == "/api/me":
                    return self._send(200, {"Content-Type": "application/json"}, b'{"name": "Moe", "role": "player"}')
                if self.path != "/api/me/export":
                    return self._send(404, {"Content-Type": "application/json"}, b'{"detail": "Not Found"}')
                if hub.answer:
                    return self._send(*hub.answer)
                return self._send(200, {"Content-Type": "application/zip", "Cache-Control": "no-store"}, hub.data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _my_data_wait(srv, s=10):
    end = time.time() + s
    while time.time() < end:
        st = call(srv, "/api/mydata")[1]
        if st["state"] != "running":
            return st
        time.sleep(0.05)
    raise AssertionError("my data download still running")


def test_my_data_download():
    """Settings → "Download my data": the app gets the hub's zip with the hub key (never given to the page) and saves
    it as Downloads\\pcs-my-data-<date>.zip (a second one beside it, never over it); the hub's 429 says when to try
    again without holding back the app's other hub calls; an old hub, a refused key and a broken download are said
    plainly; nothing without a hub address. The button is at the very bottom of Settings, only with a hub."""
    hub = _fresh_hub()
    hub.set_key(PLAYER_KEY)
    fake = MyDataHub()
    downloads = TMP / "my-downloads" / "Downloads"
    shutil.rmtree(downloads.parent, ignore_errors=True)
    real_dl = pcs_server.downloads_folder
    pcs_server.downloads_folder = lambda: downloads
    auto = _Auto(str(TMP / "mydatarecs"))
    b = pcs_server.Backend(auto)
    shown = []
    b.reveal_file = shown.append                                   # never Explorer on the test PC
    srv = pcs_server.Server(b)
    srv.start()
    try:
        auto.s.hub_url = ""
        code, r, _ = call(srv, "/api/mydata/download", {})
        assert code == 500 and "No team hub" in r["error"] and not fake.calls, r
        assert call(srv, "/api/mydata")[1] == {"state": "idle"}
        auto.s.hub_url = fake.url
        code, r, _ = call(srv, "/api/mydata/download", {})
        assert code == 200 and r["state"] in ("running", "done"), r
        st = _my_data_wait(srv)
        day = time.strftime("%Y-%m-%d")
        f = downloads / f"pcs-my-data-{day}.zip"
        assert st["state"] == "done" and st["file"] == f.name and st["shown"] == f"Downloads\\{f.name}", st
        assert st["got"] == len(fake.data) and f.read_bytes() == fake.data and not list(downloads.glob("*.partial"))
        assert fake.calls == [("GET", "/api/me/export", "Bearer " + PLAYER_KEY)]
        assert PLAYER_KEY not in json.dumps(st) and PLAYER_KEY not in json.dumps(call(srv, "/api/state")[1])
        assert "path" not in st                                    # the page gets the short name only
        assert call(srv, "/api/mydata/show", {})[0] == 200 and shown == [f]
        # again: beside the first one, never over it
        fake.data = _zip_bytes("second")
        call(srv, "/api/mydata/download", {})
        st = _my_data_wait(srv)
        assert st["state"] == "done" and st["file"] == f"pcs-my-data-{day} (2).zip", st
        assert f.read_bytes() != fake.data and (downloads / st["file"]).read_bytes() == fake.data
        # the hub's "one every 10 minutes": the wait is said, the app's other hub calls go on
        fake.answer = (429, {"Content-Type": "application/json", "Retry-After": "540"},
                       b'{"detail": "One download every 10 minutes.", "error": "too_many_exports"}')
        call(srv, "/api/mydata/download", {})
        st = _my_data_wait(srv)
        assert st["state"] == "failed" and st["why"] == "too_soon" and st["wait_min"] == 9, st
        assert hub.request(fake.url, "GET", "/api/me").status_code == 200       # not taken for the wrong-key limit
        for answer, why in (((404, {"Content-Type": "application/json"}, b'{"detail": "Not Found"}'), "old_hub"),
                            ((500, {"Content-Type": "application/json"}, b'{"error": "export_failed"}'), "hub_error"),
                            ((200, {"Content-Type": "application/zip"}, b"not a zip at all"), "broke")):
            fake.answer = answer
            call(srv, "/api/mydata/download", {})
            st = _my_data_wait(srv)
            assert st["state"] == "failed" and st["why"] == why, (why, st)
        assert sorted(p.name for p in downloads.iterdir()) == sorted([f.name, f"pcs-my-data-{day} (2).zip"])   # no leftovers
        fake.answer = None
        hub.set_key(BAD_KEY)
        call(srv, "/api/mydata/download", {})
        st = _my_data_wait(srv)
        assert st["state"] == "failed" and st["why"] == "refused", st
        # the page: the section at the very bottom of Settings (only Updates, 15 Dec 2026, comes after it), only with a
        # hub; every reason worded
        js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
        settings = js[js.index("function renderSettings()"):]
        settings = settings[:settings.index("const q = $('#f-bitrate_mbps')")]
        tail = settings[settings.index("${hubSet() ? myDataHTML() : ''}"):]
        assert "<section" not in tail.replace("<section class=\"card section\"><h2>${t('Updates')}</h2>", "", 1), tail
        assert settings.index("t('About')") < settings.index("myDataHTML()")
        for why in ("refused", "network", "wait", "too_soon", "old_hub", "hub_error", "broke", "disk"):
            assert why + ":" in js[js.index("function myDataLine"):js.index("function myDataHTML")], why
        assert "/api/mydata/download" in js and "Download my data" in js
    finally:
        pcs_server.downloads_folder = real_dl
        srv.stop()
        fake.stop()
        _fresh_hub()


def test_my_data_file_names():
    """A free name in the folder: the date name, then (2), (3)...; a .partial left by a broken download counts."""
    d = TMP / "freename"
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir()
    assert pcs_server.free_name(d, "pcs-my-data-2026-12-15.zip").name == "pcs-my-data-2026-12-15.zip"
    (d / "pcs-my-data-2026-12-15.zip").write_bytes(b"x")
    (d / "pcs-my-data-2026-12-15 (2).zip.partial").write_bytes(b"x")
    assert pcs_server.free_name(d, "pcs-my-data-2026-12-15.zip").name == "pcs-my-data-2026-12-15 (3).zip"
    assert isinstance(pcs_server.downloads_folder(), Path)

# ------------------------------------------------------------------ languages (app/web/i18n, pcs_i18n)

GAME_WORDS = ("knock", "third party", "ring", "care package", "harvester", "banner", "beacon", "Ranked", "Pubs", "Wildcard",
              "Scrims", "RP", "kill feed", "squad", "dropship", "stronghold", "Ultimate", "Tactical", "shield", "health")


def _i18n_tables():
    d = Path(pcs_server.WEB) / "i18n"
    return {f.stem: json.loads(f.read_text(encoding="utf-8")) for f in d.glob("*.json")}


def test_language_tables_match():
    """One table per language, English text as the key. Every key of every language is in en.json, French has them
    all (none falls back to English), every t('...') of the web UI is in en.json, a translation keeps the same {values},
    and the game words stay in English in the French text."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
    import i18n_keys
    tables = _i18n_tables()
    en, fr = tables["en"], tables["fr"]
    assert en["_language"] == "English" and fr["_language"] == "Français"
    keys = {k for k in en if not k.startswith("_")}
    assert len(keys) > 900, len(keys)
    for code, tr in tables.items():
        extra = [k for k in tr if not k.startswith("_") and k not in keys]
        assert not extra, (code, extra[:5])
    missing = sorted(k for k in keys if k not in fr)
    assert not missing, missing[:10]                       # documented fallback: none for French today
    used = i18n_keys.js_keys()
    assert not [k for k in used if k not in keys], [k for k in used if k not in keys][:10]
    for k in keys:
        assert sorted(re.findall(r"\{(\w+)\}", k)) == sorted(re.findall(r"\{(\w+)\}", fr[k])), (k, fr[k])
        for w in GAME_WORDS:
            if re.search(r"(?<![A-Za-z])" + re.escape(w), k, re.I):
                assert re.search(re.escape(w), fr[k], re.I), (w, k, fr[k])
    gloss = (Path(pcs_server.WEB) / "i18n" / "glossary.md").read_text(encoding="utf-8")
    for w in ("knock", "third party", "care package", "harvester", "EVO", "banner", "beacon", "RP", "Diamond", "Wildcard",
              "shield", "health", "purple"):
        assert w in gloss, w
    for c in ("white", "blue", "purple", "red", "gold"):     # armour colours are game words (coach, 20 Nov 2026)
        assert fr[c] == c, (c, fr[c])


def _web_leftovers(src):
    """Player-facing English in a web UI file that does not go through t(): text between tags, title / placeholder /
    aria-label / alt values, single-quoted sentences. Names and game words (glossary.md) may stay."""
    keep = {"YouTube", "EEC", "Discord", "TeamSpeak", "PCS Scanner", "Scanner", "PCS Esports", "Scan", "ner", "Coach", "IGL",
            "Fragger", "Anchor", "Support", "Sub", "Scrims", "Ranked", "Pubs", "Wildcard", "Scrim", "HEVC / H.264",
            "World's Edge", "Storm Point", "E-District", "Olympus", "Broken Moon", "Kings Canyon", "Mad Maggie",
            "Shield cell", "Shield battery", "Med kit", "Phoenix kit", "Waiting for Apex", "Mumble.exe", "Mb/s", "MB", "GB"}
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    src = re.sub(r"(?m)(^|\s)//.*$", r"\1", src)
    src = re.sub(r"""\b(?:t|tx)\(\s*(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")""", "t(''", src)
    src = re.sub(r'(<[^>]*\sdata-i18n="[^"]*"[^>]*>)[^<]*', r"\1", src)          # index.html: translated at load
    src = re.sub(r'\b(?:title|aria-label)="[^"]*"(?=[^>]*data-i18n-(?:title|aria)=)', "", src)
    src = re.sub(r'data-i18n(?:-title|-aria)?="[^"]*"', "", src)
    out = []
    for m in re.finditer(r">([^<>]+)<", src):
        seg = re.sub(r"\$\{[^{}]*\}", " ", m.group(1)).strip()
        if (re.fullmatch(r"[A-Za-z][A-Za-z ,.…:!’'/-]*", seg) and re.search(r"[A-Za-z]{2,}", seg) and seg not in keep
                and (seg[0].isupper() or " " in seg) and not re.search(r"\w\.\w", seg)):
            out.append(seg)
    for m in re.finditer(r'\b(title|placeholder|aria-label|alt)="([^"$]*)"', src):
        v = m.group(2)
        if re.search(r"[A-Za-z]{3,}", v) and v not in keep and not re.search(r"://|\\|^\w+\.\w+$", v):
            out.append(f'{m.group(1)}="{v}"')
    for m in re.finditer(r"'((?:[^'\\\n]|\\.)*)'", src):
        v = m.group(1)
        if v in keep or re.search(r"[<>=#{}$;]|\.\w+\(|^\W", v):
            continue
        if re.fullmatch(r"[A-Z][a-z’\\']+(?: [A-Za-z’\\',.:…!?/-]+)+[.…!?]?", v):
            out.append(v)
    return out


def test_no_hardcoded_english_in_web_ui():
    """What the player reads in the main pages goes through t() (or data-i18n in index.html); the check finds the
    English that was there before (several hundred lines) and nothing now."""
    web = Path(pcs_server.WEB)
    assert _web_leftovers('<b>Get set up</b> <button title="Hide this">x</button> toast(\'Saved the file.\')')
    for name in ("index.html", "app.js", "session.js", "review-extras.js", "minimap.js", "clip.js"):
        left = _web_leftovers((web / name).read_text(encoding="utf-8"))
        assert not left, (name, left[:10])
    html = (web / "index.html").read_text(encoding="utf-8")
    assert html.index("i18n.js") < html.index("app.js")      # t() exists before the pages are drawn


def test_python_text_in_the_players_language():
    """Python keeps writing English (app.log, Activity data); what reaches the player is matched to the table with its
    values: corner messages, tray, Activity lines and reasons shown in the page."""
    import pcs_i18n
    try:
        pcs_i18n.reset(); pcs_i18n.set_language("fr")
        tx = pcs_i18n.tx
        assert tx("Results sent") == "Résultats envoyés"
        assert tx("Scan of Apex Legends_2026.11.02-09.03.mp4 done, but not sent: Hub down") == \
            "Scan de Apex Legends_2026.11.02-09.03.mp4 terminé, mais non envoyé : Hub arrêté"      # value translated too
        assert tx("[Auto-record] Results not sent yet: Hub down. They are kept and sent automatically as soon as it works.") == \
            "[Enregistrement auto] Résultats pas encore envoyés : Hub arrêté. Ils sont gardés et envoyés automatiquement dès que ça marche."
        assert tx("2 games: World's Edge, Storm Point") == "2 parties : World's Edge, Storm Point"     # map names stay
        assert tx("not sent yet: no team hub") == "pas encore envoyé : pas de hub d'équipe"
        assert tx("Something the table doesn't know") == "Something the table doesn't know"
        assert pcs_i18n.t("Settings") == "Paramètres" and pcs_i18n.t("A key no table has") == "A key no table has"
        assert pcs_i18n.t("Update to {tag}", tag="v1.12.0") == "Mettre à jour vers v1.12.0"
        from pcs_recorder import runtime
        assert runtime.tx("Open PCS Scanner") == "Ouvrir PCS Scanner"          # tray menu and corner messages
        pcs_i18n.set_language("en")
        assert tx("Results sent") == "Results sent" and runtime.tx("Quit") == "Quit"
        # the app's own messages stay English (app.log, Activity data); only the page shows them translated
        pcs_i18n.set_language("fr")
        b = pcs_server.Backend()
        b.say("Auto-record is off.")
        assert b.messages[-1]["text"] == "Auto-record is off."
    finally:
        pcs_i18n.reset()


def test_language_setting():
    """Settings → Language: saved in the app's settings, the page's tables follow at once. A settings file from an
    older version (no language) loads and gets the Windows display language when the app has it, else English."""
    import pcs_i18n
    old = dict(core.SETTINGS)
    f = TMP / "old-settings.json"
    f.write_text(json.dumps({"player": "Xno", "role": "", "uploaded": [], "library": []}), encoding="utf-8")
    s = core.load_json(str(f), {})
    assert s["player"] == "Xno" and "language" not in s
    assert pcs_i18n.pick(s) in ("en", "fr") and pcs_i18n.pick(s) == pcs_i18n.windows_language()
    assert pcs_i18n.pick({"language": "fr"}) == "fr" and pcs_i18n.pick({"language": "xx"}) == pcs_i18n.windows_language()
    assert [l["code"] for l in pcs_i18n.languages()][:1] == ["en"] and {"en", "fr"} <= {l["code"] for l in pcs_i18n.languages()}
    b = pcs_server.Backend()
    srv = pcs_server.Server(b)
    srv.start()
    try:
        pcs_i18n.reset()
        st, r, _ = call(srv, "/api/settings", {"language": "fr"})
        assert st == 200 and core.SETTINGS["language"] == "fr" and r["language"] == "fr"
        assert json.loads(Path(core.SETTINGS_F).read_text(encoding="utf-8"))["language"] == "fr"
        st, d, _ = call(srv, "/api/i18n")
        assert st == 200 and d["lang"] == "fr" and d["tr"]["Settings"] == "Paramètres" and d["en"]["Settings"] == "Settings"
        assert {"code": "fr", "name": "Français"} in d["languages"]
        assert call(srv, "/api/i18n", token=False)[0] == 403
        st, r, _ = call(srv, "/api/settings", {"language": "xx"})
        assert st >= 400 and core.SETTINGS["language"] == "fr"
        call(srv, "/api/settings", {"language": "en"})
        assert call(srv, "/api/i18n")[1]["tr"] == {}
        js = (Path(pcs_server.WEB) / "app.js").read_text(encoding="utf-8")
        assert "id=\"lang-select\"" in js and "langChoiceHTML()" in js and "location.reload()" in js
    finally:
        srv.stop()
        core.SETTINGS.clear(); core.SETTINGS.update(old); core.save_settings()
        pcs_i18n.reset()


def test_language_switch_changes_the_page():
    """In a real page (headless Edge): English, then French after the setting changes; the pages draw without an
    error in both languages (a t() hidden by a local variable would throw here)."""
    import pcs_i18n
    old = dict(core.SETTINGS)
    b = pcs_server.Backend()
    srv = pcs_server.Server(b)
    srv.start()
    page = None
    try:
        call(srv, "/api/settings", {"language": "en"})
        page = _Page(srv.url)
        pages = ["#home", "#recordings", "#settings", "#youtube", "#team", "#home"]

        def visit():
            page.js("window.__errs = window.__errs || []; window.onerror = m => { __errs.push(String(m)); }; 1")
            seen = {}
            for h in pages:
                page.js(f"location.hash = '{h}'; 1")
                time.sleep(0.8)
                seen[h] = page.js("document.querySelector('#main').textContent")
            return seen
        en = visit()
        assert page.js("document.querySelector('#nav a[data-page=settings]').textContent") == "Settings"
        assert "Recordings" in en["#recordings"] and "Language" in en["#settings"], en["#settings"][:200]
        call(srv, "/api/settings", {"language": "fr"})
        page.send("Page.reload")
        end = time.time() + 15
        while time.time() < end and page.js("typeof I18N === 'object' && I18N.lang") != "fr":
            time.sleep(0.2)
        fr = visit()
        assert page.js("document.querySelector('#nav a[data-page=settings]').textContent") == "Paramètres"
        assert page.js("document.documentElement.lang") == "fr"
        assert "Enregistrements" in fr["#recordings"] and "Langue" in fr["#settings"] and "Paramètres" in fr["#settings"]
        assert fr["#settings"] != en["#settings"]
        assert page.js("window.__errs") == [], page.js("window.__errs")
    finally:
        if page:
            page.close()
        srv.stop()
        core.SETTINGS.clear(); core.SETTINGS.update(old); core.save_settings()
        pcs_i18n.reset()


def test_any_game_holds_server_work():
    """A fake Deadlock running holds a scan by hand, clips, the hub backup copy / teammates' tracks / transcripts
    (`_backup_busy`) and the map downloads; the state shows it; Watch together still only cares about Apex; the
    switch off lets them run; /api/games lists the games for Settings."""
    import subprocess
    from pcs_recorder import games
    real = games.DETECTOR
    procs = {9: "deadlock.exe"}
    games.DETECTOR = games.Detector(procs=lambda: dict(procs), registry=lambda: {}, foreground=lambda: None)
    b = pcs_server.Backend(_Auto(str(TMP / "gamerecs")))
    b._apex_running = lambda: False
    stopped = []
    from pcs_recorder import core as rcore
    real_stop = rcore.stop_tree
    rcore.stop_tree = lambda p, **k: stopped.append(p)
    try:
        assert b._busy_reason() == "Deadlock is running"
        assert b._clip_busy() == "Deadlock is running. Close Deadlock to make a clip"
        assert b._backup_busy() == "Deadlock is running"
        assert b.game_now() == "Deadlock" and b.state()["game"] == "Deadlock"
        b.auto.s.hub_url = "http://hub.invalid:8420"
        assert b.minimaps_tick() == 0
        b.auto.s.hub_url = ""

        class P:
            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired("scan", timeout)
        p = P()
        assert b._run_scan(p, every_s=0.01) is None and stopped == [p] and b._scan_held_by == "Deadlock"
        assert b._game_running() == "Deadlock"
        b._apex_running = lambda: True
        assert b._game_running() == "Apex" and b._busy_reason() == "Apex is running"
        b._apex_running = lambda: False
        b.auto.s.game_pause = False                          # the switch off: other games hold nothing
        assert b._busy_reason() is None and b._backup_busy() is None and b._clip_busy() is None
        b.auto.s.game_pause = True
        info = b.games_info()
        assert info["pause"] is True and any(g["exe"] == "deadlock.exe" and g["running"] for g in info["games"]), info
        procs.clear(); games.DETECTOR._snap_at = float("-inf")
        assert b._busy_reason() is None
    finally:
        games.DETECTOR = real
        rcore.stop_tree = real_stop


def test_games_settings_saved_through_api():
    """Settings → Games: the switches and lists go through /api/settings and reach the detector at once."""
    from pcs_recorder import settings as st, games
    b = pcs_server.Backend(_Auto(str(TMP / "gamerecs2")))
    st_save = st.save
    st.save = lambda s: None
    real = games.DETECTOR
    games.DETECTOR = games.Detector(procs=lambda: {}, registry=lambda: {}, foreground=lambda: None)
    try:
        b.save_settings({"game_pause": False, "game_fullscreen": True, "game_exes": ["mygame.exe"],
                         "game_ignore": ["peak.exe"]})
        s = b.auto.s
        assert s.game_pause is False and s.game_fullscreen is True and s.game_exes == ["mygame.exe"]
        d = games.DETECTOR
        assert d.pause is False and d.fullscreen is True and d.extra == ["mygame.exe"] and d.ignore == ["peak.exe"]
        assert b.state()["recorder"]["settings"]["game_exes"] == ["mygame.exe"]
    finally:
        st.save = st_save
        games.DETECTOR = real


def test_settings_page_has_games_section():
    """The Games section and its switch go through t() and are sent with Save changes."""
    js = (Path(__file__).resolve().parent.parent / "app" / "web" / "app.js").read_text(encoding="utf-8")
    for k in ("t('Games')", "f-game_pause", "f-game_fullscreen", "body.game_exes", "/api/games",
              "t('Paused while a game runs ({game})'"):
        assert k in js, k
    assert "gaming()" in js and "S.game" in js


def test_settings_hotkey_sound_volume():
    """Settings -> Hotkeys: one "Hotkey sound" choice Off / Quiet / Normal (coach, 6 Dec 2026), Quiet by default, saved
    as hk_sounds + hk_sound_volume (Off keeps the volume chosen before)."""
    from pcs_recorder import settings as st
    js = (Path(__file__).resolve().parent.parent / "app" / "web" / "app.js").read_text(encoding="utf-8")
    for k in ("id=\"f-hk_sound\"", "t('Hotkey sound')", "['off', t('Off')]", "['quiet', t('Quiet')]",
              "['normal', t('Normal')]", "body.hk_sounds = hks.value !== 'off'", "body.hk_sound_volume = hks.value"):
        assert k in js, k
    assert "f-hk_sounds" not in js and "Beep on hotkeys" not in js
    assert "hk_sounds" in pcs_server.REC_FIELDS and "hk_sound_volume" in pcs_server.REC_FIELDS
    assert st.Settings().hk_sound_volume == "quiet" and st.Settings().hk_sounds is True
    fr = _i18n_tables()["fr"]
    assert fr["Hotkey sound"] and fr["Quiet"] and fr["Normal"]



def test_player_buttons_on_picture():
    """Theatre and Full screen buttons on the player itself, bottom right (coach, 15 Dec 2026): icons with a tooltip and an
    aria-label through t(), keyboard reachable (real buttons), theatre remembered (pcs-theatre), full screen = the player
    box (the video's own full-screen button stays hidden so drawings show)."""
    web = Path(__file__).resolve().parent.parent / "app" / "web"
    js = (web / "app.js").read_text(encoding="utf-8")
    css = (web / "app.css").read_text(encoding="utf-8")
    for k in ('id="pctl"', '<button type="button" class="pbtn" id="pTheatre">', '<button type="button" class="pbtn" id="pFull">',
              "t('Theatre (T)')", "t('Normal view (T)')", "t('Full screen (F)')", "t('Exit full screen (F)')",
              "b.setAttribute('aria-label', label)", "b.title = label", "'aria-pressed'",
              "addEventListener('fullscreenchange', playerButtons)", "$('#pTheatre').onclick", "$('#pFull').onclick",
              "controlslist=\"nofullscreen\"", "localStorage.setItem('pcs-theatre'", "p.requestFullscreen()"):
        assert k in js, k
    assert "else if (k === 't' || k === 'T') theatre();" in js and "else if (k === 'f' || k === 'F') fullScreen();" in js
    for k in (".pctl{position:absolute;right:10px;bottom:", ".player:hover .pctl,.pctl:focus-within{opacity:1}",
              ".pbtn:focus-visible"):
        assert k in css, k
    fr = _i18n_tables()["fr"]
    for k in ("Theatre (T)", "Normal view (T)", "Full screen (F)", "Exit full screen (F)"):
        assert fr.get(k), k


def test_review_never_scrolls_the_page_by_itself():
    """While a recording plays (and is being scanned) the page stayed put only in full screen: the Events list followed
    the video with scrollIntoView, which also scrolled the whole window (coach, 15 Dec 2026). The list now scrolls
    inside its own box only, and nothing on the poll or time-update path calls scrollIntoView."""
    js = (Path(__file__).resolve().parent.parent / "app" / "web" / "app.js").read_text(encoding="utf-8")
    assert "scrollIntoView" not in js
    i = js.index("function onTime(force)")
    body = js[i:js.index("\n}\n", i)]
    assert "keepInBox(body, best)" in body and "scrollTo" not in body
    k = js.index("function keepInBox(box, el)")
    assert "box.scrollTop" in js[k:js.index("\n}\n", k)]
    i = js.index("async function poll()")
    body = js[i:js.index("\n}\n", i)]
    assert "renderReview" not in body and "scroll" not in body.lower()


def test_review_list_follow_pauses_and_highlight_lead():
    """The Events list follows the video inside its own box only, only when that box really scrolls, and not for
    10 s after the player scrolled it himself (coach, 16 Dec 2026: the page kept going down while a recording played).
    A highlight's click (Events row, gold star on the lane) seeks 30 s before it, not before the game's start; other
    events and marks keep their own time."""
    web = Path(__file__).resolve().parent.parent / "app" / "web"
    js = (web / "app.js").read_text(encoding="utf-8")
    fn = lambda name: js[js.index(name):js.index("\n}\n", js.index(name))]
    assert "scrollIntoView" not in js and "scrollIntoView" not in (web / "review-extras.js").read_text(encoding="utf-8")
    assert "box.scrollHeight <= box.clientHeight + 1) return" in fn("function keepInBox(box, el)")
    assert "if (!v.paused && listFollows()) keepInBox(body, best)" in fn("function onTime(force)")
    assert "const FOLLOW_PAUSE_MS = 10000;" in js
    follow = fn("function followList(box)")
    for ev in ("'wheel'", "'touchmove'", "'keydown'", "'pointerdown'"):
        assert ev in follow, ev
    assert "Date.now() - RV.listScrolledAt > FOLLOW_PAUSE_MS" in js
    assert "followList($('#rvBody'));" in fn("async function renderReview(id)")
    # highlights: 30 s lead, clamped to the game's start and 0; rows and stars carry it, the clicks use it
    assert "const HL_LEAD = 30;" in js
    lead = fn("function hlSeekT(h)")
    assert "gameStart(g)" in lead and "h.t0 - HL_LEAD" in lead and "Math.max(0," in lead
    assert 'class="ev hl" data-t="${h.t0}" data-seek="${hlSeekT(h)}"' in js
    assert 'class="mk hl" data-t="${h.t0}" data-seek="${hlSeekT(h)}"' in js
    assert js.count("data-seek=") == 2                               # highlights only
    assert "seek(+(el.dataset.seek ?? el.dataset.t))" in fn("function drawSide()")
    assert "t = ds.seek ?? ds.t; seek(" in js                        # the timeline's click
    assert "clipOpenRange(h.t0 - HL_BEFORE, h.t1 + HL_AFTER)" in js  # Clip it unchanged
    for lang in ("en", "fr"):
        assert _i18n_tables()[lang].get("Click: watch from {n} s before"), lang


def test_hub_backup_public_address():
    """19 Dec 2026: the backup route is an admin route, refused on the hub's public address with 403 admin_local_only
    whatever the key. That refusal says so ("works only on the hub's home or Tailscale address"), never "this key
    isn't the coach's", and the coach role stays. With the public hub address and the hub on this PC (its local
    address answers /api/ping), the copy uses the local address."""
    hubbackup, hub, fake, b, hb, srv, clock, target = _backup_setup()
    real_sd, real_public = hubbackup.system_drive, hubbackup.PUBLIC_HOSTS
    hubbackup.system_drive = lambda: "Q:"
    try:
        assert hb.role() == "coach"
        hb.set(str(target), 14)
        fake.fail, fake.fail_code = 403, "admin_local_only"
        res = hb.copy_once()
        assert not res["ok"] and res["error"] == hubbackup.LOCAL_ONLY, res
        assert "coach" not in res["error"] and hb._role is not None and hb.role(ask=False) == "coach"
        hb._record(res, "daily")
        assert hb.public() is not None                       # still the coach: the Settings block stays
        # a real "not the coach" refusal keeps its message
        fake.fail_code = "coach_only"
        res = hb.copy_once()
        assert res["error"] == "this key isn't the coach's", res
        # the public address with the same hub on this PC: proved by the hub id (public keyed /api/status = local
        # /api/ping asked without a key), port from the hub's status; then the local address is used.
        # Here "localhost" plays the public name and 127.0.0.1 the local listener (both the fake hub).
        assert "hub.godspot.cc" in real_public and hubbackup.NEED_HTTPS is True
        assert hb.source("http://hub.godspot.cc") == "http://hub.godspot.cc"      # never without https
        hubbackup.PUBLIC_HOSTS, hubbackup.NEED_HTTPS = ("localhost",), False
        port = int(fake.url.rsplit(":", 1)[1])
        public = f"http://localhost:{port}"
        fake.fail, fake.zips, fake.ping_ok, fake.status_port = 0, {"20261118": _zip_bytes("local")}, True, port
        assert hb.source(public) == fake.url
        assert hb.source(fake.url) == fake.url and hb.source("http://100.74.1.2:8420") == "http://100.74.1.2:8420"
        hb.hub_url = lambda: public
        fake.calls.clear()
        res = hb.copy_once()
        assert res["ok"] and (target / "pcs-hub-20261118.zip").read_bytes() == fake.zips["20261118"], res
        assert fake.calls[:2] == [("GET", "/api/status"), ("GET", "/api/ping")], fake.calls
        assert ("HEAD", "/api/backup/latest") in fake.calls
        # a local service that answers {"ok": true} (or another hub's id) but isn't this hub never gets the key
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        seen = []
        other = {"id": None}

        class Impostor(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen.append((self.command, self.path, self.headers.get("Authorization")))
                body = json.dumps({"ok": True, **({"hub_id": other["id"]} if other["id"] else {})}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            do_HEAD = do_POST = do_GET

        imp = ThreadingHTTPServer(("127.0.0.1", 0), Impostor)
        imp.daemon_threads = True
        threading.Thread(target=imp.serve_forever, daemon=True).start()
        try:
            fake.status_port = imp.server_address[1]
            for other["id"] in (None, "h-" + "cd" * 16):
                assert hb.source(public) == public
            fake.calls.clear()
            res = hb.copy_once()                       # the public address: here the fake hub's backup answers
            assert res["ok"] and ("HEAD", "/api/backup/latest") in fake.calls, res
            assert seen and all(p == "/api/ping" and a is None for _, p, a in seen), seen
        finally:
            imp.shutdown()
            imp.server_close()
        # nothing on the local port, or a hub whose status has no id (older hub): the address as set
        fake.status_port = 9
        assert hb.source(public) == public
        fake.status_port, fake.hub_id = port, ""
        assert hb.source(public) == public
        for lang in ("en", "fr"):
            assert _i18n_tables()[lang].get(hubbackup.LOCAL_ONLY), lang
    finally:
        hubbackup.system_drive, hubbackup.PUBLIC_HOSTS, hubbackup.NEED_HTTPS = real_sd, real_public, True
        _backup_done(srv, fake)


if __name__ == "__main__":
    try:
        code = run_all([(n, f) for n, f in list(globals().items()) if n.startswith("test_")])
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(code)
