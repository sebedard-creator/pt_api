"""Exact placement targeting and deterministic naming of audio definitions."""
import struct
import unittest

from tests.test_move import block, event, event_info, make_session
from tests.test_rename import append_clip


def snapshot(session):
    return [bytes(root.to_bytes()[0]) for root in session.root_items]


class SampleEditTests(unittest.TestCase):
    def test_duplicate_names_and_occurrences_are_resolved_before_writing(self):
        a, b, c = event(0, 200000), event(2, 10), event(0, 450001)
        s, pl = make_session([a, b, c])
        append_clip(s, "TARGET")
        initial = snapshot(s)
        self.assertEqual(s.move_clip_samples("TARGET", 10, 10), 1)
        self.assertEqual(snapshot(s), initial)
        self.assertEqual(s.move_clip_samples("TARGET", 200000, 450003), 1)
        self.assertEqual([event_info(ev) for ev in pl.items[1:-1]],
                         [(2, 10), (0, 450001), (0, 450003)])
        self.assertEqual(pl.items[-1], b"TRAILER!")
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            s.move_clip("TARGET", 0, 0, 0, 1)

    def test_same_sample_requires_disambiguation(self):
        a, b, c = event(0, 0), event(2, 0), event(2, 0)
        s, _ = make_session([a, b])
        append_clip(s, "TARGET")
        other = block(3, 0x1052, [bytearray(struct.pack("<I", 1) + b"B" + struct.pack("<I", 1)), c])
        s.root_items[1].items.extend([other])
        s.root_items[1].items[0] = struct.pack("<I", 2)
        original = snapshot(s)
        for selector in ({}, {"clip_id": 2}, {"track": "AUDIO TRACK"}, {"clip_id": 1}):
            with self.assertRaises(ValueError):
                s.move_clip_samples("TARGET", 0, 43, **selector)
            self.assertEqual(snapshot(s), original)
        s.move_clip_samples("TARGET", 0, 43, track="AUDIO TRACK", clip_id=2)
        self.assertEqual([event_info(e) for e in (a, b, c)], [(0, 0), (2, 43), (2, 0)])

    def test_bounds_fade_collisions_and_wrong_samples_refuse_before_writing(self):
        fade = event(1, 96000, 1)
        struct.pack_into("<I", fade.items[0].items[0], 2, 0)
        s, _ = make_session([event(0, 0), fade, event(1, 96000)])
        data = bytearray(22)
        struct.pack_into("<H", data, 8, 100)
        s.root_items.append(block(1, 0x2630, [struct.pack("<I", 1), block(2, 0x262f, [data])]))
        original = snapshot(s)
        for start, end in ((0, True), (-1, 100), (20, 10), (0, 1 << 62), (0, 96000)):
            with self.assertRaises((TypeError, ValueError)):
                s.move_clip_samples("TARGET", start, end)
            self.assertEqual(snapshot(s), original)
        with self.assertRaisesRegex(NotImplementedError, "attached fades"):
            s.move_clip_samples("OTHER", 96000, 99999)
        self.assertEqual(snapshot(s), original)

    def test_bulk_names_reserve_future_suffixes_and_preserve_media(self):
        s, _ = make_session()
        for name in ("Clé.A12", "Clé.A12", "Clé.A12", "Clé-01.A12", "TARGET", "target-01"):
            append_clip(s, name)
        def tails():
            return [bytes(b.items[0][4+struct.unpack_from("<I", b.items[0])[0]:])
                    for b, _ in s._audio_name_entries()]
        before = tails()
        self.assertEqual(s.make_clip_names_unique(),
                         [(3, "Clé.A12", "Clé-02.A12"), (4, "Clé.A12", "Clé-03.A12"),
                          (6, "TARGET", "TARGET-02")])
        self.assertEqual(tails(), before)
        self.assertEqual(s.make_clip_names_unique(), [])

    def test_late_invalid_name_leaves_earlier_duplicates_alone(self):
        s, _ = make_session()
        append_clip(s, "OTHER")
        last = append_clip(s, "Broken")
        struct.pack_into("<I", last.items[0], 0, 999999)
        before = snapshot(s)
        with self.assertRaises(ValueError):
            s.make_clip_names_unique()
        self.assertEqual(snapshot(s), before)
