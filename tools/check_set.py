#!/usr/bin/env python3
"""Labelled check set: truths about recordings at given times (checked by eye on screen), and a scorer that runs the
readers on the region cache (tools/region_cache.py) at those times, so a reader's accuracy is a number.

  python tools/check_set.py score <checkset.json> [--cache DIR] [--fields squadsLeft,kills] [--split dev|held]

File format (JSON):
  {"format": "pcs-checkset/1",
   "truths": [
     {"recording": "<file name of the recording>", "t": 3597, "squadsLeft": 8, "kills": 3, "assists": 0,
      "knocks": 3, "damage": 1123, "source": "given", "split": "dev", "note": "..."},
     {"recording": "...", "t": 2213, "legends": ["catalyst", "vantage", "bangalore"], "self": 3, "ranked": true},
     {"recording": "...", "t": 2190, "mode": "ranked", "map": "SP"}
   ]}
Optional 'split' per truth (e.g. "dev" for the truths a reader may be tuned on, "held" for truths kept back to test
it on unseen games; decide the split before tuning). Any subset of fields per truth. Fields and the reader that answers each:
  squadsLeft            SquadsLeft.read
  kills assists knocks  OwnStats.read ('knocks' is a legacy name: this is the strip's third number, Ranked "team
                        assists" = squad kills without the player (coach, 15 Dec 2026), never the player's knocks;
                        kept as the field name so the existing truth files and scores stay as they are)
  teamAssists           the same number under its right name (OwnStats.read key 'knocks')
  damage                OwnStats.read (key 'damage')
  legends               Legends.read: the legend in each slot, in slot order (None = slot not named)
  self                  Legends.read: the slot (1..3) of the recording player
  ranked                Legends.read: rank badges on the select screen (true / false)
  mode, map             Banner.read: the loading banner's mode key (ranked, wildcard, pubs) and map code (SP, ED...)
  ringReveal            Feed.read on that frame: a "<name> revealed the next ring on map" line is in the feed (true / false)
  recapKills recapAssists recapKnocks recapDamage recapSurvival (seconds) recapRevives recapRespawns
                        pcs_recap.read: the end-of-game summary screen, the recording player's (middle) card
  recapPlacement recapSquadKills   pcs_recap.read: "SQUAD PLACED #n", "TOTAL KILLS WITH SQUAD n"
  recapLeft recapRight  pcs_recap.read: a teammate's card, all its numbers ({kills, assists, knocks, damage,
                        survival, revives, respawns}); correct only when every number is
Two measures per truth: the read at the nearest keyframe, and 'any read within +-3 s' (more lenient: correct when
one of the reads in the window gives the truth, read when any gives a value).
The real truth files reference private recordings: keep them out of this repo (tools/checkset_example.json is a
synthetic example).
"""
import os, sys, json, argparse, collections
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

FIELDS = {   # field -> (reader in region_cache.READERS, function(read value) -> the field's value or None)
    'squadsLeft': ('squads', lambda v: v),
    'kills':      ('own', lambda v: v.get('kills')),
    'assists':    ('own', lambda v: v.get('assists')),
    'knocks':     ('own', lambda v: v.get('knocks')),        # legacy name: this is team assists
    'teamAssists': ('own', lambda v: v.get('knocks')),       # same number, right name
    'damage':     ('own', lambda v: v.get('damage')),
    'legends':    ('legends', lambda v: [s['legend'] for s in sorted(v['squad'], key=lambda s: s['slot'])]),
    'self':       ('legends', lambda v: next((s['slot'] for s in v['squad'] if s['self']), None)),
    'ranked':     ('legends', lambda v: bool(v.get('ranked'))),
    'mode':       ('banner', lambda v: v.get('mode')),
    'map':        ('banner', lambda v: v.get('map')),
    'ringReveal': ('ringreveal', lambda v: bool(v)),
    **{'recap' + f[0].upper() + f[1:]: ('recap', (lambda f: lambda v: v['cards'][1].get(f))(f))
       for f in ('kills', 'assists', 'knocks', 'damage', 'survival', 'revives', 'respawns')},
    'recapPlacement': ('recap', lambda v: v.get('placement')),
    'recapSquadKills': ('recap', lambda v: v.get('squadKills')),
    'recapLeft':  ('recap', lambda v: v['cards'][0] or None),
    'recapRight': ('recap', lambda v: v['cards'][2] or None),
}
WINDOW = 3.0

