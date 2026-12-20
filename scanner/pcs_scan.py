#!/usr/bin/env python3
"""PCS recording scanner: dropship spots, Evo harvesters, landing and ring timings from Apex recordings.

Usage:
  python pcs_scan.py "D:/Videos/Apex Legends_2026.10.02-22.04.mp4" [more files...]
  python pcs_scan.py --image screenshot.png        (one still frame)
Options:
  --out DIR     where the results go (default: a "pcs_scan" folder next to this script)
  --snaps       also save a JPEG of every drop screen and map frame used

Needs: Python 3.9+, ffmpeg + ffprobe on PATH, and:  pip install numpy pillow scipy
Only keyframes are decoded (about 1 per second), so a 2-hour 1440p block takes a few minutes.
Output: <out>/<recording name>.scan.json  (small file: send it to Claude for import)
"""
import sys, os, re, json, time, subprocess, argparse, datetime
import numpy as np
from PIL import Image
from scipy import ndimage
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pcs_hud as HUD
import pcs_ring, pcs_respawn, pcs_bars, pcs_mapicons, pcs_fights, pcs_usage, pcs_minimap, pcs_ranked, pcs_ammo, pcs_highlights, pcs_inventory
import pcs_bans, pcs_recap

VERSION = '1.16.2'
HERE = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))  # bundled data when frozen (PCS Scanner app)

def build_stamp(here=HERE):
    """Which build made a scan, for results files ('scannerBuild'; 'scanner' stays VERSION for the hub and old readers):
    a release build = VERSION; a test build from the workflow (build.json version 'dev-N') = VERSION + '+dev.N', so scans
    made between releases can be told apart; run from source (no build.json) = VERSION + '+source'."""
    try: b = json.load(open(os.path.join(here, 'build.json'), encoding='utf-8-sig'))
    except Exception: return VERSION + '+source'
    v = str(b.get('version') or '')
    if v.startswith('dev-'): return f"{VERSION}+dev.{v[4:]}"
    return VERSION if v == VERSION else f'{VERSION}+{v or "unknown"}'
MAPS = json.load(open(os.path.join(HERE, 'pcs_maps.json')))
W, H = 2560, 1440  # every frame is scaled to this
USE_HW = True
ICONS_EVERY = 2.0  # s between two care package / stronghold reads of the full map (about 0.1 s a read)
EMBLEM_EVERY = 3.0  # s between two reads of the playlist emblem (top right; about 3 ms a read)
RING_FLOOR = 1.5   # s: a new map open's ring read waits at least this long after the last one
RING_EVERY = 3.0   # s between two ring-circle reads of the full map (one read takes about 2 s; a 10 s map open gives 4)
LAYOUT = None   # None = detect per recording; False = 16:9; True = 4:3 stretched to 16:9 (forced with --layout)

# ---------- 4:3 stretched recordings ----------
# Apex in 4:3 stretched to 16:9 keeps every HUD element at its 16:9 left/right position but squashes it to 75 % height.
# Top elements (ring clock, kill feed, ranked badge) stay anchored to the top; the drop-screen map panel keeps its
# bottom edge; the full map is centred. These row maps rebuild the 16:9 layout so the normal readers work unchanged.
_Y = np.arange(H)
ROWS_TOP = np.clip(np.round(_Y * 0.75), 0, H - 1).astype(int)
ROWS_MAP = np.clip(np.round(204 + (_Y[:1340] - 40) * 0.75), 0, H - 1).astype(int)        # map 204..1149 -> 40..1300
ROWS_DROP = np.clip(np.round(337 + (_Y[88:1088] - 88) * 0.75), 0, H - 1).astype(int)     # panel 337..1087 -> 88..1088
ST_MAP_M0 = np.array([[100 / 1264, 0], [0, 100 / 1264], [-648 * 100 / 1264, -40 * 100 / 1264]])

# Each view fills only the boxes its readers look at (left black elsewhere; a new zero frame costs nothing until
# written): the whole remapped frame used to be built 3 to 4 times per keyframe. Boxes, by reader:
#   top:  ring clock rows 417..563 (spectating +85) x 0..400, debug overlay 40..110 x 0..300, ranked badge
#         120..190 x 2480..2545, kill feed 260..640 x 1820..2470  -> rows 0..640, whole width
#   map:  full map 0..1340 x 560..1960 (remapped), key-hint bar 1362..1430 (not remapped)
#   drop: map panel 88..1088 x 1520..2520 (remapped), legend 1125..1180 x 1740..2075 (moved right)
TOP_ROWS = 640
def view_top(img):
    b = np.zeros_like(img); b[:TOP_ROWS] = img[ROWS_TOP[:TOP_ROWS]]; return b
def view_map(img):
    b = np.zeros_like(img); b[:1340, 560:1960] = img[ROWS_MAP, 560:1960]; b[1340:] = img[1340:]; return b
def view_drop(img):
    b = np.zeros_like(img); b[88:1088, 1520:2520] = img[ROWS_DROP, 1520:2520]
    b[1125:1180, 1740:2075] = img[1140:1195, 1983:2318]    # legend ('Your / Enemy Drop Point') moves right
    return b

# Checked on the first real 4:3 stretched recording (15 Dec 2026: Apex at 1280 x 960 stretched, recorded at 2560 x 1440),
# against the game files' layout rules (pcs-next research note 13: the 4:3 HUD canvas is 1920 x 1440 design units):
#   - HUD elements pinned to the bottom edge (squad cards, own bars, abilities) keep x and sit at 75 % of their
#     distance from the bottom edge (ROWS_BOT); the heal panel and the end-of-game summary's cards are pinned to the
#     centre line (ROWS_MID), the summary's title band to the top. Measured on the real frames within 2 px.
#   - the legend select roster is scaled by the screen's height, not squashed: the same rows as 16:9, x distances from
#     the left edge x 4/3 (COLS_ROSTER). The old squashed guess never found it, so no game started at legend select.
#   - the minimap is at the top (the HUD rule), not 180 design units lower (the game's minimap position predictor).
ROWS_BOT = np.clip(np.round(H - (H - _Y) * 0.75), 0, H - 1).astype(int)
ROWS_MID = np.clip(np.round(H / 2 + (_Y - H / 2) * 0.75), 0, H - 1).astype(int)
COLS_ROSTER = np.clip(np.round(np.arange(700) * 4 / 3), 0, W - 1).astype(int)
#   low:    squad cards + own bars 860..1400 x 0..600, abilities 1180..1440 x 600..1440 (bottom); heal panel 900..1060 x
#           1560..2300 (centre)  -> rows 800..1440 from the bottom rule, then the heal panel's box from the centre rule
#   recap:  the summary screen's cards, rows 330..1000 (centre), and its title band 200..330 (top: it hangs under the tabs)
#   roster: legend select roster rows 0..600 x 0..700 (from source columns 0..933)
LOW_ROWS = 800
def view_low(img):
    b = np.zeros_like(img); b[LOW_ROWS:] = img[ROWS_BOT[LOW_ROWS:]]
    b[880:1080, 1500:2400] = img[ROWS_MID[880:1080], 1500:2400]
    return b
def view_recap(img):
    b = np.zeros_like(img); b[330:1000] = img[ROWS_MID[330:1000]]; b[200:330] = img[ROWS_TOP[200:330]]; return b
def view_roster(img):
    b = np.zeros_like(img); b[:600, :700] = img[:600][:, COLS_ROSTER]; return b

# ---------- image helpers ----------
def blobs(mask, amin, amax):
    """Connected blobs -> [(cx, cy, area)] with amin <= area <= amax (bincount based: fast with many specks)."""
    lab, n = ndimage.label(mask)
    if n == 0: return []
    ys, xs = np.nonzero(lab); l = lab[ys, xs]
    cnt = np.bincount(l, minlength=n + 1); sx = np.bincount(l, xs, n + 1); sy = np.bincount(l, ys, n + 1)
    k = np.nonzero((cnt >= amin) & (cnt <= amax))[0]
    return [(sx[i] / cnt[i], sy[i] / cnt[i], int(cnt[i])) for i in k]

def lime_mask(r, g, b, loose=False):  # respawn beacons
    if loose:   # stretched recordings come out paler: lime = clearly greener than red, far greener than blue
        return (g > 165) & (g - b > 55) & (r > 100) & (g - r >= 15)
    return (r > 150) & (r < 215) & (g > 205) & (b > 60) & (b < 130)

def chev_mask(r, g, b):  # Evo harvesters (yellow)
    return (r > 190) & (g > 190) & (b < 80) & (np.abs(r - g) < 35)

def fit(P, B, M, iters=25):
    for _ in range(iters):
        X = np.c_[P, np.ones(len(P))] @ M
        dd = np.linalg.norm(X[:, None] - B[None], axis=2); j = dd.argmin(1); dm = dd.min(1)
        k = dm < np.percentile(dm, 75) + 0.3
        if k.sum() < 3: break
        M = np.linalg.lstsq(np.c_[P[k], np.ones(k.sum())], B[j[k]], rcond=None)[0]
    X = np.c_[P, np.ones(len(P))] @ M
    dm = np.linalg.norm(X[:, None] - B[None], axis=2).min(1)
    return float(np.median(dm)), M, int((dm < 0.7).sum())

def sane(M, s=None):
    sx, sy = M[0, 0], M[1, 1]
    ok = sx > 0 and abs(sx - sy) < 0.03 * sx and abs(M[0, 1]) < 0.02 * sx and abs(M[1, 0]) < 0.02 * sx
    return ok and (s is None or abs(sx - s) < 0.1 * s)

def search(P, B, scales, grid=10, step=2.0):
    best = None
    for s0 in scales:
        c = B.mean(0) - s0 * P.mean(0)
        for dx in np.arange(-grid, grid + 0.1, step):
            for dy in np.arange(-grid, grid + 0.1, step):
                M = np.array([[s0, 0], [0, s0], [c[0] + dx, c[1] + dy]], float)
                res = fit(P, B, M)
                if not sane(res[1]): continue
                if best is None or res[0] < best[0]: best = res
                if best and best[0] < 0.08 and best[2] >= 0.6 * len(P): return best
    return best or (99.0, np.zeros((3, 2)), 0)

def pip(x, y, poly):
    ins = False; n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]; x2, y2 = poly[(i + 1) % n]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1 + 1e-12) + x1: ins = not ins
    return ins

def poi_at(mp, x, y):
    P = MAPS[mp]['pois']
    for p in P:
        if p.get('poly') and pip(x, y, p['poly']): return p['id'], True
    p = min(P, key=lambda q: (q['x'] - x) ** 2 + (q['y'] - y) ** 2)
    return p['id'], False

POI_NEAR = 12.0   # map %: on a map without POI outlines, a landing farther than this from every POI centre gets no name

def landing_poi(mp, x, y):
    """The POI named for a landing. Maps with POI outlines: as poi_at. Maps with centres only (BM, KC): the nearest
    centre only when it is within POI_NEAR, else None (the nearest far-away centre would be a wrong name)."""
    pid, inside = poi_at(mp, x, y)
    P = MAPS[mp]['pois']
    if inside or any(p.get('poly') for p in P): return pid
    p = next(q for q in P if q['id'] == pid)
    return pid if (p['x'] - x) ** 2 + (p['y'] - y) ** 2 <= POI_NEAR ** 2 else None

# ---------- frame readers ----------
MARK_AREA = (120, 560)      # px at 1440p: one drop marker (shield) on the drop screen's map, red or green, after closing
                            # (~400; a grid line across it or the green ring over it leaves 140-250)
MARK_MAX = 4                # touching markers read as one blob: up to this many, split by area
DROP_MARKS = None           # the markers of the last drop screen read_dropscreen accepted (else None)

def drop_marks(M, mp, red, grn, scale=1.0):
    """Drop markers on the drop screen's map: blobs the size of a marker (the map's small red dots are 16 px, the
    'nearby' rings are not filled), touching markers split by area. -> [{x, y, kind, area}] in map %."""
    out = []
    lo, hi = MARK_AREA[0] * scale * scale, MARK_AREA[1] * scale * scale
    for kind, L in (('enemy', red), ('ours', grn)):
        merged = []     # the map's grid lines cut a marker in two: pieces within 25 px are one marker
        for x, y, ar in sorted(L, key=lambda v: -v[2]):
            for m in merged:
                if abs(m[0] - x) < 25 and abs(m[1] - y) < 25:
                    m[0] = (m[0] * m[2] + x * ar) / (m[2] + ar); m[1] = (m[1] * m[2] + y * ar) / (m[2] + ar); m[2] += ar; break
            else: merged.append([x, y, ar])
        for x, y, ar in merged:
            n = 1 if ar <= hi else int(round(ar / ((lo + hi) / 2)))
            if ar < lo or n > MARK_MAX: continue
            X, Y = (np.array([x, y, 1]) @ M)
            if not (0 <= X <= 100 and 0 <= Y <= 100): continue
            out.append({'x': round(float(X), 2), 'y': round(float(Y), 2), 'kind': kind, 'area': int(ar), 'n': n,
                        'px': round(float(x)), 'py': round(float(y))})      # panel pixels (checking by eye)
    return out

