"""Check native-audit SMF construction independently of the future PTX reader."""
import struct
import unittest

from tests.midi_audit_support import build_midi, notes, vlq, END_TICK, PPQ


def decode_midi(raw):
    assert raw[:4] == b"MThd"
    size, kind, count, ppq = struct.unpack_from(">IHHH", raw, 4)
    assert (size, kind, count, ppq) == (6, 1, 3, 960)
    offset, decoded = 14, []
    for track in range(count):
        assert raw[offset:offset + 4] == b"MTrk"
        length = struct.unpack_from(">I", raw, offset + 4)[0]
        end = offset + 8 + length
        offset += 8
        time, name, active = 0, None, {}

        def variable():
            nonlocal offset
            number = 0
            for _ in range(4):
                value = raw[offset]
                offset += 1
                number = (number << 7) | (value & 127)
                if value < 128: return number
            raise AssertionError("Invalid VLQ")

        while offset < end:
            time += variable()
            status = raw[offset]
            offset += 1
            if status == 255:
                kind = raw[offset]
                offset += 1
                size = variable()
                value = raw[offset:offset + size]
                offset += size
                if kind == 3: name = value.decode("ascii")
                if kind == 47:
                    assert size == 0 and offset == end and time == END_TICK and not active
            else:
                pitch, velocity = raw[offset:offset + 2]
                offset += 2
                key = (status & 15, pitch)
                if status >> 4 == 9:
                    assert velocity and key not in active
                    active[key] = (time, velocity)
                elif status >> 4 == 8:
                    start, loudness = active.pop(key)
                    decoded.append(dict(track=name, channel=key[0], start_ticks=start,
                                        duration_ticks=time - start, pitch=pitch, velocity=loudness))
                else:
                    raise AssertionError("Unexpected message")
        assert offset == end
    assert offset == len(raw)
    return sorted(decoded, key=lambda row: (row["track"], row["start_ticks"], row["pitch"]))


class MidiAuditSupportTests(unittest.TestCase):
    def test_standard_midi_files_decode_to_exact_source_notes(self):
        for modified in (False, True):
            self.assertEqual(decode_midi(build_midi(modified)), notes(modified))
            self.assertEqual(build_midi(modified), build_midi(modified))
        self.assertEqual(PPQ, 960)

    def test_modified_file_changes_only_three_values(self):
        before, after = decode_midi(build_midi()), decode_midi(build_midi(True))
        changes = [(i, key) for i, (left, right) in enumerate(zip(before, after))
                   for key in left if left[key] != right[key]]
        self.assertEqual(changes, [(0, "pitch"), (1, "velocity"), (2, "duration_ticks")])

    def test_gaps_polyphony_overlaps_and_two_channels_are_present(self):
        data = decode_midi(build_midi())
        a = [row for row in data if row["track"] == "MIDI_A"]
        self.assertEqual(len(data), 12)
        self.assertEqual({row["channel"] for row in data}, {0, 1})
        self.assertEqual(a[2]["start_ticks"], a[3]["start_ticks"])
        self.assertLess(a[4]["start_ticks"], a[3]["start_ticks"] + a[3]["duration_ticks"])
        self.assertGreater(a[5]["start_ticks"], a[4]["start_ticks"] + a[4]["duration_ticks"])

    def test_variable_length_delta_encoding_and_bounds(self):
        for value, expected in ((0, b"\x00"), (127, b"\x7f"), (128, b"\x81\x00"),
                                (960, b"\x87\x40"), (0x0fffffff, b"\xff\xff\xff\x7f")):
            self.assertEqual(vlq(value), expected)
        for bad in (-1, True, 0x10000000, 1.2):
            with self.assertRaises(ValueError): vlq(bad)


if __name__ == "__main__":
    unittest.main()
