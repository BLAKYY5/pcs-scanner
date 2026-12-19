"""HUD readers for the PCS scanner: ring clock + label, debug overlay (POS / VEL), timeline building."""
import os, re, io, sys, json, base64, subprocess
import numpy as np
from PIL import Image

HERE = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))  # bundled data when frozen (PCS Scanner app)
DEC = []   # decoder options chosen by the scanner (GPU when available)
_SWFMT = {}

def sw_format(path, dec=None):
    """'format=<pix_fmt>,' to put first in the -vf chain when the GPU decodes, '' on the CPU.
    GPU decoders hand their frames over as NV12 (P010 for 10 bit), the CPU decoder as yuv420p. The decoded values are
    the same (AV1, HEVC and H.264 decoding is exact: 0 different YUV frames, 20 Nov 2026), but ffmpeg turns NV12 into
    RGB by another route than yuv420p: 84 % of the RGB values differed, by up to 51. Repacking the GPU's frames into
    the CPU decoder's format first (lossless) gives the CPU's RGB byte for byte, so a scan no longer depends on which
    decoder (or which GPU) read the recording."""
    dec = DEC if dec is None else dec
    if '-hwaccel' not in dec: return ''
    if path not in _SWFMT:
        try:
            fmt = subprocess.check_output(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=pix_fmt',
                                           '-of', 'csv=p=0', path], creationflags=0x08000000 if os.name == 'nt' else 0).decode().strip()
        except Exception: fmt = ''
        _SWFMT[path] = fmt if re.fullmatch(r'[a-z0-9_]+', fmt or '') else 'yuv420p'
    return f'format={_SWFMT[path]},'
_F = json.load(open(os.path.join(HERE, 'pcs_fonts.json')))
RING_T = {k: np.array(v) for k, v in _F['ring'].items()}
DBG_T = {k: np.array(v) for k, v in _F['dbg'].items() if k != '.'}
PRE_T = {k: np.array(v) for k, v in _F['pre'].items()}
RSLOTS = [(295, 313), (335, 353), (355, 373)]       # m : s s   (x at 2560 wide)
PSLOTS = [(203, 229), (231, 254), (280, 307), (307, 333)]   # pre-ring clock 'mm:ss' next to the round icon
SPEC_OFF = 85                                        # HUD drops 85 px while spectating
CROP = ''   # 'crop=w:h:x:y,' when the picture sits inside black bars (pcs_scan.layout_check): cut out before the scale
SOFT = False   # recording 1200 high or less (1080p...), scaled up: text is softer (pcs_scan.soft_text)
STRETCH = False   # 4:3 stretched recording (decided by the scanner): the 60 fps corner reads unsquash rows too
LOOSE = False   # set by the scanner for 4:3 stretched recordings (softer, rescaled text): looser text thresholds
NUMRX = re.compile(r'(?<![\d])(-?\d{1,6})[.?\-](\d\d)(?!\d)')
# map % = 50 + X/s , 50 - Y/s   (s = world units per 1 % of map); refined from calibration pairs later
# map % = cx + X/sx , cy - Y/sy  (fitted from 220 map opens: own arrow vs POS, Oct 2026)
CAL = {'WE': (914.2, 49.46, 885.1, 49.82), 'SP': (1024.1, 49.17, 1070.4, 50.63)}   # ED: below (game transform)

def _game_tx(pos_x, pos_y, scale):
    """The game's own minimap transform (px = (x - pos_x) / scale on its 4096 px minimap) as map %. The app's map
    pictures are framed like the game's minimap (checked Nov 2026: own-arrow / POS pairs on BM and ED, POI centres
    on the minimap pictures of BM, KC, SP)."""
    s = scale * 40.96
    return (s, -pos_x / s, s, pos_y / s)

# Broken Moon: the game transform, checked on 12 own-arrow / POS pairs from 3 games (Nov 2026): residual rms 0.75 % (x)
# and 0.48 % (y), mean offset under 0.3 %. A free fit on the same pairs moves the 9 known landings by 0.1 to 1.3 %.
CAL['BM'] = _game_tx(-45000, 43500, 21)
# E-District: the game transform since 16 Nov 2026 (coach's decision). On 13 own-arrow / POS pairs from 6 games
# (3, 4 Nov scans; 19 pairs built from the 3, 4, 15 Nov scans, 6 arrow outliers rejected) it fits better than the Oct fit: rms 0.33 % (x) / 0.49 % (y) against
# 0.74 / 0.69 %, mean offset under 0.1 % against 0.55 / 0.50 %. It moves points up to 3 % in x near the map edges;
# none of the 16 known ED landings (3, 4, 15 Nov) changes place. Old Oct fit: (902.9, 49.03, 861.1, 50.39).
CAL['ED'] = _game_tx(-43008, 43008, 21)
# Kings Canyon: the game transform only, no own-arrow pairs yet (the map's POI centres sit on the game minimap's
# buildings, so the framing matches). Its landings carry mapCalibrated = False until pairs confirm it.
# Olympus: left out (its minimap picture isn't identified, so the framing can't be checked); its game transform
# would be _game_tx(-52024, 48025, 22).
CAL['KC'] = _game_tx(-37541, 43886, 20)
CAL_UNCHECKED = {'KC'}

def minmax(s):
    """Per-pixel min and max over the colour channels, as int16. Same values as s.min(2) / s.max(2), but numpy's
    reduction over a 3-long last axis is slow (about 8x slower than combining the three channel planes)."""
    r, g, b = s[..., 0], s[..., 1], s[..., 2]
    return (np.minimum(np.minimum(r, g), b).astype(np.int16), np.maximum(np.maximum(r, g), b).astype(np.int16))

def white(s, lo=180):
    if LOOSE: lo = min(lo, 165)
    mn, mx = minmax(s)
    return (mn > lo) & ((mx - mn) < 50)

# ---------- ring clock ----------
def _glyph(m, T=RING_T, hmin=18, hmax=26):
    ys, xs = np.nonzero(m)
    if len(xs) < 20: return None
    g = m[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    if not (hmin <= g.shape[0] <= hmax): return None
    g = np.array(Image.fromarray((g * 255).astype(np.uint8)).resize((12, 18), Image.BILINEAR)) / 255.0
    sc = sorted((float(np.abs(g - t).mean()), d) for d, t in T.items())
    if sc[0][0] > (0.2 if LOOSE else 0.15) or sc[1][0] - sc[0][0] < 0.025: return None
    return int(sc[0][1])

def _runs(m, x0, x1, n):
    """Digit columns found from the text itself (stretched HUDs sit a few px off the fixed slots); the colon is dropped."""
    col = m[:, x0:x1].sum(0) > 0; runs = []; st = None
    for i, v in enumerate(list(col) + [False]):
        if v and st is None: st = i
        elif not v and st is not None:
            if i - st >= 5 and m[:, x0 + st:x0 + i].sum() >= 40: runs.append((x0 + st, x0 + i))
            st = None
    return runs if len(runs) == n else [(0, 0)] * n

def read_ring(a):
    for off in (0, SPEC_OFF):
        if white(a[441 + off:442 + off, 70:370]).mean() < 0.8: continue
        m = white(a[449 + off:478 + off, :400])     # the clock's columns only (digits to x 375, label from x 60)
        d = [_glyph(m[:, x0 - 2:x1 + 2]) for x0, x1 in RSLOTS]
        if None in d: return None
        sep = m[:, 314:336]
        if sep[10:18].sum() > 0:            # colon  -> m:ss (display rounds down)
            if d[1] > 5: return None
            v, fine = d[0] * 60 + d[1] * 10 + d[2], False
        elif sep[20:27].sum() > 0:          # point  -> s.cc (last 10 seconds)
            v, fine = d[0] + (d[1] * 10 + d[2]) / 100, True
        else: return None
        return {'v': v, 'fine': fine, 'spec': off > 0, 'lab': m[3:27, 60:290]}
    for off in (0, SPEC_OFF):               # before the ring is drawn: round icon (orange circle) + 'mm:ss'
        c = a[417 + off:465 + off, 131:179].astype(np.int16)
        orange = (c[..., 0] > 190) & (c[..., 1] > 90) & (c[..., 1] < 180) & (c[..., 2] < 90)
        reddish = (c[..., 0] > 110) & (c[..., 0] - c[..., 2] > 25) & (c[..., 0] - c[..., 1] > 25)   # later rounds: dull red ring
        cmn, cmx = minmax(c)
        icon = (cmn > 190) & ((cmx - cmn) < 40)
        ring_w = icon.sum()
        if orange.sum() < 30 and not (reddish.sum() >= 30 and ring_w >= 40) and not (LOOSE and ring_w >= 150): continue
        mn, mx = minmax(a[422 + off:460 + off, :400])     # the clock's columns only (digits to x 345)
        m = (mn > (165 if LOOSE else 190)) & ((mx - mn) < 40)
        d = [_glyph(m[:, x0:x1], PRE_T, 24, 34) for x0, x1 in (_runs(m, 195, 345, 4) if LOOSE else PSLOTS)]
        if None in d or d[2] > 5: return None
        return {'v': (d[0] * 10 + d[1]) * 60 + d[2] * 10 + d[3], 'fine': False, 'spec': off > 0, 'lab': icon, 'pre': True}
    return None

class Labels:
    """Clusters the ring label bitmaps ('ROUND 1 - CLOSING', ...) so Claude can read each one once."""
    def __init__(self): self.reps = []; self.n = []
    def id(self, m):
        if m.sum() < 30: return -1
        for i, r in enumerate(self.reps):
            if r.shape != m.shape: continue
            if (r ^ m).sum() / max(1, (r | m).sum()) < 0.18: self.n[i] += 1; return i
        self.reps.append(m.copy()); self.n.append(1); return len(self.reps) - 1
    def export(self):
        out = []
        for r, n in zip(self.reps, self.n):
            b = io.BytesIO(); Image.fromarray(np.where(r, 0, 255).astype(np.uint8)).save(b, 'PNG', optimize=True)
            out.append({'n': n, 'png': base64.b64encode(b.getvalue()).decode()})
        return out

# ---------- debug overlay (cl_showpos style: NAME / POS / ANG / VEL) ----------
_DBG_KEYS = list(DBG_T)
_DBG_STACK = np.stack([DBG_T[k] for k in _DBG_KEYS]) if DBG_T and len({v.shape for v in DBG_T.values()}) == 1 else None

def _dbg_line(m, y):
    s = ''
    cells = None
    if _DBG_STACK is not None and _DBG_STACK.shape[1:] == (9, 7) and m.shape[0] >= y + 9 and m.shape[1] >= 3 + 8 * 35 + 7:
        # every cell against every glyph in one go (was one Python loop per glyph: the debug overlay's biggest cost)
        cells = np.stack([m[y:y + 9, 3 + 8 * c:3 + 8 * c + 7] for c in range(6, 36)]).astype(np.int16)
        dist = (_DBG_STACK[None] != cells[:, None]).sum((2, 3))
    for c in range(6, 36):
        x = 3 + 8 * c; cell = m[y:y + 9, x:x + 7].astype(np.int16); n = int(cell.sum())
        if n == 0: s += ' '; continue
        if cells is not None:
            d = dist[c - 6]; lo = int(d.min())
            best = (lo, min(k for k, v in zip(_DBG_KEYS, d) if v == lo))      # same tie-break as min((dist, key))
        else:
            best = min((int((t != cell).sum()), k) for k, t in DBG_T.items())
        if best[0] <= 9: s += best[1]; continue
        if 1 <= cell[7:9, 1:5].sum() <= 4 and cell[:6].sum() <= 2: s += '.'; continue
        s += '-' if cell[3:6, 1:6].sum(1).max() >= 4 and cell[7:9].sum() <= 2 else '?'
    return s

# POS line: exactly three numbers from the line's start. The decimal point is often read as '-' or '?', the gap before
# a minus as '-'. Anything else unreadable makes the line unread instead of wrong (Nov 2026, checked against the
# minimap position): a '?' at the start is a lost minus sign or first digit (?1607 for 11607), a '?' inside the
# digits split a number (15?63 for 15863.63; -7?77-31-27333 for -7377.31 27333). Wrong POS reads 1.9 % -> 0.4 %, reads kept 89 % -> 83 %.
_POSN = r'(-?\d{1,6})[.\-?](\d\d)'
POSRX = re.compile(r'^ *' + _POSN + r'[ -]' + _POSN + r'[ -]' + _POSN + r'(?!\d)')   # a gap cell between the numbers

def read_dbg(a):
    m = white(a[40:110, 0:300], 170)
    p = POSRX.match(_dbg_line(m, 22))
    pos = [float(p.group(2 * i + 1) + '.' + p.group(2 * i + 2)) for i in range(3)] if p else None
    vel = [float(x + '.' + y) for x, y in NUMRX.findall(_dbg_line(m, 50))]
    return pos, (vel[0] if vel else None)

# Debug overlay on a 4:3 stretched recording (the coach's 15 Dec 2026 session: 1280 x 960 stretched, recorded at
# 2560 x 1440). The overlay is engine text drawn at the render size, so it follows neither HUD rule: in game its
# characters are 12.79 px apart (1.6 x the 16:9 cell) and 11 rows high (1.2 x), the POS line's glyphs from row 74, VEL's
# from row 108. With adaptive resolution the render size, and so the text, changes now and then (the dropship showed it
# smaller): such frames do not fit the grid and read as nothing, never as other numbers (POSRX / NUMRX refuse a line with
# a doubtful character). Glyphs: 11 x 11 grey cells from our own frames (pcs_banner.json 'dbg43'), matched by
# normalised correlation; '.' and '-' are the small marks (at most 3 rows), told apart by their height in the cell.
DBG43_X0, DBG43_PX, DBG43_CELL = 4.25, 12.79, 11
DBG43_ROWS = (74, 108)                  # top rows of the POS and VEL lines' glyphs
DBG43_MIN, DBG43_GAP = 0.8, 0.02        # correlation with the best glyph; lead over the second best
def _dbg43_table():
    t = BANNER_T.get('dbg43') or {}
    if not t: return [], None
    keys = sorted(t); S = np.array([[int(c, 16) * 17 for c in t[k]] for k in keys], np.float32)
    S -= S.mean(1, keepdims=True); S /= np.linalg.norm(S, axis=1, keepdims=True)
    return keys, S

def _dbg43_line(g, top):
    keys, S = DBG43_T
    s = ''; n = DBG43_CELL
    for k in range(6, 36):
        x = int(round(DBG43_X0 + DBG43_PX * k)); c = g[top:top + n, x:x + n]
        if c.shape != (n, n) or c.max() <= 120: s += ' '; continue
        hi = c > 120; ys = np.nonzero(hi)[0]
        if hi.sum() <= 24 and ys.max() - ys.min() <= 3:              # a small mark: decimal point (low) or minus
            s += '.' if ys.mean() >= 7 else '-'; continue
        v = c.ravel() - c.mean(); v /= np.linalg.norm(v) + 1e-6
        d = S @ v; o = np.argsort(-d)
        s += keys[o[0]] if d[o[0]] > DBG43_MIN and d[o[0]] - d[o[1]] > DBG43_GAP else '?'
    return s

def read_dbg43(a):
    """read_dbg for a 4:3 stretched recording, on the frame itself (not a remapped view)."""
    if DBG43_T[1] is None: return None, None
    g = minmax(a[DBG43_ROWS[0]:DBG43_ROWS[1] + DBG43_CELL, :int(DBG43_X0 + DBG43_PX * 36) + 1])[0].astype(np.float32)
    p = POSRX.match(_dbg43_line(g, 0))
    pos = [float(p.group(2 * i + 1) + '.' + p.group(2 * i + 2)) for i in range(3)] if p else None
    vel = [float(x + '.' + y) for x, y in NUMRX.findall(_dbg43_line(g, DBG43_ROWS[1] - DBG43_ROWS[0]))]
    return pos, (vel[0] if vel else None)

# ---------- timeline ----------
def _end(pts):
    """pts: [(t, v, fine)]. m:ss shows floor(remaining) -> end in [t+v, t+v+1]; s.cc -> end = t+v (+-0.02)."""
    if not pts: return None, 0
    fine = [t + v for t, v, f in pts if f]
    if len(fine) >= 2: return float(np.median(fine)), 0.02
    lo = np.array([t + v - (0.02 if f else 0) for t, v, f in pts]); hi = np.array([t + v + (0.02 if f else 1) for t, v, f in pts])
    best = (-1, 0.0, 0.0)
    for c in np.unique(np.r_[lo, hi]):
        n = int(((lo <= c + 1e-6) & (hi >= c - 1e-6)).sum())
        if n > best[0]: best = (n, c, c)
        elif n == best[0]: best = (n, best[1], c)
    return (best[1] + best[2]) / 2, (best[2] - best[1]) / 2

def ring_segments(samples):
    """samples: [t, lab, v, spec, x, y, z, vel, fine]. A phase = run of frames whose (t + v) stays constant.
    endsAt uses your own view; spectating is delayed, so it is only used when nothing else was seen."""
    R = [(s[0], s[1], s[2], s[3], s[8], s[9] if len(s) > 9 else False) for s in samples if s[2] is not None]
    segs = []
    for t, lab, v, spec, fine, pre in R:
        k = t + v
        if segs and abs(k - segs[-1]['k']) < 2.5 and t - segs[-1]['last'] < 120 and segs[-1]['pre'] == pre:
            g = segs[-1]
        else:
            g = {'k': k, 'pts': [], 'labs': {}, 'first': t, 'firstV': v, 'last': t, 'pre': pre}; segs.append(g)
        g['pts'].append((t, v, fine, spec)); g['labs'][lab] = g['labs'].get(lab, 0) + 1; g['last'] = t
        g['k'] = float(np.median([a + b for a, b, _, _ in g['pts']]))
    out = []
    for g in segs:
        if len(g['pts']) < 3: continue
        own = [(t, v, f) for t, v, f, sp in g['pts'] if not sp]
        spc = [(t, v, f) for t, v, f, sp in g['pts'] if sp]
        e, err = _end(own) if own else _end(spc)
        es, _ = _end(spc)
        r = {'style': 'roundIcon' if g['pre'] else 'bar', 'label': max(g['labs'], key=g['labs'].get), 'firstSeen': round(g['first'], 2), 'firstV': g['firstV'],
             'lastSeen': round(g['last'], 2), 'endsAt': round(e, 2), 'endsAtErr': round(err, 2), 'samples': len(g['pts']),
             'fromSpectate': not own}
        if own and spc and es is not None: r['spectateLag'] = round(es - e, 2)
        out.append(r)
    return out

def clean_pos(samples):
    """The minus sign is the most fragile glyph (thin line, bright skies). For x and y, take the sign most
    neighbours (+-5 samples, similar magnitude) agree on; not within 3000 units of 0, where the player can really be
    on either side (a landing at x 748 was turned to -748)."""
    P = [s for s in samples if s[4] is not None]
    for k in (4, 5):
        signs = [1 if s[k] >= 0 else -1 for s in P]
        for i in range(len(P)):
            a = abs(P[i][k]); vote = 0
            if a < 3000: continue        # near 0 the player really crosses between signs: the neighbours can't tell
            for j in range(max(0, i - 5), min(len(P), i + 6)):
                if j != i and abs(abs(P[j][k]) - a) < 3000: vote += signs[j]
            if vote and (1 if vote > 0 else -1) != signs[i]: P[i][k] = -P[i][k]
    return samples

def landing(samples, t0):
    """Own view only. On the dropship VEL reads 0.00; jumping makes it > 0; free fall > 600.
    exit = first moving sample of the run that leads into free fall; touchdown = height stops dropping.
    VEL counts from frames whose POS line was not read too (the POS reader refuses doubtful lines)."""
    P = [(s[0], s[4], s[5], s[6], s[7]) for s in samples if s[0] >= t0 and not s[3] and (s[4] is not None or s[7] is not None)]
    if sum(1 for p in P if p[1] is not None) < 4: return None
    fall = next((i for i in range(1, len(P)) if (P[i][4] or 0) > 600), None)
    if fall is None: return None
    ex = fall
    while ex > 0 and (P[ex - 1][4] is None or P[ex - 1][4] > 50): ex -= 1   # unreadable speed: keep walking back
    Z = [i for i in range(fall, len(P)) if P[i][1] is not None]            # touchdown: frames with a position
    land = None
    for a, b in zip(Z, Z[1:]):
        dz = (P[b][3] - P[a][3]) / max(P[b][0] - P[a][0], 0.2)
        if dz > -60 and (P[a][4] or 0) < 600: land = a; break
    if land is None: return None
    prev = max((i for i in range(land) if P[i][1] is not None), default=land)
    return {'exitWindow': [round(P[ex - 1][0], 2) if ex > 0 else None, round(P[ex][0], 2)], 'exitAt': round(P[ex][0], 2),
            'exitZ': P[ex][3], 'landWindow': [round(P[prev][0], 2), round(P[land][0], 2)], 'landedAt': round(P[land][0], 2),
            'x': P[land][1], 'y': P[land][2], 'z': P[land][3]}

# Scan on the team server (a keyframes-only copy of the recording, see clip_for): the 60 fps reads below need the
# frames between keyframes, so they come from short clips the player's app cuts (stream copy) and sends afterwards.
CLIPS = None   # folder of those clips (None = an ordinary scan of the whole recording)
NEEDS = []     # windows [a, b] a 60 fps read wanted while no clip covered it (sent back to the app)
_clip_list = None

def _start_time(f):
    o = subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'format=start_time,duration', '-of', 'csv=p=0', f],
                                creationflags=0x08000000 if os.name == 'nt' else 0)
    return tuple(float(x) for x in o.decode().strip().split(',')[:2])

