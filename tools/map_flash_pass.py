#!/usr/bin/env python3
"""Map flash pass: the full map and inventory opens the keyframes missed, from every frame of a recording.

A developer / server tool for the team server PC (coach, 19 Dec 2026: "Also do the map flashes server pass"), not
part of the app (not bundled in the exe). The player's scan reads one keyframe a second: a map flashed on screen for
less than a second between two keyframes is not seen. This pass decodes every frame of each game on the GPU and runs
the scanner's own checks on it: the full map as the scan counts it for mapOpens (`MapReader.is_big_map`: the map's
key-hint bar AND the map square's straight left / right edges, so the inventory, menus, death and spectate screens,
which show a key hint at the bottom left too, are not maps) and the inventory (`pcs_inventory.is_open`), then adds the
opens the scan does not have to a copy of the scan.

  python tools/map_flash_pass.py "<recording>" --scan "<recording>.scan.json" --out <dir> [--every N] [--decoder X]

It needs the full recording (the team hub only ever gets a keyframes-only copy: this runs on recordings that are on
this PC). Writes, in --out (refused on E: outside the Training footage folder, and over the --scan file):
  <name>.flashes.json     every open found per game (also the ones the scan had), decoder, frames, seconds: times only
  <name>.flash.scan.json  the scan with the missed opens ADDED (add-only: the scan's own entries are never changed nor
                          moved): mapOpens += [t0, t1, "map", "flash"], inventoryOpens += [t0, t1, "inventory",
                          "flash"] (element 3 = where the open came from), each put in time order among the scan's
                          own; top level `flashPass` says how. Run again on its own output: only the entries marked
                          "flash" are replaced. Both files are written to a temporary name, then renamed.
16:9 recordings only (the inventory gate is 16:9 only). Footage never leaves this PC: only times are written.
"""
import os, sys, re, json, time, bisect, argparse, subprocess, threading, queue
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
# Only these parts are converted to RGB and piped (rows / columns even for 4:2:0). The checks read:
#   is_map      a[1362:1430:2, ::4], a[1375:1420, 40:320]          (dark key-hint bar, M keycap / Close Map)
#   is_big_map  a[40:1340:4, x - 7:x + 7] for x in MapReader.EDGES (the map square's left / right edges; 4:3: EDGES_43)
#   is_open     a[1368:1432:8, 260:2300:16], pcs_inventory.BOXES   (dark bottom, weapon card numbers 1 and 2)
BANDS = ((1360, 1432), (218, 254))                 # whole rows
STRIP_ROWS = (40, 1340)                            # column strips over these rows: the map square's edges
STRIPS = ((596, 610), (1950, 1964), (640, 656), (1904, 1920))     # 16:9 x 603 / 1957, 4:3 stretched 648 / 1912
for _x in pcs_scan.MapReader.EDGES + pcs_scan.MapReader.EDGES_43:     # every column the edge test reads is piped
    assert any(x0 <= _x - 7 and _x + 7 <= x1 for x0, x1 in STRIPS), _x
NO_WINDOW, BELOW_NORMAL = 0x08000000, 0x00004000
FLAGS = (NO_WINDOW | BELOW_NORMAL) if os.name == 'nt' else 0      # ffmpeg below normal priority, no console window
TRAINING = 'E:\\Training footage'      # the only folder on the coach's E: drive a tool may write in


def _download_fmt(path):
    """The pixel format a GPU frame comes down in: P010 for a 10-bit recording, else NV12."""
    HUD.sw_format(path, ['-hwaccel', 'x'])           # fills HUD._SWFMT[path] with the stream's own pix_fmt (ffprobe)
    return 'p010' if re.search(r'1[02]le$|p010', HUD._SWFMT.get(path, '')) else 'nv12'


def _gpu_opts(path, want=None):
    """ffmpeg options decoding on the GPU with the frames kept there, and the filter that brings them down.
    want = 'cuda' | 'd3d11va' | 'cpu' | None (d3d11va when it works, else cuda, else the CPU)."""
    codec = pcs_scan._codec(path); nat = pcs_scan.NATIVE.get(codec, '')
    cv = ['-c:v', nat] if nat else []
    down = f'hwdownload,format={_download_fmt(path)},'
    tried = []
    cands = [want] if want else ['d3d11va', 'cuda', 'cpu']     # d3d11va: any GPU vendor, and faster here
    for c in cands:
        if c == 'cpu':
            return 'CPU', [], ''
        o = ['-hwaccel', c, '-hwaccel_output_format', {'d3d11va': 'd3d11'}.get(c, c)] + cv
        try:
            r = subprocess.run(['ffmpeg', '-v', 'error'] + o + ['-t', '0.2', '-i', path, '-an', '-vf', down.rstrip(','),
                                '-f', 'null', '-'], stdin=subprocess.DEVNULL, capture_output=True, timeout=60, creationflags=FLAGS)
            if r.returncode == 0:
                return f'GPU {c}', o, down
            tried.append(f'{c}: {r.stderr.decode("utf-8", "replace").strip()[-160:]}')
        except Exception as e:
            tried.append(f'{c}: {type(e).__name__}')
    if want != 'cpu':
        print('  WARNING: no GPU decoding (' + '; '.join(tried) + '): decoding on the CPU, about 5x slower', flush=True)
    return 'CPU', [], ''


