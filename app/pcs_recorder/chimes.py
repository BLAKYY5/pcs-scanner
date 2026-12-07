"""Hotkey sounds: short, soft chimes made here (no sound file shipped, none copied from other apps).

Coach, 6 Dec 2026: the old hotkey beeps (`winsound.Beep`, a plain tone at full level with a hard start and stop) were
"aggressive on the ears"; the sound should never bother a player mid-fight (in the spirit of Medal / SteelSeries
Moments clip sounds). Each chime is two short sine notes (a touch of the octave for body) with a soft start and a soft
end, under 0.2 s, peaking well below game audio: "quiet" -26 dBFS (default), "normal" -18 dBFS.

- mark: two notes going up (A5 -> E6), the brightest of the three
- unmuted: two lower notes going up (D5 -> G5)
- muted: two notes going down (G5 -> C5)

Played from memory with PlaySound (no window, no focus taken) in the hotkey's own thread, after the action was done:
a sound never delays the mark or the mute."""
from __future__ import annotations

import io
import logging
import math
import struct
import wave
from array import array

log = logging.getLogger("pcs.recorder")

RATE = 44100
VOLUMES = ("quiet", "normal")
PEAK_DB = {"quiet": -26.0, "normal": -18.0}
TAIL_S = 0.03                 # silence after the chime: some audio drivers cut the last milliseconds of a short sound

# (frequency Hz, start s, length s) per note
NOTES = {
    "mark": ((880.0, 0.0, 0.075), (1318.5, 0.05, 0.12)),
    "unmuted": ((587.33, 0.0, 0.08), (783.99, 0.055, 0.12)),
    "muted": ((783.99, 0.0, 0.08), (523.25, 0.055, 0.125)),
}
ATTACK_S = 0.008              # raised-cosine fade in: no click
RELEASE_S = 0.025             # raised-cosine fade out at the end of each note
DECAY_S = 0.05                # exponential decay while the note sounds (a soft "blip", not a held tone)
OCTAVE = 0.12                 # level of the octave above (adds body; a pure sine sounds thin)


def _note(freq: float, length: float) -> list[float]:
    n = int(length * RATE)
    a, r = int(ATTACK_S * RATE), int(RELEASE_S * RATE)
    out = []
    for i in range(n):
        t = i / RATE
        env = math.exp(-t / DECAY_S)
        if i < a:
            env *= 0.5 - 0.5 * math.cos(math.pi * i / a)
        if i >= n - r:
            env *= 0.5 - 0.5 * math.cos(math.pi * (n - i) / r)
        w = 2 * math.pi * freq * t
        out.append(env * (math.sin(w) + OCTAVE * math.sin(2 * w)))
    return out


def samples(what: str, volume: str = "quiet") -> array:
    """The chime as 16-bit mono samples at RATE, peak exactly at PEAK_DB[volume]."""
    notes = NOTES[what]
    end = max(start + length for _, start, length in notes)
    mix = [0.0] * (int(end * RATE) + int(TAIL_S * RATE))
    for freq, start, length in notes:
        at = int(start * RATE)
        for i, v in enumerate(_note(freq, length)):
            mix[at + i] += v
    peak = max(abs(v) for v in mix) or 1.0
    gain = 32767 * 10 ** (PEAK_DB.get(volume, PEAK_DB["quiet"]) / 20) / peak
    return array("h", (int(round(v * gain)) for v in mix))


def wav_bytes(pcm: array, rate: int = RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


_cache: dict[tuple[str, str], bytes] = {}


def wav(what: str, volume: str = "quiet") -> bytes:
    key = (what, volume if volume in VOLUMES else "quiet")
    if key not in _cache:
        _cache[key] = wav_bytes(samples(*key))
    return _cache[key]


def play(what: str, volume: str = "quiet") -> None:
    """Play a chime and wait until it ends (call from a worker thread). PlaySound from memory: no window, no focus
    taken, SND_NODEFAULT = never Windows' default sound if this one can't play. Errors are only logged."""
    if what not in NOTES:
        return
    try:
        import winsound
        winsound.PlaySound(wav(what, volume), winsound.SND_MEMORY | winsound.SND_NODEFAULT)
    except Exception as e:
        log.info("hotkey sound not played: %s", e)
