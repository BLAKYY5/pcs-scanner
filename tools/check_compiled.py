#!/usr/bin/env python3
"""Prove a built exe ships the scanner readers as native .pyd, not decompilable .py/.pyc.

Point it at a PyInstaller-extracted tree (e.g. from pyinstxtractor-ng). For each scanner
module it reports whether an unpacker finds a native `.pyd` (opaque machine code) or a
`.pyc` (trivially decompiled back to source), and exits non-zero if any reader module is
still present as .pyc/.py or is missing entirely. CI runs this so a regression can't ship
readable readers by accident.

Usage: python tools/check_compiled.py <extracted_dir>
"""
import os, sys, glob

MODULES = ['pcs_scan', 'pcs_hud', 'pcs_audio', 'pcs_ring', 'pcs_respawn', 'pcs_bars',
           'pcs_mapicons', 'pcs_fights', 'pcs_usage', 'pcs_minimap', 'pcs_ranked',
           'pcs_ammo', 'pcs_highlights', 'pcs_inventory', 'pcs_bans']


def main():
    root = sys.argv[1] if len(sys.argv) > 1 else '.'
    # Collect every file in the extracted tree once.
    files = []
    for dirpath, _dirs, names in os.walk(root):
        for n in names:
            files.append(os.path.join(dirpath, n))

    def has(module, ext):
        # a .pyd may be named pcs_hud.cp312-win_amd64.pyd; match pcs_hud(.*)?.<ext>
        pat_exact = module + ext
        pat_tag = module + '.'
        for f in files:
            b = os.path.basename(f)
            if b == pat_exact:
                return f
            if ext == '.pyd' and b.startswith(pat_tag) and b.endswith('.pyd'):
                return f
        return None

    bad = []
    print(f'{"module":<16} {"what an unpacker gets"}')
    print('-' * 48)
    for m in MODULES:
        pyd = has(m, '.pyd')
        pyc = has(m, '.pyc')
        py = has(m, '.py')
        if pyd and not pyc and not py:
            print(f'{m:<16} native .pyd')
        elif pyc or py:
            kind = '.pyc decompilable' if pyc else '.py source'
            print(f'{m:<16} READABLE: {kind}  <-- FAIL')
            bad.append(m)
        else:
            print(f'{m:<16} MISSING  <-- FAIL')
            bad.append(m)

    if bad:
        sys.exit(f'\ncheck_compiled: these reader modules are not native-only: {bad}')
    print('\ncheck_compiled: all scanner readers ship as native .pyd only.')


if __name__ == '__main__':
    main()
