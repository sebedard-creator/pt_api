"""Native numbers that can be mistaken for TLV headers in the generic parser."""
from pathlib import Path
import struct
import tempfile
import unittest

from pt_api import PTBlock, ProToolsSession
from tests.test_clip_gain import make_clip
from tests.test_loading import PREFIX_0002, SESSION_METADATA, generic_block, minimal_ptx


def empty_template():
    """Minimal blank pool with real record runs for the three indexed lists."""
    empty = bytes(4)
    names = generic_block(1, 0x2424, empty)
    metadata = generic_block(1, 0x2426, empty)
    tracks = generic_block(2, 0x1054, empty + generic_block(1, 0x4828, empty))
    hidden = generic_block(1, 0x2428, tracks)
    groups = generic_block(1, 0x262c, bytes(8))
    playlist = generic_block(3, 0x1052, struct.pack("<I", 5) + b"TRACK" + empty + b"\x01\x00")
    main = generic_block(2, 0x1054, struct.pack("<I", 1) + playlist)
    start = 20 + 11 + len(SESSION_METADATA)
    targets = (start, start + len(names), start + len(names) + len(metadata) + 9)
    pointers = struct.pack(">H", 3) + b"".join(
        PREFIX_0002 + struct.pack("<I", offset) + bytes(3) for offset in targets)
    return minimal_ptx(pointers, middle=names + metadata + hidden + groups + main)