def band_frames(path, a, b, dec, every=1):
    """Every `every`-th frame from a to b (s, recording time), as (t, full black frame with the gate bands and the
    edge strips filled in). The picture goes the scan's way (HUD.sw_format, HUD.CROP, scale to 2560 x 1440, the same
    RGB conversion), so the checks see the scan's pixels. Each part is cut, then converted to RGB; the strips (tall and
    narrow) are put side by side and transposed into a few rows, so everything travels as one W-wide picture."""
    name, opts, down = dec
    sel = f"select='not(mod(n\\,{every}))'," if every > 1 else ''
    nb, ns = len(BANDS), len(STRIPS)
    sy0, sy1 = STRIP_ROWS; sh = sy1 - sy0; sw = sum(x1 - x0 for x0, x1 in STRIPS)
    hbands = sum(y1 - y0 for y0, y1 in BANDS) + sw
    fmt = HUD.sw_format(path, ['-hwaccel', 'x'])           # 'format=<the CPU decoder's pix_fmt>,' (lossless repack)
    if HUD.CROP or tuple(pcs_scan.probe(path)) != (W, H):
        # black bars or another size: the whole picture the scan's way first (slower: every frame scaled)
        pre, post = sel + down + fmt + HUD.CROP + f'scale={W}:{H},', ''
    else:
        # 2560 x 1440 (the scale is a no-op): cut the parts first, then the same repack and RGB route on them only
        # (a crop at even rows / columns of a 4:2:0 picture keeps every value: same RGB bytes as on the whole frame)
        pre, post = sel + down, fmt
    vf = pre + f'split={nb + 1}' + ''.join(f'[s{i}]' for i in range(nb + 1)) + ';'
    vf += ''.join(f'[s{i}]crop={W}:{y1 - y0}:0:{y0},{post}format=rgb24[c{i}];' for i, (y0, y1) in enumerate(BANDS))
    vf += f'[s{nb}]crop={W}:{sh}:0:{sy0},split={ns}' + ''.join(f'[t{j}]' for j in range(ns)) + ';'
    vf += ''.join(f'[t{j}]crop={x1 - x0}:{sh}:{x0}:0,{post}format=rgb24[u{j}];' for j, (x0, x1) in enumerate(STRIPS))
    vf += ''.join(f'[u{j}]' for j in range(ns)) + f'hstack={ns},transpose=0,pad={W}:{sw}:0:0[cs];'   # transpose=0: rows <-> columns
    vf += ''.join(f'[c{i}]' for i in range(nb)) + f'[cs]vstack={nb + 1},showinfo'
    cmd = ['ffmpeg', '-hide_banner', '-nostats', '-v', 'info'] + opts + ['-copyts', '-ss', f'{max(0.0, a):.3f}', '-t', f'{b - max(0.0, a):.3f}',
           '-i', path, '-an', '-fps_mode', 'passthrough', '-filter_complex', vf, '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-']
    pr = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                          creationflags=FLAGS)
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
            try: t = ts.get(timeout=30)
            except queue.Empty:
                raise RuntimeError(f'ffmpeg gave a frame without its time (showinfo) for 30 s in {a:.1f}..{b:.1f}: {tail}') from None
            s = np.frombuffer(buf, np.uint8).reshape(hbands, W, 3); r = 0
            for y0, y1 in BANDS:
                full[y0:y1] = s[r:r + y1 - y0]; r += y1 - y0
            for x0, x1 in STRIPS:                                # transposed back: one piped row = one column
                full[sy0:sy1, x0:x1] = s[r:r + x1 - x0, :sh].transpose(1, 0, 2); r += x1 - x0
            yield t, full
    finally:
        if pr.poll() is None: pr.kill()
        rc = pr.wait()
    if ended and rc:
        raise RuntimeError(f'ffmpeg stopped (exit {rc}) in {a:.1f}..{b:.1f}: {tail}')


