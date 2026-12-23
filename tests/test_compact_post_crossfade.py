"""Native compact and variable-width crossfade readers; writers stay excluded."""
import struct
import unittest

from tests.test_timeline_read import definition, event, geometry, make_session, playlist


SHORT = bytes.fromhex("00 00 00 00 00 11 00 00 2B 56 01 01") + bytes(20)
LONG = bytes.fromhex("00 00 00 00 00 32 00 00 26 D3 9A 1B 02 01 01") + bytes(20)


def variable_session(raw, cut=100_000, linked=False):
    left_length = min(cut, 100_000)
    right = event(1, cut)
    right.items[0].items[0][33] = int(linked)
    return make_session(
        [definition("LEFT", left_length), definition("RIGHT", 100_000)],
        [playlist("TRACK", [event(0, cut - left_length), event(0, cut, 1), right])],
        [geometry(raw)],
    )


def compact_payload(duration=337):
    payload = bytearray.fromhex(
        "0000000000200000510101010000000000000000000000000000000000000000"
    )
    struct.pack_into("<H", payload, 8, duration)
    return payload


def make_crossfade_session(duration=337):
    return make_session(
        [definition("LEFT", length=10000), definition("RIGHT", length=100000)],
        [playlist("TRACK", [event(0, 90000), event(0, 100000, event_type=1), event(1, 100000)])],
        [geometry(compact_payload(duration))],
    )


def snapshot(session):
    return [root.to_bytes()[0] for root in session.root_items]


