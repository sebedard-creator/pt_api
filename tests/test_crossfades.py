import struct
import unittest

from pt_api import PTBlock, ProToolsSession
from tests.test_split import block, clip_definition, event, make_session as split_session


def make_session(declared_count=0, actual_count=0):
    session = ProToolsSession.__new__(ProToolsSession)
    session.sample_rate = 48_000
    session.frame_rate_enum = 0x09
    session.is_bigendian = False
    session._removed_offsets = []

    geometries = []
    for _ in range(actual_count):
        geometry = PTBlock(2, 0x262F, 1)
        geometry.items = [bytearray(36)]
        geometries.append(geometry)
    geometry_list = PTBlock(1, 0x2630, 1)
    geometry_list.items = [
        bytearray(struct.pack("<I", declared_count)),
        *geometries,
    ]
    session.root_items = [geometry_list]
    return session


def make_event(clip_id, timestamp):
    payload = bytearray(35)
    struct.pack_into("<I", payload, 2, clip_id)
    struct.pack_into("<Q", payload, 7, timestamp)
    payload[15] = 0x03
    b104f = PTBlock(10, 0x104F, 1)
    b104f.items = [payload]
    event = PTBlock(3, 0x1050, 1)
    event.items = [b104f, bytearray(b"\x00\x01\x01")]
    return event