def _clips(path):
    """[(clip, start, end)] in the recording's own time (0 = its first frame), cut with -copyts from the recording."""
    global _clip_list
    if _clip_list is None:
        _clip_list = []
        try: base = _start_time(path)[0]          # the keyframes-only copy keeps the recording's times (-copyts)
        except Exception: base = 0.0
        for n in sorted(os.listdir(CLIPS)) if CLIPS and os.path.isdir(CLIPS) else []:
            if not n.lower().endswith(('.mp4', '.mkv', '.mov')): continue
            f = os.path.join(CLIPS, n)
            try:
                st, du = _start_time(f)
                _clip_list.append((f, st - base, st - base + du))
            except Exception:
                continue
    return _clip_list

def clip_for(path, a, b):
    """The clip (path, start in recording time) holding every frame from a to b, or None: the window goes to NEEDS.
    A clip is cut with -copyts, so its times are the recording's; '-ss x' on it seeks to start + x, and the decoder
    starts from the same keyframe as on the whole recording: the frames are the same."""
    for f, st, en in _clips(path):
        if st <= max(0, a) and en >= b: return f, st
    if [round(a, 3), round(b, 3)] not in NEEDS: NEEDS.append([round(a, 3), round(b, 3)])
    return None

def _corner(path, a, b, W=2560, H=1440, cw=420, ch=570):
    """Every frame (60 fps) between a and b, top-left corner only (debug overlay + ring clock live there)."""
    src, ss = path, max(0, a)
    if CLIPS is not None:
        c = clip_for(path, a, b)
        if c is None: return
        src, ss = c[0], max(0, a) - c[1]
    cmd = ['ffmpeg', '-v', 'error'] + DEC + ['-ss', f'{ss:.3f}', '-i', src, '-t', f'{b - a:.3f}',
           '-vf', sw_format(src) + CROP + (f'scale={W}:{H},crop={cw}:{round(ch * 0.75)}:0:0,scale={cw}:{ch}:flags=neighbor' if STRETCH else f'scale={W}:{H},crop={cw}:{ch}:0:0'),
           '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-']
    raw = subprocess.run(cmd, capture_output=True, timeout=180).stdout
    n = cw * ch * 3
    for i in range(0, len(raw) - n + 1, n):
        yield max(0, a) + (i // n) / 60.0, np.frombuffer(raw[i:i + n], np.uint8).reshape(ch, cw, 3)

def _topleft(path, a, b):
    out = []
    for t, f in _corner(path, a, b, ch=110, cw=300):
        p, v = read_dbg(f); out.append((t, p, v))
    return out

def refine_phases(path, segs, samples):
    """Frame-exact first appearance of each ring phase (search between the previous keyframe and the first sighting)."""
    ts = [s[0] for s in samples]
    for r in segs[:1]:   # only the R1 timer (game clock anchor); later phases are pinned by their countdown end times
        prev = [t for t in ts if t < r['firstSeen']]
        if not prev or r['firstSeen'] - prev[-1] > 3: continue
        try:
            for t, f in _corner(path, prev[-1], r['firstSeen'] + 0.02):
                rg = read_ring(f)
                if rg and abs((t + rg['v']) - (r['firstSeen'] + r['firstV'])) < 2.5:
                    r['appearedAt'] = round(t, 3); break
        except Exception:
            pass
    return segs

def refine_landing(path, ld):
    """Decode every frame (60 fps) inside the two keyframe windows: frame-exact jump and touchdown."""
    try:
        a, b = ld['exitWindow']
        if a is not None:
            fr = [(t, p, v) for t, p, v in _topleft(path, a, b + 0.05) if p and v is not None]
            for i in range(len(fr) - 6):          # jump = horizontal speed > 0 and stays > 0 (ignores 1-frame spikes)
                if all(fr[k][2] > 0.5 for k in range(i, i + 6)):
                    ld['exitAtExact'] = round(fr[i][0], 3)
                    k = i - 1                      # dropship hovering at the drop-off: height steady before the jump
                    k = i - 3
                    while k > 0 and abs(fr[k][1][2] - fr[k - 1][1][2]) < 1.2: k -= 1
                    if k < i - 6: ld['shipStoppedAt'] = round(fr[k][0], 3)
                    break
        a, b = ld['landWindow']
        fr = [(t, p[2]) for t, p, v in _topleft(path, a, b + 0.6) if p]
        for i in range(len(fr) - 4):
            if all(fr[k + 1][1] - fr[k][1] > -1.5 for k in range(i, i + 4)):
                ld['landedAtExact'] = round(fr[i][0], 3); break
    except Exception as e:
        ld['refineError'] = str(e)[:80]
    return ld

def to_map(mp, x, y):
    c = CAL.get(mp)
    return (round(c[1] + x / c[0], 2), round(c[3] - y / c[2], 2)) if c else None

# ---------- ring schedule (seconds after round 1 starts closing), measured Oct 2026 ----------
_OFF_WE_ED = [('C', 1, 264.3), ('W', 2, 388.4), ('C', 2, 489.9), ('W', 3, 583.8), ('C', 3, 630.4), ('W', 4, 724.9),
              ('C', 4, 776.6), ('W', 5, 855.5), ('C', 5, 912.5), ('W', 6, 975.0)]
_OFF_SP = [('C', 1, 281.6), ('W', 2, 405.5), ('C', 2, 525.1), ('W', 3, 619.0), ('C', 3, 682.8), ('W', 4, 776.8),
           ('C', 4, 828.9), ('W', 5, 907.9)]
# Broken Moon, measured Dec 2026 on our own scans (ring clock reads, 35 BM games of 15 Oct - 14 Dec, ranked + pubs:
# 64 phases after round 1, 63 within 1 s of these, all within 2 s; pubs and ranked the same). The ring timings are
# not in the game's files (they come with the playlist the game downloads), so recordings are the source, as for
# the other maps.
_OFF_BM = [('C', 1, 271.5), ('W', 2, 396.0), ('C', 2, 511.0), ('W', 3, 605.0), ('C', 3, 651.9), ('W', 4, 746.0),
           ('C', 4, 798.3), ('W', 5, 877.0), ('C', 5, 932.0), ('W', 6, 996.0)]
SCHED = {'WE': _OFF_WE_ED, 'ED': _OFF_WE_ED, 'SP': _OFF_SP, 'BM': _OFF_BM}

def number_rounds(segs, mp):
    """Round number + kind for each ring phase: matched to the map's schedule from the round-1 anchor
    (so a missed phase never shifts the numbering). Falls back to counting when no anchor was seen."""
    off = SCHED.get(mp, _OFF_WE_ED)
    w1 = next((r for r in segs if r['style'] == 'roundIcon' and r['firstV'] >= 60), None)
    rnd = 0
    for r in segs:
        kind = 'wait' if r['style'] == 'roundIcon' else 'closing'
        r['kind'] = kind
        if w1 is not None:
            if r is w1: r['round'] = 1; continue
            rel = r['endsAt'] - w1['endsAt']
            cand = [(abs(rel - o), n) for k, n, o in off if (k == 'W') == (kind == 'wait')]
            best = min(cand) if cand else (99, 0)
            if best[0] <= 6: r['round'] = best[1]; continue
            r['round'] = None; r['offSchedule'] = round(rel, 1); continue
        if kind == 'wait': rnd += 1
        r['round'] = rnd or None
    return segs

def restart_cuts(samples, segs, mp):
    """Times where a new game starts without a drop screen: >25 s without HUD + position jump, and the next
    ring phase does not fit the current game's schedule (respawns keep the same ring clock).
    A new game's ring clock starts with round 1's countdown, read in the player's own view (he is alive at the
    start): the next phase must be one (round icon, 60 s or more left, not only seen while spectating). After the
    player's death the overlay goes quiet, then shows a teammate's position (a jump) and a later phase of the same
    game while spectating; on Broken Moon, which then had no schedule of its own here, that phase never fit the
    World's Edge timings, and one ranked game was cut in two (14 Dec 2026: the recap of game 1 landed in a "game 2")."""
    offs = [0.0] + [o for _, _, o in SCHED.get(mp, _OFF_WE_ED)]
    P = [x for x in samples if x[4] is not None]
    anchor = next((r['endsAt'] for r in segs if r['style'] == 'roundIcon' and r['firstV'] >= 60), None)
    cuts = []
    for i in range(1, len(P)):
        if not (P[i][0] - P[i - 1][0] > 25 and abs(abs(P[i][4]) - abs(P[i - 1][4])) + abs(abs(P[i][5]) - abs(P[i - 1][5])) > 5000): continue
        nxt = next((r for r in segs if r['firstSeen'] > P[i][0]), None)
        if nxt is None or anchor is None: continue
        if nxt['style'] != 'roundIcon' or nxt['firstV'] < 60 or nxt.get('fromSpectate'): continue
        if min(abs(nxt['endsAt'] - anchor - o) for o in offs) > 4:
            cuts.append(P[i - 1][0] + 1); anchor = nxt['endsAt']
    return cuts

# ---------- weapon icon of a kill line ----------
def weapon_file():
    """The private weapon icons file: where PCS_WEAPON_ICONS says, else the app's data folder, else next to the scanner."""
    data = os.environ.get('PCS_DATA_DIR')
    for p in (os.environ.get('PCS_WEAPON_ICONS'), os.path.join(data, 'pcs_weapons.npz') if data else None, os.path.join(HERE, 'pcs_weapons.npz')):
        if p and os.path.exists(p): return p
    return None
WEAPON_NAMES = {'r97': 'R-99', 'r45': 'RE-45', 'r301': 'R-301', 'energy_ar': 'Havoc', 'g7': 'G7 Scout', 'bow': 'Bocek',
                'lstar': 'L-STAR', 'car': 'CAR', '3030repeater': '30-30 Repeater', 'eva8': 'EVA-8', 'hemlock': 'Hemlok',
                'sniper': 'Kraber', 'dragon': 'Rampage', 'p2020': 'P2020', 'p2020_akimbo_active': 'Dual P2020',
                'mozambique_akimbo_active': 'Dual Mozambique', 'wingman_akimbo_active': 'Dual Wingman'}

class Weapons:
    """Names the weapon icon in a kill-feed line by comparing it with the game's own icons.
    The icons come from a private file (pcs_weapons.npz: one small grey picture per weapon, at the size and
    orientation the feed draws them on a 2560-wide frame). The file is built from the game's files on the coach's
    PC and is not part of the public repo; without it no weapon is read and the scan is otherwise unchanged.
    Measured on real lines: a line with a weapon scores >= 0.86, a line without one <= 0.69."""
    FH, FW = 64, 704          # working canvas: one feed line with margin
    MIN = 0.80                # accept above this
    STD = 15.0                # a flat background must not look like a match
    def __init__(self, path=None):
        self.T = []
        try:
            z = np.load(path or weapon_file())
            for n in z.files:
                if n.startswith('legend_'): continue        # legend portraits live in the same file (see Legends)
                t = z[n].astype(np.float32); tz = t - t.mean(); pad = np.zeros((self.FH, self.FW), np.float32)
                if t.shape[0] > self.FH or t.shape[1] > self.FW: continue
                pad[:t.shape[0], :t.shape[1]] = tz
                self.T.append((n, t.shape, float(np.sqrt((tz * tz).sum())) + 1e-6, np.conj(np.fft.rfft2(pad))))
        except Exception: self.T = []
    @staticmethod
    def _integral(a):
        return np.pad(a, ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    @staticmethod
    def _box(a, h, w, c=None):
        """Sums of every h x w window of a; c: a's integral image (_integral), computed once for all icons."""
        if c is None: c = Weapons._integral(a)
        return c[h:, w:] - c[:-h, w:] - c[h:, :-w] + c[:-h, :-w]
    def match(self, rgb):
        """rgb: one feed line at full size (rows x cols x 3). -> None or {'weapon', 'score', 'x', 'y', 'w', 'h'}."""
        if not self.T: return None
        g = np.asarray(rgb, np.float32).min(2)[:self.FH, :self.FW]     # white icon stays bright, coloured names drop
        H, Wd = g.shape; c = np.zeros((self.FH, self.FW), np.float64); c[:H, :Wd] = g
        G = np.fft.rfft2(c); best = None; good = []
        I1 = self._integral(c[:H, :Wd]); I2 = self._integral(c[:H, :Wd] ** 2)     # once per line, not per icon
        for n, (th, tw), tn, F in self.T:
            if th > H or tw > Wd: continue
            # = np.fft.irfft2(G * F, s=(FH, FW))[:H - th + 1, :Wd - tw + 1], with numpy's own two steps (irfftn: ifft
            # down the columns, then irfft along the rows) and the second step only on the rows kept: same numbers,
            # about a third less work (the weapon match was the scan's biggest reader cost).
            num = np.fft.irfft(np.fft.ifft(G * F, self.FH, 0)[:H - th + 1], self.FW, 1)[:, :Wd - tw + 1]
            k = th * tw; S = self._box(None, th, tw, I1); S2 = self._box(None, th, tw, I2)
            sc = num / (np.sqrt(np.maximum(S2 - S * S / k, k * self.STD ** 2)) * tn)
            i = int(sc.argmax()); y, x = divmod(i, sc.shape[1])
            r = {'weapon': n, 'score': float(sc[y, x]), 'x': x, 'y': y, 'w': tw, 'h': th}
            if r['score'] >= self.MIN: good.append(r)
            if best is None or r['score'] > best['score']: best = r
        if not best or best['score'] < self.MIN: return None
        # A dual-wield icon is the single one drawn twice, so the single icon also fits a dual line (and can score
        # a hair higher). When a clearly bigger icon fits the same spot almost as well, it is the bigger one.
        for r in sorted(good, key=lambda r: -r['w'] * r['h']):
            if r['w'] * r['h'] >= 1.4 * best['w'] * best['h'] and r['score'] >= best['score'] - 0.06 \
               and r['x'] <= best['x'] + 2 and r['x'] + r['w'] >= best['x'] + best['w'] - 2: return r
        return best

def red_arrow(rgb, x0, x1):
    """The red down arrow the feed draws between the weapon and the victim (columns x0..x1 of a line)."""
    p = np.asarray(rgb, np.int16)[:, max(0, x0):max(0, x1)]
    return int(((p[..., 0] > 170) & (p[..., 1] < 110) & (p[..., 2] < 110)).sum()) >= 25

# ---------- who is on each side of a kill line ----------
# Around the weapon icon a kill line reads:  killer  [weapon]  marker  victim.
# Marker: red arrow = knock, gold skull = kill whose last bullet was a headshot, nothing = kill (Blakey, Nov 2026);
# in ranked, kills that give RP show the victim's rank badge there, with '+N RP' after the name (kept as 'rank').
# Names of our squad are drawn in the squad colours (orange, green, teal...), everyone else in white: that tells
# "ours" from "theirs" without reading the name, in any alphabet.
def _feed_masks(a):
    r, g, b = a[..., 0], a[..., 1], a[..., 2]; mx = a.max(2); mn = a.min(2)
    white = (mn > 195) & (mx - mn < 50)
    red = (r > 170) & (g < 110) & (b < 110)
    col = (mx > 165) & ((mx - mn) > 0.38 * mx) & ~red
    gold = (r > 190) & (g > 130) & (g < 215) & (b < 120)
    return white, red, col, gold

def _gap_runs(c, gap):
    out = []; s = l = None
    for x in np.nonzero(c)[0]:
        if s is None: s = l = x
        elif x - l > gap: out.append((int(s), int(l) + 1)); s = l = x
        else: l = x
    if s is not None: out.append((int(s), int(l) + 1))
    return out

def _hue(p):
    """Median hue in degrees of the pixels p (n x 3)."""
    p = p.astype(np.float32); mx = p.max(1); mn = p.min(1); d = np.maximum(mx - mn, 1e-3)
    r, g, b = p[:, 0], p[:, 1], p[:, 2]
    h = np.where(mx == r, ((g - b) / d) % 6, np.where(mx == g, (b - r) / d + 2, (r - g) / d + 4)) * 60
    return float(np.median(h))

SQUAD_HUES = (('orange', 20, 58), ('green', 58, 105), ('teal', 150, 195), ('blue', 195, 250), ('purple', 250, 320))
NAME_WHITE = 0.08      # a squad name has (almost) no white letters: at most this share of its ink is white

def _name(seg, white, col, run):
    """One word of a name -> None (too little to say), {'side': 'other'} or {'side': 'squad', 'hue', 'color'}.
    The colour must be the letters' own, not the background's: the feed's plate is see-through, so on a bright orange,
    yellow, red, blue or purple screen the background between and around white letters passes the colour test and
    outnumbers them (about 1 in 30 new Ranked kill lines read an enemy as ours, 20 Nov 2026). The game draws a name
    either white or in its squad colour, never both: a word with white letters is not a squad name (squad names read
    on our recordings: at most 5 % white ink; white names over coloured screens: 9 to 40 %)."""
    s, e = run; w = int(white[:, s:e].sum()); c = int(col[:, s:e].sum())
    if w + c < 40: return None
    if c > 0.6 * (w + c):
        if w > NAME_WHITE * (w + c): return None              # white letters: the colour is the screen behind them
        h = _hue(seg[:, s:e][col[:, s:e]])
        return {'side': 'squad', 'hue': round(h), 'color': next((n for n, lo, hi in SQUAD_HUES if lo <= h < hi), 'other')}
    if w > 0.6 * (w + c): return {'side': 'other'}
    return None

def kill_parts(rgb, wp, rank=None):
    """rgb: a feed line at full size; wp: the weapon found in it (Weapons.match); rank: what rp_parts found in a
    Ranked kill line ending in '+N RP' ({'rpX', 'badgeX'}), or None.
    -> {'marker': 'arrow' | 'skull' | 'other' | None, 'killer': ..., 'victim': ...} (names as in _name).
    A Ranked line that gives us RP reads '[badge] killer [weapon] [badge] victim +N RP': the victim's badge sits where
    the arrow / skull would be, and the green '+N RP' follows the name. Both are left out of the victim's name (its
    shape must match the same line captured before the RP showed), and the badge never counts as a coloured name
    (it is blue / teal, like a squad name: both sides read 'squad' and the kill was dropped)."""
    a = np.asarray(rgb, np.int16); y0 = max(0, wp['y'] - 6); y1 = min(a.shape[0], wp['y'] + wp['h'] + 6)
    out = {'marker': None, 'killer': None, 'victim': None}
    xs = wp['x'] + wp['w'] - 2; xe = a.shape[1]
    if rank and rank.get('rpX') is not None and rank['rpX'] > xs: xe = max(xs + 1, rank['rpX'] - 3)
    seg = a[y0:y1, xs:xe]; white, red, col, gold = _feed_masks(seg); anyt = white | red | col
    R = _gap_runs(anyt.sum(0) >= 2, 9); k = 0
    bx = None if not rank or rank.get('badgeX') is None else rank['badgeX'] - xs
    if bx is not None and -4 <= bx <= 60:
        # the victim's badge: every run it touches goes (a badge and the name can touch at the 9 px gap)
        keep = []
        for s, e in R:
            if e <= bx - 2:                            # between the weapon and the badge: a gold skull (headshot) or nothing
                n = max(1, int(anyt[:, s:e].sum()))
                if e - s >= 18 and gold[:, s:e].sum() >= 0.45 * n: out['skull'] = True
            elif s >= bx + 30: keep.append((s, e))
            elif e > bx + 30 + 2:                      # the name glued to the badge: keep the name's part, from its ink
                keep += [(bx + 30 + s2, bx + 30 + e2) for s2, e2 in _gap_runs(anyt[:, bx + 30:e].sum(0) >= 2, 9)]
        R = keep; out['marker'] = 'rank'
    elif R and R[0][0] <= 45:
        s, e = R[0]; n = max(1, int(anyt[:, s:e].sum())); w = e - s
        ys = np.nonzero(anyt[:, s:e].sum(1) >= 2)[0]; h = int(ys[-1] - ys[0] + 1) if len(ys) else 0
        if w <= 22 and red[:, s:e].sum() >= 0.5 * n: out['marker'] = 'arrow'; k = 1
        elif 22 <= w <= 40 and h >= 28 and gold[:, s:e].sum() >= 0.45 * n: out['marker'] = 'skull'; k = 1
        elif w <= 22 and white[:, s:e].sum() < 0.3 * n: out['marker'] = 'rank'; k = 1
    if out['marker'] is None:      # a line that is fading out: the arrow is only a pale red smear before the name
        z = seg[:, 16:52]      # red, not the orange of a squad name: green well under red
        soft = (z[..., 0] > 120) & (z[..., 0] - np.maximum(z[..., 1], z[..., 2]) > 60) & (z[..., 1] < 0.56 * z[..., 0])
        cols = soft.sum(0) >= 3
        if soft.sum() >= 40 and 5 <= int(cols.sum()) <= 24 and not (white[:, 16:52] & ~soft).sum() > 60:
            out['marker'] = 'arrow'; R = [r for r in R if r[0] >= 46] if R and R[0][0] < 46 else R; k = 0
    if len(R) > k and R[k][0] <= 115:
        out['victim'] = _name(seg, white, col, R[k]); out['victimSig'] = _sig(white | col, R[k:], +1)
    seg = a[y0:y1, :max(0, wp['x'] + 2)]; white, red, col, gold = _feed_masks(seg)
    R = _gap_runs((white | col).sum(0) >= 2, 9)
    if R and seg.shape[1] - R[-1][1] <= 45:
        out['killer'] = _name(seg, white, col, R[-1]); out['killerSig'] = _sig(white | col, R, -1)
    return out

def rp_parts(rgb):
    """rgb: a feed line at full size. A Ranked kill line that gives us RP ends in a green '+N RP' and shows the
    victim's rank badge before the victim's name (pcs_ranked reads both). -> None, or {'rp': N, 'rpX': where the
    green text starts, 'badgeX': the victim's badge or None, 'badgeY'}."""
    import pcs_ranked as PR
    a = np.asarray(rgb)
    rp = PR.feed_rp(a)
    if rp is None: return None
    g = PR._green(a); cols = np.nonzero(g.sum(0) >= 2)[0]
    if not len(cols): return None
    x = int(cols[-1])
    for c in cols[::-1]:                     # the green cluster at the right end ('+', digits, 'RP')
        if x - c > 24: break              # green only: the white name before it never joins
        x = int(c)
    vb = PR.victim_badge(a)
    out = {'rp': rp, 'rpX': x, 'badgeX': None, 'badgeY': None}
    if vb and vb[0] < x - 20: out['badgeX'], out['badgeY'] = int(vb[0]), int(vb[1])
    return out

def green_end(rgb):
    """Where a green text block at the right end of a feed line starts ('+N RP' whose number was not read: fading, or
    'All Previous Kill Points Increased' growing it), or None. Only to keep it out of the victim's name shape."""
    a = np.asarray(rgb, np.int16); r, gg, b = a[..., 0], a[..., 1], a[..., 2]
    # the RP green (~70, 245, 80), not a lime squad name (~150, 215, 60): red stays low
    g = (gg > 150) & (r < 130) & (b < 130) & (gg - r > 80)
    cols = np.nonzero(g.sum(0) >= 2)[0]
    if len(cols) < 12 or int(g.sum()) < 60: return None
    x = int(cols[-1])
    for c in cols[::-1]:
        if x - c > 24: break
        x = int(c)
    return x if cols[-1] - x <= 120 else None

def rp_kill(rgb, rank):
    """A Ranked kill line with no weapon icon ('[Bleed Out]', '[Finisher]', an ability) that gives us RP: only our
    squad's kills give RP, so it is our kill. Needs the green '+N RP' read and the victim's badge found.
    -> {'killer': {'side': 'squad', 'hue'?, 'color'?}, 'victim': {'side': 'other'}, 'victimSig', 'killerSig'?} or None."""
    import pcs_ranked as PR
    if not rank or rank.get('badgeX') is None: return None
    a = np.asarray(rgb, np.int16); bx, rx = rank['badgeX'], rank['rpX']
    by = rank.get('badgeY') or 0; y0 = max(0, by - 2); y1 = min(a.shape[0], by + 30)
    seg = a[y0:y1, bx + 30:max(bx + 31, rx - 3)]; white, red, col, gold = _feed_masks(seg)
    R = _gap_runs((white | col).sum(0) >= 2, 9)
    if not R: return None
    out = {'killer': {'side': 'squad'}, 'victim': _name(seg, white, col, R[0]) or {'side': 'other'},
           'victimSig': _sig(white | col, R, +1)}
    if out['victim'].get('side') != 'other': return None          # a victim in colour: not an enemy kill line
    h = PR.killer_hue(np.asarray(rgb), bx)
    c = None if h is None else next((n for n, lo, hi in SQUAD_HUES if lo <= h < hi), None)
    if c: out['killer'] = {'side': 'squad', 'hue': round(h), 'color': c}
    return out

def _sig(mask, R, direction):
    """Shape of a whole name (its words, up to the first wide gap) as 36 hex digits: the same name gives nearly the
    same digits, so one line captured twice (the feed scrolls and fades) can be recognised. Not readable text."""
    R = list(R) if direction > 0 else list(R)[::-1]; x0, x1 = R[0]
    for s, e in R[1:]:
        if (s - x1 if direction > 0 else x0 - e) > 26 or (max(e, x1) - min(s, x0)) > 300: break
        x0, x1 = min(x0, s), max(x1, e)
    m = mask[:, x0:x1]; ys = np.nonzero(m.sum(1) >= 2)[0]
    if len(ys) < 4 or x1 - x0 < 8: return None
    m = m[ys[0]:ys[-1] + 1]
    bits = np.array(Image.fromarray((m * 255).astype(np.uint8)).resize((24, 6), Image.BILINEAR)) > 60
    return '%036x' % int(''.join('1' if b else '0' for b in bits.ravel()), 2)

def _same_sig(a, b):
    if not a or not b: return a == b
    return bin(int(a, 16) ^ int(b, 16)).count('1') <= 26          # of 144 points

def feed_stats(lines, t0, t1, squad=None):
    """What the kill lines between t0 and t1 say about our squad: knocks and kills we made, times we went down.
    squad (the slots read on the game's legend select screen, each with the hue of its colour): the feed writes
    each squad member's name in that same colour, so the counts are also given per player in 'players'."""
    s = {'squadKnocks': 0, 'squadKills': 0, 'squadKnocked': 0, 'squadKilled': 0, 'headshotKills': 0}
    P = [{'slot': q['slot'], 'legend': q.get('legend'), 'self': bool(q.get('self')), 'knocks': 0, 'kills': 0, 'knocked': 0,
          'killed': 0, 'headshotKills': 0, '_h': q['hue']} for q in (squad or []) if q.get('hue') is not None]
    def who(side):
        h = (side or {}).get('hue')
        if h is None or not P: return None
        d = [min(abs(h - q['_h']), 360 - abs(h - q['_h'])) for q in P]
        return P[int(np.argmin(d))] if min(d) <= 20 else None
    seen = []
    for l in lines:
        if not (t0 <= l['t'] < t1) or 'event' not in l: continue
        k = (l.get('killer') or {}).get('side'); v = (l.get('victim') or {}).get('side')
        if k == 'squad' and v == 'squad': continue          # firing range / friendly fire: not a fight
        if k != 'squad' and v != 'squad': continue
        # the feed scrolls and fades, so one line is often captured two or three times: count it once
        if any(l['t'] - p['t'] < 25 and p['event'] == l['event'] and p.get('weapon') == l.get('weapon')
               and _same_sig(p.get('killerSig'), l.get('killerSig')) and _same_sig(p.get('victimSig'), l.get('victimSig')) for p in seen):
            continue
        seen.append(l)
        knock = l['event'] == 'knock'
        if k == 'squad':
            s['squadKnocks' if knock else 'squadKills'] += 1; q = who(l.get('killer'))
            if l.get('headshot'): s['headshotKills'] += 1
            if q:
                q['knocks' if knock else 'kills'] += 1
                if l.get('headshot'): q['headshotKills'] += 1
        if v == 'squad':
            s['squadKnocked' if knock else 'squadKilled'] += 1; q = who(l.get('victim'))
            if q: q['knocked' if knock else 'killed'] += 1
    if P: s['players'] = [{k_: v_ for k_, v_ in q.items() if k_ != '_h'} for q in P]
    return s

# ---------- kill feed / event feed (top right): every new line saved once, read by Claude at import ----------
class Feed:
    """Lines of the feed under 'squads left' (kills, knocks, shield breaks, pings, squad eliminations,
    kill leader). Each new line is kept once as a small colour JPEG + time; text is read at import.
    A line that shows a weapon icon also gets 'weapon' (the game's name for it), 'weaponName', 'weaponScore',
    'arrow' (red arrow after the icon) and 'event' when the weapon icons file is present. The red arrow means a
    knock; a weapon line without it is a kill (Blakey, 14 Nov 2026). Such a line also gets, when they can be told:
    'marker' (arrow / skull / rank), 'headshot' (gold skull: the kill's last bullet was a headshot), and 'killer' /
    'victim' = {'side': 'squad' or 'other'} with the squad colour ('hue', 'color') for our own squad's names.
    Best capture (1.16.3): a line is seen on several keyframes; when a later capture shows the first one was covered (the
    mouse cursor) its reads and picture replace the first ones, 'bestT' / 'bestY' = that capture (t / y unchanged)."""
    X0, X1, Y0, Y1 = 1820, 2470, 260, 640
    REVEAL_LOOKS = 4          # later captures of a line without a weapon checked again for the ring console words
    RIGHT = 100               # a line's text must end within this many px of X1 (Ranked ends ~85 px in, pubs ~55)
    def __init__(self, weapons=None): self.recent = []; self.lines = []; self.weapons = weapons if weapons is not None else Weapons()
    @staticmethod
    def _text(p):
        r, g, b = p[..., 0], p[..., 1], p[..., 2]
        mn, mx = minmax(p)
        white = (mn > 222) & ((mx - mn) < 40)
        warm = (r > 210) & (g > 90) & (b < 110) & (r - b > 120)          # orange / yellow highlights
        squad = (mx > 170) & ((mx - mn) > 0.45 * mx) & ~((r > 150) & (g < 100) & (b < 100))   # squad-coloured names (teal, blue, green, purple...), not the red knock arrow
        return white | warm | squad
    @staticmethod
    def _texty(mm):
        """Text-shaped band: many short vertical strokes (letters), not a smooth bright stripe."""
        col = mm.any(0); runs = int(np.count_nonzero(col[1:] & ~col[:-1]))
        fill = mm.sum() / max(1, mm.shape[0] * max(1, col.sum()))
        return runs >= 8 and 0.12 <= fill <= 0.6
    def read(self, a, t):
        reg = a[self.Y0:self.Y1, self.X0:self.X1]
        m = self._text(reg.astype(np.int16)); rows = m.sum(1)
        bands = []; cur = None
        for i, v in enumerate(list(rows) + [0]):
            if v > 5 and cur is None: cur = i
            elif v <= 5 and cur is not None:
                if 12 <= i - cur <= 40: bands.append((cur, i))
                cur = None
        self.recent = [r for r in self.recent if t - r[0] < 25]
        for y0, y1 in bands:
            mm = m[y0:y1]; cols = np.nonzero(mm.sum(0))[0]
            # right-aligned text only. The feed's right edge is not where it was: pubs end their lines at x ~2415, Ranked
            # at ~2385 (the rank emblem sits further in), so a Ranked line passed only when something bright behind it
            # happened to reach the last 60 px (most Ranked kill lines were never captured; 20 Nov 2026).
            if len(cols) < 20 or cols[-1] < mm.shape[1] - self.RIGHT or not self._texty(mm): continue
            x0 = max(0, cols[0] - 6); w = mm.shape[1] - x0
            sig = np.array(Image.fromarray((mm[:, x0:] * 255).astype(np.uint8)).resize((64, 6), Image.BILINEAR)) > 50
            dup = None
            for r in self.recent:
                if abs(r[2] - w) < 14 and (r[1] ^ sig).mean() < 0.14: r[0] = t; dup = r; break
            look = None; read = None
            if dup is None and getattr(self.weapons, "T", None):
                # not the same shape as a recent line, but maybe the same line with something over it on one of the two
                # captures (the mouse cursor makes the band taller or changes enough of its shape): same place, seen just
                # before, the two differ in one small spot only, with a cursor-like flat bright area on one side, and
                # what this capture reads doesn't say it is another line (another event, weapon or names: a knock right
                # after a kill with the same weapon, at the same place, differs only by its red arrow)
                for r in self.recent:
                    if len(r) > 7 and r[6] is not None and t - r[0] <= self.MERGE_S and \
                       (abs(r[7][0] - y0) <= 6 or abs(r[7][1] - y1) <= 6):          # where the line was last seen
                        v = self._cover(r, m, reg, y0, y1, at=r[7])
                        # (one spot different with no flat bright area on either side is what a line fading or sliding
                        # in looks like: those captures stay lines of their own, as before)
                        if v not in ('kept', 'new'): continue
                        if read is None: read = self._capture(reg, y0, y1, x0, t)
                        if self._other_line(r[3], read): continue
                        r[0] = t; dup = r; look = v; break
            if dup is not None:
                ln = dup[3] if len(dup) > 3 else None
                if ln is None: continue
                if len(dup) > 7: dup[7] = (y0, y1)
                if getattr(self.weapons, "T", None) and len(dup) > 6 and dup[6] is not None and dup[5] < self.BEST_LOOKS \
                   and t - ln['t'] <= self.BEST_S:
                    # best capture (1.16.3): the line was saved when first seen, and the mouse cursor (drawn in recordings
                    # since 1.16.2: death / deathbox screens, map, inventory) may have covered it then. When this capture
                    # and the kept one differ in one small spot and the kept one is the covered one (or it can't be told
                    # and the kept read is not complete), this capture is read too and the better read is kept. The line
                    # stays one line, at the time and place it was first seen.
                    v = look or self._cover(dup, m, reg, y0, y1)
                    if v == 'kept' or (v == 'unsure' and not self._complete(ln)):
                        dup[5] += 1
                        try:
                            c2 = read or self._capture(reg, y0, y1, x0, t)
                            q2, q1 = self.quality(c2), self.quality(ln)
                            # the kept capture had the cursor: this one wins unless it reads less (no weapon, fewer
                            # names, a clearly weaker icon match); can't tell which had it: only a better read wins
                            better = (q2[:2] >= q1[:2] and q2[2] >= q1[2] - 0.03) if v == 'kept' else (q2 > q1)
                            # never another line's reads (event, weapon, marker). Names are not compared here: this
                            # capture already matched the line's whole shape, and the spot that differs (the cursor)
                            # is often on a name, whose shape and side are exactly what the covered capture misread
                            if better and not self._other_line(ln, c2, names=False):
                                self._take(ln, c2); dup[1] = sig; dup[2] = w; dup[6] = self._keep(m, reg, y0, y1)
                        except Exception: pass
                # the line was saved when first seen, often while it fades in: look again for the ring console words
                # on the next few captures of a line that showed no weapon
                if 'weapon' not in ln and 'ringReveal' not in ln and dup[4] < self.REVEAL_LOOKS:
                    dup[4] += 1
                    try:
                        c2 = Image.fromarray(reg[max(0, y0 - 5):y1 + 5, x0:].astype(np.uint8))
                        c2 = np.asarray(c2.resize((max(1, c2.width * 2 // 3), max(1, c2.height * 2 // 3)), Image.LANCZOS))
                        s = ring_reveal(c2)
                        if s >= RING_REVEAL_MIN:
                            ln['ringReveal'] = round(s, 2); by = ring_reveal_by(c2)
                            if by: ln['ringRevealBy'] = by
                    except Exception: pass
                continue
            rec = [t, sig, w]; self.recent.append(rec)
            line = read or self._capture(reg, y0, y1, x0, t)
            rec += [line, 0, 0, self._keep(m, reg, y0, y1) if getattr(self.weapons, "T", None) else None, (y0, y1)]
            self.lines.append(line)

    # ---- best capture of a line (1.16.3) ----
    # rec = [last seen, shape, width, line, ring looks, best looks, kept capture (rows y0-PAD..y1+PAD: first row, band
    # top, band bottom, text mask, pixels), band where last seen]. None of this goes in the scan: only the line's reads,
    # and 'bestT' / 'bestY'.
    BEST_LOOKS = 3            # captures of one line read again at most
    BEST_S = 8.0              # and only within this many seconds of its first sight (the same shape later may be another line)
    MERGE_S = 2.5             # a capture that doesn't match a line's shape may still be it when seen this soon after
    PAD = 8
    SPOT_W = 90               # the spot where two captures differ: at most this wide (a 64 px cursor is ~40 px wide)
    SPOT_MIN = 20             # and at least this many text pixels different
    FLAT_MIN = 12             # flat bright pixels more on one side: that capture has the cursor
    def _keep(self, m, reg, y0, y1):
        r0 = max(0, y0 - self.PAD); r1 = min(m.shape[0], y1 + self.PAD)
        return (r0, y0, y1, m[r0:r1].copy(), reg[r0:r1].copy())

    @staticmethod
    def _dil(a):
        """3 x 3 dilation of a bool mask (numpy shifts: faster than scipy on these small bands, same result)."""
        o = a.copy(); o[1:] |= a[:-1]; o[:-1] |= a[1:]
        p = o.copy(); p[:, 1:] |= o[:, :-1]; p[:, :-1] |= o[:, 1:]
        return p

    @staticmethod
    def _flat(px):
        """Pixels inside flat near-white areas (all three channels >= 200, 5 x 5 all of them): a white cursor's body.
        Letters are thinner than that; the red knock arrow, a gold skull, coloured names and most scenery behind the
        see-through plate are not near-white (with 'any channel bright' they were, and clean lines fading in or over
        a bright screen were judged covered). A cursor drawn in another colour is not seen: its captures stay lines
        of their own, as before 1.16.3."""
        from scipy import ndimage
        return int(ndimage.binary_erosion(px.min(2) >= 200, np.ones((5, 5), bool)).sum())

    def _cover(self, rec, m, reg, y0, y1, at=None):
        """Compare this capture with the line's kept one -> None (alike, or not one line with a spot over it), 'kept'
        (the kept capture is the covered one), 'new' (this one is), 'unsure' (one spot differs, can't tell which)."""
        r0, ky0, ky1, K, KP = rec[6]
        best = None
        ref = at or (y0, y1)                       # the line may have moved down since the kept capture (the feed scrolls)
        for dy in {ref[0] - ky0, ref[1] - ky1}:
            n0 = r0 + dy
            if n0 < 0 or n0 + K.shape[0] > m.shape[0]: continue
            N = m[n0:n0 + K.shape[0]]
            d = K ^ N
            if d.sum() >= self.SPOT_MIN:                                  # (most captures of a still line stop here)
                d = (K & ~self._dil(N)) | (N & ~self._dil(K))                  # 1 px wobble is no difference
            if best is None or d.sum() < best[0].sum(): best = (d, n0)
        if best is None: return None
        d, n0 = best; nd = int(d.sum())
        if nd < self.SPOT_MIN: return None
        cs = np.convolve(d.sum(0), np.ones(min(self.SPOT_W, d.shape[1]), int), 'valid'); x = int(cs.argmax())
        inside = int(cs[x]); ink = int((K | m[n0:n0 + K.shape[0]]).sum())
        if inside < self.SPOT_MIN or nd - inside > max(15, 0.03 * ink): return None     # differs elsewhere too
        if nd > 0.5 * ink: return None                                                # mostly different: another line
        xs = slice(max(0, x - 6), x + self.SPOT_W + 6)
        fk = self._flat(KP[:, xs]); fn = self._flat(reg[n0:n0 + K.shape[0], xs])
        if fk - fn >= self.FLAT_MIN: return 'kept'
        if fn - fk >= self.FLAT_MIN: return 'new'
        return 'unsure'

    @staticmethod
    def _other_line(a, b, names=True):
        """Reads a (kept) and b (this capture) that can't be one line: both kill lines, with another weapon, another event
        or marker, or names of other shapes. A knock then the kill of the same player, same names and weapon, is the
        most common pair in the feed: a different event is always another line (a cursor hiding a knock's red arrow
        leaves that capture as a line of its own, as before 1.16.3)."""
        if 'event' not in a or 'event' not in b: return False
        if a.get('weapon') != b.get('weapon') or a['event'] != b['event']: return True
        if (a.get('marker') or None) != (b.get('marker') or None) and a.get('marker') and b.get('marker'): return True
        if not names: return False
        # a name the cursor covered usually gets no side: its shape is compared only when both reads gave it one
        return any(a.get(n) and b.get(n) and a.get(k) and b.get(k) and not _same_sig(a[k], b[k])
                   for n, k in (('killer', 'killerSig'), ('victim', 'victimSig')))

    @staticmethod
    def _complete(ln):
        return 'weapon' in ln and bool(ln.get('killer')) and bool(ln.get('victim'))

    @staticmethod
    def quality(line):
        """How much a capture of a line could be read: a weapon first, then how many of the two names got a side, then
        the weapon match score. A capture with a cursor over the icon or a name reads less, so the clean one wins."""
        return ('weapon' in line, bool(line.get('killer')) + bool(line.get('victim')), line.get('weaponScore', 0.0))

    # what a capture reads (everything but the time and place it was first seen)
    READ_KEYS = ('jpg', 'weapon', 'weaponName', 'weaponScore', 'arrow', 'event', 'marker', 'headshot', 'killer', 'victim',
                 'killerSig', 'victimSig', 'rp')
    @classmethod
    def _take(cls, line, better):
        """The better capture's reads replace the first one's; 't' and 'y' stay (when and where the line first showed),
        'bestT' / 'bestY' say which capture the reads come from. A ring console read already found is kept."""
        for k in cls.READ_KEYS:
            line.pop(k, None)
            if k in better: line[k] = better[k]
        for k in ('ringReveal', 'ringRevealBy'):
            if k in better and k not in line: line[k] = better[k]
        line['bestT'] = better['t']; line['bestY'] = better['y']

    def _capture(self, reg, y0, y1, x0, t):
        """Read one capture of a feed line (band rows y0..y1 of the feed box, text from column x0): picture + reads."""
        crop = Image.fromarray(reg[max(0, y0 - 5):y1 + 5, x0:].astype(np.uint8))
        crop = crop.resize((max(1, crop.width * 2 // 3), max(1, crop.height * 2 // 3)), Image.LANCZOS)
        b = io.BytesIO(); crop.save(b, 'JPEG', quality=80)
        line = {'t': round(t, 2), 'y': int(self.Y0 + y0), 'jpg': base64.b64encode(b.getvalue()).decode()}
        try:
            full = reg[max(0, y0 - 12):y1 + 12, x0:]
            wp = self.weapons.match(full)
            rank = None; cut = None
            try: rank = rp_parts(full) if self.weapons.T else None        # same as weapons: no icons file, no kill reads
            except Exception: rank = None
            if rank: line['rp'] = rank['rp']
            elif self.weapons.T:
                try:
                    gx = green_end(full)
                    if gx is not None: cut = {'rpX': gx, 'badgeX': None}
                except Exception: pass
            if not wp and rank:
                rk = rp_kill(full, rank)
                if rk:
                    line.update(event='kill', arrow=False, marker='rank', **rk)
            if wp:
                arrow = red_arrow(full, wp['x'] + wp['w'], wp['x'] + wp['w'] + 80)
                line.update(weapon=wp['weapon'], weaponName=WEAPON_NAMES.get(wp['weapon'], wp['weapon'].replace('_', ' ').title()),
                            weaponScore=round(wp['score'], 2), arrow=arrow, event='knock' if arrow else 'kill')
                try:
                    kp = kill_parts(full, wp, rank or cut)
                    if kp['marker'] == 'arrow' and not arrow: line.update(arrow=True, event='knock')   # arrow fading out
                    if kp['marker'] == 'skull' and not line['arrow']: line['headshot'] = True
                    if kp['marker']: line['marker'] = kp['marker']
                    for key in ('killer', 'victim', 'killerSig', 'victimSig'):
                        if kp.get(key): line[key] = kp[key]
                    if rank:
                        # knocks give no RP: a red arrow read on a '+N RP' line is the red screen behind it
                        line.update(event='kill', arrow=False)
                        if line.get('marker') in (None, 'arrow'): line['marker'] = 'rank'
                        if kp.get('skull'): line['headshot'] = True
                        # '+N RP': only our squad's kills give RP, so the killer is ours
                        # (his name may be cut off or unreadable) and the victim is an enemy
                        if (line.get('killer') or {}).get('side') != 'squad': line['killer'] = {'side': 'squad'}
                        if (line.get('victim') or {}).get('side') != 'other': line['victim'] = {'side': 'other'}
                except Exception: pass
        except Exception: pass
        if 'weapon' not in line:
            try:
                s = ring_reveal(np.asarray(crop))
                if s >= RING_REVEAL_MIN:
                    line['ringReveal'] = round(s, 2); by = ring_reveal_by(np.asarray(crop))
                    if by: line['ringRevealBy'] = by
            except Exception: pass
        return line


# ---------- ring console: "<name> revealed the next ring on map" in the feed ----------
# When a squad member uses a ring console (controller legends, Season 31) the game writes that line in the feed of the
# whole squad (and only of that squad): the squad knows the next ring before everyone else. The line is the name, then
# fixed words. They are found by their look: the feed line (at the size of its saved picture, 2/3 of the screen's)
# turned into "white letter" strength, cut to the text band, compared at every position with the shape of the words
# "the next ring on map" (pcs_banner.json 'ringReveal': grey cells 0..f, the mean of 7 such lines of our own
# recordings, 7 and 17 Nov 2026). English game text only (the coach's game; another language = not found).
# Measured on 10,170 feed lines of 20 of our recordings (read with Windows' text recognition as the truth): every
# reveal found at least once except 1 of 12 (a single faded capture), no other line above 0.44 (the threshold is 0.55;
# "revealed enemies on the map", the recon beacon's line, scores at most 0.43).
RING_REVEAL_H = 14
def _ring_reveal_template():
    t = BANNER_T.get('ringReveal') or {}
    try: return np.array([[int(c, 16) for c in row] for row in t['cells']], np.float32) / 15
    except Exception: return None
RING_REVEAL_MIN = 0.55        # best correlation for a reveal line (other lines: at most 0.44 on our recordings)

def _reveal_band(a):
    """White-letter strength (0..1) of a feed line picture (RGB), RING_REVEAL_H rows around the middle of its text."""
    a = a.astype(np.float32); mn = a.min(2); mx = a.max(2)
    w = np.clip((mn - 120) / 100, 0, 1) * np.clip(1 - (mx - mn) / 90, 0, 1)
    rows = (w > 0.5).sum(1)
    if rows.max() < 5: return None
    ys = np.nonzero(rows >= max(3, rows.max() * 0.25))[0]
    y0 = int(round((ys[0] + ys[-1]) / 2)) - RING_REVEAL_H // 2
    out = np.zeros((RING_REVEAL_H, w.shape[1]), np.float32)
    for i in range(RING_REVEAL_H):
        if 0 <= y0 + i < w.shape[0]: out[i] = w[y0 + i]
    return out

_RR = []
def ring_reveal(a):
    """Best normalised correlation (-1..1) of the words "the next ring on map" along a feed line picture (RGB, the size
    of the saved line picture). 0 when the line is too short or the shape table is missing."""
    if not _RR: _RR.append(_ring_reveal_template())
    T = _RR[0]
    b = _reveal_band(np.asarray(a))
    if T is None or b is None or b.shape[1] < T.shape[1]: return 0.0
    tw = T.shape[1]; Tz = T - T.mean(); tn = float(np.sqrt((Tz * Tz).sum()))
    P = np.lib.stride_tricks.sliding_window_view(b, (RING_REVEAL_H, tw))[0]          # positions x rows x cols
    Pm = P.mean((1, 2), keepdims=True); Pz = P - Pm
    pn = np.sqrt((Pz * Pz).sum((1, 2)))
    s = (Pz * Tz).sum((1, 2)) / np.maximum(pn * tn, 1e-6)
    s[pn < 1e-3] = 0
    return float(s.max())

# Who used the console: the line starts with "You" for the recording player, else with the user's name (white too).
# Read on the same picture: from where "the next ring on map" sits, back over "revealed " to the first word (letters
# 1-2 px apart, words 4-6 px, at the picture's 2/3 size). "You revealed " is 74-77 px wide there and its first word
# matches the shape of "You" (pcs_banner.json 'ringRevealYou', 2 lines of our recordings: 0.90-0.91; names: <= 0.52);
# a name is wider than 92 px (our 15 name lines: 104-162). A line whose first word runs into the picture's left edge
# (white scenery behind the feed) is left undecided.
YOU_W = (66, 86)              # width of "You revealed " (px of the saved picture)
YOU_MIN = 0.7
_RY = []
def _you_template():
    t = BANNER_T.get('ringRevealYou') or {}
    try: return np.array([[int(c, 16) for c in row] for row in t['cells']], np.float32) / 15
    except Exception: return None

def ring_reveal_by(a):
    """'self' ("You revealed..."), 'mate' (a name), or None (unsure) for a reveal line picture (RGB, saved size)."""
    if not _RR: _RR.append(_ring_reveal_template())
    if not _RY: _RY.append(_you_template())
    T, Y = _RR[0], _RY[0]
    b = _reveal_band(np.asarray(a))
    if T is None or Y is None or b is None or b.shape[1] < T.shape[1]: return None
    tw = T.shape[1]; Tz = T - T.mean(); tn = float(np.sqrt((Tz * Tz).sum()))
    P = np.lib.stride_tricks.sliding_window_view(b, (RING_REVEAL_H, tw))[0]
    Pz = P - P.mean((1, 2), keepdims=True); pn = np.sqrt((Pz * Pz).sum((1, 2)))
    x = int(np.argmax((Pz * Tz).sum((1, 2)) / np.maximum(pn * tn, 1e-6)))
    col = (b > 0.5).any(0); st = x; gap = 0
    for i in range(x - 1, -1, -1):           # back to the start of the first word: a gap of 8+ empty columns ends it
        if col[i]: st = i; gap = 0
        else:
            gap += 1
            if gap > 7: break
    w = x - st
    if st < 2: return None
    if w > 92: return 'mate'
    if not (YOU_W[0] <= w <= YOU_W[1]) or st + Y.shape[1] > b.shape[1]: return None
    g = b[:, st:st + Y.shape[1]]; gz = g - g.mean(); yz = Y - Y.mean()
    c = float((gz * yz).sum() / max(np.sqrt((gz * gz).sum() * (yz * yz).sum()), 1e-6))
    return 'self' if c >= YOU_MIN else 'mate' if c < 0.4 else None

def ring_intel(lines, t0, t1, same_s=20.0):
    """The ring console reveals of one game (feed lines between t0 and t1): [{'t', 'by'?}], one per reveal (the same
    line captured again within same_s counts once). by = 'self' (the recording player used the console) or 'mate',
    from the captures of that line that could tell (the most common answer; none when they disagree evenly)."""
    out = []; votes = []
    for l in sorted((l for l in lines if 'ringReveal' in l and t0 <= l['t'] < t1), key=lambda l: l['t']):
        if not out or l['t'] - out[-1]['t'] > same_s: out.append({'t': l['t']}); votes.append([])
        if l.get('ringRevealBy'): votes[-1].append(l['ringRevealBy'])
    for o, v in zip(out, votes):
        if v and v.count('self') != v.count('mate'): o['by'] = max(('self', 'mate'), key=v.count)
    return out


# ---------- legend select screen: start of a game + each squad member's legend ----------
# legend keys are the game's internal names; public names where they differ (others: the key capitalised)
LEGEND_NAMES = {'nova': 'Horizon', 'madmaggie': 'Mad Maggie', 'overdrive': 'Axle', 'dummie': 'Dummy (Firing Range)'}
class Legends:
    """The legend select screen before a game: the squad roster at the top left has one slot per player (a portrait
    in a coloured frame, numbered in pick order). Seeing it marks the start of a game; the portrait in each slot is
    compared with the game's own legend tiles to name the legend.
    The tiles come from the same private file as the weapon icons (keys 'legend_<name>': the middle of each tile,
    grey, at the size the roster draws it on a 2560-wide frame; 0 = transparent). Without them the screen is still
    recognised by its frames, only the legends stay unnamed.
    Measured on real frames: the right legend scores 0.53 to 0.90, the best wrong one 0.49 at most (usually < 0.45)."""
    TOP, STEP = 172, 106.5        # top of slot 1's portrait, distance between slots (px at 1440 high)
    X0, CW, CH = 170, 256, 128    # search window per slot: x from X0, canvas CW x CH from 22 px above the portrait
    MIN, GAP = 0.52, 0.06         # accept: score and lead over the second best
    SHIFTS = (0, -114)            # ranked: a rank badge left of each slot; other modes: none, the roster sits 114 px further left
    ROW = 31                      # row of the window where the portrait sits (the lobby's party list draws them elsewhere)
    LIT = (20, 80)                # frame coloured: pixels of its left edge window (of 140) within RGB distance 60 of the badge colour
    BADGE = 680                   # a badge (with its digit) colours at most 620 of its window's 768 pixels; more = a coloured background
    MINE = 100                    # own name: at least this many pixels of the name window in the badge's colour
    def __init__(self, path=None):
        self.T = []
        try:
            z = np.load(path or weapon_file())
            for n in z.files:
                if not n.startswith('legend_'): continue
                t = z[n].astype(np.float64); m = (t > 0).astype(np.float64); k = m.sum()
                if k < 200 or t.shape[0] > self.CH or t.shape[1] > self.CW: continue
                tz = (t - (t * m).sum() / k) * m
                pz = np.zeros((self.CH, self.CW)); pz[:t.shape[0], :t.shape[1]] = tz
                pm = np.zeros((self.CH, self.CW)); pm[:t.shape[0], :t.shape[1]] = m
                self.T.append((n[7:], t.shape, k, float(np.sqrt((tz * tz).sum())) + 1e-6, np.conj(np.fft.rfft2(pz)), np.conj(np.fft.rfft2(pm))))
        except Exception: self.T = []
    @classmethod
    def frames(cls, a):
        """Cheap test (well under 1 ms): which roster slots are on screen. Each slot has a small coloured number
        badge at its lower right corner (always), and its frame takes the same colour once that player is picking
        or has locked in (grey before). -> list of (slot, hue of the badge, frame coloured) for slots 1..3,
        empty when this is not the legend select screen.
        The frame counts as coloured when enough pixels of its left edge have the badge's own colour (RGB distance):
        the window also holds the screen's background, which is often a saturated orange, so a median hue over the
        window drifted between the two colours and a frame read as coloured or not by a few degrees, which the CPU and
        GPU decoders did not agree on (a locked legend could be missed on every frame, or an orange player's grey frame
        read as coloured). Measured: coloured frame 33 to 60 of the 140 pixels, grey frame 0 to 2; 90 or more = the
        whole window is the background's colour. Same for the badge: an orange background fills the whole badge window
        at the wrong roster position (ranked vs other modes), a real badge with its digit at most 620 of 768 pixels."""
        for dx in cls.SHIFTS:
            out = []
            for k in range(3):
                y0 = int(round(cls.TOP + cls.STEP * k))
                bs = cls._badge(a, y0, dx)
                if not 60 <= len(bs) <= cls.BADGE: break
                L = a[y0 + 35:y0 + 42, 188 + dx:208 + dx].reshape(-1, 3)
                lit = cls.LIT[0] <= cls._near(L, bs) <= cls.LIT[1]          # the frame's edge is a stripe, not the whole window
                if not lit and (L.min(1) > 150).sum() < 6: break          # grey frame: its bright edge must be there
                out.append((k + 1, int(round(_hue(bs))), bool(lit)))
            if out: return out, dx
        return [], 0
    @staticmethod
    def _badge(a, y0, dx):
        """Coloured pixels of a slot's number badge (n x 3)."""
        B = a[y0 + 56:y0 + 80, 296 + dx:328 + dx].reshape(-1, 3)
        return B[(B.max(1) - B.min(1) > 100) & (B.max(1) > 140)]
    @staticmethod
    def _near(px, badge):
        """How many of the pixels px (n x 3) have the badge's colour (RGB distance < 60 to its median)."""
        return int((((px.astype(np.float32) - np.median(badge, 0).astype(np.float32)) ** 2).sum(1) < 60 ** 2).sum())
    def name(self, a, slot, dx=0):
        """-> (legend, score) for the portrait in this slot, or (None, best score)."""
        if not self.T: return None, 0.0
        y0 = int(round(self.TOP + self.STEP * (slot - 1))) - 22
        g = a[y0:y0 + self.CH, self.X0 + dx:self.X0 + dx + self.CW].astype(np.float64)
        g = 0.299 * g[..., 0] + 0.587 * g[..., 1] + 0.114 * g[..., 2]
        if g.shape != (self.CH, self.CW): return None, 0.0
        G = np.fft.rfft2(g); G2 = np.fft.rfft2(g * g); res = []
        for n, (th, tw), k, tn, F, Fm in self.T:
            s = (self.CH, self.CW); v = (slice(0, self.CH - th + 1), slice(0, self.CW - tw + 1))
            num = np.fft.irfft2(G * F, s=s)[v]; S = np.fft.irfft2(G * Fm, s=s)[v]; S2 = np.fft.irfft2(G2 * Fm, s=s)[v]
            sc = num / (np.sqrt(np.maximum(S2 - S * S / k, k * 25.0)) * tn); i = int(sc.argmax())
            res.append((float(sc.flat[i]), n, i // sc.shape[1], i % sc.shape[1] + tw))
        res.sort(reverse=True)
        ok = res[0][0] >= self.MIN and (len(res) < 2 or res[0][0] - res[1][0] >= self.GAP) and abs(res[0][2] - self.ROW) <= 3
        return (res[0][1] if ok else None), round(res[0][0], 3)
    def read(self, a):
        """a: full frame (1440 x 2560 x 3, 16:9). -> None, or {'squad': [{'slot', 'hue', 'locked', 'self', 'legend', 'score'}]}.
        Without the portraits file the screen needs three slots with three different colours to count."""
        fr, dx = self.frames(a)
        if not fr: return None
        squad = []; whites = []
        for slot, hue, lit in fr:
            y0 = int(round(self.TOP + self.STEP * (slot - 1)))
            nm = a[y0 + 4:y0 + 40, 318 + dx:560 + dx].reshape(-1, 3)
            # letters in the slot's own colour: own name 211 to 600 such pixels, white names 0 (the background behind
            # the names is often orange too, which is why this compares with the badge's colour, not a median hue)
            mine = self._near(nm, self._badge(a, y0, dx)) >= self.MINE
            whites.append(int((nm.min(1) > 190).sum()) if mine else 999)            # white name = someone else
            legend, score = self.name(a, slot, dx)
            squad.append({'slot': slot, 'hue': hue, 'locked': lit, 'self': False, 'legend': legend, 'score': score})
        if self.T:
            if not any(s['legend'] for s in squad): return None
        elif len(squad) < 3 or min(min(abs(p['hue'] - q['hue']), 360 - abs(p['hue'] - q['hue']))
                                   for i, p in enumerate(squad) for q in squad[i + 1:]) < 25: return None
        low = [i for i, w in enumerate(whites) if w < 40]       # the player's own name is coloured, not white
        if len(low) == 1 and (len(whites) == 1 or sorted(whites)[1] > 100): squad[low[0]]['self'] = True
        b = a[self.TOP - 2:self.TOP + 82, 72:156].astype(np.float32).mean(2)     # ranked: a rank badge left of each slot
        return {'squad': squad, 'ranked': bool(dx == 0 and b.std() > 35)}

def select_runs(events, gap=5.0, min_s=8.0, min_frames=5, max_s=120.0):
    """Keep only the legend select reads that form a real screen: seen for 8 s to 2 min without a hole
    (the screen lasts about 25 s; a look-alike in the lobby or one odd frame in a game must not start a game)."""
    runs = []
    for e in events:
        if e['kind'] != 'select': continue
        if runs and e['t'] - runs[-1][-1]['t'] <= gap: runs[-1].append(e)
        else: runs.append([e])
    bad = {id(e) for r in runs if not (min_s <= r[-1]['t'] - r[0]['t'] <= max_s and len(r) >= min_frames) for e in r}
    return [e for e in events if id(e) not in bad]

def new_select(d, t):
    """First frame of a legend select screen."""
    sel = {'tFirst': t, 'tLast': t, 'frames': 1, 'squad': [dict(x) for x in d['squad']], 'ranked': bool(d.get('ranked')),
           '_rk': int(bool(d.get('ranked'))), '_own': {x['slot']: int(x['self']) for x in d['squad']}}
    if sel['_rk']: sel['rankedFrames'] = 1      # frames with rank badges (pcs_scan.mode_seen: a sign next to a drop screen)
    return sel

def merge_select(sel, d, t):
    """Add one more frame of the same legend select screen. Before a player's turn their slot shows a legend they
    may not end up with, so a read with the coloured frame (picking or locked in) beats one without, and among
    equals the latest wins. 'self' (which slot is the recording player) and 'ranked' are votes over all frames."""
    sel['tLast'] = t; sel['frames'] += 1; sel['_rk'] += int(bool(d.get('ranked')))
    have = {x['slot']: x for x in sel['squad']}
    for x in d['squad']:
        sel['_own'][x['slot']] = sel['_own'].get(x['slot'], 0) + int(x['self'])
        o = have.get(x['slot'])
        if o is None: sel['squad'].append(dict(x)); continue
        if x['legend'] and (x['locked'] or not o['locked'] or not o['legend']): o.update(x)
    sel['squad'].sort(key=lambda x: x['slot'])
    top = max(sel['_own'].values())
    for x in sel['squad']: x['self'] = top >= 2 and sel['_own'].get(x['slot'], 0) == top and list(sel['_own'].values()).count(top) == 1
    sel['ranked'] = sel['_rk'] * 2 >= sel['frames']
    if sel['_rk']: sel['rankedFrames'] = sel['_rk']
    return sel


# ---------- loading banner before a game: the mode and the map in big white letters, top left ----------
try: BANNER_T = json.load(open(os.path.join(HERE, 'pcs_banner.json')))
except Exception: BANNER_T = {'mode': {}, 'map': {}}
DBG43_T = _dbg43_table()     # 4:3 debug overlay glyphs (read_dbg43)
class Banner:
    """While players connect (the 20 to 40 s before the legend select screen) a banner at the top left gives the
    mode ("RANKED", "WILDCARD") and under it the map ("STORM POINT"). Each word is recognised by its shape: the
    white letters, squeezed to 10 x 60 cells, against the shapes in pcs_banner.json (a table we built from our own
    recordings, in English; a word not in the table is returned as its shape so it can be named later)."""
    ROWS = {'mode': (138, 198), 'map': (273, 298)}
    X0 = 180
    WHITE = 215     # letters: every channel above this
    NEAR = 60       # cells (of 600) a word may differ from its shape
    @staticmethod
    def shape(m):
        """White letters (rows x cols of True/False) -> (150 hex digits, width / height) or None."""
        ys = np.where(m.sum(1) > 1)[0]; xs = np.where(m.sum(0) > 0)[0]
        if len(ys) < 8 or len(xs) < 40: return None
        m = m[ys[0]:ys[-1] + 1, xs[0]:xs[-1] + 1].astype(np.uint8) * 255
        g = np.asarray(Image.fromarray(m).resize((60, 10), Image.BOX)) > 110
        return ''.join('%x' % int(''.join('1' if v else '0' for v in g.flat[i:i + 4]), 2) for i in range(0, 600, 4)), round(m.shape[1] / m.shape[0], 2)
    @classmethod
    def near(cls, sig, ratio, table):
        best = None
        for word, L in table.items():
            for s2, r2 in L:
                if abs(r2 - ratio) > 0.08 * r2: continue
                d = bin(int(sig, 16) ^ int(s2, 16)).count('1')
                if best is None or d < best[1]: best = (word, d)
        return best[0] if best and best[1] <= cls.NEAR else None       # 600 cells: a tenth may differ
    @classmethod
    def read(cls, a):
        """a: full 16:9 frame. -> None or {'mode', 'modeSig', 'map', 'mapSig'} (a name is None when the word is unknown)."""
        if (a[150:190:4, 20:60:4].max(2) > 215).mean() > 0.2: return None       # the plate left of the icon is never white
        out = {}
        for key, (y0, y1) in cls.ROWS.items():
            m = a[y0:y1, cls.X0:1100].min(2) > cls.WHITE; col = m.sum(0) > 0; xs = np.where(col)[0]
            if not len(xs) or not (6 <= xs[0] <= 22): return None                # both words start at the same column
            end = xs[0]; gap = 0
            for x in range(xs[0], len(col)):                                     # the word ends at the first wide gap
                if col[x]: end = x; gap = 0
                else:
                    gap += 1
                    if gap >= 30: break
            m = m[:, xs[0]:end + 1]
            if m.sum(1).min() == 0 and key == 'mode': return None                # capital letters fill every row
            if m.mean() < 0.25 or m.mean() > 0.75: return None
            sh = cls.shape(m)
            if not sh: return None
            out[key] = cls.near(sh[0], sh[1], BANNER_T.get(key, {})); out[key + 'Sig'] = [sh[0], sh[1]]
        return out


# ---------- playlist emblem (top right: pubs, Wildcard) ----------
def _emblem_table(table):
    """pcs_banner.json 'emblems': {asset id: {'mode', 'rgb': 768 hex (16 x 16 x RGB, 4 bits), 'mask': 64 hex}}."""
    out = []
    for key, e in table.get('emblems', {}).items():
        rgb = np.array([int(c, 16) * 17 for c in e['rgb']], np.float32).reshape(16, 16, 3)
        mask = np.array([b == '1' for c in e['mask'] for b in format(int(c, 16), '04b')]).reshape(16, 16)
        out.append((key, e.get('mode'), rgb, mask))
    return out

class ModeEmblem:
    """The playlist's round emblem at the top right: in a game (x 2422..2539, y 8..123 at 1440p, under the minimised
    counters) and on the "waiting for players" screen (134 px lower). Pubs shows the red "unranked" emblem, Wildcard a
    teal one, ranked a rank badge instead (not an emblem: ranked is told by the RP panel, `ranked`). The emblem is
    squeezed to 16 x 16 colour cells and compared, on the cells the emblem fully covers, with the cells derived from
    the game's own emblem images (pcs_banner.json 'emblems', built by tools/mode_emblems.py; the images are not in the
    repo). Measured: the right emblem 9..14 apart (mean of |RGB| on 0..255), any other emblem, rank badge or scene 41
    or more. Small shifts are searched (the HUD sits a few px differently between decoders and screens)."""
    T = _emblem_table(BANNER_T)
    ANCHORS = ((8, 2422), (142, 2420))      # (y, x) of the emblem's top left: in game, waiting screen
    SIZE = (116, 118)                       # rows, columns
    ACCEPT, MARGIN = 24.0, 12.0
    SHIFTS = (-4, 0, 4)
    @classmethod
    def read(cls, a):
        """a: full 16:9 frame. -> (asset id, mode or None, distance) or None."""
        if not cls.T: return None
        h, w = cls.SIZE; best = None
        for y0, x0 in cls.ANCHORS:
            for dy in cls.SHIFTS:
                for dx in cls.SHIFTS:
                    y, x = y0 + dy, x0 + dx
                    if y < 0: continue
                    c = a[y:y + h, x:x + w]
                    if c.shape[:2] != (h, w): continue
                    # the emblem is a filled disc: its centre is never near-white or near-black in all channels
                    m = c[h // 2 - 8:h // 2 + 8, w // 2 - 8:w // 2 + 8]
                    if m.max() < 40: continue
                    s = np.asarray(Image.fromarray(np.ascontiguousarray(c)).resize((16, 16), Image.BOX)).astype(np.float32)
                    for key, mode, rgb, mask in cls.T:
                        d = float(np.abs(s - rgb)[mask].mean())
                        if best is None or d < best[2]: best = (key, mode, d, y, x)
                    if best and best[2] < cls.ACCEPT / 2: break     # a clear match: no need to look further
        if not best or best[2] > cls.ACCEPT: return None
        # the runner-up must be another emblem clearly further away (at the same place)
        y, x = best[3], best[4]
        s = np.asarray(Image.fromarray(np.ascontiguousarray(a[y:y + h, x:x + w])).resize((16, 16), Image.BOX)).astype(np.float32)
        other = min((float(np.abs(s - rgb)[mask].mean()) for key, mode, rgb, mask in cls.T if key != best[0]), default=999)
        if other - best[2] < cls.MARGIN: return None
        return best[0], best[1], round(best[2], 1)

def emblem_vote(reads, lo, hi, need=3, share=0.9):
    """Emblem reads [(t, asset id, mode, distance)] between lo and hi -> (asset id or None, mode or None, counts).
    One emblem must be read at least `need` times and make `share` of the reads, else nothing is told."""
    C = {}
    for t, key, mode, d in reads:
        if lo <= t < hi: C[key] = C.get(key, 0) + 1
    if not C: return None, None, C
    key = max(C, key=C.get); n = sum(C.values())
    if C[key] < need or C[key] < share * n: return None, None, C
    mode = next((m for k, m, _, _ in ModeEmblem.T if k == key), None)
    return key, mode, C


# ---------- Firing Range (coach, 26 Nov 2026: a training ground, never a game) ----------
class RangePanel:
    """The Firing Range's settings box at the top right ("Friendly Fire ON", "Full Combat Dummies OFF", then
    "[HOLD] CUSTOMIZE RANGE" under it). It is drawn nowhere else. Read at 1440p, 16:9:
    - its border: a light grey line (about 150 on 0..255, opaque, so the same on a dark or a bright scene) along the top
      (y ~70), the bottom (y ~165) and the right side (x ~2495);
    - two rows of white labels, right-aligned so they end at x ~2382 whatever the language, then an empty gap
      (x 2388..2425) before the values (ON / OFF).
    The lines alone also match a plain grey rock or the legend select screen (7 Nov 2026); the labels never do.
    Checked on the region caches of 7 Nov 21.42 (1,631 reads in its 30 min of Firing Range, none elsewhere) and
    15 Nov 17.09 (none)."""
    GREY = (128, 180)            # border line: mean of the channels
    SAT = 45                     # ... and grey (max - min of the channels)
    LINE = 0.8                   # share of the line's pixels that must be border grey
    WHITE = 170                  # label letters: every channel above this
    END, GAP = 30, 20            # white pixels at the labels' right end (each row), at most in the gap
    @staticmethod
    def _line(band, axis):
        g = band.mean(2); s = band.max(2) - band.min(2)
        ok = (g >= RangePanel.GREY[0]) & (g <= RangePanel.GREY[1]) & (s <= RangePanel.SAT)
        return float(ok.mean(axis=1 if axis == 0 else 0).max())
    @classmethod
    def read(cls, a):
        """a: full 16:9 frame (uint8). -> True when the Firing Range box is on screen, else False."""
        r = a[76:160, 2490:2502].astype(np.int16)
        if cls._line(r, 1) < cls.LINE: return False                 # cheap first test: the right side's line
        wh = a[85:153, 2360:2426].min(2) > cls.WHITE
        if wh[:, 28:].sum() > cls.GAP: return False                  # something white between the labels and values
        if wh[:28, :26].sum() < cls.END or wh[40:, :26].sum() < cls.END: return False   # rows 85..112 and 125..152
        if cls._line(a[66:76, 2300:2486].astype(np.int16), 0) < cls.LINE: return False
        return cls._line(a[160:172, 2300:2486].astype(np.int16), 0) >= cls.LINE


RANGE_JOIN = 120        # s: Firing Range reads closer than this are one stretch (the box hides while a menu is open)
RANGE_MIN_READS = 3     # a stretch needs this many reads (one stray read never makes one)
RANGE_GAME_SHARE = 0.1  # in-game reads (ring clock, squads counter) inside a stretch above this share of its reads: not one

def range_stretches(reads, game_reads=()):
    """Firing Range reads (times) -> [{t0, t1, reads}] (t1 = the last read). A stretch holding in-game reads (the ring
    clock, "N SQUADS LEFT": the Firing Range has neither) for more than RANGE_GAME_SHARE of its reads is dropped:
    the box was mis-read in a game."""
    out = []
    for t in sorted(reads):
        if out and t - out[-1]['t1'] <= RANGE_JOIN: out[-1]['t1'] = t; out[-1]['reads'] += 1
        else: out.append({'t0': t, 't1': t, 'reads': 1})
    G = sorted(game_reads); keep = []
    for s in out:
        if s['reads'] < RANGE_MIN_READS: continue
        n = sum(1 for t in G if s['t0'] <= t <= s['t1'])
        if n > RANGE_GAME_SHARE * s['reads']: continue
        keep.append({'t0': round(float(s['t0']), 2), 't1': round(float(s['t1']), 2), 'reads': s['reads']})
    return keep


# ---------- "N SQUADS LEFT" (top right during a game) ----------
class SquadsLeft:
    """The number in front of "SQUADS LEFT": white digits 22 px high, right-aligned just left of the words.
    The words must be there (their box is 17 to 33 % white, starting and ending where they always do), then each
    digit is compared with the shapes in pcs_banner.json ('digits': 12 x 16 cells each, from our own recordings)."""
    T = [(d, int(h, 16)) for d, L in BANNER_T.get('digits', {}).items() for h in L]
    WHITE = 232                 # letters and digits: every channel above this
    FILL = (0.17, 0.33)         # share of white in the words' box
    DH, DW = (19, 22), (4, 18)  # digit height, width (px)
    BITS = 26                   # cells (of 192) a digit may differ from its shape
    @classmethod
    def read(cls, a):
        """a: full 16:9 frame. -> the number (1..60) or None."""
        if not cls.T: return None
        w = cls._white(a[77:99, 2138:2294]); c = w.sum(0) > 0
        if not (cls.FILL[0] < w.mean() < cls.FILL[1]) or c[:2].any() or not c[2:4].any() or not c[-4:].any(): return None
        m = cls._white(a[77:99, 2040:2134]); col = m.sum(0) > 0; x = len(col) - 1; out = ''; boxes = []
        while x >= 0 and len(out) < 2:              # from the right: at most two digits, then nothing for 12 columns
            if not col[x]:
                if out and not col[max(0, x - 12):x + 1].any(): break
                x -= 1; continue
            e = x
            while x >= 0 and col[x]: x -= 1
            g = m[:, x + 1:e + 1]; ys = np.where(g.sum(1) > 0)[0]; g = g[ys[0]:ys[-1] + 1]
            if not (cls.DH[0] <= g.shape[0] <= cls.DH[1] and cls.DW[0] <= g.shape[1] <= cls.DW[1]): return None
            n = np.asarray(Image.fromarray(g.astype(np.uint8) * 255).resize((12, 16), Image.BOX)) > 110
            v = int(''.join('1' if b else '0' for b in n.flat), 2)
            d, dist = min(((d, bin(v ^ t).count('1')) for d, t in cls.T), key=lambda r: r[1])
            if dist > cls.BITS: return None
            out = d + out; boxes.insert(0, (2040 + x + 1, 2040 + e + 1, 77 + int(ys[0]), 78 + int(ys[-1])))
        if not out or col[max(0, x - 12):x + 1].any(): return None       # something else left of the number: not a clean read
        if not cls.confirm(a, boxes, out): return None
        n = int(out)
        return n if 1 <= n <= 60 else None
    @classmethod
    def confirm(cls, a, boxes, out):
        return True
    @classmethod
    def _white(cls, s):
        return s.min(2) > cls.WHITE

def _strip_table(table):
    """pcs_banner.json 'strip': {font: [[label, 216 hex digits (12 x 18 grey cells, 0..f), width in px], ...]}."""
    out = {}
    for f, L in table.get('strip', {}).items():
        out[f] = (np.array([r[0] for r in L]), np.array([[int(c, 16) / 15.0 for c in r[1]] for r in L], np.float32),
                  np.array([r[2] for r in L], np.float32))
    return out

_LIN = {}
def _lin(n, m):
    """n x m matrix that resamples m values to n (linear, pixel centres aligned): a cheap bilinear resize."""
    if (n, m) not in _LIN:
        R = np.zeros((n, m), np.float32); x = (np.arange(n) + 0.5) * m / n - 0.5
        x0 = np.clip(np.floor(x).astype(int), 0, m - 1); x1 = np.clip(x0 + 1, 0, m - 1); f = np.clip(x - x0, 0, 1)
        np.add.at(R, (np.arange(n), x0), 1 - f); np.add.at(R, (np.arange(n), x1), f)
        _LIN[(n, m)] = R
    return _LIN[(n, m)]

class OwnStats:
    """The recording player's own numbers in the strip under "SQUADS LEFT": kills (skull), assists (handshake),
    team assists (dark digits on a white plate, ranked; key 'knocks') and damage (its own plate, right).
    'knocks' is a legacy name: this is team assists. The third number is not the player's knocks but "team assists",
    the squad's kills the player did not take part in (no kill, no assist) that his team eliminated (coach, 15 Dec 2026;
    by eye on the 17 / 18 Nov Ranked recordings it never moved on the player's own knocks, and rose with each teammate
    kill that gave him neither a kill nor an assist). Real knocks show only on the end-of-game stat recap / credits.
    The scan keeps 'knocks' (and 'participation', the 21 Nov name) and adds the same value as games[].own.teamAssists.

    Nothing is at a fixed place: the strip is built from the right (the damage plate's digits end at x = 2336, the
    plate grows to the left with the number), and the other plates come and go (kills + assists once one is not zero,
    the knocks plate in ranked, none of them in pubs where kills + assists use the small digits). So the strip is
    parsed from what is on screen: in rows 131..157, white shapes (brighter than the plate behind them, measured in
    the plate rows above and below the digits) and dark shapes on bright plates are cut into blobs, and each number is
    found next to its icon: damage right of the damage icon (37 x 24, digits ending at 2330..2342), assists right of
    the handshake (38 x 27), kills ending 16..34 px before the handshake and right of the skull, knocks right of the
    dark knocks icon (36 x 26). Three digit sizes: 'B' 22 px white (ranked kills / assists), 'S' 17 px white (damage,
    pubs kills / assists), 'K' 16 px dark (team assists; 'K' and 'knocks' are the legacy names).

    Each digit is cut at its own contrast (ink between the plate behind it and the brightest stroke, so thin strokes
    survive a bright scene behind the translucent plate), squeezed to 12 x 18 grey cells and compared with the shapes in
    pcs_banner.json ('strip': several per digit and size, averaged from our own recordings, labelled from frames read
    by eye). A digit counts only when the nearest shape is close AND clearly closer than any other digit's; one
    doubtful digit = no number. Shapes that are not digits (pieces of icons, plate edges) are in the table as 'X'."""
    Y0, Y1, X0, X1 = 128, 162, 1900, 2380
    REF = [1, 2, 3, 28, 29, 30]              # rows 129..131 and 156..158 (of the band): plate, no digits
    T = _strip_table(BANNER_T)               # font -> (labels, shapes n x 216, widths)
    ACCEPT, MARGIN = 0.16, 0.03             # mean grey difference to the nearest shape; lead over another digit
    INK, INK_K, PLATE = 35, 0.5, 185        # white shapes: above the plate by max(INK, INK_K x the room left); plates up to PLATE
    BRIGHT = 190                            # dark shapes: on plates brighter than this
    CONTRAST = 40                           # a digit's strokes at least this far from its plate
    KINDS = {'K': ((14, 18), (3, 14), (133, 138)), 'S': ((15, 19), (3, 15), (133, 138)), 'B': ((20, 24), (3, 18), (130, 135))}
    SPLIT = ((14, 24), 16, 19, 34)           # two touching digits: height range, min width (small / big), max width
    @staticmethod
    def _medfilt(v, k=15, step=3):
        """Running median over k columns, taken every 'step' columns (the plate changes slowly)."""
        p = np.pad(v, k // 2, mode='edge')
        w = np.lib.stride_tricks.sliding_window_view(p, k)[::step]
        return np.repeat(np.partition(w, k // 2, axis=1)[:, k // 2], step)[:len(v)]
    @staticmethod
    def _runs(m, x0, y0):
        """Runs of columns with ink -> [(x0, x1, y0, y1)] (absolute, end excluded)."""
        col = m.any(0)
        d = np.diff(np.concatenate(([0], col.view(np.int8), [0])))
        st = np.flatnonzero(d == 1); en = np.flatnonzero(d == -1)
        if not len(st): return []
        top = np.where(col, m.argmax(0), 999); bot = np.where(col, m.shape[0] - m[::-1].argmax(0), 0)
        t = np.minimum.reduceat(top, st); b = np.maximum.reduceat(bot, st)
        return [(x0 + int(s), x0 + int(e), y0 + int(u), y0 + int(v)) for s, e, u, v in zip(st, en, t, b)]
    @classmethod
    def white(cls, a):
        """White shapes brighter than the plate behind them (measured per column in the plate rows without digits;
        not on a bright plate) -> blobs (x0, x1, y0, y1) sorted by x."""
        b = a[cls.Y0:cls.Y1, cls.X0:cls.X1]
        mn = np.minimum(np.minimum(b[..., 0], b[..., 1]), b[..., 2]).astype(np.int16)     # (much faster than .min(2))
        bg = cls._medfilt(np.median(mn[cls.REF], axis=0))
        return cls._split(((mn > bg + np.maximum(cls.INK, (255 - bg) * cls.INK_K)) & (bg <= cls.PLATE))[3:30], False)
    @classmethod
    def dark(cls, a):
        """Dark shapes on a bright plate (the knocks plate, white or tinted) -> blobs sorted by x."""
        b = a[cls.Y0:cls.Y1, cls.X0:cls.X1]
        mx = np.maximum(np.maximum(b[..., 0], b[..., 1]), b[..., 2]).astype(np.int16)
        hi = cls._medfilt(np.median(mx[cls.REF], axis=0))
        return cls._split(((mx < (hi + 30) / 2) & (hi > cls.BRIGHT))[3:30], True)
    @classmethod
    def blobs(cls, a):
        return cls.white(a), cls.dark(a)
    @classmethod
    def _split(cls, m, dark):
        """Blobs of the mask (rows 131..157); two digits that touch (71, 11...) are cut where the ink is thinnest."""
        out = []
        for b in cls._runs(m, cls.X0, cls.Y0 + 3):
            w = b[1] - b[0]; h = b[3] - b[2]
            sh = cls.SPLIT
            if (sh[0][0] <= h <= sh[0][1]) and (sh[1] if h < 20 else sh[2]) <= w <= sh[3] and cls.kind((b[0], b[0] + 8, b[2], b[3]), dark):
                ink = m[:, b[0] - cls.X0 + 4:b[1] - cls.X0 - 4].sum(0)
                x = b[0] + 4 + int(ink.argmin())
                for x0, x1 in ((b[0], x), (x + 1, b[1])):
                    ys = np.where(m[:, x0 - cls.X0:x1 - cls.X0].any(1))[0]
                    if len(ys): out.append((x0, x1, cls.Y0 + 3 + int(ys[0]), cls.Y0 + 4 + int(ys[-1])))
            else: out.append(b)
        return [cls._trim(m, b) for b in out] if cls.TRIM and not dark else out
    ALIGN = 1                                # damage digits: tops and bottoms at most this many rows apart (others: 1)
    TRIM = 0                                 # (4:3) trim a digit-sized blob taller than this: see OwnStats43
    @classmethod
    def _trim(cls, m, b):
        """A white blob of a digit's width up to 3 rows taller than TRIM loses its top / bottom rows holding at most
        3 ink pixels (a dot of the plate's checker pattern touching a softened digit), while it stays taller than TRIM.
        Only right of the damage icon (x >= 2270): the damage digits; icons, their pieces and the bigger kills / assists
        digits are left as they are."""
        x0, x1, y0, y1 = b
        if not cls.TRIM < y1 - y0 <= cls.TRIM + 3 or x1 - x0 > 16 or x0 < 2270: return b
        ink = m[y0 - cls.Y0 - 3:y1 - cls.Y0 - 3, x0 - cls.X0:x1 - cls.X0].sum(1)
        i, j = 0, len(ink)
        while j - i > cls.TRIM and ink[i] <= 3: i += 1
        while j - i > cls.TRIM and ink[j - 1] <= 3: j -= 1
        return (x0, x1, y0 + i, y0 + j)
    @classmethod
    def kind(cls, b, dark=False):
        """'S' / 'B' / 'K' for a digit-sized blob, else None."""
        w = b[1] - b[0]; h = b[3] - b[2]
        fit = lambda f: cls.KINDS[f][0][0] <= h <= cls.KINDS[f][0][1] and cls.KINDS[f][1][0] <= w <= cls.KINDS[f][1][1]             and cls.KINDS[f][2][0] <= b[2] <= cls.KINDS[f][2][1]
        if dark: return 'K' if fit('K') else None
        if fit('S'): return 'S'
        if fit('B'): return 'B'
        return None
    @classmethod
    def _icon(cls, b, w0, w1, h0, h1, dark=False):
        return b is not None and cls.kind(b, dark) is None and w0 <= b[1] - b[0] <= w1 and h0 <= b[3] - b[2] <= h1
    @classmethod
    def _chain(cls, L, j, step, font, dark=False, maxn=4):
        """Digit-sized blobs from L[j] on (step +1: to the right, -1: to the left), at most 6 px apart."""
        out = [L[j]]; k = j + step
        while 0 <= k < len(L) and cls.kind(L[k], dark) == font and len(out) <= maxn:
            gap = L[k][0] - out[-1][1] if step > 0 else out[-1][0] - L[k][1]
            if gap > 6: break
            out.append(L[k]); k += step
        return out if step > 0 else out[::-1]
    @classmethod
    def layout(cls, a):
        """-> {field: (font, [blob, ...])}: where each number of the strip is, from the icons on screen."""
        Wl = cls.white(a); out = {}
        di = [b for b in Wl if cls._icon(b, 34, 41, 22, 27) and 2235 <= b[0] <= 2280]
        if not di: return out                                         # no damage plate: no strip
        Dl = cls.dark(a)
        dic = di[-1]; j = Wl.index(dic)
        if j + 1 < len(Wl) and cls.kind(Wl[j + 1]) == 'S' and Wl[j + 1][0] - dic[1] <= 6:
            ch = cls._chain(Wl, j + 1, 1, 'S')
            if 2330 <= ch[-1][1] <= 2342: out['damage'] = ('S', ch)
        for j, b in enumerate(Wl):                                    # assists, then kills left of the handshake
            if b[1] > dic[0]: break
            if not (cls._icon(b, 35, 41, 24, 28) and j + 1 < len(Wl) and Wl[j + 1][0] - b[1] <= 6): continue
            font = cls.kind(Wl[j + 1])
            if font not in ('S', 'B'): continue
            ch = cls._chain(Wl, j + 1, 1, font, maxn=2)
            if ch[-1][1] < dic[0]: out['assists'] = (font, ch)
            ks = [m for m in range(j) if cls.kind(Wl[m]) == font and 16 <= b[0] - Wl[m][1] <= 34]
            if ks:                                                    # the skull (crowned from 4 kills): 4..14 px left
                kc = cls._chain(Wl, ks[-1], -1, font, maxn=2); m = Wl.index(kc[0]) - 1
                if len(kc) > 1 and kc[0][1] - kc[0][0] >= 8 and cls.digit(a, kc[0], font)[0] == 'X': kc = kc[1:]; skull = True
                else:                                                 # the skull may fall apart in pieces (its eyes)
                    q = m
                    while q > 0 and Wl[q][0] - Wl[q - 1][1] <= 12: q -= 1
                    skull = m >= 0 and 4 <= kc[0][0] - Wl[m][1] <= 14 and Wl[m][1] - Wl[q][0] >= 16 and max(Wl[x][3] - Wl[x][2] for x in range(q, m + 1)) >= 20
                if skull: out['kills'] = (font, kc)
        for j, b in enumerate(Dl):                                    # knocks: right of the dark knocks icon
            if b[1] > dic[0]: break
            if cls._icon(b, 33, 38, 24, 28, True) and j + 1 < len(Dl) and cls.kind(Dl[j + 1], True) == 'K' and Dl[j + 1][0] - b[1] <= 6:
                ch = cls._chain(Dl, j + 1, 1, 'K', True, maxn=2)
                if ch[-1][1] < dic[0]: out['knocks'] = ('K', ch)   # legacy name: this is team assists
        return out
    @classmethod
    def patch(cls, a, b, font):
        """The digit's ink from 0 (plate) to 1 (stroke), at its own contrast, as 12 x 18 grey cells; None if too faint."""
        x0, x1, y0, y1 = b
        box = a[y0 - 2:y1 + 2, max(0, x0 - 3):x1 + 3]
        v = (255 - np.maximum(np.maximum(box[..., 0], box[..., 1]), box[..., 2]) if font == 'K'
             else np.minimum(np.minimum(box[..., 0], box[..., 1]), box[..., 2])).astype(np.float32)
        s = v.ravel(); k1, k2 = int(0.25 * (s.size - 1)), int(0.97 * (s.size - 1))
        s = np.partition(s, (k1, k2)); lo, hi = float(s[k1]), float(s[k2])        # plate behind / the strokes
        if hi - lo < cls.CONTRAST: return None
        g = np.clip((v[2:-2, x0 - max(0, x0 - 3):x0 - max(0, x0 - 3) + x1 - x0] - lo) / (hi - lo), 0, 1)
        return (_lin(18, g.shape[0]) @ g @ _lin(12, g.shape[1]).T).ravel()
    @classmethod
    def digit(cls, a, b, font):
        """-> (label, distance, lead): label a digit, 'X' (not a digit) or None (doubtful)."""
        if font not in cls.T: return None, 1.0, 0.0
        p = cls.patch(a, b, font)
        if p is None: return None, 1.0, 0.0
        labels, S, Wd = cls.T[font]
        d = np.abs(S - p).mean(1) + 0.5 * (np.abs(Wd - (b[1] - b[0])) > 3)
        i = int(d.argmin()); lab = labels[i]; di = float(d[i])
        rest = d[labels != lab]; other = float(rest.min()) if len(rest) else 1.0
        if di > cls.ACCEPT or other - di < cls.MARGIN: return None, di, other - di
        return str(lab), di, other - di
    @classmethod
    def number(cls, a, font, ch):
        """Digits of one number -> int or None. A not-digit shape may only follow the number (the edge of the next
        plate); every shape before must be a sure digit, all of the same height."""
        labs = [cls.digit(a, b, font)[0] for b in ch]
        while labs and labs[-1] == 'X': labs.pop(); ch = ch[:-1]
        if not labs or any(l is None or l == 'X' for l in labs) or len(labs) > 4: return None
        al = cls.ALIGN if font == 'S' else 1
        if max(b[2] for b in ch) - min(b[2] for b in ch) > al or max(b[3] for b in ch) - min(b[3] for b in ch) > al: return None
        s = ''.join(labs)
        return None if len(s) > 1 and s[0] == '0' else int(s)
    @classmethod
    def read(cls, a):
        """a: full 16:9 frame. -> {} or {'kills', 'assists', 'knocks', 'damage'} with the numbers that could be read.
        For about 2 s after one of its numbers changes the strip flashes red: its icons turn red (the digits stay white),
        so no white damage icon is found and nothing was read. Such a strip (flash()) is read again by OwnStatsRed."""
        if not cls.T: return {}
        out = cls._read(a)
        if 'damage' not in out and cls is OwnStats:
            try: red = OwnStatsRed._read(a) if OwnStatsRed.flash(a) else {}
            except Exception: red = {}
            if 'damage' in red: return red
        return out
    @classmethod
    def _read(cls, a):
        out = {}
        try: lay = cls.layout(a)
        except Exception: return out
        for k, (font, ch) in lay.items():
            try: v = cls.number(a, font, ch)
            except Exception: v = None
            if v is not None: out[k] = v
        return out

class Legends43(Legends):
    """Legends on a 4:3 stretched recording, read on the scanner's remapped top (pcs_scan.view_top). The player's own
    name is drawn small and coloured, then scaled up and video-compressed: little of its colour is left (7 to 88
    pixels of the badge's colour on synthetic stretched frames, where 16:9 has 300 to 410; white names 0), so less is
    asked; the white test (the own name has no white letters, the others 200 or more) still decides. Shares the
    portraits of a Legends already loaded."""
    MINE = 5
    def __init__(self, path=None, like=None):
        if like is not None: self.T = like.T
        else: super().__init__(path)

class Banner43(Banner):
    """Banner on a 4:3 stretched recording, read on the scanner's remapped top (pcs_scan.view_top)."""
    WHITE, NEAR = 190, 70

class SquadsLeft43(SquadsLeft):
    """SquadsLeft on a 4:3 stretched recording, read on the scanner's remapped top (pcs_scan.view_top). The text is
    softer (the game draws the HUD at its 4:3 render size), so the white cut is lower and the shapes may differ more;
    also the second try on 16:9 recordings 1200 high or less (SOFT: 1080p scaled up x1.33; on synthetic 1080p frames
    the 16:9 reader read no squads count at all: its white cut and digit heights are tight for native 1440p);
    in exchange each digit must also be read the same by the own-stats digit test (same font as the big kills digits,
    grey cells at the digit's own contrast, shapes softened like the text): on synthetic stretched frames from two
    recordings the cut alone took a faint 8 for a 9 or a 6 now and then."""
    WHITE = 200; FILL = (0.12, 0.36); DH, DW = (18, 24), (3, 20); BITS = 34
    SPECK = 8           # white blobs smaller than this (px) are dropped: on the real 4:3 recording (15 Dec 2026) lone
    #                     pixels of the plate's checker pattern pass the white cut and read as "something left of the number"
    @classmethod
    def confirm(cls, a, boxes, out):
        return ''.join(str(OwnStats43.digit(a, b, 'B')[0]) for b in boxes) == out
    @classmethod
    def _white(cls, s):
        m = s.min(2) > cls.WHITE
        from scipy import ndimage
        lab, n = ndimage.label(m)
        if n:
            small = np.bincount(lab.ravel(), minlength=n + 1) < cls.SPECK; small[0] = False
            m &= ~small[lab]
        return m

def read_squads(a):
    """The squads count on a 16:9 frame: SquadsLeft, then on soft text (SOFT: 1080p and smaller, scaled up) the soft-text
    reader SquadsLeft43. On synthetic 1080p counters (dark plate) it reads 41 of 60 counts, none wrong; counts ending in
    6, 8 or 9 and 60 are never read there (its second digit test refuses them): games[].squadsLeftSoft says so."""
    v = SquadsLeft.read(a)
    return SquadsLeft43.read(a) if v is None and SOFT else v

def _soften(T, sx=0.5625, sy=0.75):
    """Digit shapes (font -> labels, n x 216 grey cells 12 x 18, widths) as a 4:3 stretched recording shows them: the
    game draws the HUD at its 4:3 render size (0.5625 of the width, 0.75 of the height of a 1440p 16:9 HUD), then the
    picture is scaled back up. Each shape goes down to that size and back up, then is spread again from 0 to 1."""
    out = {}
    for f, (labels, S, Wd) in T.items():
        R = []
        for c in S:
            g = Image.fromarray((c.reshape(18, 12) * 255).astype(np.uint8))
            g = np.asarray(g.resize((max(2, round(12 * sx)), max(2, round(18 * sy))), Image.BOX).resize((12, 18), Image.BILINEAR), np.float32)
            lo, hi = float(np.percentile(g, 25)), float(g.max())
            R.append(np.clip((g - lo) / max(hi - lo, 1.0), 0, 1).ravel())
        out[f] = (labels, np.array(R, np.float32), Wd)
    return out

def _merge_tables(*tables):
    """Strip shape tables (font -> (labels, shapes, widths)) joined font by font."""
    out = {}
    for T in tables:
        for f, (L, S, Wd) in T.items():
            if f in out: out[f] = (np.r_[out[f][0], L], np.r_[out[f][1], S], np.r_[out[f][2], Wd])
            else: out[f] = (L, S, Wd)
    return out

class OwnStatsRed(OwnStats):
    """The strip while it flashes red (about 2 s after one of its numbers changed): plates red or pink, the icons
    (skull, handshake, damage) saturated red or pink instead of white, the white digits unchanged, the knocks plate
    bright red with its dark digits. The digits are found and compared as in OwnStats (white on red stays sharp on the
    darkest channel); the red icons are added from the red channel, so every number is found next to its icon as
    usual and a doubtful digit is still no number. Used only when OwnStats found no damage on a strip that flash()
    calls red."""
    FLASH = 150                              # saturated red pixels in the damage icon's place (37 x 24 = 888 px)
    FLASH_X = (2235, 2291)                   # columns of the damage icon's place
    @classmethod
    def flash(cls, a):
        """True when the damage icon's place (x 2235..2290, rows 132..156) holds a red / pink icon-sized patch."""
        b = a[132:157, cls.FLASH_X[0]:cls.FLASH_X[1]].astype(np.int16)
        r, g, bl = b[..., 0], b[..., 1], b[..., 2]
        return int(((r > 180) & (g < 180) & (r - np.maximum(g, bl) > 60)).sum()) >= cls.FLASH
    INK_K = 0.3                              # the red icons are less above their red plate than white ones
    REDDISH = 50                             # icon pixels: red channel this far above green and blue
    @classmethod
    def white(cls, a):
        """The white shapes of OwnStats.white (the digits, unchanged) plus the red icons: shapes brighter than the plate
        on the red channel AND clearly red (white digits are not). The red damage icon has darker red inside and falls
        apart: pieces at most 3 px apart that together have the icon's size where it sits (x 2235..2290) are joined."""
        b = a[cls.Y0:cls.Y1, cls.X0:cls.X1].astype(np.int16)
        r = b[..., 0]; red = r - np.maximum(b[..., 1], b[..., 2])
        def reddish(w):                                       # a light pink icon also passes the white test: not a digit
            box = (slice(w[2] - cls.Y0, w[3] - cls.Y0), slice(w[0] - cls.X0, w[1] - cls.X0))
            hi = r[box] > 200
            return hi.any() and float(np.median(red[box][hi])) > cls.REDDISH
        W0 = [w for w in OwnStats.white.__func__(cls, a) if not reddish(w)]
        bg = cls._medfilt(np.median(r[cls.REF], axis=0))
        m = (r > bg + np.maximum(cls.INK, (255 - bg) * cls.INK_K)) & (red > cls.REDDISH) & (bg <= cls.PLATE)
        for w in W0: m[:, max(0, w[0] - cls.X0 - 2):w[1] - cls.X0 + 2] = False   # the digits' pink edges are not icons
        R = cls._runs(m[3:30], cls.X0, cls.Y0 + 3)
        icons = []; i = 0
        while i < len(R):
            q = R[i]; k = i; mm = q; j = None
            if 2235 <= q[0] <= 2280:
                while k + 1 < len(R) and R[k + 1][0] - mm[1] <= 3 and R[k + 1][1] - q[0] <= 41:
                    k += 1; mm = (q[0], R[k][1], min(mm[2], R[k][2]), max(mm[3], R[k][3]))
                    if 34 <= mm[1] - mm[0] <= 41 and 22 <= mm[3] - mm[2] <= 27: j = (k, mm)
            if j:
                icons.append(j[1]); i = j[0] + 1; continue
            icons.append(q); i += 1
        icons = [q for q in icons if not any(q[0] < w[1] and w[0] < q[1] for w in W0)]
        return sorted(W0 + icons)
    @classmethod
    def dark(cls, a):
        """As OwnStats.dark; the knocks icon on the red plate may fall apart in pieces: joined as in OwnStats43."""
        return _join_knocks_icon(cls, super().dark(a))

class OwnStats43(OwnStats):
    """OwnStats on a 4:3 stretched recording, read on the scanner's remapped top (pcs_scan.view_top). Its digits are
    doubtful more often (softer text), so a number may stop being read while it is still on screen with a new value:
    read() also gives '_seen', the numbers whose place was found on the strip, read or not, and the game's total is
    refused when its number was seen but not read after its last read (pcs_scan.timeline): a total too low is worse
    than none."""
    INK, INK_K = 30, 0.35
    REF = [0, 1, 32, 33]                     # plate rows further out: the softened digits bleed a row or two
    S_RIGHT = ((15, 21), (3, 15), (133, 138))   # damage digits (right of the damage icon, x >= 2270): up to 21 rows
    ALIGN = 2                                # (round tops and the red flash's soft rows reach 1-2 rows higher)
    @classmethod
    def kind(cls, b, dark=False):
        """As OwnStats.kind; right of the damage icon a white digit-sized blob up to 21 rows tall is 'S' (left of it,
        where the bigger kills / assists digits are, nothing changes)."""
        if not dark and b[0] >= 2270:
            (h0, h1), (w0, w1), (y0, y1) = cls.S_RIGHT
            if h0 <= b[3] - b[2] <= h1 and w0 <= b[1] - b[0] <= w1 and y0 <= b[2] <= y1: return 'S'
        return super().kind(b, dark)
    TRIM = 19                                # damage digits: a white dot of the plate's checker pattern often touches the top
    @classmethod
    def read(cls, a):
        out = super().read(a)
        if 'damage' not in out and cls is OwnStats43:   # the red flash after a change, as OwnStats (it was never read on 4:3)
            try: red = OwnStatsRed43._read(a) if OwnStatsRed43.flash(a) else {}
            except Exception: red = {}
            if 'damage' in red: out = red
        try: seen = tuple(sorted(cls.layout(a))) if cls.T else ()
        except Exception: seen = ()
        if seen: out['_seen'] = seen
        return out
    # the 16:9 shapes softened as a 4:3 render would draw them, plus the shapes seen on the first real 4:3 recording
    # (pcs_banner.json 'strip43'): its 1280 x 960 render draws the strip's font a little taller than a squashed 16:9
    # strip, and the softened shapes alone left most 8s, 6s and 9s doubtful (dev: damage read on 5 of 25 frames)
    T = _merge_tables(_soften(OwnStats.T), _strip_table({'strip': BANNER_T.get('strip43', {})}))
    TIGHT = 0.5                              # damage digits taller than 19 rows: rows whose strongest ink is below this go
    ACCEPT_S = 0.19                          # damage digits: nearest shape at most this far (bold end-of-game digits)
    PAIR_NEAR = 0.06                         # ... against every digit whose nearest shape is less than this further away
    PAIR_CUT, PAIR_LEAD = 0.25, 0.10         # two digits too close overall: cells where their shapes differ, lead needed there
    @classmethod
    def patch(cls, a, b, font):
        """As OwnStats.patch; a damage digit taller than 19 rows (the red flash draws a soft row above and below the
        digits, round tops reach a row higher) is first cut to the rows holding real ink, so its cells line up with the
        table's shapes."""
        if font == 'S' and b[3] - b[2] > 19:
            x0, x1, y0, y1 = b
            box = a[y0 - 2:y1 + 2, max(0, x0 - 3):x1 + 3]
            v = np.minimum(np.minimum(box[..., 0], box[..., 1]), box[..., 2]).astype(np.float32)
            s = v.ravel(); k1, k2 = int(0.25 * (s.size - 1)), int(0.97 * (s.size - 1))
            s = np.partition(s, (k1, k2)); lo, hi = float(s[k1]), float(s[k2])
            if hi - lo < cls.CONTRAST: return None
            r = ((v[2:-2, x0 - max(0, x0 - 3):x0 - max(0, x0 - 3) + x1 - x0] - lo) / (hi - lo)).max(1)
            i, j = 0, len(r)
            while j - i > 19 and r[i] < cls.TIGHT: i += 1
            while j - i > 19 and r[j - 1] < cls.TIGHT: j -= 1
            b = (x0, x1, y0 + i, y0 + j)
        return super().patch(a, b, font)
    @classmethod
    def digit(cls, a, b, font):
        """As OwnStats.digit; for damage digits, when the nearest shape is close but another digit's shape is nearly as
        close (8 / 6 differ in a few cells only, so the overall lead stays small), the two are compared again on the
        cells where their shapes differ (by more than PAIR_CUT): the nearest counts when it leads there by PAIR_LEAD
        against every digit less than PAIR_NEAR (twice MARGIN) behind overall. Else doubtful, as before."""
        lab, di, lead = super().digit(a, b, font)
        if lab is not None or font != 'S' or di > cls.ACCEPT_S or font not in cls.T: return lab, di, lead
        p = cls.patch(a, b, font)
        if p is None: return lab, di, lead
        labels, S, Wd = cls.T[font]
        d = np.abs(S - p).mean(1) + 0.5 * (np.abs(Wd - (b[1] - b[0])) > 3)
        i = int(d.argmin())
        for other in set(labels[(labels != labels[i]) & (d - d[i] < cls.PAIR_NEAR)]):  # each digit nearly as close
            k = np.flatnonzero(labels == other); j = k[d[k].argmin()]
            D = np.abs(S[i] - S[j]) > cls.PAIR_CUT
            if D.sum() < 4: return lab, di, lead
            if float(np.abs(p[D] - S[j][D]).mean() - np.abs(p[D] - S[i][D]).mean()) < cls.PAIR_LEAD: return lab, di, lead
        return str(labels[i]), di, lead
    @classmethod
    def _split(cls, m, dark):
        """As OwnStats._split; three damage digits run together into one blob (36..46 px wide, right of the damage
        icon: the softened strokes touch) are cut in three where the ink is thinnest near a third and two thirds."""
        out = []
        for b in super()._split(m, dark):
            w = b[1] - b[0]; h = b[3] - b[2]
            if dark or b[0] < 2270 or not 36 <= w <= 46 or not cls.S_RIGHT[0][0] <= h <= cls.S_RIGHT[0][1]:
                out.append(b); continue
            ink = m[:, b[0] - cls.X0:b[1] - cls.X0].sum(0)
            cuts = [k - 3 + int(ink[k - 3:k + 4].argmin()) for k in (round(w / 3), round(2 * w / 3))]
            for x0, x1 in ((0, cuts[0]), (cuts[0] + 1, cuts[1]), (cuts[1] + 1, w)):
                ys = np.where(m[:, b[0] - cls.X0 + x0:b[0] - cls.X0 + x1].any(1))[0]
                if len(ys): out.append(cls._trim(m, (b[0] + x0, b[0] + x1, cls.Y0 + 3 + int(ys[0]), cls.Y0 + 4 + int(ys[-1]))))
        return out
    @classmethod
    def white(cls, a):
        """As OwnStats.white; the damage icon, drawn smaller and scaled up, often falls apart into pieces one empty
        column apart: pieces that together have the icon's size where it sits (x 2235..2280) are joined."""
        W = super().white(a); out = []; i = 0
        while i < len(W):
            b = W[i]; k = i; m = b
            if 2235 <= b[0] <= 2280:
                while k + 1 < len(W) and W[k + 1][0] - m[1] <= 1 and W[k + 1][1] - b[0] <= 41:
                    k += 1; m = (b[0], W[k][1], min(m[2], W[k][2]), max(m[3], W[k][3]))
                if k > i and 34 <= m[1] - m[0] <= 41 and 22 <= m[3] - m[2] <= 27:
                    out.append(m); i = k + 1; continue
            out.append(b); i += 1
        return out
    @classmethod
    def dark(cls, a):
        """As OwnStats.dark; the knocks icon's lighter middle often drops out, leaving its two sides: pieces that are
        not digits and together have the icon's size (33..38 x 24..28) are joined."""
        return _join_knocks_icon(cls, super().dark(a))

class OwnStatsRed43(OwnStatsRed, OwnStats43):
    """OwnStatsRed on a 4:3 stretched recording: the red icons of OwnStatsRed, the digits cut and compared as in
    OwnStats43 (its ink cut, plate rows, trimmed blobs and shapes)."""
    INK_K = OwnStats43.INK_K
    FLASH_X = (2235, 2315)                   # the 4:3 damage icon sits further right with a short number (x 2276..2311 at 17)

def _join_knocks_icon(cls, D):
    """Dark blobs D (sorted by x): pieces that are not digits and together have the knocks icon's size (33..38 x
    24..28) are joined into one."""
    out = []; i = 0
    while i < len(D):
        b = D[i]; k = i; m = b; j = None
        while k + 1 < len(D) and D[k + 1][1] - b[0] <= 38 and cls.kind(D[k + 1], True) is None:
            k += 1; m = (b[0], D[k][1], min(m[2], D[k][2]), max(m[3], D[k][3]))
            if 33 <= m[1] - m[0] <= 38 and 24 <= m[3] - m[2] <= 28: j = (k, m)
        if j and cls.kind(b, True) is None:
            out.append(j[1]); i = j[0] + 1; continue
        out.append(b); i += 1
    return out

SINGLE_JUMP = 250      # damage: largest rise accepted from the read before a last value seen once (see stat_final)

def stat_final(reads, t0, t1, end=None, single_jump=None):
    """reads: [(t, value)] of a number that only grows during a game (damage, kills, assists, knocks).
    end: time of the last read of the strip in this game (any of its numbers): a number whose own last read is more
    than 10 s before it stopped being readable while the strip was still there, so its last value is not the total.
    single_jump: None = a last value seen only once is never the total; a number = it is, when consistent (below).
    -> (final value, time it was first read, time of the last read of any value, rests on a single read) or None.

    A value counts once it was read twice in a row (no other value read between). Normally the final value is the
    value of the LAST TWO reads of the game, which must be equal. The number often grows in the very last second of
    a game (damage in a final fight: 355 -> 375, 262 -> 297 -> 353, 106 -> 164 on the last frame with the strip),
    so with single_jump the last read alone is taken (coach's decision, 16 Nov 2026) when it is consistent:
    it is higher than EVERY earlier read of the game (a misread digit mostly gives a lower value, which this
    refuses) and at most single_jump above the read just before it (a misread higher digit gives a jump of hundreds;
    the largest real rise between two reads in our recordings was 178). Each read already passed the digit test.
    Always refused: values read twice that go down inside a game (a misread, or another player's strip), and a
    number whose last read is more than 10 s before the strip's (its value is only a floor)."""
    R = [(t, v) for t, v in reads if t0 <= t < t1]
    if len(R) < 2: return None
    if end is not None and R[-1][0] < end - 10: return None
    vals = [R[i][1] for i in range(1, len(R)) if R[i][1] == R[i - 1][1]]
    if any(b < a for a, b in zip(vals, vals[1:])): return None
    v = R[-1][1]
    if R[-2][1] == v:
        first = next(R[i - 1][0] for i in range(1, len(R)) if R[i][1] == v and R[i - 1][1] == v)
        return v, round(first, 2), round(R[-1][0], 2), False
    if single_jump is None or not vals: return None
    if v <= max(x for _, x in R[:-1]) or v - R[-2][1] > single_jump: return None
    return v, round(R[-1][0], 2), round(R[-1][0], 2), True

def squads_timeline(reads, t0, t1):
    """reads: [(t, n)] over the recording. -> [[t, n]]: when each new, lower count was first seen in this game.
    The count only goes down during a game; a value counts once it was read twice within 30 s, so one bad read
    never moves it. The first entry is the number of squads at the start."""
    R = [(t, n) for t, n in reads if t0 <= t < t1]; out = []
    for i, (t, n) in enumerate(R):
        if out and n >= out[-1][1]: continue
        if any(n2 == n and 0 < t2 - t <= 30 for t2, n2 in R[i + 1:i + 40]): out.append([round(t, 2), n])
    return out


# ---------- game mode: ranked badge (RP panel, top right) ----------
try: RANK_T = np.load(os.path.join(HERE, 'rank_rp.npy')).astype(np.float32)
except Exception: RANK_T = None
def ranked(a):
    """True when the ranked RP panel (top-right, under the rank badge) is on screen."""
    if RANK_T is None: return False
    g = a[120:190, 2480:2545].astype(np.float32).mean(2); T = RANK_T - RANK_T.mean(); tn = np.sqrt((T * T).sum())
    best = -1
    for dy in (0, 4, 8):
        for dx in (0, 4, 8):
            x = g[dy:dy + T.shape[0], dx:dx + T.shape[1]]
            if x.shape != T.shape: continue
            x = x - x.mean(); best = max(best, float((x * T).sum() / (np.sqrt((x * x).sum()) * tn + 1e-9)))
    return best > 0.5
