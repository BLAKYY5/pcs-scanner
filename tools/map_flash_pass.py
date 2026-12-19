#!/usr/bin/env python3
"""Map flash pass: the full map and inventory opens the keyframes missed, from every frame of a recording.

A developer / server tool for the team server PC (coach, 19 Dec 2026: "Also do the map flashes server pass"), not
part of the app (not bundled in the exe). The player's scan reads one keyframe a second: a map flashed on screen for
less than a second between two keyframes is not seen (2 games of 6 Dec: 38 of 61 sub-second map flashes seen). This
pass decodes every frame of each game on the GPU and runs the scanner's own gates on it (`MapReader.is_map`,
`pcs_inventory.is_open`), then adds the opens the scan does not have to a copy of the scan.

  python tools/map_flash_pass.py "<recording>" --scan "<recording>.scan.json" --out <dir> [--every N] [--decoder X]

It needs the full recording (the team hub only ever gets a keyframes-only copy: this runs on recordings that are on
this PC). Writes, in --out (never next to the recording unless --out says so):
  <name>.flashes.json   every open found per game (also the ones the scan had), decoder, frames, seconds: times only
  <name>.scan.json      the scan with the missed opens ADDED (add-only: the scan's own entries are never changed):
                        mapOpens += [t0, t1, "map", "flash"], inventoryOpens += [t0, t1, "inventory", "flash"]
                        (element 3 = where the open came from), in time order; top level `flashPass` says how.
                        Run again on its own output: only the entries marked "flash" are replaced.
16:9 recordings only (the inventory gate is 16:9 only). Footage never leaves this PC: only times are written.
"""
import os, sys, re, json, time, argparse, subprocess, threading, queue
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'scanner'))
import pcs_scan                          # noqa: E402
import pcs_hud as HUD                    # noqa: E402
import pcs_inventory                     # noqa: E402

W, H = 2560, 1440
V = 1
SOURCE = 'flash'
JOIN = 0.5          # s: gate frames closer than this are one open (as the 20 Hz study of 19 Dec 2026)
MIN_FRAMES = 2      # frames in a row the gate must fire on (one frame of 60 = 17 ms is not a look)
# Only these rows are converted to RGB and piped (y0, y1 even for 4:2:0). The gates read:
#   is_map    a[1362:1430:2, ::4], a[1375:1420, 40:320]            (dark key-hint bar, M keycap / Close Map)
#   is_open   a[1368:1432:8, 260:2300:16], pcs_inventory.BOXES     (dark bottom, weapon card numbers 1 and 2)
BANDS = ((1360, 1432), (218, 254))


def _gpu_opts(path, want=None):
    """ffmpeg options decoding on the GPU with the frames kept there, and the filter that brings them down.
    want = 'cuda' | 'd3d11va' | 'cpu' | None (d3d11va when it works, else cuda, else the CPU)."""
    codec = pcs_scan._codec(path); nat = pcs_scan.NATIVE.get(codec, '')
    cv = ['-c:v', nat] if nat else []
    cands = [want] if want else ['d3d11va', 'cuda', 'cpu']     # d3d11va: any GPU vendor, and faster here
    for c in cands:
        if c == 'cpu':
            return 'CPU', [], ''
        o = ['-hwaccel', c, '-hwaccel_output_format', {'d3d11va': 'd3d11'}.get(c, c)] + cv
        try:
            r = subprocess.run(['ffmpeg', '-v', 'error'] + o + ['-t', '0.2', '-i', path, '-an', '-vf', 'hwdownload,format=nv12',
                                '-f', 'null', '-'], stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                               creationflags=0x08000000 if os.name == 'nt' else 0)
            if r.returncode == 0:
                return f'GPU {c}', o, 'hwdownload,format=nv12,'
        except Exception:
            pass
    return 'CPU', [], ''


