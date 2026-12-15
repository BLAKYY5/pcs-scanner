#!/usr/bin/env python3
"""Build the 'recap' shapes in scanner/pcs_banner.json (characters of the end-of-game summary, pcs_recap) from our own
recordings and the truths read by eye in a check set.

A developer tool for the coach's PC, not part of the app (not bundled in the exe).

  python tools/recap_signs.py <checkset-recap.json> --video "<folder>[;<folder>]" [--split dev] [--write]

Only the truths of the given split are used (default dev: the held-out games stay unseen). For each truth the keyframe
nearest its time is decoded with the scanner's own keyframes(); every number of the three cards and of the title band
is cut into characters (pcs_recap.glyphs / header) and lined up with the truth's text ("3 / 0 / 3" -> 3, /, 0, /, 3;
damage 1910 -> 1, ',', 9, 1, 0; survival 283 s -> 4, ':', 4, 3). A row whose character count differs from its text is
left out. Each label's shape = the mean of its 12 x 18 grey cells (4 bits per cell), one per size (numbers 'S', title
band 'B'), with the mean width / height. Commas and colons are told by their place (pcs_recap.char): not stored.
Only numbers derived from the frames go into the table; frames and recordings never go into the repo.
"""
import os, sys, json, argparse, glob
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'scanner'))
import pcs_recap as R      # noqa: E402

TABLE = os.path.join(HERE, '..', 'scanner', 'pcs_banner.json')
F = ('kills', 'assists', 'knocks', 'damage', 'survival', 'revives', 'respawns')


def card_texts(c):
    """{field: value} of one card -> {row key: expected text} for the rows the truth knows."""
    out = {}
    if all(k in c for k in ('kills', 'assists', 'knocks')): out['kak'] = f"{c['kills']}/{c['assists']}/{c['knocks']}"
    if 'damage' in c: out['damage'] = f"{c['damage']:,}"
    if 'survival' in c: out['survival'] = f"{c['survival'] // 60}:{c['survival'] % 60:02d}"
    for k in ('revives', 'respawns'):
        if k in c: out[k] = str(c[k])
    return out


def truth_cards(tr):
    me = {f: tr['recap' + f[0].upper() + f[1:]] for f in F if 'recap' + f[0].upper() + f[1:] in tr}
    return [tr.get('recapLeft') or {}, me, tr.get('recapRight') or {}]


def collect(a, tr, samples, misses):
    rows = dict(R.ROWS)
    for x0, c in zip(R.CARDS, truth_cards(tr)):
        for key, want in card_texts(c).items():
            y = rows[key]; bs = R.glyphs(a, y, x0)
            want = want.replace(' ', '')
            if not bs or len(bs) != len(want): misses.append((tr['recording'], tr['t'], x0, key, want, len(bs or []))); continue
            for b, ch in zip(bs, want):
                if ch in ',:': continue
                p = R.patch(a, b)
                if p is not None: samples.setdefault(('S', ch), []).append((p, (b[1] - b[0]) / max(1, b[3] - b[2])))
    # title band: '#n' and the squad's kills
    hb = header_boxes(a)
    for key, want in (('placement', '#%s'), ('squadKills', '%s')):
        f = 'recap' + key[0].upper() + key[1:]
        if f not in tr or hb is None: continue
        bs = hb[0] if key == 'placement' else hb[1]; want = want % tr[f]
        if len(bs) != len(want): misses.append((tr['recording'], tr['t'], 'header', key, want, len(bs))); continue
        for b, ch in zip(bs, want):
            p = R.patch(a, b)
            if p is not None: samples.setdefault(('B', ch), []).append((p, (b[1] - b[0]) / max(1, b[3] - b[2])))


def header_boxes(a):
    """The two groups of big yellow characters in the title band (as pcs_recap.header cuts them), or None."""
    y0, y1, x0, x1 = R.HDR
    s = a[y0:y1, x0:x1]
    r, g, b = s[..., 0].astype(np.int16), s[..., 1].astype(np.int16), s[..., 2].astype(np.int16)
    m = (r > 180) & (g > 130) & (b < 110) & (r - b > 110)
    col = m.any(0); groups = []; x = 0; n = len(col)
    while x < n:
        if not col[x]: x += 1; continue
        e = x
        while e < n and col[e]: e += 1
        ys = np.flatnonzero(m[:, x:e].any(1))
        bx = (x0 + x, x0 + e, y0 + int(ys[0]), y0 + int(ys[-1]) + 1)
        if R.HDR_H[0] <= bx[3] - bx[2] <= R.HDR_H[1]:
            if groups and bx[0] - groups[-1][-1][1] < 40: groups[-1].append(bx)
            else: groups.append([bx])
        x = e
    return groups if len(groups) == 2 else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('checkset'); ap.add_argument('--video', required=True); ap.add_argument('--split', default='dev')
    ap.add_argument('--write', action='store_true')
    a = ap.parse_args()
    import pcs_scan as S
    files = {}
    for r in a.video.split(';'):
        for f in glob.glob(os.path.join(r, '**', '*'), recursive=True):
            if f.lower().endswith(('.mp4', '.mkv')): files.setdefault(os.path.basename(f), f)
    truths = [t for t in json.load(open(a.checkset, encoding='utf-8'))['truths'] if t.get('split') == a.split]
    samples = {}; misses = []
    for tr in truths:
        fr = [(t, img) for t, img in S.keyframes(files[tr['recording']], max(0.0, tr['t'] - 0.6), tr['t'] + 0.6)]
        if not fr: print('  no keyframe at', tr['recording'], tr['t']); continue
        t, img = min(fr, key=lambda x: abs(x[0] - tr['t']))
        collect(img, tr, samples, misses)
    table = []
    for (size, ch), L in sorted(samples.items()):
        P = np.mean([p for p, _ in L], 0); ratio = float(np.mean([r for _, r in L]))
        table.append([ch, ''.join('%x' % int(round(v * 15)) for v in P), round(ratio, 3), size, len(L)])
        print(f'  {size} {ch!r}: {len(L)} samples, width / height {ratio:.2f}')
    for m in misses: print('  row not lined up:', m)
    if a.write:
        # the rest of the file is kept byte for byte: the recap keys are the last lines, replaced on each run
        s = open(TABLE, encoding='utf-8', newline='').read()
        nl = '\r\n' if '\r\n' in s else '\n'; s = s.replace('\r\n', '\n')
        mark = s.find(',\n"recap": ')
        s = (s[:mark] if mark >= 0 else s.rstrip().rstrip('}').rstrip()) + ',\n"recap": ' + \
            json.dumps([r[:4] for r in table], separators=(',', ':')) + ',\n"recapNote": ' + json.dumps(
                'end-of-game summary characters (pcs_recap): [label, 12 x 18 grey cells 0..f, width / height, size S '
                'numbers / B title band], means over our own recordings (dev truths), built by tools/recap_signs.py') + '\n}\n'
        json.loads(s)
        open(TABLE, 'w', encoding='utf-8', newline='').write(s.replace('\n', nl))
        print('  written', TABLE)


if __name__ == '__main__':
    main()
