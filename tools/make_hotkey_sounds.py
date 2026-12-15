"""Write the hotkey sounds as .wav files to listen to them without the app (developer tool, not in the exe).

    python tools/make_hotkey_sounds.py <folder>

<sound>-<volume>.wav: what the app plays (app/pcs_recorder/chimes.py, made here, nothing copied). Nothing is played."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
from pcs_recorder import chimes  # noqa: E402


def main(folder: str) -> None:
    out = Path(folder)
    out.mkdir(parents=True, exist_ok=True)
    for what in chimes.NOTES:
        for vol in chimes.VOLUMES:
            (out / f"{what}-{vol}.wav").write_bytes(chimes.wav(what, vol))
    for f in sorted(out.glob("*.wav")):
        print(f)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "hotkey-sounds")
