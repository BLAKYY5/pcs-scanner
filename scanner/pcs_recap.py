"""End-of-game squad recap: the player's real knocks (and the rest of his game) from the summary screen.

When the squad is out (or wins), Apex shows a summary screen ("SUMMARY" tab after the match, also called the stat
recap / credits): a coloured title band ("SQUAD ELIMINATED" red, "MATCH SUMMARY" green, "CHAMPIONS" gold) with
"SQUAD PLACED #n" and "TOTAL KILLS WITH SQUAD n" at its right, then one card per squad member, the recording player
in the middle. Each card lists, under small grey labels, in this order:
  Kills / Assists / Knocks   orange, "k / a / n"     <- the player's real knocks (the in-game strip has none:
                                                         its third number is team assists, pcs_hud.OwnStats)
  Damage Dealt               white, "1,910"
  Survival Time              white, "m:ss" (minutes can pass 60: "17:39")
  Revive Given               white
  Respawn Given              white
Seen on the Ranked recordings of Nov / Dec 2026 (S31) at 2560 x 1440. The numbers sit at fixed places on the
finished screen: cards' numbers start at x = 310, 1017, 1724; rows 552, 646, 739, 833, 926 (29 px high). While the
screen slides in or out nothing is at its place: those keyframes are not read (each number must start where it
should and its rows above and below must be clear). Custom lobbies (scrims) end on "GAME OVER" and the lobby's
match table instead: no card there unless a player opens the summary tab himself.

Each character is cut at its own contrast, squeezed to 12 x 18 grey cells (its own box) and compared with the shapes in
pcs_banner.json ('recap': [label, 216 hex cells, width / height], from our own recordings, built by
tools/recap_signs.py); commas and colons are told by their place in the row. A character must be close to a shape AND
clearly closer than to any other label's; one doubtful character = no number. A game's value of a field is the one
read on at least two keyframes, with no other value read twice (never one read alone). A screen read on a single
keyframe (players often go on to spectating at once: up for less than ~2 s) is read again on the frames between
keyframes (10 a second, 1 s either side, `attach(frames=...)`): a value then needs frames at least 0.5 s apart that
agree, no other value on two frames, none on the keyframe.
"""
import json
import os
import re
import sys
from collections import Counter

import numpy as np

_HERE = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))

CARDS = (310, 1017, 1724)           # x where each card's numbers start (2560 x 1440); the middle card is the player's
ME = 1
ROWS = (('kak', 552), ('damage', 646), ('survival', 739), ('revives', 833), ('respawns', 926))
RH = 29                             # rows of a number
SPAN = 236                          # a number lies in x0 - 8 .. x0 + SPAN (the card's picture begins further right)
INK = 150                           # brightest channel above this: ink (white numbers, orange k / a / n); card < 110
LEFT = 9                            # a number starts at most this far from its card's x
GAP = 22                            # columns without ink that end a number
HDR = (222, 292, 1700, 2520)        # title band, right part: '#n' placement and the squad's total kills (yellow, ~56 px)
HDR_H = (44, 62)                    # height of the big yellow characters
ACCEPT, MARGIN = 0.17, 0.04         # mean grey difference to the nearest shape; lead over another label
MARGIN43 = 0.025                    # 4:3 stretched (rows drawn at 75 % and scaled back up): 8 / 6 / 9 lead by 0.03..0.04
FIELDS = ('kills', 'assists', 'knocks', 'damage', 'survival', 'revives', 'respawns')


def _table():
    try: t = json.load(open(os.path.join(_HERE, 'pcs_banner.json'), encoding='utf-8')).get('recap') or []
    except Exception: t = []
    if not t: return None
    return (np.array([r[0] for r in t]), np.array([[int(c, 16) / 15.0 for c in r[1]] for r in t], np.float32),
            np.array([r[2] for r in t], np.float32), [r[3] for r in t])
T = _table()                        # (labels, shapes n x 216, width / height, size 'S' numbers / 'B' title band)