def load(path):
    d = json.load(open(path, encoding='utf-8'))
    if d.get('format') != 'pcs-checkset/1': raise ValueError(f'{path}: not a pcs-checkset/1 file')
    return d['truths']

def field_value(field, v):
    if v is None or v == {}: return None
    try: return FIELDS[field][1](v)
    except Exception: return None

def score(truths, reads_at, fields=None, window=WINDOW):
    """truths: list of dicts. reads_at(recording, t0, t1, readers) -> [(t, {reader: value})] for each keyframe in
    [t0, t1]. -> {field: {'n', 'nearRead', 'nearOk', 'winRead', 'winOk', 'misses': [...]}}."""
    res = collections.OrderedDict()
    for tr in truths:
        fs = [f for f in FIELDS if f in tr and (not fields or f in fields)]
        if not fs: continue
        readers = sorted({FIELDS[f][0] for f in fs})
        frames = reads_at(tr['recording'], tr['t'] - window - 0.5, tr['t'] + window + 0.5, readers)
        near = min(frames, key=lambda fr: abs(fr[0] - tr['t'])) if frames else None
        win = [fr for fr in frames if abs(fr[0] - tr['t']) <= window]
        for f in fs:
            r = res.setdefault(f, {'n': 0, 'nearRead': 0, 'nearOk': 0, 'winRead': 0, 'winOk': 0, 'misses': []})
            r['n'] += 1; want = tr[f]
            nv = field_value(f, near[1].get(FIELDS[f][0])) if near else None
            wv = [field_value(f, fr[1].get(FIELDS[f][0])) for fr in win]; wv = [x for x in wv if x is not None]
            r['nearRead'] += nv is not None; r['nearOk'] += nv == want
            r['winRead'] += bool(wv); r['winOk'] += want in wv
            if nv != want:
                r['misses'].append({'recording': tr['recording'], 't': tr['t'], 'truth': want, 'nearest': nv,
                                    'nearestT': round(near[0], 2) if near else None, 'window': sorted(set(map(json.dumps, wv)))})
    return res

def table(res):
    w = max([11] + [len(f) for f in res])
    lines = [f'{"field":{w}s} {"truths":>6s} | {"nearest keyframe":^19s} | {"any read within 3 s":^19s}',
             f'{"":{w}s} {"":6s} | {"read":>8s} {"correct":>9s} | {"read":>8s} {"correct":>9s}']
    for f, r in res.items():
        lines.append(f'{f:{w}s} {r["n"]:6d} | {r["nearRead"]:8d} {r["nearOk"]:9d} | {r["winRead"]:8d} {r["winOk"]:9d}')
    for f, r in res.items():
        for m in r['misses']:
            lines.append(f'  miss {f} {m["recording"]} t={m["t"]}: truth {json.dumps(m["truth"])}, nearest '
                         f'({m["nearestT"]}) {json.dumps(m["nearest"])}, within 3 s {", ".join(m["window"]) or "nothing"}')
    return '\n'.join(lines)

def cache_reads(root=None):
    """reads_at() backed by the region cache: runs the readers on the cached keyframes."""
    import region_cache as RC
    caches = {}
    def reads_at(rec, t0, t1, readers):
        if rec not in caches:
            d = RC.cache_dir(rec, root)
            caches[rec] = RC.Cache(d) if os.path.exists(os.path.join(d, 'index.json')) else None
            if caches[rec] is None: print(f'  no cache for {rec} in {d}: its truths count as unread', flush=True)
        c = caches[rec]
        if c is None: return []
        import pcs_hud as HUD
        HUD.SOFT = c.soft                               # as the scanner reads that recording (1080p: soft text)
        out = []
        for t, a in c.frames(t0, t1, RC.boxes_for(readers)):
            vals = {}
            for r in readers:
                try: vals[r] = RC.READERS[r][1](a)
                except Exception: vals[r] = None
            out.append((t, vals))
        return out
    return reads_at