def read_dropscreen(a, loose=False):
    """Scrim/custom pre-game screen: drop map panel on the right with red/green markers.
    a: the frame (uint8 or int16); the gates only compare values, the panel is made int16 here for its arithmetic.
    Also keeps the screen's whole markers in DROP_MARKS (Ranked's dropzone screen: rankedDrops)."""
    global DROP_MARKS
    DROP_MARKS = None
    q = a[88:1088:4, 1520:2520:4]            # cheap gate on a 1/16 sample: dark panel with red markers
    if ((q[..., 0] > 140) & (q[..., 1] < 50) & (q[..., 2] < 50)).sum() < 25: return None   # no brightness test: Storm Point is bright
    lg = a[1125:1180, 1740:1800]; lr = a[1125:1180, 2020:2075]
    if ((lg[..., 1] > 150) & (lg[..., 0] < 120)).sum() < 40 or ((lr[..., 0] > 140) & (lr[..., 1] < 60)).sum() < 40: return None
    p = a[88:1088, 1520:2520].astype(np.int16); r, g, b = p[..., 0], p[..., 1], p[..., 2]
    red = blobs(ndimage.binary_closing((r > 140) & (g < 50) & (b < 50), iterations=3), 60, 3000)
    if len(red) < 5: return None
    grn = blobs(ndimage.binary_closing((g > 150) & (r < 120) & (b < 120), iterations=3), 60, 3000)
    if len(red) + len(grn) < 8: return None
    lime = blobs(lime_mask(r, g, b, loose), 4 if loose else 5, 200)
    if len(lime) < 12: return None
    P = np.array([[x, y] for x, y, _ in lime]); best = None
    for mp, d in MAPS.items():
        B = np.array(d['beacons'])
        res = search(P, B, [0.1], grid=4, step=2)
        if best is None or res[0] < best[1][0]: best = (mp, res)
    mp, (err, M, inl) = best
    if err > 0.15 or inl < 0.7 * len(P) or not sane(M, 0.1): return None
    spots = []
    for kind, L in (('enemy', red), ('ours', grn)):
        merged = []  # one marker can split into 2 blobs (skull cut-out): merge within 25 px
        for x, y, a in sorted(L, key=lambda v: -v[2]):
            for m in merged:
                if abs(m[0] - x) < 25 and abs(m[1] - y) < 25:
                    m[0] = (m[0] * m[2] + x * a) / (m[2] + a); m[1] = (m[1] * m[2] + y * a) / (m[2] + a); m[2] += a; break
            else: merged.append([x, y, a])
        for x, y, _ in merged:
            X, Y = (np.array([x, y, 1]) @ M)
            pid, inside = poi_at(mp, X, Y)
            spots.append({'poi': pid, 'inside': inside, 'x': round(float(X), 2), 'y': round(float(Y), 2), 'kind': kind})
    DROP_MARKS = drop_marks(M, mp, red, grn)
    return {'map': mp, 'err': round(err, 3), 'spots': spots}

class MapReader:
    """Full map (M key) during a game: register on respawn beacons, read harvesters."""
    SCALES = [100 / 1353] + list(np.geomspace(100 / 1500, 100 / 4500, 7))
    def __init__(self): self.cache = None; self.cool = 0
    @staticmethod
    def is_map(a):
        """Cheap gate (<1 ms): full map = dark key-hint bar along the bottom + white 'M' keycap bottom-left
        (or, on controller, a 'Close Map' button glyph and text in the same corner)."""
        bar = a[1362:1430:2, ::4]
        if (HUD.minmax(bar)[1] < 40).mean() <= 0.8: return False
        if (HUD.minmax(a[1375:1420, 80:120])[0] > 200).mean() > 0.3: return True
        wf = (HUD.minmax(a[1375:1420, 40:320])[0] > 170).mean()
        return 0.04 < wf < 0.5
    # is_map's key-hint test also passes on other screens with a key hint at the bottom left: the inventory and menus
    # ("ESC Back"), the death screen ("LSHIFT Show Player Banner") and spectating ("Next Teammate"): 1.16.2's mapOpens
    # held 40-50 % such screens. The full map itself (unzoomed, zoomed, any map) is drawn in a fixed square: the map
    # picture's straight left and right edges at x 603 / 1957 at 1440p (the fast path's M0; 4:3 stretched: 648 / 1912,
    # ST_MAP_M0, rows already remapped by view_map), with the game world beside it. Positive evidence, whatever the key
    # glyphs (controller players' "Close Map" was never seen).
    EDGES = (603, 1957)
    EDGES_43 = (648, 1912)
    EDGE_MIN = 0.25         # share of rows where the edge shows, on both sides (dev: maps >= 0.51, other screens <= 0.12)
    @staticmethod
    def edge_share(a, x):
        """Share of rows (40..1340, every 4th) with a straight vertical edge at column x: the colour jumps across x
        (summed over R, G, B, > 24) and more than twice as much as just beside it on either side."""
        g = a[40:1340:4, x - 7:x + 7].astype(np.int16)          # columns x-7 .. x+6
        d = np.abs(g[:, 9] - g[:, 4]).sum(1)                      # x+2 vs x-3: across the edge
        s = np.maximum(np.abs(g[:, 4] - g[:, 0]).sum(1), np.abs(g[:, 13] - g[:, 9]).sum(1))   # beside it
        return float(((d > 24) & (d > 2 * s)).mean())
    @classmethod
    def is_big_map(cls, a, stretched=False, gate=None, read=None):
        """The full map is really on screen (games[].mapOpens): is_map's cheap gate AND positive map evidence: the
        frame was read as a map (read: MapReader.read's result, when the caller has it), or the map square's two
        straight edges show. Inventory, menus, death and spectate screens pass the gate but have no such edges."""
        if not (cls.is_map(a) if gate is None else gate): return False
        if read: return True
        return all(cls.edge_share(a, x) >= cls.EDGE_MIN for x in (cls.EDGES_43 if stretched else cls.EDGES))
    def read(self, a, stretched=False, gate=None):
        """a: the frame (uint8 or int16); the map area is made int16 here for its arithmetic. gate = is_map(a) when
        the caller has it already."""
        if not (self.is_map(a) if gate is None else gate): return None
        X0 = 560; c = a[0:1340, X0:1960].astype(np.int16)          # map area only (all image work on this crop)
        r, g, b = c[..., 0], c[..., 1], c[..., 2]
        sh = lambda L: [(x + X0, y, s_) for x, y, s_ in L]
        lime = sh(blobs(lime_mask(r, g, b, stretched), 4 if stretched else 5, 300))
        if not (10 <= len(lime) <= 80): return None
        P = np.array([[x, y] for x, y, _ in lime]); res = None
        if self.cache:
            mp, M0 = self.cache
            res = fit(P, np.array(MAPS[mp]['beacons']), M0)
            if not (res[0] < 0.12 and res[2] >= 0.6 * len(P) and sane(res[1])): res = None
            else: res = (mp,) + res
        if res is None:   # fast path: unzoomed full map always sits at the same place on screen
            M0 = ST_MAP_M0 if stretched else np.array([[0.0739, 0], [0, 0.0739], [-44.64, 0.27]])
            for mp, d in MAPS.items():
                rr = fit(P, np.array(d['beacons']), M0)
                if rr[0] < 0.12 and rr[2] >= 0.6 * len(P) and sane(rr[1]): res = (mp,) + rr; break
        if res is None: return None   # zoomed / half-open map: skipped (the unzoomed map gives the same data)
        mp, err, M, inl = res; self.cache = (mp, M)
        ch = sh(blobs(ndimage.binary_dilation(chev_mask(r, g, b), iterations=2), 45, 150))
        hv = [[round(float(v), 2) for v in (np.array([x, y, 1]) @ M)] for x, y, _ in ch]
        hv = [h for h in hv if 0 <= h[0] <= 100 and 0 <= h[1] <= 100]
        me = sorted(sh(blobs((r < 140) & (g > 190) & (b > 190), 40, 400)), key=lambda v: -v[2])[:1]   # cyan = own arrow (calibration of world -> map)
        # drop markers shown on the full map while in the dropship (ranked: only nearby squads, scrims: all)
        dm = []
        for kind, mk in (('enemy', (r > 140) & (g < 50) & (b < 50)), ('ours', (g > 115) & (r < 110) & (b < 80) & (g - r > 60))):
            for x, y, a_ in sh(blobs(ndimage.binary_closing(mk, iterations=3), 300, 4000)):
                X, Y = (np.array([x, y, 1]) @ M)
                if 0 <= X <= 100 and 0 <= Y <= 100: dm.append({'kind': kind, 'x': round(float(X), 2), 'y': round(float(Y), 2), 'poi': poi_at(mp, X, Y)[0]})
        me = [[round(float(v), 2) for v in (np.array([x, y, 1]) @ M)] + [a_] for x, y, a_ in me]
        return {'map': mp, 'err': round(err, 3), 'scale': round(float(M[0, 0]), 4), 'harv': hv, 'me': me, 'dropMarks': dm}

DROP_NEAR = 1.5            # map %: one marker read on two keyframes lands within this (markers are ~3 % wide)
DROP_READS = 2             # keyframes a marker must be read on to count

def ranked_drops(mp, frames):
    """Ranked's dropzone screen (17 Nov 2026 update): every squad's drop point. The screen first shows the squads
    near ours, then for its last ~3 s every squad's marker (red; ours green). frames = [(t, marks)] of the screen's
    keyframes; a marker counts when read on DROP_READS keyframes at the same place (one read alone could be anything
    red of that size). -> [{x, y, poi, poiName, ours, reads, squads?}] in map %, ours first, then top to bottom;
    None when the screen was not read (zoomed in, other screen)."""
    if not frames: return None
    cl = []
    for t, marks in frames:
        for m in marks:
            for c in cl:
                if c['kind'] == m['kind'] and abs(c['x'] - m['x']) < DROP_NEAR and abs(c['y'] - m['y']) < DROP_NEAR:
                    c['xs'].append(m['x']); c['ys'].append(m['y']); c['ns'].append(m['n']); c['ts'].add(t); break
            else: cl.append({'kind': m['kind'], 'x': m['x'], 'y': m['y'], 'xs': [m['x']], 'ys': [m['y']], 'ns': [m['n']], 'ts': {t}})
    names = {p['id']: p['name'] for p in MAPS[mp]['pois']}
    out = []
    for c in cl:
        if len(c['ts']) < DROP_READS: continue
        x, y = round(sum(c['xs']) / len(c['xs']), 2), round(sum(c['ys']) / len(c['ys']), 2)
        pid = landing_poi(mp, x, y)
        d = {'x': x, 'y': y, 'poi': pid, 'poiName': names.get(pid), 'ours': c['kind'] == 'ours', 'reads': len(c['ts'])}
        n = max(set(c['ns']), key=c['ns'].count)
        if n > 1: d['squads'] = n         # touching markers read as one
        out.append(d)
    out.sort(key=lambda d: (not d['ours'], d['y'], d['x']))
    return out

# ---------- games ----------
def new_game(t, mp):
    return {'tStart': t, 'tEnd': t, 'map': mp, 'drop': None, 'harvRaw': [], 'mapFrames': 0, 'calib': []}

def assemble(events):
    games = []; g = None; events = HUD.select_runs(events); banner = []; rdrop = []
    def ranked_drop(g, t):
        """Ranked's drop-point screen seen just before the game (kept as data: it never starts a game or proves a scrim)."""
        R = [x for x in rdrop if 0 <= t - x[0] < 180]; rdrop.clear()
        if not R: return
        best = max(R, key=lambda x: len(x[1]['spots']))[1]
        g['rankedDrop'] = dict({k: v for k, v in best.items() if k != 'marks'}, tFirst=R[0][0], tLast=R[-1][0], frames=len(R))
        g['rankedDrops'] = ranked_drops(best['map'], [(t, d['marks']) for t, d in R if d.get('marks') is not None and d['map'] == best['map']])
    def titled(g, t):
        """Give the game the mode and map words of the loading banner seen just before its legend select
        (the word read most often; a word the scanner doesn't know yet is kept as its shape)."""
        B = [b for b in banner if 0 <= t - b[0] < 180]; banner.clear()
        if not B: return
        out = {'t': B[0][0], 'frames': len(B)}
        for key in ('mode', 'map'):
            names = [b[1][key] for b in B if b[1].get(key)]
            out[key] = max(set(names), key=names.count) if names else None
            if not names: out[key + 'Sig'] = B[len(B) // 2][1][key + 'Sig']
        rk = sum(1 for b in B if b[1].get('mode') == 'ranked')
        if rk: out['rankedFrames'] = rk          # any RANKED read: a ranked sign next to a drop screen (mode_seen)
        g['banner'] = out
        if out['map'] in MAPS: g['map'] = out['map']
    for ev in events:
        t, kind, d = ev['t'], ev['kind'], ev['data']
        if kind == 'banner': banner.append((t, d)); continue
        if kind == 'rankedDrop': rdrop.append((t, d)); continue
        if kind == 'select':    # legend select screen: a new game starts here
            if g and g.get('select') and t - g['select']['tLast'] <= 5: HUD.merge_select(g['select'], d, t); g['tEnd'] = max(g['tEnd'], t); continue
            if g and g['drop'] and g['mapFrames'] == 0 and not g.get('select') and t - g['drop']['tLast'] < 180:
                g['select'] = HUD.new_select(d, t); g['tEnd'] = t; continue      # same game: its drop screen came first
            g = new_game(t, None); g['select'] = HUD.new_select(d, t); titled(g, t); ranked_drop(g, t); games.append(g); continue
        if kind == 'drop':
            if g and g.get('select') and not g['drop'] and g['mapFrames'] == 0 and t - g['select']['tLast'] < 180:
                g['map'] = d['map']; g['tStart'] = g['tEnd'] = t; g['drop'] = dict(d, tFirst=t, tLast=t); continue   # same game: legend select came first
            if g and g['drop'] and t - g['tEnd'] < 60 and g['map'] == d['map']:
                g['tEnd'] = t; g['drop']['tLast'] = t   # same drop screen, later keyframe: add markers missed before
                have = {x['poi'] for x in g['drop']['spots']}
                g['drop']['spots'] += [x for x in d['spots'] if x['poi'] not in have]
                g['drop']['frames'] = g['drop'].get('frames', 1) + 1
                continue
            g = new_game(t, d['map']); g['drop'] = dict(d, tFirst=t, tLast=t); games.append(g); continue
        # map frame
        if g is not None and g['map'] is None: g['map'] = d['map']      # game opened by its legend select: first map seen
        elif g is not None and g.get('banner') and g['mapFrames'] == 0 and g['map'] != d['map']: g['map'] = d['map']   # the full map outranks the banner word
        if g is None or g['map'] != d['map'] or (t - g['tEnd'] > 25 * 60 and not g['drop']):
            g = new_game(t, d['map']); ranked_drop(g, t); games.append(g)
        elif d['harv'] and len(g['harvRaw']) >= 5 and not any(e['kind'] == 'drop' for e in events):  # ranked only
            known = np.array([h[:2] for h in g['harvRaw']])
            near = [np.min(np.linalg.norm(known - np.array(h), axis=1)) < 1.0 for h in d['harv']]
            if len(d['harv']) >= 4 and sum(near) < 0.3 * len(near):
                g = new_game(t, d['map']); games.append(g)
        g['tEnd'] = t; g['mapFrames'] += 1
        g['harvRaw'] += [[h[0], h[1], t] for h in d['harv']]
        g.setdefault('calib', []).append({'t': t, 'me': d.get('me', [])})
        if d.get('dropMarks') and len(d['dropMarks']) > len(g.get('dropMap') or []): g['dropMap'] = d['dropMarks']
    out = []
    for g in games:
        if g.get('select') and not g['drop']: g['tStart'] = g['select']['tLast']     # the game starts when the screen closes
        if g['map'] is None: g['map'] = '?'
        cl = []
        for x, y, t in g['harvRaw']:
            for c in cl:
                if abs(c['x'] - x) < 0.8 and abs(c['y'] - y) < 0.8:
                    c['n'] += 1; c['sx'] += x; c['sy'] += y; break
            else: cl.append({'x': x, 'y': y, 'sx': x, 'sy': y, 'n': 1, 't': t})
        hv = [{'x': round(c['sx'] / c['n'], 2), 'y': round(c['sy'] / c['n'], 2), 'frames': c['n'], 'firstSeen': c['t'],
               'poi': poi_at(g['map'], c['sx'] / c['n'], c['sy'] / c['n'])[0]} for c in cl]
        # reliable = seen in >= 25 % of map opens (min 2) and not a ghost within 2 % of a stronger detection
        top = max([h['frames'] for h in hv] or [0]); keep = []
        for h in sorted(hv, key=lambda h: -h['frames']):
            ok = h['frames'] >= max(2, 0.25 * top) and all(abs(h['x'] - k['x']) > 2 or abs(h['y'] - k['y']) > 2 for k in keep)
            h['reliable'] = ok
            if ok: keep.append(h)
        hv.sort(key=lambda h: (h['y'], h['x']))
        out.append({'map': g['map'], 'tStart': g['tStart'], 'tEnd': g['tEnd'], 'mapFrames': g['mapFrames'],
                    'drop': g['drop'], 'dropMap': g.get('dropMap'), 'harvesters': hv, 'calib': g['calib']})
        if g.get('select'): out[-1]['select'] = {k: v for k, v in g['select'].items() if not k.startswith('_')}
        if g.get('banner'): out[-1]['banner'] = g['banner']
        if g.get('rankedDrop'): out[-1]['rankedDrop'] = g['rankedDrop']
        if g.get('rankedDrops') is not None: out[-1]['rankedDrops'] = g['rankedDrops']
    # a game opened by its legend select where nobody opened the full map: same map as the nearest game of the
    # session (less than 45 min away), marked as a guess
    known = [g for g in out if g['map'] != '?']
    for g in out:
        if g['map'] == '?' and known:
            n = min(known, key=lambda k: abs(k['tStart'] - g['tStart']))
            if abs(n['tStart'] - g['tStart']) < 45 * 60: g['map'] = n['map']; g['mapGuessed'] = True
    return out

# ---------- input ----------
def rec_start(path):
    n = os.path.basename(path)
    m = re.search(r'(\d{4})[._-](\d{2})[._-](\d{2})[ _-](\d{2})[._-](\d{2})(?:[._-](\d{2}))?', n)
    if not m: return None
    y, mo, d, h, mi, s = m.groups()
    return f'{y}-{mo}-{d}T{h}:{mi}:{s or "00"}'

def probe(path):
    try:
        o = subprocess.check_output(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=width,height',
                                     '-of', 'csv=p=0', path]).decode().strip().split(',')
        return int(o[0]), int(o[1])
    except Exception: return 0, 0