class BinaryFieldBoundaries(unittest.TestCase):
    def test_midi_note_bytes_and_track_name_are_not_generic_children(self):
        # 5A 40 00 00 00 00 00 is a velocity of 90 followed by opaque
        # MIDI data, not a zero-size PTBlock with type 0x40.
        false_child = bytes.fromhex("5a400000000000")
        data = struct.pack("<I", 1) + b"MdChun" + bytes(6) + b"MdNLB" + false_child
        s = ProToolsSession.__new__(ProToolsSession)
        s.is_bigendian = False
        s.data = generic_block(1, 0x2000, data)
        parsed, _ = s._parse_block(0, len(s.data))
        self.assertEqual(parsed.items, [data])
        prefix = struct.pack("<I", 90) + bytes(90) + struct.pack("<I", 1)
        s.data = generic_block(4, 0x1057, prefix + generic_block(1, 0x1056))
        parsed, _ = s._parse_block(0, len(s.data))
        self.assertEqual(parsed.items[0], prefix)
        self.assertEqual(parsed.items[1].content_type, 0x1056)

    def test_marker_times_comment_lengths_and_secondary_data_are_not_blocks(self):
        from tests.test_markers import make_session
        from unittest.mock import patch
        import uuid

        s, ruler = make_session()
        # Include a valid-looking child header inside the opaque UUID.
        identity = uuid.UUID(bytes=generic_block(1, 0x260d) + bytes(7))
        with patch("uuid.uuid4", return_value=identity):
            for i, sample in enumerate((90, 346, 48000, 0x1005a)):
                s.add_marker("Note " + str(i), sample, comment=("x" * 89 + "Z") if i else "")
        expected = s.get_markers(include_comments=True)
        s.data = ruler.to_bytes()[0]
        parsed, consumed = s._parse_block(0, len(s.data))
        self.assertEqual(consumed, len(s.data))
        self.assertEqual(parsed.to_bytes()[0], s.data)
        self.assertEqual(len(parsed.get_all_blocks(0x260d)), 0)
        s.root_items[0] = parsed
        self.assertEqual(s.get_markers(include_comments=True), expected)

    def test_large_count_cannot_swallow_real_children(self):
        for parent_id, child_id, child_type in (
                (0x1004, 0x1003, 9), (0x1015, 0x1014, 1),
                (0x1058, 0x1057, 3), (0x2424, 0x2423, 4), (0x2426, 0x2425, 2),
                (0x2603, 0x2602, 2), (0x2624, 0x261c, 4), (0x262a, 0x2629, 11),
                (0x262c, 0x262b, 1), (0x2630, 0x262f, 1)):
            with self.subTest(parent=hex(parent_id)):
                # count 5a000000 followed by 5aXX00 forms a valid child of
                # size 0xXX5a00 if there are enough bytes after it.
                raw = struct.pack("<I", 90) + 90 * generic_block(child_type, child_id, bytes(9000))
                s = ProToolsSession.__new__(ProToolsSession)
                s.is_bigendian = False
                s.data = generic_block(1, parent_id, raw)
                parsed, consumed = s._parse_block(0, len(s.data))
                self.assertEqual(consumed, len(s.data))
                self.assertEqual(parsed.items[0], raw[:4])
                self.assertEqual(len(parsed.get_all_blocks(child_id)), 90)
                self.assertEqual(parsed.to_bytes()[0], s.data)

    def test_false_header_in_audio_length_stays_raw_through_gain_edit(self):
        for length in (90, 346, 602):
            with self.subTest(length=length), tempfile.TemporaryDirectory() as folder:
                d, clip = make_clip("A", 0)
                clip.items[0][10:13] = length.to_bytes(3, "little")
                clips = generic_block(1, 0x262a, struct.pack("<I", 1) + d.to_bytes()[0])
                path = Path(folder) / "input.ptx"
                path.write_bytes(minimal_ptx(middle=clips + generic_block(1, 0x2637, bytes(4))))
                s = ProToolsSession(path)
                self.assertEqual(s._audio_clip_info_by_id(0)["length"], length)
                s.set_clip_gain_automation("A", [(0, 3), (length - 1, -3)])
                out = path.with_name("gain.ptx")
                s.save(out)
                r = ProToolsSession(out)
                self.assertEqual(r._audio_clip_info_by_id(0)["length"], length)
                self.assertEqual(r.get_clip_gain_automation("A")[-1],
                                 {"source_sample": length - 1, "db": -3.0})

    def test_invalid_first_hidden_playlist_trailer_is_rejected_atomically(self):
        for count in (0, 2):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "base.ptx"
                path.write_bytes(empty_template())
                s = ProToolsSession(path)
                hidden = s._root_blocks(0x2428)[0].get_all_blocks(0x1054)[0]
                hidden.items[1:] = [PTBlock(1, 0x4828) for _ in range(count)]
                before = [b.to_bytes()[0] for b in s.root_items if isinstance(b, PTBlock)]
                with self.assertRaisesRegex(ValueError, "0x4828"):
                    s.create_empty_clip_group("TRACK", "ONE", 0, 90)
                self.assertEqual([b.to_bytes()[0] for b in s.root_items if isinstance(b, PTBlock)],
                                 before)

    def test_all_byte_ids_including_90_and_255_roundtrip(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "groups.ptx"
            path.write_bytes(empty_template())
            s = ProToolsSession(path)
            for i in range(256):
                # Avoid full-tree transaction snapshots for fixture setup.
                create = (s.create_empty_clip_group if i in (0, 89, 90, 255)
                          else s._create_empty_clip_group_impl)
                create("TRACK", "G%d" % i, i * 500, 90)
                if i in (89, 90, 255):
                    s.save(path)
                    s = ProToolsSession(path)
                    groups = s.get_timeline_clip_groups()
                    self.assertEqual([g["group_id"] for g in groups], list(range(i + 1)))
                    self.assertEqual([g["start_samples"] for g in groups],
                                     [j * 500 for j in range(i + 1)])
            before = path.read_bytes()
            with self.assertRaisesRegex(NotImplementedError, "256 groups"):
                s.create_empty_clip_group("TRACK", "OVER", 150000, 90)
            s.save(path)
            self.assertEqual(path.read_bytes(), before)

    def test_empty_groups_keep_real_children_counters_and_pointers(self):
        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder) / "base.ptx"
            out = src.with_name("out.ptx")
            src.write_bytes(empty_template())
            s = ProToolsSession(src)
            spans = [(0, 90), (90, 346), (500, 0x1005a), (90000, 0x100005a)]
            for i, (start, length) in enumerate(spans):
                s.create_empty_clip_group("TRACK", "NOTE %d" % i, start, length)
            expected = s.get_timeline_clip_groups()
            for _ in range(2):
                s.save(out)
                s = ProToolsSession(out)
                self.assertEqual(s.get_timeline_clip_groups(), expected)
                definitions = s._root_blocks(0x262c)[0].get_all_blocks(0x2628)
                self.assertEqual(len(definitions), len(spans))
                for definition, (start, length) in zip(definitions, spans):
                    raw, properties, trailer = definition.items
                    self.assertEqual(properties.content_type, 0x2523)
                    real_child, timing = properties.items
                    self.assertEqual(real_child.content_type, 0x2526)
                    self.assertEqual(len(timing), 65)
                    self.assertEqual(struct.unpack_from("<I", timing, 0)[0], start)
                    self.assertEqual(struct.unpack_from("<I", timing, 44)[0], start + length)
                    self.assertEqual(len(trailer), 23)
                table = s._root_blocks(0x0002)[0].items[0]
                n = struct.unpack_from(">H", table)[0]
                self.assertEqual(n, 3 + 3 * len(spans))
                actual = {struct.unpack_from("<I", table, 10 + 15 * i)[0] for i in range(n)}
                wanted = {b.original_offset for kind in (0x2424, 0x2426, 0x2428)
                          for b in s._root_blocks(kind)[0].get_all_blocks()
                          if b.content_type in (0x2424, 0x2426, 0x1054, 0x2423, 0x2425, 0x1052)}
                self.assertEqual(actual, wanted)
            self.assertEqual(src.read_bytes(), empty_template())


if __name__ == "__main__":
    unittest.main()