class CompactPostCrossfadeTests(unittest.TestCase):
    def test_variable_native_spans_preserve_audio_order_and_bytes(self):
        for raw, cut, start, length, end in (
            (SHORT, 1_768_991_224, 1_768_991_181, 86, 1_768_991_267),
            (LONG, 1_754_684_932, 1_754_630_878, 138_138, 1_754_769_016),
        ):
            with self.subTest(size=len(raw)):
                session = variable_session(raw, cut)
                before = snapshot(session)
                audio = session.get_timeline_clips(include_fades=False)
                rows = session.get_timeline_clips()
                left, fade, right = rows
                self.assertEqual([left, right], audio)
                self.assertEqual([r["is_fade"] for r in rows], [False, True, False])
                self.assertEqual(fade, dict(right, is_fade=True, start_samples=start,
                                            length_samples=length, end_samples=end))
                self.assertEqual(snapshot(session), before)

    def test_variable_signatures_and_sizes_are_strict_only_for_placed_fades(self):
        for raw in (SHORT, LONG):
            malformed = [raw[:-1], raw + b"\0", raw[:34].ljust(34, b"\0")]
            for offset in (*range(8), -22, -21, -20, -1):
                changed = bytearray(raw)
                changed[offset] ^= 1
                malformed.append(changed)
            for bad in malformed:
                with self.subTest(raw=bad.hex()):
                    session = variable_session(bad)
                    before = snapshot(session)
                    with self.assertRaisesRegex(ValueError, "Unsupported 0x262f"):
                        session.get_timeline_clips()
                    self.assertEqual(len(session.get_timeline_clips(include_fades=False)), 2)
                    self.assertEqual(snapshot(session), before)

    def test_variable_pre_cut_bounds(self):
        for raw, a, b in ((SHORT, 1, 1), (LONG, 2, 3)):
            for pre, length, cut in ((0, 100, 100), (1, 0, 100), (101, 100, 200),
                                     (100, 101, 99), (100, 100, 100)):
                with self.subTest(size=len(raw), pre=pre, length=length, cut=cut):
                    data = (raw[:8] + pre.to_bytes(a, "little")
                            + length.to_bytes(b, "little") + raw[-22:])
                    session = variable_session(data, cut)
                    if pre == length == cut:
                        fade, = [r for r in session.get_timeline_clips() if r["is_fade"]]
                        self.assertEqual((fade["start_samples"], fade["end_samples"]), (0, cut))
                    else:
                        with self.assertRaisesRegex(ValueError, "extent|before sample zero"):
                            session.get_timeline_clips()

    def test_additional_native_pre_roll_widths_are_read_only(self):
        for a, b, pre, length in ((1, 2, 64, 256), (3, 3, 70_000, 90_000)):
            raw = (bytes(5) + bytes([b * 16 + a, 0, 0]) + pre.to_bytes(a, "little")
                   + length.to_bytes(b, "little") + b"\x01\x01" + bytes(19) + b"\xff")
            session = make_crossfade_session()
            session.root_items[-1].items[1].items[0] = bytearray(raw)
            before = snapshot(session)
            row, = [r for r in session.get_timeline_clips() if r["is_fade"]]
            self.assertEqual(row["start_samples"], 100000 - pre)
            self.assertEqual(row["length_samples"], length)
            for name in ("LEFT", "RIGHT"):
                with self.assertRaisesRegex(NotImplementedError, "crossfade"):
                    session.move_clip(name, 0, 0, 8, 0)
            self.assertEqual(snapshot(session), before)
            for offset in (5, 8+a+b):
                bad = bytearray(raw)
                bad[offset] ^= 1
                session.root_items[-1].items[1].items[0] = bad
                with self.assertRaisesRegex(ValueError, "variable Crossfade"):
                    session.get_timeline_clips()

    def test_native_width_values_use_anchor_as_start_and_prefer_right_clip(self):
        for duration in (1, 255, 256, 337, 675, 877, 2160, 65535):
            with self.subTest(duration=duration):
                session = make_crossfade_session(duration)
                before = snapshot(session)
                rows = session.get_timeline_clips()
                fade = next(row for row in rows if row["is_fade"])
                self.assertEqual((fade["start_samples"], fade["end_samples"]),
                                 (100000, 100000 + duration))
                self.assertEqual(fade["length_samples"], duration)
                self.assertEqual(fade["clip_name"], "RIGHT")
                self.assertEqual(snapshot(session), before)

    def test_post_crossfade_can_start_at_sample_zero(self):
        session = make_session(
            [definition("RIGHT")], [playlist("TRACK", [event(0, 0, event_type=1), event(0, 0)])],
            [geometry(compact_payload())],
        )
        fade = next(row for row in session.get_timeline_clips() if row["is_fade"])
        self.assertEqual((fade["start_samples"], fade["end_samples"]), (0, 337))

    def test_missing_right_clip_retains_existing_crossfade_left_fallback(self):
        session = make_session(
            [definition("LEFT", length=10000)],
            [playlist("TRACK", [event(0, 90000), event(0, 100000, event_type=1)])],
            [geometry(compact_payload())],
        )
        fade = next(row for row in session.get_timeline_clips() if row["is_fade"])
        self.assertEqual(fade["clip_name"], "LEFT")

    def test_unverified_header_mode_shape_tail_and_zero_duration_are_refused(self):
        for offset, value in ((0, 1), (4, 1), (5, 0x22), (6, 1), (7, 1),
                              (10, 2), (11, 2), (12, 1), (31, 1)):
            with self.subTest(offset=offset):
                session = make_crossfade_session()
                session.root_items[-1].items[1].items[0][offset] = value
                before = snapshot(session)
                with self.assertRaisesRegex(ValueError, "compact Post Crossfade layout"):
                    session.get_timeline_clips()
                self.assertEqual(snapshot(session), before)
        with self.assertRaisesRegex(ValueError, "duration must be positive"):
            make_crossfade_session(0).get_timeline_clips()

    def test_truncated_and_wrong_size_profiles_are_refused(self):
        session = make_crossfade_session()
        for size in (0, 8, 10, 12, 31, 33):
            raw = compact_payload()[:size]
            if size == 33:
                raw.append(0)
            with self.subTest(size=size):
                with self.assertRaisesRegex(ValueError, "compact Post Crossfade layout"):
                    session._decode_compact_post_crossfade_length(raw)

    def test_ambiguous_or_missing_audio_association_is_refused(self):
        session = make_crossfade_session()
        track = session.root_items[1].items[1]
        track.items.insert(-1, event(0, 100000))
        struct.pack_into("<I", track.items[0], 4 + len("TRACK"), 4)
        with self.assertRaisesRegex(ValueError, "associated with one audio placement"):
            session.get_timeline_clips()
        session = make_crossfade_session()
        fade_payload = session.root_items[1].items[1].items[2].items[0].items[0]
        struct.pack_into("<Q", fade_payload, 7, 100001)
        with self.assertRaisesRegex(ValueError, "associated with one audio placement"):
            session.get_timeline_clips()

    def test_variable_association_never_crosses_playlists_or_guesses_between_neighbors(self):
        for raw in (SHORT, LONG):
            for lefts, rights in ((1, 0), (0, 0), (2, 0), (1, 2)):
                with self.subTest(size=len(raw), lefts=lefts, rights=rights):
                    events = [event(0, 0) for _ in range(lefts)] + [event(0, 100_000, 1)]
                    events.extend(event(1, 100_000) for _ in range(rights))
                    session = make_session(
                        [definition("LEFT", 100_000), definition("RIGHT", 100_000)],
                        [playlist("A", events), playlist("B", [event(1, 100_000)])],
                        [geometry(raw)],
                    )
                    if lefts == 1 and not rights:
                        fade, = [r for r in session.get_timeline_clips() if r["is_fade"]]
                        self.assertEqual((fade["track"], fade["clip_name"]), ("A", "LEFT"))
                    else:
                        with self.assertRaisesRegex(ValueError, "associated with one audio"):
                            session.get_timeline_clips()

    def test_variable_catalog_references_are_distinct_from_audio_ids(self):
        for raw in (SHORT, LONG):
            for ids, error in (((1,), None), ((2,), "unknown geometry ID"),
                               ((1, 1), "Duplicate fade geometry ID")):
                with self.subTest(size=len(raw), ids=ids):
                    events = [event(i, 100_000, 1) for i in ids] + [event(1, 100_000)]
                    session = make_session(
                        [definition("BIN"), definition("RIGHT", 100_000)],
                        [playlist("TRACK", events)], [geometry(bytes(31)), geometry(raw)],
                    )
                    before = snapshot(session)
                    if error:
                        with self.assertRaisesRegex(ValueError, error):
                            session.get_timeline_clips()
                    else:
                        fade, audio = session.get_timeline_clips()
                        self.assertTrue(fade["is_fade"])
                        self.assertEqual([audio], session.get_timeline_clips(False))
                        with self.assertRaisesRegex(ValueError, "geometry counts do not match"):
                            session.move_clip("RIGHT", 0, 0, 5, 0)
                    self.assertEqual(snapshot(session), before)

    def test_timing_writers_refuse_either_side_even_without_link_flag(self):
        for name in ("LEFT", "RIGHT"):
            operations = (
                lambda s: s.move_clip(name, 0, 0, 5, 0),
                lambda s: s.move_clip_samples(name, 0 if name == "LEFT" else 100_000, 240_000),
                lambda s: s.duplicate_clip(name, 0, 0, 5, 0),
                lambda s: s.delete_clip(name),
                lambda s: s.trim_clip_start(name, 100),
                lambda s: s.trim_clip_end(name, 100),
                lambda s: s.add_fade("TRACK", name, 0, 0, 2 if name == "LEFT" else 3, 0,
                                     duration_ss=0, duration_ff=1),
            )
            for raw in (compact_payload(), SHORT, LONG):
                for linked in (False, True):
                    for operation in operations:
                        with self.subTest(name=name, selector=raw[5], linked=linked,
                                          operation=operation):
                            session = variable_session(raw, linked=linked)
                            before = snapshot(session)
                            with self.assertRaises(NotImplementedError) as caught:
                                operation(session)
                            if not linked:
                                self.assertIn(f"compact {len(raw)}-byte crossfade",
                                              str(caught.exception))
                            self.assertEqual(snapshot(session), before)
                            self.assertEqual(session._removed_offsets, [])


if __name__ == "__main__":
    unittest.main()