# ---------- screen shapes (odd-resolution audit, 17 Dec 2026) ----------
# Every frame is scaled to 2560 x 1440 and the readers know two layouts: 16:9, and 4:3 stretched to 16:9 (a 4:3 video
# scaled to 16:9 is exactly that). Apex keeps its HUD at the screen's own shape, so a 16:10, 21:9, 32:9 or 5:4 recording
# scaled to 16:9 puts every HUD element off its box: nothing read, or a few stray reads, and the recording could even
# pass for one with no game (deleted early). But a 16:9 / 4:3 game stretched by OBS over a 21:9 or 16:10 canvas (exclusive
# fullscreen on an ultrawide) reads fine once scaled, so the file's shape alone never refuses a scan: an odd shape is
# scanned as before, and only when that scan found no game and (nearly) no layout vote does it say why (`perf.layout`
# 'unsupported', top level `layoutUnsupported`). The app writes the game picture's own size (`video.source` in
# events.json): a 16:9 / 4:3 source is readable whatever the canvas. A readable picture inside black bars (Apex's own
# aspect setting, e.g. 16:9 on a 16:10 screen) is cut out of the bars first (`perf.crop`) and read as usual.
SHAPE_TOL = 0.03                                    # |w / h - shape| allowed
READABLE = (('16:9', 16 / 9), ('4:3', 4 / 3))
NAMED = (('16:10', 16 / 10), ('21:9', 2.37), ('32:9', 32 / 9), ('5:4', 5 / 4), ('3:2', 3 / 2))   # names for the message only
BAR_LEVEL = 40          # a column / row whose brightest grey over the sampled frames stays below this is black bar
BAR_FRAMES = 8          # frames sampled across the recording to find the bars

def shape_of(w, h):
    """'16:9', '4:3' (the readable shapes), else a name for the message: '16:10', '21:9' (2560 x 1080 to 3840 x 1600),
    '32:9', '5:4', '3:2', 'portrait' or '<w>x<h>'."""
    if w <= 0 or h <= 0: return ''
    r = w / h
    for name, v in READABLE:
        if abs(r - v) <= SHAPE_TOL: return name
    if r < 1: return 'portrait'
    for name, v in NAMED:
        if abs(r - v) <= (0.04 if name == '21:9' else SHAPE_TOL): return name
    return f'{w}x{h}'

def find_picture(frames, w, h):
    """A readable picture inside black bars, from grey frames (h x w) sampled across the recording: [x, y, cw, ch]
    (even numbers, for ffmpeg's crop), or None (no bars, bars not even on both sides, or the picture inside is not
    16:9 / 4:3 either). A column or row is bar only when it stays black on every sampled frame."""
    if not frames: return None
    mx = np.max(np.stack(frames), axis=0)
    cols, rows = np.nonzero(mx.max(0) >= BAR_LEVEL)[0], np.nonzero(mx.max(1) >= BAR_LEVEL)[0]
    if not len(cols) or not len(rows): return None
    x0, x1, y0, y1 = int(cols[0]), int(cols[-1]) + 1, int(rows[0]), int(rows[-1]) + 1
    if x0 + (w - x1) + y0 + (h - y1) < 8: return None                     # no bars
    if abs(x0 - (w - x1)) > max(4, 0.01 * w) or abs(y0 - (h - y1)) > max(4, 0.01 * h): return None   # not centred
    x0, y0 = x0 // 2 * 2, y0 // 2 * 2
    cw, ch = (x1 - x0) // 2 * 2, (y1 - y0) // 2 * 2
    if cw < 320 or ch < 180 or shape_of(cw, ch) not in ('16:9', '4:3'): return None
    return [x0, y0, cw, ch]

def sample_grey(path, w, h, n=BAR_FRAMES):
    """n grey frames at the recording's own size, spread over its length (one seek each, CPU decoding)."""
    total = duration(path); out = []
    for k in range(n):
        t = total * (k + 0.5) / n if total > 0 else 0.0
        try:
            raw = subprocess.run(['ffmpeg', '-v', 'error', '-ss', f'{t:.2f}', '-i', path, '-frames:v', '1', '-f', 'rawvideo',
                                  '-pix_fmt', 'gray', '-'], stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                                 creationflags=0x08000000 if os.name == 'nt' else 0).stdout
        except Exception: continue
        if len(raw) == w * h: out.append(np.frombuffer(raw, np.uint8).reshape(h, w))
    return out

UNSUPPORTED_VOTES = 10   # an odd shape whose scan found no game and fewer layout votes than this: not read

def source_size(path):
    """The game picture's own size in OBS before it was stretched over the canvas: events.json `video.source` [w, h]
    next to the recording (app 17 Dec 2026 and later), else None."""
    try:
        with open(os.path.splitext(path)[0] + '.events.json', encoding='utf-8') as fh:
            w, h = (json.load(fh).get('video') or {}).get('source') or (0, 0)
        return (int(w), int(h)) if int(w) > 0 and int(h) > 0 else None
    except Exception: return None

def layout_check(path, sample=None, source=None):
    """Can the readers read this recording's shape? -> {'size': [w, h], 'shape', 'crop': [x, y, cw, ch] or None,
    'source': the game picture's size from events.json or None, 'unsupported': the reason it may not be readable, or
    None}. The scan always runs (a 16:9 / 4:3 game stretched by OBS over a 21:9 or 16:10 canvas reads fine once scaled
    to 2560 x 1440); 'unsupported' is only a suspicion that `unsupported_verdict` confirms after the scan. A size that
    can't be read (ffprobe failed) passes as before."""
    w, h = probe(path); shape = shape_of(w, h)
    src = source if source is not None else source_size(path)
    res = {'size': [w, h], 'shape': shape, 'crop': None, 'source': list(src) if src else None, 'unsupported': None}
    if not shape or shape in ('16:9', '4:3'): return res
    if src and shape_of(*src) in ('16:9', '4:3'): return res      # a readable game stretched over the canvas
    crop = find_picture((sample or sample_grey)(path, w, h), w, h)
    if crop:
        res['crop'] = crop
        return res
    res['unsupported'] = f'recorded at {w}x{h} ({shape}): the scanner reads 16:9 and 4:3 stretched only'
    return res

def crop_filter(crop):
    """ffmpeg's crop for the picture inside black bars ('' without bars), first in the chain before the scale."""
    return f'crop={crop[2]}:{crop[3]}:{crop[0]}:{crop[1]},' if crop else ''

SOFT_H = 1200      # recordings this high or lower (1080p, 900p, 768p) are scaled up x1.2 or more: softer text

def soft_text(path, height=None):
    """The recording is scaled up to 1440 high by 1.2 or more (1080p and smaller): HUD.SOFT. height: the picture's own
    height when it is not the file's (a picture cut out of black bars)."""
    h = height if height is not None else probe(path)[1]
    return 0 < h <= SOFT_H

DECODER = None   # ffmpeg input options chosen by pick_decoder()
NATIVE = {'av1': 'av1', 'hevc': 'hevc', 'h264': 'h264'}

def _codec(path):
    try:
        return subprocess.check_output(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=codec_name',
                                        '-of', 'csv=p=0', path]).decode().strip()
    except Exception: return ''

def _bench(path, opts, start, secs=30):
    """Decode `secs` of video keyframes-only to RGB; returns (keyframes, seconds) or None if it fails."""
    cmd = ['ffmpeg', '-hide_banner', '-nostats', '-v', 'error'] + opts + ['-skip_frame', 'nokey', '-ss', f'{start:.1f}', '-t', str(secs),
           '-i', path, '-fps_mode', 'passthrough', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-']
    try:
        t = time.time(); r = subprocess.run(cmd, capture_output=True, timeout=90); dt = time.time() - t
        w, h = probe(path); n = len(r.stdout) // max(1, w * h * 3)
        if r.returncode != 0 or n == 0: return None
        return n, dt
    except Exception: return None

def pick_decoder(path):
    """Pick the fastest decoder for this video format: CPU, DirectX 11 (AMD / NVIDIA / Intel) or CUDA (NVIDIA).
    For AV1, '-hwaccel' alone is ignored (ffmpeg picks the CPU decoder libdav1d), so the GPU needs '-c:v av1'.
    The choice is remembered in decoder.json next to this script, so the tests run only once per video format."""
    global DECODER
    if DECODER is not None: return DECODER
    codec = _codec(path); w, h = probe(path); key = f'{codec}-{w}x{h}-{"gpu" if USE_HW else "cpu"}'
    cache_f = os.path.join(os.environ.get('PCS_DATA_DIR', HERE), 'decoder.json')
    try: cache = json.load(open(cache_f))
    except Exception: cache = {}
    if key in cache:
        name, opts = cache[key]; print(f'  decoder: {name} (remembered for {codec} {w}x{h}; delete decoder.json to re-test)', flush=True)
        DECODER = (name, opts); HUD.DEC = opts; return DECODER
    start = max(0.0, min(600.0, duration(path) / 3))
    nat = NATIVE.get(codec, '')
    cands = [('CPU', [])]
    if USE_HW: cands += [('GPU d3d11va', ['-hwaccel', 'd3d11va'] + (['-c:v', nat] if nat else [])),
                         ('GPU cuda', ['-hwaccel', 'cuda'] + (['-c:v', nat] if nat else []))]
    res = []
    for name, o in cands:
        b = _bench(path, o, start, secs=20)
        if b: res.append((b[1] / b[0], name, o, b[0])); print(f'  decoder test {name:12s}: {1000 * b[1] / b[0]:.0f} ms per keyframe', flush=True)
        else: print(f'  decoder test {name:12s}: not available', flush=True)
    cpu = next((r for r in res if r[1] == 'CPU'), None)
    ok = [r for r in res if cpu is None or r[3] <= cpu[3] * 1.2]   # must really skip to keyframes like the CPU path
    best = min(ok or res, key=lambda r: r[0]) if (ok or res) else (0, 'CPU', [], 0)
    print(f'  -> using {best[1]}', flush=True)
    DECODER = (best[1], best[2]); HUD.DEC = best[2]
    try: cache[key] = [best[1], best[2]]; json.dump(cache, open(cache_f, 'w'), indent=1)
    except Exception: pass
    return DECODER

# How the decoded frames get from ffmpeg to the scanner. Each 1440p keyframe is 11 MB. Until 1.10.11 the pipe was read
# through a 100 MB Python buffer (bufsize=10**8, then .read(n)): 134 ms and 0.18 CPU-s per keyframe, 3/4 of it kernel
# time. Read straight into one buffer per frame (no Python buffer in between): 25 to 30 ms and 0.08 CPU-s, the same
# bytes. Measured 18 Nov 2026, also against a socket on 127.0.0.1 (29 ms, ~12 % more CPU than this pipe).
def _read_full(f, buf):
    """Fill buf from the unbuffered stream f. False if the stream ended first."""
    mv = memoryview(buf); got = 0; n = len(buf)
    while got < n:
        r = f.readinto(mv[got:])
        if not r: return False
        got += r
    return True

def keyframes(path, start=0.0, end=None, every=0.0):
    """Keyframes (about 1 per second) between start and end, as (time, RGB image). The images are read-only.
    every > 0: only one keyframe per `every` seconds is converted and handed over (the mode probe); the others are
    dropped by ffmpeg right after decoding (no RGB conversion, no pipe)."""
    name, dec = pick_decoder(path)
    pick = f"select='isnan(prev_selected_t)+gte(t-prev_selected_t,{every - 0.05:.2f})'," if every > 0 else ''
    # always scaled (a no-op at 2560 x 1440: the same bytes), so every frame has the size read below, also when a
    # recording joined after a crash holds parts of two sizes (the size used to be decided from the first part only)
    vf = pick + HUD.sw_format(path, dec) + HUD.CROP + f'scale={W}:{H},showinfo'
    cmd = ['ffmpeg', '-hide_banner', '-nostats', '-v', 'info'] + dec + ['-skip_frame', 'nokey', '-copyts'] + \
          (['-ss', f'{start:.2f}'] if start > 0 else []) + \
          ['-i', path, '-fps_mode', 'passthrough', '-vf', vf, '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-']
    pr = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                          creationflags=0x08000000 if os.name == 'nt' else 0)       # no console window
    import threading, queue, collections
    ts = queue.Queue(); tail = collections.deque(maxlen=3)
    def rd():
        for line in pr.stderr:
            m = re.search(rb'pts_time:([0-9.]+)', line)
            if m: ts.put(float(m.group(1)))
            elif line.strip(): tail.append(line.strip()[-200:])
    threading.Thread(target=rd, daemon=True).start()
    n = W * H * 3; i = 0; ended = False; last = None
    try:
        while True:
            buf = bytearray(n)                          # a new buffer per frame: a reader may keep the previous one
            if not _read_full(pr.stdout, buf): ended = True; break
            try: t = ts.get(timeout=10)
            except Exception: t = start + float(i)
            i += 1
            if t < start - 0.01: continue
            if end is not None and t >= end: break
            img = np.frombuffer(buf, np.uint8).reshape(H, W, 3); img.flags.writeable = False    # read-only, as before
            last = t
            yield t, img
    finally:
        if pr.poll() is None: pr.kill()
        rc = pr.wait()
    # ffmpeg stopped before the piece's end (killed by a stop of the scan tree, a decoder crash): the frames so far are
    # not the whole piece. Never end quietly then: a chunk cut short this way was once kept as finished (.partial) and
    # its game lost its last 7 minutes, the next game and every feed line in between (18 Nov 22.28, 20 Nov 2026).
    if ended and rc:
        try: why = b' | '.join(list(tail)).decode('utf-8', 'replace')
        except RuntimeError: why = ''                   # the stderr thread still adding a line
        raise RuntimeError(f'ffmpeg stopped (exit {rc}) after {"t=%.1f" % last if last is not None else "no frame"} '
                           f'of {start:.1f}..{end if end is not None else "end"}: {why}')

