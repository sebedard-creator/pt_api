"""Deterministic SMF inputs for native PTX comparisons, not an API ZIP/MIDI feature.

All times here are standard MIDI ticks (960 per quarter note). They are not
assumed to be PTX sample or musical-clock fields. These files supply known
notes, polyphony, gaps and overlaps without asking a user to draw them.
"""
import struct


PPQ = 960
END_TICK = 15360
REFERENCE_NOTES = (
    ("MIDI_A", 0, 0, 960, 60, 96),
    ("MIDI_A", 0, 960, 480, 62, 80),
    ("MIDI_A", 0, 2400, 960, 64, 72),
    ("MIDI_A", 0, 2400, 1440, 67, 88),
    ("MIDI_A", 0, 3000, 1200, 71, 64),
    ("MIDI_A", 0, 7680, 1920, 48, 100),
    ("MIDI_A", 0, 9600, 960, 50, 90),
    ("MIDI_A", 0, 12480, 960, 52, 50),
    ("MIDI_B", 1, 480, 960, 55, 75),
    ("MIDI_B", 1, 1920, 480, 57, 92),
    ("MIDI_B", 1, 4000, 240, 59, 110),
    ("MIDI_B", 1, 11520, 1920, 43, 64),
)


def notes(modified=False):
    result = [list(row) for row in REFERENCE_NOTES]
    if modified:
        result[0][4] = 61       # One pitch only.
        result[1][5] = 81       # One velocity only.
        result[2][3] = 480      # One duration only; no later onset shifts.
    return [dict(zip(("track", "channel", "start_ticks", "duration_ticks", "pitch", "velocity"), row))
            for row in result]


def vlq(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0x0fffffff:
        raise ValueError("SMF delta must be an integer within 0..0x0fffffff.")
    result = [value & 127]
    while value >> 7:
        value >>= 7
        result.append(128 | (value & 127))
    return bytes(reversed(result))


def _track(events):
    previous = 0
    encoded = bytearray()
    for time, priority, message in sorted(events):
        encoded.extend(vlq(time - previous))
        encoded.extend(message)
        previous = time
    encoded.extend(vlq(END_TICK - previous) + b"\xff\x2f\x00")
    return b"MTrk" + struct.pack(">I", len(encoded)) + encoded


def build_midi(modified=False):
    """SMF type1, conductor plus two named MIDI tracks; no instrument needed."""
    tracks = [_track([(0, 0, b"\xff\x51\x03\x07\xa1\x20"),
                      (0, 1, b"\xff\x58\x04\x04\x02\x18\x08")])]
    for name in ("MIDI_A", "MIDI_B"):
        label = name.encode("ascii")
        events = [(0, 0, b"\xff\x03" + vlq(len(label)) + label)]
        for note in notes(modified):
            if note["track"] != name:
                continue
            start, duration = note["start_ticks"], note["duration_ticks"]
            channel, pitch, velocity = note["channel"], note["pitch"], note["velocity"]
            events.append((start, 2, bytes((0x90 | channel, pitch, velocity))))
            events.append((start + duration, 1, bytes((0x80 | channel, pitch, 0))))
        tracks.append(_track(events))
    return b"MThd" + struct.pack(">IHHH", 6, 1, len(tracks), PPQ) + b"".join(tracks)