_LIN = {}
def _lin(n, m):
    """n x m matrix that resamples m values to n (linear, pixel centres aligned)."""
    if (n, m) not in _LIN:
        R = np.zeros((n, m), np.float32); x = (np.arange(n) + 0.5) * m / n - 0.5
        x0 = np.clip(np.floor(x).astype(int), 0, m - 1); x1 = np.clip(x0 + 1, 0, m - 1); f = np.clip(x - x0, 0, 1)
        np.add.at(R, (np.arange(n), x0), 1 - f); np.add.at(R, (np.arange(n), x1), f)
        _LIN[(n, m)] = R
    return _LIN[(n, m)]


def _bright(s):
    """Brightest channel per pixel (channel planes: fast), int16."""
    return np.maximum(np.maximum(s[..., 0], s[..., 1]), s[..., 2]).astype(np.int16)


def shown(a):
    """Cheap test (a few small boxes): the finished recap screen is up. The player's card shows its orange k / a / n
    and white damage at their places, with clear rows above and below the damage."""
    k = a[552:581, CARDS[ME] - 6:CARDS[ME] + 120]
    r, g, b = k[..., 0], k[..., 1], k[..., 2]
    if int(((r > 200) & (g > 90) & (g < 200) & (b < 120)).sum()) < 30: return False
    if int((_bright(a[646:675, CARDS[ME] - 6:CARDS[ME] + 120]) > 200).sum()) < 30: return False
    return not (_bright(a[637:644, CARDS[ME] - 6:CARDS[ME] + 60]) > INK).any() and \
        not (_bright(a[680:690, CARDS[ME] - 6:CARDS[ME] + 60]) > INK).any()


def glyphs(a, y, x0):
    """The characters of the number at row y, card x x0 -> [(x0, x1, y0, y1)] (frame coordinates, y1 / x1 exclusive),
    or None when the row does not hold a clean number (nothing, or not starting at the card's x)."""
    lo = x0 - 8
    band = _bright(a[y - 9:y + RH + 11, lo:x0 + SPAN]) > INK
    mid = band[9:9 + RH]; edge = band[:7].any(0) | band[-6:].any(0)     # ink above / below the row (a comma reaches 4 rows
    #                                                                       under it): not text, the card's picture
    col = mid.any(0)
    xs = np.flatnonzero(col)
    if not len(xs) or xs[0] > 8 + LEFT or xs[0] < 2 or edge[xs[0]]: return None
    out = []; x = int(xs[0]); n = len(col)
    while x < n:
        e = x
        while e < n and col[e]: e += 1
        if edge[x:e].any(): break                                   # the card's picture: the number ended before
        ys = np.flatnonzero(mid[:, x:e].any(1))
        out.append((lo + x, lo + e, y + int(ys[0]), y + int(ys[-1]) + 1))
        nxt = np.flatnonzero(col[e:e + GAP + 1])
        if not len(nxt): break
        x = e + int(nxt[0])
    return out


def patch(a, b):
    """A character's ink from 0 (card) to 1 (stroke), at its own contrast, as 12 x 18 grey cells (its own box)."""
    x0, x1, y0, y1 = b
    v = _bright(a[y0:y1, x0:x1]).astype(np.float32)
    bg = float(np.percentile(_bright(a[y0 - 3:y1 + 3, x0 - 3:x1 + 3]), 25)); hi = float(v.max())
    if hi - bg < 60: return None
    g = np.clip((v - bg) / (hi - bg), 0, 1)
    return (_lin(18, g.shape[0]) @ g @ _lin(12, g.shape[1]).T).ravel()