RECAP_ROWS = (140, 1000)     # rows of the summary screen (4:3 stretched: its title band from row ~150, cards to ~930)

def recap_frames(path, a, b):
    """pcs_recap.FINE_FPS frames a second of the recording from a to b, as the summary reader takes them (the 4:3
    stretched view when the recording is stretched): for a summary screen up on a single keyframe (pcs_recap.attach).
    Only the screen's rows are decoded into the picture; the rest stays black. On the team server the frames come from
    a clip (HUD.clip_for: a missing one is asked for, as for the 60 fps reads)."""
    src, ss = path, max(0.0, a)
    if HUD.CLIPS is not None:
        c = HUD.clip_for(path, a, b)
        if c is None: return
        src, ss = c[0], max(0.0, a) - c[1]
    y0, y1 = RECAP_ROWS
    cmd = ['ffmpeg', '-v', 'error'] + HUD.DEC + ['-ss', f'{ss:.3f}', '-i', src, '-t', f'{b - max(0.0, a):.3f}',
           '-vf', HUD.sw_format(src) + HUD.CROP + f'scale={W}:{H},fps={pcs_recap.FINE_FPS},crop={W}:{y1 - y0}:0:{y0}',
           '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-']
    raw = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=180,
                         creationflags=0x08000000 if os.name == 'nt' else 0).stdout
    n = W * (y1 - y0) * 3
    for i in range(0, len(raw) - n + 1, n):
        img = np.zeros((H, W, 3), np.uint8)
        img[y0:y1] = np.frombuffer(raw[i:i + n], np.uint8).reshape(y1 - y0, W, 3)
        yield max(0.0, a) + (i // n) / pcs_recap.FINE_FPS, (view_recap(img) if HUD.STRETCH else img)

def duration(path):
    try:
        return float(subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', path]).decode().strip())
    except Exception: return 0.0

def scan_frames(frames, snapdir=None, total=0, quiet=False, perf=None):
    mr = MapReader(); labels = HUD.Labels(); feed = HUD.Feed(); rpfeed = pcs_ranked.Tracker(); events = []; samples = []; t0 = time.time(); last = 0
    legends = HUD.Legends(); legends43 = HUD.Legends43(like=legends); ring_at = -99.0; icons_at = -99.0; mm_at = -99.0; emb_at = -99.0
    map_before = False     # the keyframe before read the full map (a new map open gets its ring and icon reads at once)
    bans = pcs_bans.Bans()
    perf = perf if perf is not None else {}; tw = time.time()
    mode = LAYOUT; votes = {False: 0, True: 0}     # layout: 16:9 (False) or 4:3 stretched (True), voted from successful reads
    for t, img in frames:
        tp = time.time(); perf['decode'] = perf.get('decode', 0) + tp - tw
        cands = [mode] if mode is not None else ([True, False] if votes[True] > votes[False] else [False, True])
        d = None; hud = None; top = []; bn = None; map_open = False; map_read = False
        def view_top_once():    # 4:3 stretched: the remapped top, built once per keyframe
            if not top: top.append(view_top(img))
            return top[0]
        lay = mode if mode is not None else votes[True] > votes[False]      # the layout as known before this keyframe
        # legend select screen (start of a game, the squad's legends), else the loading banner (mode and map in words).
        # Both sit in the top band, so a 4:3 stretched recording is read on its remapped top (view_top). The stretched
        # view is tried only once the recording is known to be stretched, or while nothing is known yet and the 16:9
        # read found nothing (the start of a chunk is often the lobby, before any ring or map read could vote).
        # While unknown, both views are read: the 16:9 reader also "reads" a stretched roster now and then (slots
        # misplaced: a slot gets its neighbour's legend), so the select read whose named slots score higher wins, and
        # a stretched banner read must name its mode or map (an unnamed word could be anything white).
        guess = not lay and mode is None and votes[True] == votes[False]
        tops = [None] if lay else ([img] if False in cands else []) + ([None] if guess else [])
        sel = []
        for v in tops:
            st43 = v is None
            try: r = (legends43 if st43 else legends).read(view_roster(img) if st43 else v)     # 4:3: height-scaled roster
            except Exception: r = None
            if r: sel.append(r)
        if len(sel) > 1:
            score = lambda r: sum(x['score'] for x in r['squad'] if x['legend'])
            sel = [max(sel, key=score)] if score(sel[1]) > score(sel[0]) else sel[:1]
        if sel: d = sel[0]; events.append({'t': round(t, 2), 'kind': 'select', 'data': d})
        if not lay:      # legend bans (Ranked Diamond+): ban phase and legend select screens only, 16:9 (pcs_bans)
            try: bz = bans.read_if(img, bool(sel))
            except Exception: bz = None
            if bz: perf.setdefault('_bans', []).append((round(t, 2), bz))
            try: rc = None if d else pcs_recap.read(img)     # end-of-game summary: the player's real knocks (16:9)
            except Exception: rc = None
            if rc: perf.setdefault('_recap', []).append((round(t, 2), rc))
        else:            # 4:3 stretched: the summary screen is pinned to the centre line (view_recap)
            try: rc = None if d else pcs_recap.read(view_recap(img), pcs_recap.MARGIN43)
            except Exception: rc = None
            if rc: perf.setdefault('_recap', []).append((round(t, 2), rc))
        for v in ([] if d else tops):
            st43 = v is None
            try: bn = (HUD.Banner43 if st43 else HUD.Banner).read(view_top_once() if st43 else v)
            except Exception: bn = None
            if bn and st43 and guess and not (bn.get('mode') or bn.get('map')): bn = None
            if bn: events.append({'t': round(t, 2), 'kind': 'banner', 'data': bn}); d = bn; break
        # The readers take the uint8 frame and make int16 only the small areas they compute on: converting the whole
        # 1440p frame cost about 6 ms each time, up to three times per keyframe (results are identical).
        # A banner read does not end the keyframe: the scrim drop screen shows the map's name in the same place at the
        # top left (custom lobbies, e.g. "WORLD'S EDGE (SEASON 17)"), read as a banner with unknown words. Skipping the
        # drop reader there lost every scrim's drop screen, so no scrim mode (1.10.8 to 1.10.14; found on Oct 2026 scrims).
        if bn: d = None
        for st in ([] if d else cands):
            HUD.LOOSE = st
            d = read_dropscreen(view_drop(img) if st else img, st)
            if d and bn and bn.get('mode') == 'ranked':     # Ranked's drop-point screen ("RANKED - DROPZONE", 17 Nov
                d['ranked'] = True                          # 2026 update): same layout as the scrim one, kept as data only
                if DROP_MARKS is not None: d['marks'] = DROP_MARKS   # every squad's marker: rankedDrops
                events.append({'t': round(t, 2), 'kind': 'rankedDrop', 'data': d}); break
            if d: events.append({'t': round(t, 2), 'kind': 'drop', 'data': d}); votes[st] += 1; break
            vm = view_map(img) if st else img
            gate = MapReader.is_map(vm)      # the full map is open (also zoomed or half open: those are not read)
            d = mr.read(vm, st, gate)
            # mapOpens: the gate alone also passes on inventory / menus / death / spectate screens (1.16.2)
            map_open = map_open or MapReader.is_big_map(vm, st, gate, d)
            if d:
                events.append({'t': round(t, 2), 'kind': 'map', 'data': d}); votes[st] += 1; map_read = True
                # A map open's first keyframe is always read for rings and icons: a map flashed on screen for a moment
                # (often one keyframe) right after another open was left out by the 3 s / 2 s rhythm
                # (never closer than RING_FLOOR to the last ring read: two flashes in a row are one look)
                if t - ring_at >= RING_EVERY or (not map_before and t - ring_at >= RING_FLOOR):     # ring circles (about 2 s a read)
                    ring_at = t
                    R = perf.get('_rings') or [(None, None, None)]
                    hint = R[-1][2] if R[-1][1] == d['map'] and t - R[-1][0] < 90 else None    # same ring a moment ago
                    try: rr = pcs_ring.read(view_map(img) if st else img, mr.cache[1], hint)
                    except Exception: rr = None
                    if rr and (rr['cur'] or rr['next'] or rr.get('reveal')): perf.setdefault('_rings', []).append((round(t, 2), d['map'], rr))
                if t - icons_at >= ICONS_EVERY or not map_before:    # care packages and strongholds (pcs_mapicons)
                    icons_at = t
                    try: ic = pcs_mapicons.read(view_map(img) if st else img, mr.cache[1], pcs_mapicons.SCALE_43 if st else 1.0)
                    except Exception: ic = None
                    if ic and (ic['care'] or ic['strongholds']): perf.setdefault('_icons', []).append((round(t, 2), d['map'], ic))
                break
        map_before = map_read
        if map_open: perf.setdefault('_mapOpen', []).append(round(t, 2))     # games[].mapOpens
        if bn and not d: d = bn     # a loading banner only: as before (no HUD reads on it)
        if not d:   # normal HUD: ring clock + debug overlay + event feed
            for st in cands:
                HUD.LOOSE = st
                a = view_top_once() if st else img
                rg = HUD.read_ring(a); pos, vel = HUD.read_dbg43(img) if st else HUD.read_dbg(a)   # 4:3: overlay at render size
                if rg or pos: hud = (st, a, rg, pos, vel); votes[st] += 1; break
            st = hud[0] if hud else (mode if mode is not None else votes[True] > votes[False])
            if hud:
                _, a, rg, pos, vel = hud
                perf.setdefault('_rank', []).append((round(t, 2), HUD.ranked(a)))
                samples.append([round(t, 2), labels.id(rg['lab']) if rg else -1, rg['v'] if rg else None, bool(rg and rg['spec'])]
                               + (pos if pos else [None, None, None]) + [vel, bool(rg and rg['fine']), bool(rg and rg.get('pre'))])
            try: feed.read(view_top_once() if st else img, t)
            except Exception: pass
            try: rpfeed.read(view_top_once() if st else img, t)     # ranked: green '+N RP' feed lines, victim's rank badge
            except Exception: pass
            try: perf.setdefault('_storm', []).append((round(t, 2), pcs_fights.read_storm(img)))   # ring damage: red screen edges
            except Exception: pass
            try: rp = pcs_ranked.panel_rp(view_top_once() if st else img)    # ranked: the game's RP so far, under the rank emblem
            except Exception: rp = None
            if rp is not None and not (hud and hud[2] and hud[2]['spec']): perf.setdefault('_rp', []).append((round(t, 2), rp))
            # "N SQUADS LEFT" and the own stats strip under it: 4:3 stretched on the remapped top, with the stretched
            # readers (softer text: the game draws the HUD at its 4:3 render size)
            try: sq = (HUD.SquadsLeft43 if st else HUD.SquadsLeft).read(view_top_once() if st else img)
            except Exception: sq = None
            if sq is None and not st and HUD.SOFT:     # 1080p and smaller, scaled up: the soft-text reader (confirmed)
                try: sq = HUD.read_squads(img)
                except Exception: sq = None
            if sq: perf.setdefault('_squads', []).append((round(t, 2), sq))
            try: own = (HUD.OwnStats43 if st else HUD.OwnStats).read(view_top_once() if st else img)
            except Exception: own = {}
            if own and not (hud and hud[2] and hud[2]['spec']):       # while spectating the strip is someone else's
                perf.setdefault('_own', []).append((round(t, 2), own))
            try: rng = HUD.RangePanel.read(view_top_once() if st else img)     # the Firing Range's settings box
            except Exception: rng = False
            if rng: perf.setdefault('_range', []).append(round(t, 2))
            # HUD minimap: position. Every keyframe (OBS writes one a second; 0.05 s slack for the times' rounding,
            # the extra keyframes of a scene change in between are left out)
            if t - mm_at >= pcs_minimap.EVERY - 0.05 and not (hud and hud[2] and hud[2]['spec']):
                try: mm = pcs_minimap.grab(view_top_once() if st else img)     # 4:3: at the top, squashed (view_top)
                except Exception: mm = None
                if mm is not None: mm_at = t; perf.setdefault('_minimap', []).append((round(t, 2), mm))
        lay = mode if mode is not None else votes[True] > votes[False]
        if (not d or bn) and t - emb_at >= EMBLEM_EVERY:     # playlist emblem, top right (pubs, Wildcard)
            emb_at = t
            try: em = HUD.ModeEmblem.read(view_top_once() if lay else img)
            except Exception: em = None
            if not em and not lay and mode is None and votes[True] == votes[False]:    # layout not known yet
                try: em = HUD.ModeEmblem.read(view_top_once())
                except Exception: em = None
            if em: perf.setdefault('_emblem', []).append((round(t, 2),) + em)
        low = view_low(img) if lay else img     # 4:3 stretched: bottom HUD (cards, bars, abilities) + heal panel
        # squad cards
        try: cards = pcs_respawn.read_cards(low)
        except Exception: cards = []
        if cards: perf.setdefault('_cards', []).append((round(t, 2), cards, bool(hud[2]['spec']) if hud and hud[2] else None))
        try: own_bar = pcs_bars.read_own(low); mate_bars = pcs_bars.read_mates(low, cards)    # shields, health, knocks
        except Exception: own_bar, mate_bars = None, []
        if own_bar or mate_bars:
            perf.setdefault('_bars', []).append((round(t, 2), own_bar, mate_bars, bool(hud[2]['spec']) if hud and hud[2] else None))
        if not d:                                                       # own HUD only (no map, drop or select)
            try: us = pcs_usage.read(low, t, perf)                   # heal panel, ult and tactical icons
            except Exception: us = None
            if us: perf.setdefault('_usage', []).append(us)
            try: am = None if lay else pcs_ammo.read(img, t)        # ammo in hand, heals carried (16:9 only)
            except Exception: am = None
            if am: perf.setdefault('_ammo', []).append(am)
            try: iv = None if lay else pcs_inventory.read(img, t)   # inventory screen open (Tab): what the player carries (16:9 only)
            except Exception: iv = None
            if iv: perf.setdefault('_inventory', []).append(iv)
        if mode is None and max(votes.values()) >= 3 and min(votes.values()) == 0:
            mode = votes[True] > votes[False]
            if not quiet: print(f'  layout: {"4:3 stretched" if mode else "16:9"}', flush=True)
        if d and snapdir: Image.fromarray(img).resize((1280, 720)).save(os.path.join(snapdir, f'{int(t):05d}_{events[-1]["kind"]}.jpg'), quality=80)
        perf['frames'] = perf.get('frames', 0) + 1
        if not quiet and time.time() - last > 5:
            last = time.time(); pct = f' ({100 * t / total:.0f}%)' if total else ''
            print(f'  {int(t // 60):3d}:{int(t % 60):02d}{pct}  events: {len(events)}  HUD samples: {len(samples)}  [{time.time() - t0:.0f}s]', flush=True)
        tw = time.time(); perf['analysis'] = perf.get('analysis', 0) + tw - tp
    perf['feedLines'] = len(feed.lines); perf['_feed'] = feed.lines; perf['_rpSeen'] = rpfeed.seen; perf['_rpLines'] = rpfeed.finish()
    perf['_votes43'] = votes[True]; perf['_votes169'] = votes[False]
    return events, samples, labels

# ---------------------------------------------------------------------------------------------------- mode probe
# Coach, 5 Dec 2026 (question 100): "scan on the pc first for the gamemode, isolate the scrim and ranked games,
# disregard everything else for the server". Before a recording goes to the team server, this PC looks at one keyframe
# every PROBE_EVERY seconds with the scanner's own mode signs only (no game is put together, nothing is saved):
# legend select (rank badges), loading banner word, drop screen (the scrim one, or Ranked's dropzone screen: both mean
# scrim or ranked), ring clock (a game is being played), ranked RP panel, playlist emblem, Firing Range box. The reads
# are cut into stretches at each group of pre-game screens (a gap of PROBE_GAP s or more between them starts a new
# one) and each stretch gets a verdict:
#   'ok'      scrim or ranked: a drop screen, or a ranked sign (rank badges at legend select, banner RANKED, RP panel on
#             >= 20 % of HUD reads with >= 3 of them); an emblem of a playlist we can't name is ignored next to these
#             (as mode_seen: rank badges are round too, and the scrim lobby's corner is unknown);
#   'other'   pubs or Wildcard named (emblem >= 3 reads, or the banner word), or another playlist's emblem (>= 3 reads)
#             with no scrim / ranked sign; also a named pubs / Wildcard sign next to a ranked one (conflict);
#   'unknown' a game was played (>= PROBE_GAME ring clock reads) and nothing names its mode;
#   'none'    no game there (lobby, menus).
# Sent to the server only when at least one stretch is 'ok' with a game in it (ring clock reads: a loading screen
# alone is no game) and none is 'other' or 'unknown'. Everything else is scanned on this PC, as before: a doubt costs a local scan, never a game sent.
# Firing Range time is allowed (coach, 6 Dec 2026, decision 120: his ranked sessions start with a Firing Range warm-up
# in the same recording; the server scanner leaves it out anyway): every read inside a Firing Range stretch +-RANGE_PAD
# is dropped before the stretches are judged, as the scan's drop_range does, so it never counts for or against a send.
PROBE_EVERY = 3.0       # s between two probed keyframes (the scan's emblem reads are 3 s apart too)
PROBE_GAP = 240.0       # s without a pre-game screen before the next one starts a new stretch
PROBE_GAME = 10         # ring clock reads in a stretch: a game was played there
PROBE_EMBLEM = 3        # emblem reads of one playlist in a stretch to count it (the scan's emblem vote needs 3 too)

def probe_reads(frames, quiet=True):
    """Reads of the mode signs on the given frames (16:9). -> {kind: [...]} with times."""
    R = {'start': [], 'select': [], 'banner': [], 'drop': [], 'ring': [], 'rank': [], 'emblem': [], 'range': [], 'frames': 0}
    legends = HUD.Legends()
    for t, img in frames:
        R['frames'] += 1; t = round(float(t), 2)
        try: sel = legends.read(img)
        except Exception: sel = None
        bn = d = None
        if sel:
            R['start'].append(t)
            if sel.get('ranked'): R['select'].append(t)
        else:
            try: bn = HUD.Banner.read(img)
            except Exception: bn = None
            if bn:
                R['start'].append(t)
                if bn.get('mode'): R['banner'].append((t, bn['mode']))
            HUD.LOOSE = False
            try: d = read_dropscreen(img, False)
            except Exception: d = None
            if d: R['start'].append(t); R['drop'].append(t)
        if not (sel or d or bn):
            try: rg = HUD.read_ring(img)
            except Exception: rg = None
            if rg:
                R['ring'].append(t)
                try: R['rank'].append((t, bool(HUD.ranked(img))))
                except Exception: pass
            try:
                if HUD.RangePanel.read(img): R['range'].append(t)
            except Exception: pass
        if not (sel or d) or bn:
            try: em = HUD.ModeEmblem.read(img)
            except Exception: em = None
            if em: R['emblem'].append((t, em[0], em[1]))
    return R

def probe_verdict(R):
    """The mode probe's reads -> {'send': bool, 'why': text, 'stretches': [{t0, verdict, signs}], 'firingRange'}."""
    fr = HUD.range_stretches(R.get('range') or [])
    if fr:                  # Firing Range time is left out, never judged (decision 120, 6 Dec 2026)
        W = range_windows(fr)
        def out_of_range(x): return not any(a <= (x[0] if isinstance(x, (tuple, list)) else x) <= b for a, b in W)
        R = dict(R, **{k: [x for x in (R.get(k) or []) if out_of_range(x)]
                       for k in ('start', 'select', 'banner', 'drop', 'ring', 'rank', 'emblem')})
    starts = sorted(set(R.get('start') or []))
    begins = [float('-inf')]
    last = None
    for t in starts:
        if last is None or t - last >= PROBE_GAP: begins.append(t)
        last = t
    def at(t, lead=0.0):
        k = 0
        for i, b in enumerate(begins):
            if b <= t + lead: k = i
        return k
    S = [{'t0': None if b == float('-inf') else b, 'ring': 0, 'rank': [0, 0], 'select': 0, 'banner': {}, 'drop': 0, 'emblem': {}}
         for b in begins]
    for t in R.get('ring') or []: S[at(t)]['ring'] += 1
    for t, r in R.get('rank') or []: S[at(t)]['rank'][0] += 1; S[at(t)]['rank'][1] += int(bool(r))
    for t in R.get('select') or []: S[at(t)]['select'] += 1
    for t in R.get('drop') or []: S[at(t)]['drop'] += 1
    for t, m in R.get('banner') or []: b = S[at(t)]['banner']; b[m] = b.get(m, 0) + 1
    names = {k: m for k, m, *_ in HUD.ModeEmblem.T} if HUD.ModeEmblem.T else {}
    for t, key, mode in R.get('emblem') or []:
        e = S[at(t, EMBLEM_BEFORE)]['emblem']; e[key] = e.get(key, 0) + 1
    out = []
    for s in S:
        n, r = s['rank']
        ranked = s['select'] > 0 or s['banner'].get('ranked', 0) > 0 or (n >= 3 and r / n >= 0.2)
        named = {names.get(k) for k, c in s['emblem'].items() if c >= PROBE_EMBLEM and names.get(k) in ('pubs', 'wildcard')}
        named |= {m for m in ('pubs', 'wildcard') if s['banner'].get(m)}
        unnamed = any(c >= PROBE_EMBLEM and not names.get(k) for k, c in s['emblem'].items())
        if named: v = 'other'
        elif ranked or s['drop']: v = 'ok'
        elif unnamed: v = 'other'
        elif s['ring'] >= PROBE_GAME: v = 'unknown'
        else: v = 'none'
        sign = [x for x, on in (('drop', s['drop']), ('ranked', ranked), *((m, 1) for m in sorted(named)),
                                ('other playlist', unnamed and not named), ('game', s['ring'] >= PROBE_GAME)) if on]
        out.append({'t0': s['t0'], 'verdict': v, 'signs': sign})
    kinds = {s['verdict'] for s in out}
    if 'other' in kinds: why = 'a game that is not scrim or ranked (pubs, Wildcard or another playlist)'
    elif 'unknown' in kinds: why = 'a game whose mode could not be read'
    elif not any(x['verdict'] == 'ok' and 'game' in x['signs'] for x in out): why = 'no scrim or ranked game found'
    else: why = ''
    return {'send': not why, 'why': why or 'only scrim and ranked games', 'stretches': out, 'firingRange': bool(fr),
            'frames': R.get('frames', 0)}

def mode_probe(path, every=PROBE_EVERY):
    """Which modes a recording holds, from one keyframe every `every` s (16:9 only: a 4:3 stretched recording reads
    nothing and is never sent). -> probe_verdict's answer, plus the seconds it took."""
    t0 = time.time()
    if shape_of(*probe(path)) not in ('16:9', ''):      # 4:3, black bars, other shapes: scanned on the player's PC
        return {'send': False, 'why': 'not a 16:9 recording', 'stretches': [], 'firingRange': False, 'frames': 0,
                'seconds': round(time.time() - t0, 1)}
    v = probe_verdict(probe_reads(keyframes(path, every=every)))
    v['seconds'] = round(time.time() - t0, 1)
    return v

def _segment(args):
    """Worker: scan one chunk of the recording (runs in its own process)."""
    path, start, end, snap, dec, layout, crop = args
    global DECODER, LAYOUT; DECODER = dec; HUD.DEC = dec[1]; LAYOUT = layout; HUD.CROP = crop
    m = re.match(r'crop=\d+:(\d+):', crop or '')       # a picture cut out of black bars: its own height
    HUD.SOFT = soft_text(path, height=int(m.group(1)) if m else None)
    perf = {}
    ev, sm, lb = scan_frames(keyframes(path, start, end), snap, quiet=True, perf=perf)
    return start, ev, sm, [(r, n) for r, n in zip(lb.reps, lb.n)], perf

# Processes scanning at the same time. 54-min recording, 18 Nov 2026 (peak memory of the whole scan / wall time):
# 8 (old, buffered pipe) 4.5 GB / 151 s; 2: 0.85 GB / 134 s; 3: 1.2 GB / 106 s; 4: 1.6 GB / 99 s (~360 MB each).
WORKERS = 2

def default_chunks(total):
    """How many pieces a recording is cut into. Results depend on where the cuts are (each piece starts its readers
    afresh), so this is the same split as before 1.10.12, whatever the number of worker processes."""
    return 1 if total < 300 else max(1, min(8, (os.cpu_count() or 2) // 2))

class Resume:
    """Finished chunks of an unfinished scan, kept on disk so a scan stopped while Apex runs (the app stops it instead
    of keeping it paused in memory) goes on later from the chunks still to do. A chunk is used again only for the same
    file (size, time), the same cuts, decoder, layout and scanner build: then its results are what a rescan would give."""
    def __init__(self, folder, path, edges, dec, snap):
        self.folder = folder
        try: stt = os.stat(path); f = [os.path.basename(path), stt.st_size, stt.st_mtime_ns]
        except OSError: f = [os.path.basename(path)]
        self.key = json.dumps({'file': f, 'edges': [round(e, 3) for e in edges], 'decoder': list(dec[1]), 'layout': LAYOUT,
                               'snaps': bool(snap), 'build': build_stamp(), **({'crop': HUD.CROP} if HUD.CROP else {})},
                              sort_keys=True)
    def _f(self, k): return os.path.join(self.folder, f'chunk{k:02d}.pkl')
    def load(self):
        """-> {chunk number: result} of the chunks finished earlier (nothing when anything differs)."""
        import pickle
        try:
            with open(os.path.join(self.folder, 'key.json'), encoding='utf-8') as fh:
                if fh.read() != self.key: return {}
        except OSError: return {}
        done = {}
        for name in sorted(os.listdir(self.folder)):
            m = re.fullmatch(r'chunk(\d+)\.pkl', name)
            if not m: continue
            try:
                with open(os.path.join(self.folder, name), 'rb') as fh: done[int(m.group(1))] = pickle.load(fh)
            except Exception: pass                      # half-written or damaged: that chunk is scanned again
        return done
    def save(self, k, res):
        import pickle
        try:
            os.makedirs(self.folder, exist_ok=True)
            kf = os.path.join(self.folder, 'key.json')
            if not os.path.exists(kf):
                with open(kf + '.tmp', 'w', encoding='utf-8') as fh: fh.write(self.key)
                os.replace(kf + '.tmp', kf)
            with open(self._f(k) + '.tmp', 'wb') as fh: pickle.dump(res, fh, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(self._f(k) + '.tmp', self._f(k))          # all or nothing: a stop mid-write leaves no chunk
        except OSError: pass
    def reset(self):
        """A different key on disk (other file, cuts or build): its chunks are not ours to use."""
        try:
            with open(os.path.join(self.folder, 'key.json'), encoding='utf-8') as fh: same = fh.read() == self.key
        except OSError: same = True
        if not same: self.clear()
    def clear(self):
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

def _segment_k(args):
    return args[0], _segment(args[1])

def scan_video(path, snap=None, workers=0, chunks=0, resume=None, total=None):
    """Split the recording into chunks and scan them in parallel; merge the results in time order.
    workers: processes at the same time (default WORKERS); chunks: pieces (default: as before, see default_chunks);
    resume: a folder for finished chunks (Resume), so a stopped scan goes on from there; total: the recording's length
    when `path` is a copy whose own length differs by a few ms (the team server's keyframes-only copy): the chunks are
    then cut where they are on the player's PC."""
    import multiprocessing as mp
    total = total or duration(path); dec = pick_decoder(path)
    chunks = chunks or default_chunks(total)
    workers = max(1, min(workers or WORKERS, chunks))
    edges = [total * k / chunks for k in range(chunks + 1)]; edges[-1] = total + 5
    jobs = [(path, edges[k], edges[k + 1], snap, dec, LAYOUT, HUD.CROP) for k in range(chunks)]
    rs = Resume(resume, path, edges, dec, snap) if resume else None
    done = {}
    if rs:
        rs.reset(); done = rs.load()
        if done: print(f'  going on with an earlier scan: {len(done)} of {chunks} chunk(s) already done', flush=True)
    todo = [(k, jobs[k]) for k in range(chunks) if k not in done]
    print(f'  scanning {total / 60:.0f} min of video in {chunks} chunk(s), {workers} at a time ...', flush=True)
    t0 = time.time(); out = list(done.values())
    def got(k, r):
        out.append(r)
        if rs: rs.save(k, r)
        print(f'  chunk {len(out)}/{chunks} done  [{time.time() - t0:.0f}s]', flush=True)
    if workers == 1 or len(todo) <= 1:
        for k, j in todo: got(k, _segment(j))
    elif todo:
        with mp.Pool(min(workers, len(todo))) as pool:
            for k, r in pool.imap_unordered(_segment_k, todo): got(k, r)
    out.sort(key=lambda r: r[0])
    labels = HUD.Labels(); events = []; samples = []; perf = {}; feed = []; rpc = []; rpl = []; rps = []; rank = []; squads = []; own = []
    rings = []; cards = []; icons = []; bars = []; storm = []; usage = []; minimap = []; emblem = []; ammo = []; inventory = []
    bans = []; rng = []; recap = []; map_open = []
    for start, ev, sm, reps, pf in out:
        rng += pf.pop('_range', []); map_open += pf.pop('_mapOpen', [])
        feed += pf.pop('_feed', []); rpc += pf.pop('_rp', []); rpl += pf.pop('_rpLines', []); rps += pf.pop('_rpSeen', []); rank += pf.pop('_rank', []); squads += pf.pop('_squads', []); own += pf.pop('_own', [])
        rings += pf.pop('_rings', []); cards += pf.pop('_cards', []); icons += pf.pop('_icons', []); bars += pf.pop('_bars', []); storm += pf.pop('_storm', [])
        usage += pf.pop('_usage', []); minimap += pf.pop('_minimap', []); emblem += pf.pop('_emblem', []); pf.pop('_usageMaskAt', None)
        ammo += pf.pop('_ammo', []); inventory += pf.pop('_inventory', [])
        bans += pf.pop('_bans', []); recap += pf.pop('_recap', [])
        remap = {}
        for i, (rep, n) in enumerate(reps):
            gid = labels.id(rep); labels.n[gid] += n - 1; remap[i] = gid
        for s_ in sm:
            if s_[1] >= 0: s_[1] = remap.get(s_[1], -1)
        events += ev; samples += sm
        for k, v in pf.items(): perf[k] = perf.get(k, 0) + v
    v43, v169 = perf.pop('_votes43', 0), perf.pop('_votes169', 0)
    HUD.STRETCH = LAYOUT if LAYOUT is not None else v43 > v169; HUD.LOOSE = HUD.STRETCH
    perf['layout'] = '4:3 stretched' if HUD.STRETCH else '16:9'; perf['layoutVotes'] = {'4:3': v43, '16:9': v169}
    print(f'  layout: {perf["layout"]} ({v43} / {v169} reads)', flush=True)
    perf['wall'] = time.time() - t0; perf['workers'] = workers; perf['chunks'] = chunks; perf['chunksResumed'] = len(done); perf['decoder'] = dec[0]; perf['_feed'] = sorted(feed, key=lambda l: l['t']); perf['_rp'] = sorted(rpc); perf['_rpLines'] = sorted(rpl, key=lambda l: l['t']); perf['_rpSeen'] = sorted(rps); perf['_rank'] = sorted(rank); perf['_squads'] = sorted(squads); perf['_own'] = sorted(own, key=lambda r: r[0])
    perf['_rings'] = sorted(rings, key=lambda r: r[0]); perf['_cards'] = sorted(cards, key=lambda r: r[0]); perf['_icons'] = sorted(icons, key=lambda r: r[0])
    perf['_bars'] = sorted(bars, key=lambda r: r[0])
    perf['_storm'] = sorted(storm, key=lambda r: r[0])
    perf['_usage'] = sorted(usage, key=lambda r: r[0])
    perf['_ammo'] = sorted(ammo, key=lambda r: r[0])
    perf['_inventory'] = sorted(inventory, key=lambda r: r['t'])
    perf['_bans'] = sorted(bans, key=lambda r: r[0])
    perf['_recap'] = sorted(recap, key=lambda r: r[0])
    perf['_minimap'] = sorted(minimap, key=lambda r: r[0])
    perf['_emblem'] = sorted(emblem, key=lambda r: r[0])
    perf['_range'] = sorted(rng)
    perf['_mapOpen'] = sorted(map_open)
    return events, samples, labels, perf

def split_restarts(games, samples):
    """A game whose drop screen was missed shows up as a ring-clock restart: split it off."""
    out = []
    starts = [g['tStart'] for g in games]
    for gi, g in enumerate(games):
        lo = g['tStart'] - (300 if g['drop'] is None and not g.get('select') else 0); hi = starts[gi + 1] if gi + 1 < len(starts) else 1e12
        S = HUD.clean_pos([s for s in samples if lo <= s[0] < hi])
        cuts = HUD.restart_cuts(S, HUD.ring_segments(S), g['map'])
        b = [g['tStart']] + cuts + [hi]
        for k in range(len(b) - 1):
            part = dict(g) if k == 0 else {'map': g['map'], 'drop': None, 'dropMap': None, 'mapFrames': 0, 'calib': [], 'restart': True}
            part['tStart'] = b[k]; part['tEnd'] = min(g['tEnd'], b[k + 1]) if k == 0 else b[k + 1]
            part['harvesters'] = [h for h in g['harvesters'] if b[k] <= h['firstSeen'] < b[k + 1]]
            if k > 0 and not [s for s in samples if b[k] <= s[0] < b[k + 1] and s[2] is not None]: continue
            out.append(part)
    return out

# Coach, 15 Dec 2026: Ranked can show a 20-team drop screen too, so a scrim = the drop screen AND no ranked sign in that
# game: no RANKED word on the loading banner, no RP panel / rank badge at the top right, no rank badges at legend
# select. Next to a drop screen a few RP panel reads already count (RP_DROP_READS reads and RP_DROP_SHARE of the HUD
# reads; without a drop screen the panel still needs 20 %, as before), and so do 2 legend select frames with rank
# badges, a single RANKED banner read, or the Ranked drop-point screen (rankedDrop). The YouTube gate (app youtube.scrim_proof) uses the same numbers.
RP_DROP_READS, RP_DROP_SHARE = 3, 0.05
SELECT_DROP_FRAMES = 2  # legend select frames with rank badges (the majority vote still decides without a drop screen)
EMBLEM_BEFORE = 150     # s: the "waiting for players" screen (emblem 134 px lower) comes up to this long before a game's start

def mode_seen(g, R, emblem, starts, gi):
    """What the screen tells about a game's mode, and the mode it gives ('ranked', 'scrim', 'wildcard', 'pubs' or None).
    Signals: the ranked RP panel (share of HUD reads, R), the scrim drop screen, rank badges on the legend select
    screen, the loading banner's mode word, the playlist emblem at the top right (pubs, Wildcard, or another
    playlist's). A scrim needs the drop screen, as before. When two signals name different modes the game stays
    unlabelled (mode None, conflict true): better no label than a wrong one."""
    lo = g['tStart'] - EMBLEM_BEFORE
    hi = starts[gi + 1] - EMBLEM_BEFORE if gi + 1 < len(starts) else float('inf')
    ekey, emode, counts = HUD.emblem_vote(emblem or [], lo, hi)
    out = {'mode': None, 'from': [], 'conflict': False, 'emblem': ekey, 'emblemReads': counts}
    badge = bool(R) and sum(R) / len(R) >= 0.2
    rp = int(sum(R)) if R else 0
    out['rpReads'] = rp
    sel = bool((g.get('select') or {}).get('ranked'))
    word = (g.get('banner') or {}).get('mode')
    word = word if word in ('ranked', 'wildcard', 'pubs') else None
    other = 'other' if ekey and not emode else None      # an emblem of a playlist we can't name: not pubs, not Wildcard
    seen = {'badge': 'ranked' if badge else None, 'drop': 'scrim' if g.get('drop') else None,
            'select': 'ranked' if sel else None, 'banner': word, 'emblem': emode or other}
    named = {k: v for k, v in seen.items() if v}
    if 'ranked' in named.values() and named.get('emblem') == 'other':
        named.pop('emblem')         # rank badges are round emblems too: an unnamed emblem never outvotes ranked signs
    if seen['drop'] and 'ranked' not in named.values():
        # weaker ranked signs count against a drop screen (coach, 15 Dec 2026): a few RP panel reads, one RANKED banner
        # read, the Ranked drop-point screen. Each one is named, so the game is ranked (or unlabelled on a conflict).
        if rp >= RP_DROP_READS and rp / len(R) >= RP_DROP_SHARE: named['badge'] = 'ranked'
        if (g.get('banner') or {}).get('rankedFrames'): named['bannerRanked'] = 'ranked'
        if (g.get('select') or {}).get('rankedFrames', 0) >= SELECT_DROP_FRAMES: named['select'] = 'ranked'
        if g.get('rankedDrop'): named['rankedDrop'] = 'ranked'
        if 'ranked' in named.values() and named.get('emblem') == 'other': named.pop('emblem')
    if seen['drop'] and 'ranked' in named.values():
        # Since the 17 Nov 2026 update Ranked shows a drop-point screen ("RANKED - DROPZONE") laid out like the scrim
        # drop screen: any ranked sign beats it. The drop read stays as data, marked ranked, never scrim proof.
        g['drop']['ranked'] = True; seen['drop'] = None; named.pop('drop')
    if badge:                       # the RP panel: ranked, as before, unless the banner or emblem names another mode
        if any(v in ('wildcard', 'pubs') for v in named.values()):
            out['conflict'] = True; out['from'] = sorted(named); return out
        out['mode'] = 'ranked'; out['from'] = sorted(k for k, v in named.items() if v == 'ranked'); return out
    if seen['drop']:                # scrim proof: the drop screen and no ranked sign (Wildcard / pubs signs: as before)
        out['mode'] = 'scrim'; out['from'] = ['drop']; return out
    names = set(named.values())
    if len(names) > 1:
        out['conflict'] = True; out['from'] = sorted(named); return out
    if names and 'other' not in names:      # another playlist's emblem: no label
        out['mode'] = names.pop()
    out['from'] = sorted(named)
    return out

# Games the scan leaves out (coach, 21 Nov 2026): "ignore wildcard games whenever they are present as they use modified
# maps, ring logic and weapons as the main game and often include LTMs so just ignore their data altogether and don't
# scan anything if wildcard is detected." The mode is only known once the whole recording was read (the playlist emblem
# is voted over the game's window), so the keyframe pass still looks at those frames; what comes after it is skipped:
# the 60 fps reads (ring phases, landing; on the team server: no clips asked for them), the readers' per-game work
# (their reads inside the game are dropped first) and every line of the game in feed.json. The game stays in the scan
# as a minimal entry (times, map, mode, modeSeen, `skipped: "wildcard"`) so the recording's label and length stay
# right. A mode forced with --mode (the label set by hand in the app) wins: nothing is skipped then.
SKIP_MODES = ('wildcard',)
MINIMAL_KEYS = ('tStart', 'tEnd', 'tEndGame', 'clockStart', 'map', 'mode', 'modeSeen', 'rankedShare')

def skipped(g):
    return g.get('mode') in SKIP_MODES

def skip_windows(games):
    """[lo, hi) of each skipped game: from 60 s before its start (not before the previous game ended) to 60 s before
    the next game's start (the feed window of a game starts 60 s before it; that minute is the next game's lobby)."""
    W = []
    for i, g in enumerate(games):
        if not skipped(g): continue
        lo = g['tStart'] - 60
        if i: lo = max(lo, games[i - 1].get('tEndGame', games[i - 1]['tStart']))
        W.append((lo, max(lo, games[i + 1]['tStart'] - 60) if i + 1 < len(games) else float('inf')))
    return W

def _read_t(r):
    if isinstance(r, dict): r = r.get('t')
    elif isinstance(r, (list, tuple)): r = r[0] if r else None
    try: return float(r)
    except (TypeError, ValueError): return None

OPEN_JOIN = 1.5    # s: keyframes of one screen open (one a second); a longer gap = the screen was closed in between


def _spans(ts, join=OPEN_JOIN):
    """Times a screen was seen open (keyframes, sorted) -> [[t0, t1]] (t1 = its last keyframe: t0 = t1 when it was
    seen on one keyframe only)."""
    out = []
    for t in ts:
        if out and t - out[-1][1] <= join: out[-1][1] = t
        else: out.append([t, t])
    return out


def screen_opens(games, map_open):
    """Per game (added, nothing changed): mapOpens = [[t0, t1]] every time the full map was open (also zoomed, also
    in the dropship), from every keyframe whose map MapReader.is_big_map confirms (read as a map, or the map square's
    edges in place: since 1.16.3; a half-open map still animating in may be left out when its edges aren't there yet); inventoryOpens = [[t0, t1, "inventory"]] from the inventory
    reader's opens (`games[].inventory`, 16:9 only). The two join keyframes differently on purpose: a map open ends at
    a gap over OPEN_JOIN (1.5 s), an inventory open at pcs_inventory.OPEN_GAP (3.5 s: tooltips and dragged items hide
    the screen's marks for a keyframe or two, and `inventory` keeps one entry per open; splitting it here would make
    inventoryOpens disagree with `inventory`). Keyframes are one a second: a map flashed for less than that
    between two keyframes is not seen. Window: the game's start to the next game's start, at most 2 s after tEndGame."""
    spans = _spans(sorted(map_open))
    for i, g in enumerate(games):
        if g.get('skipped'): continue
        t0 = g['tStart']; t1 = games[i + 1]['tStart'] if i + 1 < len(games) else float('inf')
        end = g.get('tEndGame')
        if end is not None: t1 = min(t1, end + 2)
        g['mapOpens'] = [[round(a, 2), round(b, 2)] for a, b in spans if t0 <= a < t1]
        g['inventoryOpens'] = [[e['t'], e['tEnd'], 'inventory'] for e in g.get('inventory') or []]
    return games


def drop_skipped(reads, W):
    """The reads (tuples / lists starting with t, dicts with 't', or plain times) outside the skipped games' windows."""
    if not W or not reads: return reads
    out = []
    for r in reads:
        t = _read_t(r)
        if t is None or not any(lo <= t < hi for lo, hi in W): out.append(r)
    return out

def minimal(g):
    """A skipped game as kept in the scan: when it was, where and why it was left out."""
    out = {k: g[k] for k in MINIMAL_KEYS if k in g}
    out.update(drop=None, harvesters=[], ring=[], landing=None, skipped=g['mode'])
    return out

# Firing Range (coach, 26 Nov 2026): "leave out the firing range from the recordings too, as it is a training ground,
# unless a player marks a clip ... otherwise just don't use it in full game scans or analysis in general unless it's for
# a specific test." Its settings box (pcs_hud.RangePanel) is read on every HUD keyframe; the stretches it gives
# (pcs_hud.range_stretches) are kept at the top level of the scan (`firingRange`), and every read inside one (screens
# that start games, HUD samples, feed lines, every reader's reads, sound cues) is dropped before games are put
# together: Firing Range time never starts, extends or feeds a game, and its feed lines are not in feed.json.
# --firing-range (developers, for a test in the Firing Range) keeps everything and makes each stretch a game of its own
# (`firingRange: true`, map '?', no ring or landing), so the per-game readers (heals, heal slot, bars...) report it.
RANGE_PAD = 5           # s around a stretch's first and last read (loading in, going back to the lobby)

def range_windows(stretches):
    return [(s['t0'] - RANGE_PAD, s['t1'] + RANGE_PAD) for s in stretches or []]

def drop_range(events, samples, perf, W):
    """Everything read inside the Firing Range windows W is dropped (in place for perf). -> (events, samples, lines dropped)."""
    if not W: return events, samples, 0
    events = drop_skipped(events, W); samples = drop_skipped(samples, W)
    n = len(perf.get('_feed') or [])
    for k in [k for k, v in perf.items() if k.startswith('_') and isinstance(v, list)]:
        perf[k] = drop_skipped(perf[k], W)
    return events, samples, n - len(perf.get('_feed') or [])

def range_games(games, stretches):
    """--firing-range: each stretch no game starts in becomes a game of its own (in time order)."""
    for s in stretches:
        if any(s['t0'] - RANGE_PAD <= g['tStart'] <= s['t1'] + RANGE_PAD for g in games): continue
        g = new_game(s['t0'], '?'); g.update(tEnd=s['t1'], harvesters=[], firingRange=True)
        games.append(g)
    games.sort(key=lambda g: g['tStart'])
    return games

def change_reads(own, key, t0, t1):
    """The own stats reads of one number inside [t0, t1) as change points: [[t, value], ...] with a read each time the
    value differs from the read before, plus the last read (so the list ends where the reading ended). Small enough to
    keep in the scan (`games[].own.damageReads`)."""
    R = [(t, o[key]) for t, o in own or [] if t0 <= t < t1 and isinstance(o, dict) and o.get(key) is not None]
    out = []
    for t, v in R:
        if not out or out[-1][1] != v:
            out.append([round(t, 2), v])
    if R and out[-1][0] != round(R[-1][0], 2):
        out.append([round(R[-1][0], 2), R[-1][1]])
    return out


def timeline(games, samples, path=None, rank=None, mode=None, squads=None, own=None, emblem=None):
    starts = [g['tStart'] for g in games]
    for gi, g in enumerate(games):
        lo = g['tStart'] - (300 if g['drop'] is None and not g.get('select') else 0); hi = starts[gi + 1] if gi + 1 < len(starts) else 1e12
        if gi and lo < g['tStart']:
            # a game seen without its drop or select screen looks back up to 300 s for its jump, never into the game
            # before it: not before that game's last ring clock read (14 Dec 2026: a "game" split off after the
            # player's death took the previous game's jump and started 4 min early, inside it)
            prev = max((s[0] for s in samples if starts[gi - 1] <= s[0] < g['tStart'] and s[2] is not None), default=None)
            if prev is not None: lo = max(lo, prev + 1)
        S = [s for s in samples if lo <= s[0] < hi]
        R = [r for t_, r in (rank or []) if lo <= t_ < hi]
        g['rankedShare'] = round(sum(R) / len(R), 2) if R else None
        # scrim only with evidence: the pre-game drop screen was read and no ranked badge. Without the drop
        # screen (e.g. a ranked session where the badge wasn't read) the mode is 'unknown', never 'scrim'.
        g['modeSeen'] = seen = mode_seen(g, R, emblem, starts, gi)
        g['mode'] = mode or seen['mode'] or 'unknown'
        if skipped(g):          # Wildcard (coach, 21 Nov 2026): no rings, landing or own numbers; no 60 fps reads
            g['ring'] = []; g['landing'] = None; g['samples'] = S
            g['hud'] = {'samples': len(S), 'self': sum(1 for s in S if s[4] is not None and not s[3])}
            continue
        rng = bool(g.get('firingRange'))     # --firing-range test game: no ring, no landing, no 60 fps reads
        g['ring'] = [] if rng else HUD.number_rounds(HUD.ring_segments(S), g['map'])
        if path and not rng: HUD.refine_phases(path, g['ring'], S)
        t0 = g['drop']['tLast'] if g['drop'] else lo
        ld = None if rng else HUD.landing(HUD.clean_pos(S), t0)
        if ld:
            if path: HUD.refine_landing(path, ld)
            mp = HUD.to_map(g['map'], ld['x'], ld['y'])
            if mp:
                ld['mapX'], ld['mapY'] = mp; ld['poi'] = landing_poi(g['map'], *mp)
                ld['mapCalibrated'] = g['map'] not in HUD.CAL_UNCHECKED
        g['landing'] = ld
        g['hud'] = {'samples': len(S), 'self': sum(1 for s in S if s[4] is not None and not s[3])}
        g['samples'] = S
        if squads:
            g['squadsLeft'] = HUD.squads_timeline(squads, g['tStart'], hi)
            # soft text (1080p): counts ending in 6, 8, 9 and 60 are never read, so the first entry is not the start
            # count and the last may be above the placement (a 6th place reads 7): said with the counts
            if HUD.SOFT: g['squadsLeftSoft'] = True
        if own:                 # the recording player's own numbers: the value of the game's last two reads (stat_final)
            st = {}
            end = max((t_ for t_, _ in own if g['tStart'] <= t_ < hi), default=None)
            for k in ('kills', 'assists', 'knocks', 'damage'):
                # 4:3 stretched (OwnStats43 '_seen'): the number was on the strip but not read twice after its last read:
                # it may have grown meanwhile, so no total
                last = max((t_ for t_, o in own if k in o and g['tStart'] <= t_ < hi), default=None)
                if last is not None and sum(1 for t_, o in own if last < t_ < hi and k not in o and k in o.get('_seen', ())) >= 2: continue
                f = HUD.stat_final([(t_, o[k]) for t_, o in own if k in o], g['tStart'], hi, end,
                                   HUD.SINGLE_JUMP if k == 'damage' else None)   # damage: a consistent last read counts
                if f:
                    st[k] = f[0]; st[k + 'At'] = f[1]; st[k + 'LastRead'] = f[2]
                    if k == 'damage':
                        st['damageSingleRead'] = f[3]                       # true: the total rests on one read
                        if f[3]:    # the read before it: the rise happened in between (the sound check looks there)
                            prev = [t_ for t_, o in own if 'damage' in o and g['tStart'] <= t_ < f[1]]
                            if prev: st['damagePrevReadAt'] = round(prev[-1], 2)
            if 'knocks' in st:
                # The strip's third number (dark digits on the white plate, Ranked) is NOT the player's knocks: it is
                # "team assists", the squad's kills the player did not take part in (no kill, no assist) but his team
                # eliminated (coach, 15 Dec 2026; seen by eye on the 17 / 18 Nov Ranked recordings). The player's real
                # knocks show only on the end-of-game stat recap. 'knocks' = legacy name: this is team assists, kept as
                # it was (contract), as is 'participation' (the name used 21 Nov - 15 Dec 2026). Same value under its
                # right name, teamAssists:
                for a, b in (('knocks', 'participation'), ('knocksAt', 'participationAt'), ('knocksLastRead', 'participationLastRead'),
                             ('knocks', 'teamAssists'), ('knocksAt', 'teamAssistsAt'), ('knocksLastRead', 'teamAssistsLastRead')):
                    st[b] = st[a]
            dr = change_reads(own, 'damage', g['tStart'], hi)
            if dr and st: st['damageReads'] = dr                           # the hub splits damage per life (decision 35);
            #   never alone: no number confirmed = no games[].own, as before
            if st: g['own'] = st
    # A game seen without its drop screen used to start where the HUD was first read (often minutes after the
    # jump). It starts at the jump from the dropship when that was seen (a minute earlier: the ship ride).
    prev = None
    for g in games:
        ld = g.get('landing') or {}
        jump = ld.get('exitAtExact') or ld.get('landedAtExact')
        if g['drop'] is None and jump is not None and jump < g['tStart']:
            g['tStart'] = max(jump - 60, (prev + 60) if prev is not None else 0)
        prev = g['tStart']
    game_ends(games, samples, squads, own)
    return games

def game_ends(games, samples, squads=None, own=None):
    """games[].tEndGame: when the game is over for this recording = the last in-game HUD read (ring clock, squads
    counter, own stats strip, full map) from the game's start to the next game's start. Not the debug overlay alone:
    it also shows in the firing range and between games (3 Nov: 2.5 hours of it after a game).
    tEnd keeps its old meaning (the last drop screen / legend select / full map frame, often = tStart).
    A game's ring phases stay in its window: a phase first seen after the next game started is dropped, and a phase
    whose countdown ends after the game ended for this recording (the player died before) gets endsAfterGame."""
    for gi, g in enumerate(games):
        t0 = g['tStart']; hi = games[gi + 1]['tStart'] if gi + 1 < len(games) else float('inf')
        inside = lambda t_: t0 <= t_ < hi
        reads = [s[0] for s in samples if s[2] is not None and inside(s[0])] +[t_ for t_, _ in (squads or []) if inside(t_)] + \
                [t_ for t_, _ in (own or []) if inside(t_)] + ([g['tEnd']] if g.get('tEnd') is not None and inside(g['tEnd']) else [])
        end = max(reads, default=t0)
        g['tEndGame'] = round(float(end), 2)
        if g.get('ring') is not None:
            g['ring'] = [r for r in g['ring'] if r['firstSeen'] < hi]
            for r in g['ring']:
                if r.get('endsAt') is not None and r['endsAt'] > end: r['endsAfterGame'] = True
    return games

def unsupported_verdict(shape, games, perf, firing=None, layout=None):
    """The scan of an odd shape (16:10, 21:9, 32:9, 5:4..., no 16:9 / 4:3 picture in bars, no readable game picture in
    events.json) read nothing: no game, fewer than UNSUPPORTED_VOTES layout votes, no Firing Range. Then its HUD was
    at the screen's own shape, which no reader knows: the scan says so instead of passing for a recording with no game.
    A layout forced with --layout (developers) never gets the verdict."""
    if not shape.get('unsupported') or layout is not None or games or firing: return False
    return sum((perf.get('layoutVotes') or {}).values()) < UNSUPPORTED_VOTES

def mark_unsupported(res, shape):
    """`perf.layout` 'unsupported' (else '16:9' / '4:3 stretched') + `layoutReason`, top level `layoutUnsupported`
    {size, shape, reason}: the app keeps such a recording (never 'no game') and says so."""
    w, h = shape['size']
    res['perf'].update(layout='unsupported', layoutReason=shape['unsupported'], videoSize=[w, h], shape=shape['shape'])
    res['layoutUnsupported'] = {'size': [w, h], 'shape': shape['shape'], 'reason': shape['unsupported']}
    print(f"  layout: unsupported, {shape['unsupported']}: nothing read", flush=True)
    return res

def main():
    ap = argparse.ArgumentParser(description='Scan Apex recordings for dropship spots and Evo harvesters.')
    ap.add_argument('files', nargs='*'); ap.add_argument('--image', action='append', default=[])
    ap.add_argument('--out', default=os.path.join(HERE, 'pcs_scan')); ap.add_argument('--snaps', action='store_true')
    ap.add_argument('--cpu', action='store_true', help='do not try hardware decoding')
    ap.add_argument('--workers', type=int, default=0, help=f'processes scanning at the same time (default {WORKERS})')
    ap.add_argument('--chunks', type=int, default=0, help='pieces the recording is cut into (default: half your CPU threads, max 8; results depend on it)')
    ap.add_argument('--fresh', action='store_true', help='ignore chunks kept from an earlier, unfinished scan of the same file')
    ap.add_argument('--mode', choices=['ranked', 'scrim', 'pubs', 'wildcard'],
                    help='force the game mode instead of detecting it (the app passes a label set by hand; wildcard = every game skipped)')
    ap.add_argument('--firing-range', action='store_true',
                    help='keep the Firing Range (for a test there): each stretch becomes a game of its own instead of being left out')
    ap.add_argument('--highlights', default='', help='highlight rules: chain seconds, enemies for a multi-kill, seconds for a double (default 8,3,5)')
    ap.add_argument('--layout', choices=['auto', '16:9', '4:3'], default='auto', help='screen layout of the recordings (default: detect; 4:3 = 4:3 stretched to 16:9)')
    # scan on the team server: the file is a keyframes-only copy of the recording (pcs_recorder.serverscan)
    ap.add_argument('--duration', type=float, default=0, help=argparse.SUPPRESS)      # the recording's own length
    ap.add_argument('--clips', default='', help=argparse.SUPPRESS)    # folder of 60 fps clips; missing ones -> .needs.json
    ap.add_argument('--keep-chunks', action='store_true', help=argparse.SUPPRESS)    # keep .partial for a second pass
    ap.add_argument('--mode-probe', action='store_true', help='only say which modes the recordings hold (scrim / ranked or not), as the app does before sending one to the team server')
    A = ap.parse_args(); os.makedirs(A.out, exist_ok=True)
    global USE_HW, LAYOUT; USE_HW = not A.cpu; LAYOUT = {'auto': None, '16:9': False, '4:3': True}[A.layout]
    if A.clips: HUD.CLIPS = A.clips
    jobs = [(f, 'video') for f in A.files] + [(f, 'image') for f in A.image]
    if not jobs: ap.print_help(); return
    if A.mode_probe:                # nothing scanned or saved: one line of JSON per recording
        for f in A.files: print(json.dumps({'file': os.path.basename(f), **mode_probe(f)}), flush=True)
        return
    for path, kind in jobs:
        name = os.path.splitext(os.path.basename(path))[0]
        print(f'Scanning {name} ...', flush=True)
        snap = None
        if A.snaps: snap = os.path.join(A.out, name + '_snaps'); os.makedirs(snap, exist_ok=True)
        if kind == 'image':
            img = np.array(Image.open(path).convert('RGB').resize((W, H)))
            perf = {}; events, samples, labels = scan_frames([(0.0, img)], snap, perf=perf)
        else:
            shape = layout_check(path)
            HUD.CROP = crop_filter(shape['crop'])
            if shape['crop']: print(f"  picture inside black bars: {shape['crop'][2]}x{shape['crop'][3]} read from "
                                    f"{shape['size'][0]}x{shape['size'][1]}", flush=True)
            resume = os.path.join(A.out, name + '.partial')       # finished chunks, until the scan is complete
            if A.fresh: Resume(resume, path, [], ('', []), snap).clear()
            HUD.SOFT = soft_text(path, height=shape['crop'][3] if shape['crop'] else None)   # squadsLeftSoft
            events, samples, labels, perf = scan_video(path, snap, A.workers, A.chunks, resume, A.duration or None)
            if shape['crop']: perf['crop'] = shape['crop']
            if shape['shape'] not in ('16:9', ''): perf['videoSize'] = shape['size']; perf['shape'] = shape['shape']
            if shape['source']: perf['sourceSize'] = shape['source']
            if HUD.SOFT: perf['softText'] = True
        t_tl = time.time()
        # Firing Range: its stretches, then (unless --firing-range) every read inside them is dropped
        firing = HUD.range_stretches(perf.pop('_range', []), [s[0] for s in samples if s[2] is not None] +
                                     [r[0] for r in perf.get('_squads', [])])
        range_lines = 0
        if firing and not A.firing_range:
            events, samples, range_lines = drop_range(events, samples, perf, range_windows(firing))
        games = assemble(events)
        if not games and samples: games = [new_game(samples[0][0], '?')]; games[0].update(harvesters=[])
        if kind == 'video': games = split_restarts(games, samples)
        if firing and A.firing_range: games = range_games(games, firing)
        own_reads = perf.pop('_own', [])     # the own stats strip: also the counter rises behind highlights
        timeline(games, samples, path if kind == 'video' else None, perf.pop('_rank', []), A.mode, perf.pop('_squads', []), own_reads,
                 perf.pop('_emblem', []))
        skip = skip_windows(games)          # Wildcard games: their reads go before any reader works on them
        if skip:
            for k in ('_rings', '_icons', '_cards', '_bars', '_minimap', '_usage', '_storm', '_ammo', '_inventory', '_bans', '_recap', '_rp',
                      '_rpLines', '_rpSeen', '_feed', '_mapOpen'):
                if k in perf: perf[k] = drop_skipped(perf[k], skip)
            own_reads = drop_skipped(own_reads, skip)
        ring_reads = perf.pop('_rings', [])
        try: pcs_ring.attach(games, ring_reads)               # ring circles per stage, ring ends, speed
        except Exception as e: perf['ringError'] = f'{type(e).__name__}: {e}'[:200]
        try: pcs_mapicons.attach(games, perf.pop('_icons', []))         # care packages (after the ring ends), strongholds
        except Exception as e: perf['mapIconsError'] = f'{type(e).__name__}: {e}'[:200]
        try: pcs_respawn.attach(games, perf.pop('_cards', []), samples)    # respawns, the player's own deaths
        except Exception as e: perf['respawnError'] = f'{type(e).__name__}: {e}'[:200]
        bar_reads = perf.pop('_bars', [])
        try: pcs_bars.attach(games, bar_reads, samples)     # own knocks, shield / health timelines
        except Exception as e: perf['barsError'] = f'{type(e).__name__}: {e}'[:200]
        t_mm = time.time(); mm = perf.pop('_minimap', [])
        try: pcs_minimap.attach(games, mm)                                 # position from the HUD minimap (no debug overlay needed)
        except Exception as e: perf['minimapError'] = f'{type(e).__name__}: {e}'[:200]
        perf['minimap'] = time.time() - t_mm; perf['minimapReads'] = len(mm)
        perf.pop('_usageMaskAt', None)
        try: pcs_usage.attach(games, pcs_usage.unpack(perf.pop('_usage', [])), bar_reads)    # heals, ult / tactical uses
        except Exception as e: perf['usageError'] = f'{type(e).__name__}: {e}'[:200]
        perf['refine'] = time.time() - t_tl
        audio = None; loud = None
        if kind == 'video':     # sound cues from the game track back up what was read on screen
            t_au = time.time()
            try:
                import pcs_audio
                audio = pcs_audio.scan(path)
                loud = audio.get('_loud')
                if firing and not A.firing_range and isinstance(audio.get('cues'), dict):      # no cue from the Firing Range
                    audio['cues'] = {k: drop_skipped(v, range_windows(firing)) if isinstance(v, list) else v for k, v in audio['cues'].items()}
                pcs_audio.attach(games, audio)
            except Exception as e:      # never lose a scan to the sound check
                audio = {'error': f'{type(e).__name__}: {e}'[:200]}
            perf['audio'] = time.time() - t_au
            if audio.get('cues'):
                other = sum(len(g.get('ringSoundOther', [])) for g in games)
                print(f"  sound: ring moving heard {len(audio['cues'].get('ring_moving', []))} time(s)"
                      f", {audio.get('ringWeak', 0)} more found where the screen saw a countdown end"
                      f", {other} not a ring start by the screen", flush=True)
        st = rec_start(path)
        for gm in games:
            if st:
                gm['clockStart'] = (datetime.datetime.fromisoformat(st) + datetime.timedelta(seconds=gm['tStart'])).isoformat(timespec='minutes')
        feed_lines = perf.pop('_feed', [])
        if any('event' in l for l in feed_lines):   # our squad's knocks / kills / downs per game, from the kill lines
            for i, gm in enumerate(games):          # a game's lines: from 60 s before it starts to 60 s before the next
                t1 = games[i + 1]['tStart'] - 60 if i + 1 < len(games) else float('inf')
                gm['feedStats'] = HUD.feed_stats(feed_lines, gm['tStart'] - 60, t1, (gm.get('select') or {}).get('squad'))
        rp_reads = perf.pop('_rp', []); rp_lines = perf.pop('_rpLines', []); rp_seen = perf.pop('_rpSeen', [])
        for i, gm in enumerate(games):              # ranked: RP counter and the feed's green RP lines per game
            t1 = games[i + 1]['tStart'] - 60 if i + 1 < len(games) else float('inf')
            try:
                g_rp = pcs_ranked.game_rp(rp_reads, gm['tStart'] - 60, t1, rp_seen)
                if g_rp:            # green RP lines after the counter's last value: RP it never showed (spectating)
                    later = [l for l in rp_lines if g_rp['lastAt'] + 5 < l['t'] < t1]
                    if later: g_rp['laterLines'] = len(later)
                    gm['rp'] = g_rp
                f_rp = pcs_ranked.game_feed(rp_lines, gm['tStart'] - 60, t1)
                if f_rp: gm['rpFeed'] = f_rp
            except Exception as e: perf['rankedError'] = f'{type(e).__name__}: {e}'[:200]
        try: pcs_fights.attach(games, feed_lines, bar_reads, perf.pop('_storm', []), loud, own_stats=own_reads)    # fights, ring damage
        except Exception as e: perf['fightsError'] = f'{type(e).__name__}: {e}'[:200]
        try: pcs_ammo.attach(games, perf.pop('_ammo', []), bar_reads)     # ammo, heals carried, low-ammo fights, out of heals
        except Exception as e: perf['ammoError'] = f'{type(e).__name__}: {e}'[:200]
        try: pcs_inventory.attach(games, perf.pop('_inventory', []))       # what the player carried at each inventory open
        except Exception as e: perf['inventoryError'] = f'{type(e).__name__}: {e}'[:200]
        try: screen_opens(games, perf.pop('_mapOpen', []))               # mapOpens, inventoryOpens
        except Exception as e: perf['opensError'] = f'{type(e).__name__}: {e}'[:200]
        try: pcs_highlights.attach(games, feed_lines, own_reads, bar_reads, pcs_highlights.parse_rules(A.highlights))   # key plays
        except Exception as e: perf['highlightsError'] = f'{type(e).__name__}: {e}'[:200]
        for i, gm in enumerate(games):       # ring console reveals in the feed: the squad knew the next ring early
            try: gm['ringIntel'] = HUD.ring_intel(feed_lines, gm['tStart'] - 60, games[i + 1]['tStart'] if i + 1 < len(games) else float('inf'))
            except Exception as e: perf['ringIntelError'] = f'{type(e).__name__}: {e}'[:200]
        try: pcs_ring.attach_reveals(games, ring_reads)     # the revealed ring as a green disc on the full map
        except Exception as e: perf['ringRevealError'] = f'{type(e).__name__}: {e}'[:200]
        try: pcs_mapicons.ring_checks(games)               # care packages against the ring ends + the revealed rings
        except Exception as e: perf['ringCheckError'] = f'{type(e).__name__}: {e}'[:200]
        try: pcs_ring.check_map_opens(games, [e['t'] for e in events if e['kind'] == 'map'])   # reveal -> map opened?
        except Exception as e: perf['ringMapError'] = f'{type(e).__name__}: {e}'[:200]
        try: pcs_bans.attach(games, perf.pop('_bans', []), HUD.STRETCH)    # legends banned before each game (Ranked Diamond+)
        except Exception as e: perf['bansError'] = f'{type(e).__name__}: {e}'[:200]
        try: pcs_recap.attach(games, perf.pop('_recap', []),   # end-of-game summary: real knocks, damage, survival...
                              (lambda a, b: recap_frames(path, a, b)) if kind == 'video' else None,
                              pcs_recap.MARGIN43 if HUD.STRETCH else pcs_recap.MARGIN)
        except Exception as e: perf['recapError'] = type(e).__name__     # the type only: its text can hold a path (review L3)
        if skip:            # the skipped games: a minimal entry each, no sound cue of theirs
            games = [minimal(g) if skipped(g) else g for g in games]
            if isinstance((audio or {}).get('cues'), dict):
                audio['cues'] = {k: drop_skipped(v, skip) if isinstance(v, list) else v for k, v in audio['cues'].items()}
            print(f'  {sum(1 for g in games if g.get("skipped"))} Wildcard game(s) left out (times and mode kept)', flush=True)
        if firing:
            mins = sum(s['t1'] - s['t0'] for s in firing) / 60
            print(f'  Firing Range: {len(firing)} stretch(es), {mins:.0f} min '
                  + ('kept for a test (--firing-range)' if A.firing_range else f'left out ({range_lines} feed line(s) dropped)'), flush=True)
        if feed_lines or rp_lines:
            json.dump({'scanner': VERSION, 'scannerBuild': build_stamp(), 'file':os.path.basename(path), 'recStart': st, 'lines': feed_lines,
                       **({'rpLines': rp_lines} if rp_lines else {})},
                      open(os.path.join(A.out, name + '.feed.json'), 'w'))
            print(f'  kill/event feed: {len(feed_lines)} lines saved to {name}.feed.json', flush=True)
        res = {'scanner': VERSION, 'scannerBuild': build_stamp(), 'file':os.path.basename(path), 'recStart': st, 'scannedAt': datetime.datetime.now().isoformat(timespec='seconds'),
               'events': len(events), 'perf': {k: (round(v, 1) if isinstance(v, float) else v) for k, v in perf.items()},
               'ringLabels': labels.export(), 'games': games}
        if skip: res['skippedGames'] = sum(1 for g in games if g.get('skipped'))
        if kind == 'video' and unsupported_verdict(shape, games, perf, firing, LAYOUT):
            mark_unsupported(res, shape)
        if firing:              # Firing Range stretches [{t0, t1, reads}]: left out of every game (kept with --firing-range)
            res['firingRange'] = firing
            res['perf']['feedLinesFiringRange'] = range_lines
            if A.firing_range: res['firingRangeKept'] = True
        if audio is not None: res['audio'] = audio
        op = os.path.join(A.out, name + '.scan.json')
        json.dump(res, open(op, 'w'), indent=1)
        if kind == 'video' and not A.keep_chunks: Resume(resume, path, [], ('', []), snap).clear()     # complete: the kept chunks go
        if HUD.CLIPS is not None:       # team server: the 60 fps windows no clip covered (the app cuts and sends them)
            json.dump({'windows': sorted(HUD.NEEDS)}, open(os.path.join(A.out, name + '.needs.json'), 'w'))
        print(f'  -> {len(games)} game(s): ' + '; '.join(f"{g['map']} drop={'yes' if g['drop'] else 'no'} harvesters={len(g['harvesters'])} ring phases={len(g.get('ring', []))} landing={'yes' if g.get('landing') else 'no'}" for g in games))
        print(f'  saved {op}')
        if perf.get('frames'):
            print(f"  time: {perf.get('wall', 0) / 60:.1f} min scanning ({perf['chunks']} chunks, {perf['workers']} at a time, decoder {perf['decoder']}); "
                  f"per keyframe {1000 * perf['decode'] / perf['frames']:.0f} ms decoding + {1000 * perf['analysis'] / perf['frames']:.0f} ms analysis "
                  f"(summed over chunks); 60 fps refinement {perf['refine']:.0f} s", flush=True)

if __name__ == '__main__':
    main()