def band_frames(path, a, b, dec, every=1):
    """Every `every`-th frame from a to b (s, recording time), as (t, full black frame with the gate bands filled in).
    The picture goes the scan's way (HUD.sw_format, HUD.CROP, scale to 2560 x 1440), so the gates see the scan's pixels."""
    name, opts, down = dec
    sel = f"select='not(mod(n\\,{every}))'," if every > 1 else ''
    hbands = sum(y1 - y0 for y0, y1 in BANDS)
    split = f'split={len(BANDS)}' + ''.join(f'[s{i}]' for i in range(len(BANDS))) + ';'
    crops = ''.join(f'[s{i}]crop={W}:{y1 - y0}:0:{y0}[c{i}];' for i, (y0, y1) in enumerate(BANDS))
    stack = ''.join(f'[c{i}]' for i in range(len(BANDS))) + f'vstack={len(BANDS)},showinfo'
    fmt = HUD.sw_format(path, ['-hwaccel', 'x'])           # 'format=<the CPU decoder's pix_fmt>,' (lossless repack)
    if HUD.CROP or tuple(pcs_scan.probe(path)) != (W, H):
        # black bars or another size: the whole picture the scan's way first (slower: every frame scaled)
        vf = sel + down + fmt + HUD.CROP + f'scale={W}:{H},' + split + crops + stack
    else:
        # 2560 x 1440 (the scale is a no-op): cut the bands first, then the same repack and RGB route on the bands only
        # (a crop at even rows of a 4:2:0 picture keeps every value: same RGB bytes as on the whole frame)
        vf = sel + down + split + crops + ''.join(f'[c{i}]' for i in range(len(BANDS))) + f'vstack={len(BANDS)},' + fmt + 'showinfo'
    cmd = ['ffmpeg', '-hide_banner', '-nostats', '-v', 'info'] + opts + ['-copyts', '-ss', f'{max(0.0, a):.3f}', '-t', f'{b - max(0.0, a):.3f}',
           '-i', path, '-an', '-fps_mode', 'passthrough', '-filter_complex', vf, '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-']
    pr = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                          creationflags=0x08000000 if os.name == 'nt' else 0)
    ts = queue.Queue(); tail = []
    def rd():
        for line in pr.stderr:
            m = re.search(rb'pts_time:([0-9.]+)', line)
            if m: ts.put(float(m.group(1)))
            elif line.strip(): tail[-3:] = [line.strip()[-200:]]
    threading.Thread(target=rd, daemon=True).start()
    full = np.zeros((H, W, 3), np.uint8); n = W * hbands * 3; buf = bytearray(n); ended = False
    try:
        while True:
            if not pcs_scan._read_full(pr.stdout, buf): ended = True; break
            t = ts.get(timeout=30)
            s = np.frombuffer(buf, np.uint8).reshape(hbands, W, 3); r = 0
            for y0, y1 in BANDS:
                full[y0:y1] = s[r:r + y1 - y0]; r += y1 - y0
            yield t, full
    finally:
        if pr.poll() is None: pr.kill()
        rc = pr.wait()
    if ended and rc:
        raise RuntimeError(f'ffmpeg stopped (exit {rc}) in {a:.1f}..{b:.1f}: {tail}')


def wide_key(a):
    """MapReader.is_map's keycap test also passes on other screens with a key hint at the bottom left: the inventory
    and menus ("ESC  Back") and the death / spectate screen ("LSHIFT  Show Player Banner"), seen on 6 Dec 21.31. The
    map's "M" keycap ends at x ~114 at 1440p, with a dark gap before "Close Map"; those wider keycaps are lit there."""
    return (HUD.minmax(a[1380:1415, 116:123])[1] > 150).mean() > 0.5


def map_gate(a, inv=None):
    """The full map is open: the scanner's gate, minus the inventory screen and the screens with a wider key hint."""
    if not pcs_scan.MapReader.is_map(a): return False
    if (pcs_inventory.is_open(a) if inv is None else inv): return False
    return not wide_key(a)


def runs(rows, join=JOIN, min_frames=MIN_FRAMES):
    """rows = [(t, flag)] in time order -> [[t0, t1]] (first and last frame seen open). Frames closer than `join` are
    one open; an open needs `min_frames` gate frames."""
    out = []
    for t, f in rows:
        if not f: continue
        if out and t - out[-1][1] <= join: out[-1][1] = t; out[-1][2] += 1
        else: out.append([t, t, 1])
    return [[round(a, 3), round(b, 3)] for a, b, n in out if n >= min_frames]


def windows(games):
    """Each game's window, as pcs_scan.screen_opens: its start to the next game's start, at most 2 s after tEndGame.
    Skipped (Wildcard) games get none."""
    out = []
    for i, g in enumerate(games):
        if g.get('skipped'): out.append(None); continue
        t0 = g['tStart']; t1 = games[i + 1]['tStart'] if i + 1 < len(games) else None
        end = g.get('tEndGame')
        if end is not None: t1 = end + 2 if t1 is None else min(t1, end + 2)
        out.append((float(t0), None if t1 is None else float(t1)))
    return out


def _overlaps(a, b, spans, tol=0.05):
    return any(a - tol <= s[1] and s[0] <= b + tol for s in spans)


def merge(scan, fine, info):
    """Adds to `scan` (in place, and returns it) the fine opens the scan's own opens don't overlap.
    fine = {game index: {'map': [[t0, t1]], 'inventory': [[t0, t1]]}}. Entries marked SOURCE from an earlier pass are
    replaced; every other entry stays exactly as it was."""
    added = {'map': 0, 'inventory': 0}
    for gi, g in enumerate(scan.get('games') or []):
        for kind, field in (('map', 'mapOpens'), ('inventory', 'inventoryOpens')):
            if field not in g: continue           # a scan without the field (before 1.16.2) is not given one
            own = [e for e in g[field] if not (len(e) >= 4 and e[3] == SOURCE)]
            new = [[a, b, kind, SOURCE] for a, b in (fine.get(gi) or fine.get(str(gi)) or {}).get(kind, []) if not _overlaps(a, b, own)]
            added[kind] += len(new)
            g[field] = sorted(own + new, key=lambda e: (e[0], e[1]))
    scan['flashPass'] = dict(info, v=V, added=added)
    return scan


