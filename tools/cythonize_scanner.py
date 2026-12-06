#!/usr/bin/env python3
"""Compile the scanner's reader modules to native .pyd extension modules with Cython.

Why: a shipped PyInstaller exe keeps pure-Python modules as .pyc inside its archive, and
pyinstxtractor + a decompiler turns those back into readable source in minutes. Native
extension modules (.pyd) are machine code: an unpacker gets only an opaque binary, so the
scanner's reading logic (drop/landing/ring/kill-feed/HUD readers) can't simply be read back.

This runs in CI (build.yml) just before PyInstaller. It compiles each module in place to a
.pyd next to its .py, then deletes the .py (and the generated .c / build dirs) so PyInstaller
bundles the .pyd and never the .py/.pyc of these modules.

Developers are unaffected: the plain `python scanner/pcs_scan.py` source path is unchanged.
The .pyd are built only in CI and are never committed; the repo keeps the .py files, and
scanner/pcs_scan.py still carries VERSION as a module attribute (read as pcs_scan.VERSION by
the app selftest and by build.yml's Select-String on the source before this step runs).

Usage:
    python tools/cythonize_scanner.py scanner            # compile in place, drop .py
    python tools/cythonize_scanner.py scanner --no-build  # only generate .c (no compiler; for a quick local check)
"""
import os, sys, glob, shutil

# Every scanner/pcs_*.py. pcs_scan keeps VERSION readable as an attribute on the compiled module.
MODULES = ['pcs_scan', 'pcs_hud', 'pcs_audio', 'pcs_ring', 'pcs_respawn', 'pcs_bars',
           'pcs_mapicons', 'pcs_fights', 'pcs_usage', 'pcs_minimap', 'pcs_ranked',
           'pcs_ammo', 'pcs_highlights', 'pcs_inventory', 'pcs_bans']


def main():
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    no_build = '--no-build' in sys.argv
    src = os.path.abspath(args[0] if args else 'scanner')
    missing = [m for m in MODULES if not os.path.exists(os.path.join(src, m + '.py'))]
    if missing:
        sys.exit(f'cythonize_scanner: missing sources in {src}: {missing}')

    from Cython.Build import cythonize
    from setuptools import Extension
    from setuptools.dist import Distribution

    here = os.getcwd()
    os.chdir(src)  # build in place inside scanner/ so the .pyd land next to the sources
    try:
        exts = [Extension(m, [m + '.py']) for m in MODULES]
        ext_modules = cythonize(
            exts,
            compiler_directives={'language_level': '3'},
            build_dir='_cybuild',   # keep generated .c out of the source tree
            quiet=False,
        )
        if no_build:
            print('cythonize_scanner: --no-build, generated C only')
            return
        dist = Distribution({'ext_modules': ext_modules, 'name': 'pcs_scanner_ext'})
        cmd = dist.get_command_obj('build_ext')
        cmd.inplace = 1
        cmd.ensure_finalized()
        cmd.run()
    finally:
        os.chdir(here)

    # Verify a .pyd exists for each module, then remove the .py so only the .pyd ships.
    problems = []
    for m in MODULES:
        pyds = glob.glob(os.path.join(src, m + '*.pyd'))
        if not pyds:
            problems.append(m)
            continue
        py = os.path.join(src, m + '.py')
        if os.path.exists(py):
            os.remove(py)
    if problems:
        sys.exit(f'cythonize_scanner: no .pyd produced for: {problems}')

    # Tidy generated C and build trees so PyInstaller never looks at them.
    for d in ('_cybuild', 'build'):
        shutil.rmtree(os.path.join(src, d), ignore_errors=True)
    for c in glob.glob(os.path.join(src, '*.c')):
        os.remove(c)

    built = sorted(os.path.basename(p) for p in glob.glob(os.path.join(src, '*.pyd')))
    print(f'cythonize_scanner: built {len(built)} native module(s): {built}')


if __name__ == '__main__':
    main()
