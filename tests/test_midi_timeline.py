"""Synthetic PTX MIDI fixtures. No external file or MIDI dependency is required."""
from pathlib import Path
import struct
import tempfile
import unittest

from pt_api import ProToolsSession
from tests.midi_audit_support import notes
from tests.test_loading import generic_block as block, minimal_ptx

FLAG = 1 << 62
EPOCH = 10**12
SUFFIX = bytes.fromhex("feff00000000ffff04000400") + bytes(21) + b"\xff" * 4
DEFAULT_END = bytes.fromhex(
    "000000004d64455301000f0000004d6454454c01000400000000000000000000002a000000"
    "000102030405060701"
)


def string(s):
    raw = s.encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


def counted(typ, rows):
    return block(1, typ, struct.pack("<I", len(rows)) + b"".join(rows))


def playlist(name, placements, modern=False):
    raw = string(name) + struct.pack("<I", len(placements))
    for clip_id, anchor in placements:
        data = struct.pack("<2xIBQ", clip_id, 0, anchor) + bytes.fromhex(
            "03feff00000100ffffffffffffffff0000000000"
        )
        raw += block(1, 0x1056, block(10, 0x104f, data))
    raw += block(2, 0x2502, bytes(156)) + bytes(17 if modern else 1)
    return block(4 if modern else 3, 0x1057, raw)


def region(name, seq_id, length, ticks=True, offset=0, compact=False):
    if compact:
        data = b"\x00\x01\x30\x00\x00" + length.to_bytes(3, "little") + SUFFIX + bytes(18)
    else:
        data = bytes((0, 0x51 if ticks else 0x50, 0x40, 0x44, 8))
        data += (EPOCH + offset).to_bytes(5, "little") + length.to_bytes(4, "little")
        data += bytes(8) + b"\xff" * 8 + SUFFIX
    return block(1, 0x2633, block(5 if compact else 2, 0x2628, string(name) + data)
                 + struct.pack("<I", seq_id))


def sequence(events, ticks=True, compact=False, old_pitch=None, tail=DEFAULT_END):
    flag = FLAG if ticks else 0
    origin = 0 if compact else EPOCH
    active = bytearray(struct.pack("<I", len(events)))
    auxiliary = bytearray(struct.pack("<II", len(events), 11))
    for start, pitch, duration, velocity in events:
        active.extend(struct.pack("<QBQBBQQ", flag + origin + start, pitch,
                                  flag + duration, velocity, 64, flag, flag))
        auxiliary.extend(active[-27:-16])
    if old_pitch is not None:
        auxiliary[8] = old_pitch
    stride = 18 if compact else 1
    raw = (active + auxiliary + struct.pack("<IHI", len(events), 3 if compact else 1, stride)
           + bytes(stride * len(events)))
    chunk = b"MdNLB\x03\x00" + struct.pack("<I", len(raw)) + raw + tail
    return b"MdChun\x01\x00" + struct.pack("<I", len(chunk)) + chunk


def midi_ptx(tracks, regions, sequences, other=b""):
    return minimal_ptx(middle=other + counted(0x1058, tracks) + counted(0x2634, regions)
                       + counted(0x2000, sequences))


def mixed_ptx():
    return midi_ptx(
        [playlist("Piano", [(0, FLAG + EPOCH - 67), (1, FLAG + EPOCH + 8_000_000),
                            (0, FLAG + EPOCH + 691_868_160_000)]),
         playlist("Vide", []), playlist("Séquence", [(2, 4_151_232_000)])],
        [region("Accord", 1, 3_840_000, offset=-103), region("Silence", 2, 115_200),
         region("Solo", 0, 115_200, ticks=False)],
        [sequence([(13_098, 60, 92_092, 80)], ticks=False, old_pitch=61),
         sequence([(0, 60, 80_000, 90), (0, 64, 100_000, 80), (120_000, 67, 60_000, 78)]),
         sequence([])],
        # Not a sequence source: encoded notes can also appear under other blocks.
        other=block(1, 0x7021, counted(0x2000, [sequence([(0, 0, 1, 1)])])),
    )


class MidiTimelineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "midi.ptx"

    def load(self, data):
        self.path.write_bytes(data)
        return ProToolsSession(self.path)

    def test_mixed_units_repetition_empty_track_active_values_and_binary_roundtrip(self):
        original = mixed_ptx()
        s = self.load(original)
        self.assertEqual(s.get_midi_tracks(), ["Piano", "Vide", "Séquence"])
        rows = s.get_timeline_midi_clips()
        self.assertEqual([(x["track"], x["clip_id"], x["sequence_id"]) for x in rows],
                         [("Piano", 0, 1), ("Piano", 1, 2), ("Piano", 0, 1), ("Séquence", 2, 0)])
        first, silent, repeat, solo = rows
        self.assertEqual((first["start"], first["source_offset"], first["timebase"]),
                         (-67, -103, "ticks"))
        self.assertEqual(repeat["start"], 691_868_160_000)
        self.assertEqual(first["notes"], repeat["notes"])
        self.assertEqual([x["position"] for x in first["notes"]], [0, 0, 120_000])
        self.assertEqual((silent["length"], silent["notes"]), (115_200, []))
        self.assertEqual((solo["start"], solo["timebase"]), (4_151_232_000, "samples"))
        self.assertEqual(solo["notes"], [{"position": 13_098, "duration": 92_092, "pitch": 60,
                                          "velocity": 80, "release_velocity": 64}])
        first["notes"][0]["pitch"] = 2
        self.assertEqual(repeat["notes"][0]["pitch"], 60)
        self.assertEqual(s.get_timeline_midi_clips()[0]["notes"][0]["pitch"], 60)
        out = self.path.with_name("output.ptx")
        s.save(out)
        self.assertEqual(out.read_bytes(), original)
        self.assertEqual(ProToolsSession(out).get_timeline_midi_clips(), s.get_timeline_midi_clips())

    def test_control_notes_rests_overlaps_and_chords_in_compact_profile(self):
        for modified in (False, True):
            tracks, regions, data, expected = [], [], [], []
            for i, name in enumerate(("MIDI_A", "MIDI_B")):
                events = [(n["start_ticks"] * 1000, n["pitch"], n["duration_ticks"] * 1000,
                           n["velocity"]) for n in notes(modified) if n["track"] == name]
                tracks.append(playlist(name, [(i, FLAG + EPOCH)], modern=True))
                regions.append(region(name, i, 15_360_000, compact=True))
                data.append(sequence(events, compact=True, tail=b"opaque MdNLB controller data"))
                expected.append(events)
            s = self.load(midi_ptx(tracks, regions, data))
            rows = s.get_timeline_midi_clips()
            self.assertEqual([[(n["position"], n["pitch"], n["duration"], n["velocity"])
                               for n in row["notes"]] for row in rows], expected)
            self.assertEqual([row["start"] for row in rows], [0, 0])

    def test_missing_or_empty_map_is_not_an_invalid_map(self):
        for raw in (minimal_ptx(), midi_ptx([], [], [])):
            s = self.load(raw)
            self.assertEqual(s.get_midi_tracks(), [])
            self.assertEqual(s.get_timeline_midi_clips(), [])
        s = self.load(mixed_ptx())
        root = s._root_blocks(0x1058)[0]
        root.items[0][0] = 0
        with self.assertRaisesRegex(ValueError, "list"):
            s.get_midi_tracks()
        root.items[0][0] = 3
        root.items[1].items[0][-4] = 4
        with self.assertRaisesRegex(ValueError, "event count"):
            s.get_timeline_midi_clips()
        s.root_items.append(root)
        with self.assertRaisesRegex(ValueError, "MIDI root"):
            s.get_midi_tracks()

    def test_pitch_is_one_active_byte_and_can_reconstruct_the_original(self):
        original = mixed_ptx()
        s = self.load(original)
        before = s.get_timeline_midi_clips()
        self.assertEqual(before[3]["notes"][0]["pitch"], 60)
        s.set_midi_note_pitch(2, 0, 127)
        target = self.path.with_name("target.ptx")
        s.save(target)
        edited = target.read_bytes()
        self.assertEqual(len(original), len(edited))
        self.assertEqual(sum(a != b for a, b in zip(original, edited)), 1)
        saved = ProToolsSession(target)
        before[3]["notes"][0]["pitch"] = 127
        self.assertEqual(saved.get_timeline_midi_clips(), before)
        saved.set_midi_note_pitch(2, 0, 60)
        saved.save(target)
        self.assertEqual(target.read_bytes(), original)

    def test_pitch_refusals_are_atomic_on_shared_hidden_or_unknown_targets(self):
        original = mixed_ptx()
        s = self.load(original)
        for args in ((2, 0, False), (True, 0, 72), (2, 0., 72)):
            with self.assertRaises(TypeError):
                s.set_midi_note_pitch(*args)
        for args in ((2, 0, 128), (2, 0, -1), (3, 0, 50), (2, 1, 50),
                     (2, -1, 50), (1, 0, 50), (0, 1, 50)):
            with self.assertRaises(ValueError):
                s.set_midi_note_pitch(*args)
        output = self.path.with_name("refused.ptx")
        s.save(output)
        self.assertEqual(output.read_bytes(), original)
        for extra, msg in ((playlist("H", [(2, 0)]), "shared placements"),
                           (region("Alias", 0, 115_200, ticks=False), "shared MIDI sequence")):
            # Inserting these into a nested, not main, block must still prevent editing.
            hidden = self.load(minimal_ptx(middle=block(1, 0x2428, extra)))
            s = self.load(original)
            s.root_items.insert(-1, hidden._root_blocks(0x2428)[0])
            old = s.get_timeline_midi_clips()
            with self.assertRaisesRegex(ValueError, msg):
                s.set_midi_note_pitch(2, 0, 42)
            self.assertEqual(s.get_timeline_midi_clips(), old)

    def test_pitch_never_creates_a_unison_overlap_or_edits_a_compact_sequence(self):
        for compact in (True, False):
            raw = midi_ptx(
                [playlist("P", [(0, FLAG + EPOCH)], modern=compact)],
                [region("C", 0, 2000, compact=compact)],
                [sequence([(0, 55, 200, 100), (199, 60, 80, 95), (200, 61, 600, 75)],
                          compact=compact)],
            )
            s = self.load(raw)
            with self.assertRaises(NotImplementedError if compact else ValueError):
                s.set_midi_note_pitch(0, 0, 60)
            self.assertEqual(s.get_timeline_midi_clips()[0]["notes"][0]["pitch"], 55)
            if not compact:
                s.set_midi_note_pitch(0, 0, 61)
                self.assertEqual(s.get_timeline_midi_clips()[0]["notes"][0]["pitch"], 61)

    def test_every_truncated_stream_and_invalid_counts_are_rejected(self):
        s = self.load(mixed_ptx())
        root = s._root_blocks(0x2000)[0]
        raw = root.items[0]
        for length in range(len(raw)):
            root.items[0] = raw[:length]
            with self.assertRaises(ValueError, msg=length):
                s.get_timeline_midi_clips()
        # First sample-based sequence has one active note, a copy, and a trailer.
        start = 4 + 12 + 11 + 4
        for pos in (0, 4, 10, 12, 16, 21, 23, 27, start + 7, start + 8, start + 16,
                    start + 17, start + 18, start + 35, start + 39, start + 54, start + 60):
            root.items[0] = bytearray(raw)
            root.items[0][pos] = 255
            with self.assertRaises(ValueError, msg=pos):
                s.get_timeline_midi_clips()
        root.items[0] = raw + b"x"
        with self.assertRaisesRegex(ValueError, "stream size"):
            s.get_timeline_midi_clips()

    def test_corrupt_ids_timebase_and_definition_are_not_silently_reinterpreted(self):
        for block_id, index, offset, value in (
            (0x104f, 0, 2, 3), (0x104f, 0, 14, 0), (0x104f, 0, 20, 0),
            (0x2633, -1, 0, 4), (0x2628, 0, -1, 0), (0x2628, 0, 12, 0x10),
        ):
            with self.subTest(block_id=block_id, offset=offset):
                s = self.load(mixed_ptx())
                root = s._root_blocks(0x1058 if block_id == 0x104f else 0x2634)[0]
                root.get_all_blocks(block_id)[0].items[index][offset] = value
                with self.assertRaises(ValueError):
                    s.get_timeline_midi_clips()
