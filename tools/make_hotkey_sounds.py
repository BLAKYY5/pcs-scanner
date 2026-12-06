"""Write the hotkey sounds as .wav files to listen to them without the app (developer tool, not in the exe).

    python tools/make_hotkey_sounds.py <folder>

new-<sound>-<volume>.wav: what the app plays now (app/pcs_recorder/chimes.py, made here, nothing copied).
old-<sound>.wav: an approximation of the beeps before 6 Dec 2026 (winsound.Beep: a plain tone with a hard start and
stop; Windows plays it near full level, so it is rendered at -3 dBFS here). Nothing is played."""
from __future__ import annotations

import math
import sys
from array import array
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
from pcs_recorder import chimes  # noqa: E402

OLD = {"mark": [(1320, 90)], "muted": [(440, 140), (330, 140)], "unmuted": [(880, 90)]}


def old_beep(tones) -> array:
    amp = 32767 * 10 ** (-3 / 20)
    out = array("h")
    for freq, ms in tones:
        n = int(chimes.RATE * ms / 1000)
        out.extend(int(round(amp * math.sin(2 * math.pi * freq * i / chimes.RATE))) for i in range(n))
    out.extend([0] * int(chimes.RATE * chimes.TAIL_S))
    return out


def main(folder: str) -> None:
    out = Path(folder)
    out.mkdir(parents=True, exist_ok=True)
    for what in chimes.NOTES:
        for vol in chimes.VOLUMES:
            (out / f"new-{what}-{vol}.wav").write_bytes(chimes.wav(what, vol))
        (out / f"old-{what}.wav").write_bytes(chimes.wav_bytes(old_beep(OLD[what])))
    for f in sorted(out.glob("*.wav")):
        print(f)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "hotkey-sounds")