def map_gate(a):
    """The full map is open, as the scan counts it for mapOpens (`MapReader.is_big_map`: key-hint bar AND the map
    square's edges; no map read here: only bands and strips are piped). The key-hint test alone also passes the
    inventory, menus, death and spectate screens. 16:9 (the pass refuses 4:3 stretched recordings)."""
    return pcs_scan.MapReader.is_big_map(a)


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
    replaced; every other entry stays exactly as it was and where it was (new ones are inserted in time order)."""
    added = {'map': 0, 'inventory': 0}
    for gi, g in enumerate(scan.get('games') or []):
        for kind, field in (('map', 'mapOpens'), ('inventory', 'inventoryOpens')):
            if field not in g: continue           # a scan without the field (before 1.16.2) is not given one
            own = [e for e in g[field] if not (len(e) >= 4 and e[3] == SOURCE)]
            new = [[a, b, kind, SOURCE] for a, b in (fine.get(gi) or fine.get(str(gi)) or {}).get(kind, []) if not _overlaps(a, b, own)]
            added[kind] += len(new)
            out = list(own)
            for e in new:            # after every entry starting at or before it: the scan's own entries never move
                out.insert(bisect.bisect_right([(x[0], x[1]) for x in out], (e[0], e[1])), e)
            g[field] = out
    scan['flashPass'] = dict(info, v=V, added=added)
    return scan


JOBS = 2            # game windows decoded at once (the GPU decoder is far from full with one; the gates are ~0.4 ms)


def _game(path, a, b, dec, every, frames_too):
    rows_m, rows_i = [], []; tg = time.time(); gt = 0.0
    for t, img in band_frames(path, a, b, dec, every):
        t1 = time.time()
        rows_m.append((t, map_gate(img))); rows_i.append((t, pcs_inventory.is_open(img)))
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
    ex = ThreadPoolExecutor(max(1, jobs))
    try:
        futs = {gi: ex.submit(_game, path, a, b, dec, every, frames_too) for gi, a, b in todo}
        for gi, f in futs.items():
            fine[gi] = r = f.result()
            if not quiet:
                print(f'  game {gi + 1}: {r["window"][1] - r["window"][0]:.0f} s, {r["frames"]} frames, map {len(r["map"])} / '
                      f'inventory {len(r["inventory"])} opens, {r["seconds"]:.0f} s', flush=True)
    except BaseException:
        ex.shutdown(wait=False, cancel_futures=True)      # a failure or Ctrl+C: the games not started yet are dropped
        raise
    ex.shutdown(wait=True)
    info = {'build': getattr(pcs_scan, 'VERSION', '?'), 'every': every, 'decoder': dec[0], 'jobs': jobs,
            'frames': sum(r['frames'] for r in fine.values()), 'seconds': round(time.time() - t_all, 1),
            'windowSeconds': round(sum(b - a for _gi, a, b in todo), 1), 'join': JOIN, 'minFrames': MIN_FRAMES}
    return fine, info


def _norm(p):
    return os.path.normcase(os.path.abspath(p))


def out_paths(recording, scan_path, out):
    """The two output files in --out. ValueError when one would land on the --scan file itself, or when --out is on
    E: outside TRAINING (the coach's E: drive is read-only for tools but that folder)."""
    o, tf = _norm(out), _norm(TRAINING)
    if os.path.splitdrive(o)[0].upper() == 'E:' and not (o == tf or o.startswith(tf + os.sep)):
        raise ValueError(f'--out on E: must be inside {TRAINING} (got {out})')
    stem = os.path.splitext(os.path.basename(recording))[0]
    paths = {'flashes': os.path.join(out, stem + '.flashes.json'), 'scan': os.path.join(out, stem + '.flash.scan.json')}
    for p in paths.values():
        same = _norm(p) == _norm(scan_path)
        if not same and os.path.exists(p) and os.path.exists(scan_path):
            try: same = os.path.samefile(p, scan_path)
            except OSError: pass
        if same:
            raise ValueError(f'{p} is the --scan file itself: choose another --out')
    return paths


def write_json(path, data, **kw):
    """Written to a temporary name next to it, then renamed over it in one step (never half a file)."""
    tmp = path + '.part'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, **kw)
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('recording'); ap.add_argument('--scan', required=True); ap.add_argument('--out', required=True)
    ap.add_argument('--every', type=int, default=1, help='every Nth frame (1 = every frame)')
    ap.add_argument('--decoder', choices=('cuda', 'd3d11va', 'cpu'))
    ap.add_argument('--jobs', type=int, default=JOBS, help='game windows decoded at once')
    ap.add_argument('--frames', action='store_true', help='also keep every gate frame time in .flashes.json (checks)')
    A = ap.parse_args()
    try: paths = out_paths(A.recording, A.scan, A.out)
    except ValueError as e: sys.exit(str(e))
    with open(A.scan, encoding='utf-8') as f:
        scan = json.load(f)
    if str((scan.get('perf') or {}).get('layout', '16:9')) != '16:9':
        sys.exit('only 16:9 recordings are supported (the inventory gate is 16:9 only)')
    if not any('mapOpens' in g for g in scan.get('games') or []):
        sys.exit('this scan has no mapOpens (scanner 1.16.2 or newer needed): scan the recording again first')
    fine, info = run(A.recording, scan, A.every, A.decoder, jobs=A.jobs, frames_too=A.frames)
    os.makedirs(A.out, exist_ok=True)
    write_json(paths['flashes'], {'v': V, 'recording': os.path.basename(A.recording), 'info': info,
                                  'games': {str(k): v for k, v in fine.items()}}, indent=1)
    merge(scan, fine, info)
    write_json(paths['scan'], scan)
    print(f'added {scan["flashPass"]["added"]} opens; {info["frames"]} frames in {info["seconds"]:.0f} s', flush=True)


if __name__ == '__main__':
    main()