JOBS = 2            # game windows decoded at once (the GPU decoder is far from full with one; the gates are ~0.4 ms)


def _game(path, a, b, dec, every, frames_too):
    rows_m, rows_i = [], []; tg = time.time(); gt = 0.0
    for t, img in band_frames(path, a, b, dec, every):
        t1 = time.time()
        inv = pcs_inventory.is_open(img)
        rows_m.append((t, map_gate(img, inv))); rows_i.append((t, inv))
        gt += time.time() - t1
    out = {'window': [round(a, 2), round(b, 2)], 'map': runs(rows_m), 'inventory': runs(rows_i), 'frames': len(rows_m),
           'seconds': round(time.time() - tg, 1), 'gateSeconds': round(gt, 2)}
    if frames_too:      # every frame the gates fired on (for checks: times only)
        out['mapFrames'] = [round(t, 3) for t, f in rows_m if f]; out['inventoryFrames'] = [round(t, 3) for t, f in rows_i if f]
    return out


def run(path, scan, every=1, want=None, quiet=False, jobs=JOBS, frames_too=False):
    """The fine opens per game of the recording: {gi: {'map': [[t0, t1]], 'inventory': [[t0, t1]], ...}} and what it
    took. Game windows are decoded `jobs` at a time."""
    t_all = time.time()
    dec = _gpu_opts(path, want)
    pcs_scan.DECODER = (dec[0], dec[1]); HUD.DEC = dec[1]
    games = scan.get('games') or []; todo = []
    for gi, w in enumerate(windows(games)):
        if w is None: continue
        a, b = w
        if b is None: b = pcs_scan.duration(path) or a
        if b > a: todo.append((gi, a, b))
    fine = {}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max(1, jobs)) as ex:
        futs = {gi: ex.submit(_game, path, a, b, dec, every, frames_too) for gi, a, b in todo}
        for gi, f in futs.items():
            fine[gi] = r = f.result()
            if not quiet:
                print(f'  game {gi + 1}: {r["window"][1] - r["window"][0]:.0f} s, {r["frames"]} frames, map {len(r["map"])} / '
                      f'inventory {len(r["inventory"])} opens, {r["seconds"]:.0f} s', flush=True)
    info = {'build': getattr(pcs_scan, 'VERSION', '?'), 'every': every, 'decoder': dec[0], 'jobs': jobs,
            'frames': sum(r['frames'] for r in fine.values()), 'seconds': round(time.time() - t_all, 1),
            'windowSeconds': round(sum(b - a for _gi, a, b in todo), 1), 'join': JOIN, 'minFrames': MIN_FRAMES}
    return fine, info


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('recording'); ap.add_argument('--scan', required=True); ap.add_argument('--out', required=True)
    ap.add_argument('--every', type=int, default=1, help='every Nth frame (1 = every frame)')
    ap.add_argument('--decoder', choices=('cuda', 'd3d11va', 'cpu'))
    ap.add_argument('--jobs', type=int, default=JOBS, help='game windows decoded at once')
    ap.add_argument('--frames', action='store_true', help='also keep every gate frame time in .flashes.json (checks)')
    A = ap.parse_args()
    scan = json.load(open(A.scan, encoding='utf-8'))
    if str((scan.get('perf') or {}).get('layout', '16:9')) != '16:9':
        sys.exit('only 16:9 recordings are supported (the inventory gate is 16:9 only)')
    if not any('mapOpens' in g for g in scan.get('games') or []):
        sys.exit('this scan has no mapOpens (scanner 1.16.2 or newer needed): scan the recording again first')
    fine, info = run(A.recording, scan, A.every, A.decoder, jobs=A.jobs, frames_too=A.frames)
    os.makedirs(A.out, exist_ok=True)
    name = os.path.splitext(os.path.basename(A.recording))[0]
    json.dump({'v': V, 'recording': os.path.basename(A.recording), 'info': info,
               'games': {str(k): v for k, v in fine.items()}}, open(os.path.join(A.out, name + '.flashes.json'), 'w'), indent=1)
    merge(scan, fine, info)
    with open(os.path.join(A.out, name + '.scan.json'), 'w', encoding='utf-8') as f:
        json.dump(scan, f, ensure_ascii=False)
    print(f'added {scan["flashPass"]["added"]} opens; {info["frames"]} frames in {info["seconds"]:.0f} s', flush=True)


if __name__ == '__main__':
    main()