def readers43():
    """The readers as the scanner runs them on a 4:3 stretched recording (its remapped views and 4:3 classes)."""
    import region_cache as RC, pcs_hud as HUD, pcs_scan as S, pcs_recap
    HUD.STRETCH = HUD.LOOSE = True
    leg = []
    def legends(a):
        if not leg: leg.append(HUD.Legends43())
        return leg[0].read(S.view_roster(a))
    def dbg(a):
        pos, vel = HUD.read_dbg43(a)
        return None if pos is None and vel is None else {'pos': pos, 'vel': vel}
    out = dict(RC.READERS)
    out.update({
        'legends': (('left',), legends),
        'banner':  (('left', 'banner'), lambda a: HUD.Banner43.read(S.view_top(a))),
        'squads':  (('counters',), lambda a: HUD.SquadsLeft43.read(S.view_top(a))),
        'own':     (('counters',), lambda a: {k: v for k, v in HUD.OwnStats43.read(S.view_top(a)).items() if k != '_seen'} or None),
        'ranked':  (('counters',), lambda a: HUD.ranked(S.view_top(a)) or None),
        'dbg':     (('dbg',), dbg),
        'recap':   (('recap',), lambda a: pcs_recap.read(S.view_recap(a), pcs_recap.MARGIN43)),
    })
    return out

def video_reads(roots, layout='16:9'):
    """reads_at() backed by the recordings themselves (the scanner's own keyframes() around each truth): for readers
    whose screen region is not in the region cache (the recap screen fills the middle of the picture), and for 4:3
    stretched recordings (layout '4:3': no region cache for them)."""
    import glob, region_cache as RC
    import pcs_scan as S
    READ = readers43() if layout == '4:3' else RC.READERS
    files = {}
    for r in roots:
        for f in glob.glob(os.path.join(r, '**', '*'), recursive=True):
            if f.lower().endswith(('.mp4', '.mkv')): files.setdefault(os.path.basename(f), f)
    def reads_at(rec, t0, t1, readers):
        path = files.get(rec)
        if path is None: print(f'  no recording {rec}: its truths count as unread', flush=True); return []
        import pcs_hud as HUD
        HUD.SOFT = S.soft_text(path)
        out = []
        for t, a in S.keyframes(path, max(0.0, t0), t1):
            vals = {}
            for r in readers:
                try: vals[r] = READ[r][1](a)
                except Exception: vals[r] = None
            out.append((t, vals))
        return out
    return reads_at

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('cmd', choices=('score',))
    ap.add_argument('checkset')
    ap.add_argument('--cache', help='region cache root (default: $PCS_REGION_CACHE)')
    ap.add_argument('--video', help='read the recordings themselves (folders searched for the file names, ";" between '
                    'folders) instead of the region cache')
    ap.add_argument('--layout', choices=('16:9', '4:3'), default='16:9', help='with --video: 4:3 = a 4:3 stretched recording '
                    '(the readers on the scanner\'s 4:3 views)')
    ap.add_argument('--fields', help='only these fields, comma-separated')
    ap.add_argument('--split', help="only the truths with this 'split' value (e.g. dev, held)")
    a = ap.parse_args()
    fields = [f.strip() for f in a.fields.split(',')] if a.fields else None
    truths = [t for t in load(a.checkset) if not a.split or t.get('split') == a.split]
    reads = video_reads(a.video.split(';'), a.layout) if a.video else cache_reads(a.cache)
    print(table(score(truths, reads, fields)))

if __name__ == '__main__':
    main()