class CrossfadePreflightTests(unittest.TestCase):
    def test_full_split_fade_ignores_colliding_group_and_preserves_gain(self):
        group = event(2)
        group.items[1] = bytes((0, 0, 1))
        original = group.to_bytes()[0]
        session, _, track = split_session(timeline_events=[group, event(0, 10000)])
        session.root_items.extend([block(1, 0x2630, [bytes(4)]), block(1, 0x2637, [bytes(4)])])
        session.set_clip_gain("CLIP", -6)
        session.add_crossfade("AUDIO TRACK", "CLIP", 0, 0, 5, 0, 0, 0, 1, 0)
        self.assertEqual(track.items[1].to_bytes()[0], original)
        self.assertEqual([x.items[0].items[0][33] for x in track.items[1:-1]], [0, 0, 1, 1])
        fade, = [row for row in session.get_timeline_clips() if row["is_fade"]]
        self.assertEqual((fade["clip_name"], fade["start_samples"], fade["end_samples"]),
                         ("CLIP-02", 216000, 264000))
        for name in ("CLIP-01", "CLIP-02"):
            self.assertEqual(session.get_clip_gain_automation(name)[0]["db"], -6)

    def test_sample_accurate_handle_checks_and_rollback(self):
        for start, length, valid in ((24000, 48000, True), (24001, 48000, False),
                                     (24000, 47999, False)):
            s, _, _ = split_session(length=length, timeline_events=[event(0, start)])
            s.root_items.append(block(1, 0x2630, [bytes(4)]))
            before = [x.to_bytes()[0] for x in s.root_items]
            args = ("AUDIO TRACK", "CLIP", 0, 0, 1, 0, 0, 0, 1, 0)
            if valid:
                s.add_crossfade(*args)
                row, = [x for x in s.get_timeline_clips() if x["is_fade"]]
                self.assertEqual((row["start_samples"], row["end_samples"]), (24000, 72000))
            else:
                with self.assertRaisesRegex(ValueError, "beyond the original clip"):
                    s.add_crossfade(*args)
                self.assertEqual([x.to_bytes()[0] for x in s.root_items], before)

    def test_zero_duration_is_rejected_before_implementation(self):
        session = make_session()
        called = []
        session._add_crossfade_impl = lambda *args: called.append(True)

        with self.assertRaisesRegex(ValueError, "greater than zero"):
            session.add_crossfade("T", "C", 0, 0, 1, 0, 0, 0, 0, 0)

        self.assertEqual(called, [])

    def test_inconsistent_geometry_count_is_rejected(self):
        session = make_session(declared_count=1, actual_count=0)

        with self.assertRaisesRegex(ValueError, "geometry count"):
            session.add_crossfade("T", "C", 0, 0, 1, 0, 0, 0, 1, 0)

    def test_duplicate_geometry_roots_are_rejected_before_implementation(self):
        session = make_session()
        duplicate = PTBlock(1, 0x2630, 1)
        duplicate.items = [bytearray(struct.pack("<I", 0))]
        session.root_items.append(duplicate)
        called = []
        session._add_crossfade_impl = lambda *args: called.append(True)

        with self.assertRaisesRegex(ValueError, "unique fade geometry list"):
            session.add_crossfade("T", "C", 0, 0, 1, 0, 0, 0, 1, 0)

        self.assertEqual(called, [])

    def test_late_failure_rolls_back_every_mutation(self):
        session = make_session()
        original_bytes = session.root_items[0].to_bytes(False, 20)[0]

        def fail_after_mutation(*args):
            session.root_items[0].items[0] = bytearray(struct.pack("<I", 99))
            session._removed_offsets.append(123)
            raise RuntimeError("late failure")

        session._add_crossfade_impl = fail_after_mutation

        with self.assertRaisesRegex(RuntimeError, "late failure"):
            session.add_crossfade("T", "C", 0, 0, 1, 0, 0, 0, 1, 0)

        self.assertEqual(session.root_items[0].to_bytes(False, 20)[0], original_bytes)
        self.assertEqual(session._removed_offsets, [])

    def test_native_geometry_and_link_flags_match_reference(self):
        # One existing geometry proves that the new fade ID is the geometry
        # index, not the parent clip ID returned by split_clip().
        session = make_session(declared_count=1, actual_count=1)
        left = make_event(1, 0)
        right = make_event(2, 48_048)
        track_name = b"TRACK"
        track_header = bytearray(
            struct.pack("<I", len(track_name)) + track_name + struct.pack("<I", 2)
        )
        track = PTBlock(3, 0x1052, 1)
        track.items = [track_header, left, right, bytearray(b"\x01\x00")]
        timeline = PTBlock(2, 0x1054, 1)
        timeline.items = [bytearray(struct.pack("<I", 1)), track]
        session.root_items.append(timeline)
        session.root_items.append(block(1, 0x262a, [struct.pack("<I", 3)] +
                                        [clip_definition(str(i), i, 48048) for i in range(3)]))
        session.split_clip = lambda *args: (0, 1, 2, 48_048)

        session._add_crossfade_impl(
            "TRACK", "CLIP", 0, 0, 1, 0, 0, 0, 1, 0
        )

        geometry_list = session.root_items[0]
        geometry = [
            item for item in geometry_list.items
            if isinstance(item, PTBlock) and item.content_type == 0x262F
        ][-1]
        expected_geometry = bytearray(34)
        expected_geometry[5] = 0x22
        struct.pack_into("<H", expected_geometry, 8, 24_024)
        struct.pack_into("<H", expected_geometry, 10, 48_048)
        expected_geometry[12:14] = b"\x01\x01"
        self.assertEqual(geometry.items[0], expected_geometry)

        events = [
            item for item in track.items
            if isinstance(item, PTBlock) and item.content_type == 0x1050
        ]
        self.assertEqual(len(events), 3)
        fade_payload = events[1].items[0].items[0]
        right_payload = events[2].items[0].items[0]
        self.assertEqual(struct.unpack_from("<I", fade_payload, 2)[0], 1)
        self.assertEqual(fade_payload[0], 0)
        self.assertEqual(fade_payload[33], 1)
        self.assertEqual(right_payload[33], 1)

    def test_invalid_utf8_track_name_is_rejected_and_rolled_back(self):
        session = make_session()
        left = make_event(1, 0)
        right = make_event(2, 1_000)
        track = PTBlock(3, 0x1052, 1)
        track.items = [
            bytearray(struct.pack("<I", 1) + b"\xff" + struct.pack("<I", 2)),
            left,
            right,
        ]
        timeline = PTBlock(2, 0x1054, 1)
        timeline.items = [bytearray(struct.pack("<I", 1)), track]
        session.root_items.append(timeline)
        session.root_items.append(block(1, 0x262a, [struct.pack("<I", 3)] +
                                        [clip_definition(str(i), i, 48048) for i in range(3)]))
        session.split_clip = lambda *args: (0, 1, 2, 1_000)
        original_tree = [
            item.to_bytes(False, 20)[0]
            for item in session.root_items
        ]

        with self.assertRaisesRegex(ValueError, "Invalid UTF-8 track name"):
            session.add_crossfade(
                "TRACK", "CLIP", 0, 0, 1, 0, 0, 0, 1, 0
            )

        self.assertEqual(
            [item.to_bytes(False, 20)[0] for item in session.root_items],
            original_tree,
        )


if __name__ == "__main__":
    unittest.main()