def char(a, b, y, h=RH, margin=MARGIN):
    """-> (label, distance, lead). ',' and ':' by place; others against the shapes; None = doubtful."""
    x0, x1, y0, y1 = b
    if y0 - y > 0.55 * h and y1 - y0 < 0.45 * h: return ',', 0.0, 1.0           # low and short: a comma
    m = _bright(a[y0:y1, x0:x1]) > INK
    rows = m.any(1)
    if x1 - x0 <= 0.3 * h and y1 - y0 > 0.45 * h and not rows[len(rows) // 3:2 * len(rows) // 3].all() and \
            rows[:3].any() and rows[-3:].any() and (~rows).sum() >= 0.3 * len(rows):
        return ':', 0.0, 1.0                                                    # two dots with a hole between
    if T is None: return None, 1.0, 0.0
    p = patch(a, b)
    if p is None: return None, 1.0, 0.0
    labels, S, R, _ = T
    d = np.abs(S - p).mean(1) + 0.5 * (np.abs(R - (x1 - x0) / max(1, y1 - y0)) > 0.12)
    i = int(d.argmin()); lab = str(labels[i]); di = float(d[i])
    rest = d[labels != labels[i]]; other = float(rest.min()) if len(rest) else 1.0
    if di > ACCEPT or other - di < margin: return None, di, other - di
    return lab, di, other - di


def text(a, bs, y, h=RH, margin=MARGIN):
    s = ''
    for b in bs:
        c = char(a, b, y, h, margin)[0]
        if c is None: return None
        s += c
    return s


KAK = re.compile(r'^(\d{1,2})/(\d{1,2})/(\d{1,2})$')
DMG = re.compile(r'^(\d{1,3})(?:,(\d{3}))?$')
TIME = re.compile(r'^(\d{1,2}):([0-5]\d)$')
ONE = re.compile(r'^(\d{1,2})$')


def card(a, x0, margin=MARGIN):
    """The numbers of one card -> {field: value} with the ones read cleanly ({} when none)."""
    out = {}
    for key, y in ROWS:
        bs = glyphs(a, y, x0)
        s = text(a, bs, y, RH, margin) if bs else None
        if not s: continue
        if key == 'kak':
            m = KAK.match(s)
            if m: out['kills'], out['assists'], out['knocks'] = (int(v) for v in m.groups())
        elif key == 'damage':
            m = DMG.match(s)
            if m and not (m.group(2) is None and len(m.group(1)) > 3) and not (len(s) > 1 and s[0] == '0'):
                out['damage'] = int(m.group(1) + (m.group(2) or ''))
        elif key == 'survival':
            m = TIME.match(s)
            if m: out['survival'] = int(m.group(1)) * 60 + int(m.group(2))
        else:
            m = ONE.match(s)
            if m and not (len(s) > 1 and s[0] == '0'): out[key] = int(s)
    return out


def header(a, margin=MARGIN):
    """'#n' (squad placed) and the squad's total kills, the big yellow characters at the title band's right.
    -> {'placement', 'squadKills'} with what was read."""
    y0, y1, x0, x1 = HDR
    s = a[y0:y1, x0:x1]
    r, g, b = s[..., 0].astype(np.int16), s[..., 1].astype(np.int16), s[..., 2].astype(np.int16)
    m = (r > 180) & (g > 130) & (b < 110) & (r - b > 110)
    col = m.any(0); xs = np.flatnonzero(col)
    if not len(xs): return {}
    groups = []; x = int(xs[0]); n = len(col)
    while x < n:                                                    # characters, grouped where they are < 40 px apart
        e = x
        while e < n and col[e]: e += 1
        ys = np.flatnonzero(m[:, x:e].any(1))
        bx = (x0 + x, x0 + e, y0 + int(ys[0]), y0 + int(ys[-1]) + 1)
        if HDR_H[0] <= bx[3] - bx[2] <= HDR_H[1]:
            if groups and bx[0] - groups[-1][-1][1] < 40: groups[-1].append(bx)
            else: groups.append([bx])
        nxt = np.flatnonzero(col[e:])
        if not len(nxt): break
        x = e + int(nxt[0])
    out = {}
    if len(groups) != 2: return out
    p = text(a, groups[0], groups[0][0][2], 56, margin); k = text(a, groups[1], groups[1][0][2], 56, margin)
    if p and re.match(r'^#([1-9]\d?)$', p): out['placement'] = int(p[1:])
    if k and re.match(r'^(0|[1-9]\d?)$', k): out['squadKills'] = int(k)
    return out


def banner(a):
    """Colour of the title band left of its words: red (squad eliminated), green (match summary), gold (champions)."""
    s = a[238:276, 300:520].reshape(-1, 3).astype(np.float32).mean(0)
    r, g, b = (float(v) for v in s)
    if r > 1.6 * g and r > 1.6 * b: return 'red'
    if g > r and g > b: return 'green'
    if r > b * 1.5 and g > b * 1.2: return 'gold'
    return None


def read(a, margin=MARGIN):
    """a: full 16:9 frame (2560 x 1440). -> None (no finished recap screen) or {'cards': [left, player, right]
    ({field: value} each), 'placement'?, 'squadKills'?, 'banner'}. margin: MARGIN43 for a 4:3 stretched recording's
    remapped view (pcs_scan.view_recap)."""
    if not shown(a): return None
    cards = [card(a, x0, margin) for x0 in CARDS]
    if not cards[ME]: return None
    r = {'cards': cards, 'banner': banner(a)}
    r.update(header(a, margin))
    return r


def _pick(vals):
    """The value read on at least two keyframes, with no other value read twice; else None."""
    c = Counter(vals).most_common()
    if not c or c[0][1] < 2 or (len(c) > 1 and c[1][1] >= 2): return None
    return c[0][0]


FINE_FPS = 10                       # frames read per second between keyframes (a screen up for a single keyframe)
FINE_SPAN = 0.5                     # ... a value counts when read on frames at least this far apart
FINE_WINDOW = 1.0                   # ... from this long before to this long after the keyframe that read it once


def _pick_span(tv, keyframe_vals):
    """tv: [(t, value)] from frames between keyframes. The one value read on frames >= FINE_SPAN apart, with no other
    value read on two frames and none on any keyframe (keyframe_vals); else None."""
    by = {}
    for t, v in tv: by.setdefault(v, []).append(t)
    ok = [v for v, ts in by.items() if max(ts) - min(ts) >= FINE_SPAN - 1e-6]
    if len(ok) != 1 or sum(len(ts) >= 2 for ts in by.values()) > 1: return None
    if any(v != ok[0] for v in keyframe_vals): return None
    return ok[0]


def _fuse_card(reads, i, fine):
    out = {}
    for f in FIELDS:
        kv = [r['cards'][i][f] for _, r in reads if f in r['cards'][i]]
        v = _pick(kv)
        if v is None and fine: v = _pick_span([(t, r['cards'][i][f]) for t, r in fine if f in r['cards'][i]], kv)
        if v is not None: out[f] = v
    return out


def fuse(reads, fine=None):
    """reads: [(t, read())] of one game -> games[].recap, or None when no field could be confirmed. fine: [(t, read())]
    of the frames between keyframes around a screen read once (see attach): a field the keyframes leave unconfirmed
    may then come from them (frames >= FINE_SPAN apart that agree, nothing else read on two frames or any keyframe)."""
    if not reads: return None
    fields = _fuse_card(reads, ME, fine)
    for f in ('placement', 'squadKills'):
        kv = [r[f] for _, r in reads if f in r]
        v = _pick(kv)
        if v is None and fine: v = _pick_span([(t, r[f]) for t, r in fine if f in r], kv)
        if v is not None: fields[f] = v
    mates = [_fuse_card(reads, i, fine) for i in (0, 2)]
    if not fields and not any(mates): return None
    b = _pick([r['banner'] for _, r in reads if r.get('banner')])
    out = {'t': round(float(reads[0][0]), 2), 'fields': fields, 'reads': len(reads), 'mates': mates}
    if b: out['banner'] = b
    if fine: out['fineReads'] = len(fine)
    return out


def attach(games, reads, frames=None, margin=MARGIN):
    """games[].recap from the recap reads [(t, read())]: each game gets the screens seen from its start to the next
    game's start. No recap screen read = no 'recap' key (the player left before it, or a custom lobby).
    frames(a, b) -> [(t, frame as read() takes it)] (pcs_scan.recap_frames: FINE_FPS frames a second of the recording):
    when the player's card was read on a single keyframe (the screen was up for less than ~2 s: the player went on to
    spectating), the frames from FINE_WINDOW before to FINE_WINDOW after it are read too, so its numbers can still be
    confirmed on two pictures (`fineReads` = how many of those frames read the screen)."""
    for gi, g in enumerate(games):
        hi = games[gi + 1]['tStart'] if gi + 1 < len(games) else float('inf')
        rs = [(t, r) for t, r in reads if g['tStart'] <= t < hi]
        fine = None
        if frames is not None and len(rs) == 1 and rs[0][1]['cards'][ME]:
            t0 = rs[0][0]
            fine = []
            try:
                for t, a in frames(max(g['tStart'], t0 - FINE_WINDOW), min(hi, t0 + FINE_WINDOW)):
                    r = read(a, margin)
                    if r: fine.append((t, r))
            except Exception:
                fine = None
        rc = fuse(rs, fine)
        if rc: g['recap'] = rc
    return games
