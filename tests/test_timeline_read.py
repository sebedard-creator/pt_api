import struct
import unittest

from pt_api import PTBlock, ProToolsSession


def block(block_type, content_type, items):
    result = PTBlock(block_type, content_type, 1)
    result.items = items
    return result


def definition(name, length=1_000, flags=0x0000, src_offset=0):
    encoded = name.encode("utf-8")
    payload = bytearray(struct.pack("<I", len(encoded)) + encoded)
    source_width = {
        0x0000: 0,
        0x0001: 0,
        0x2000: 2,
        0x2001: 2,
        0x3000: 3,
        0x3001: 3,
        0x4001: 4,
    }.get(flags)
    if source_width is None:
        raise AssertionError("Unsupported test flag")
    if length <= 0xFF:
        length_width = 1
    elif length <= 0xFFFF:
        length_width = 2
    elif length <= 0xFFFFFF:
        length_width = 3
    else:
        length_width = 4
    selector = bytes([length_width << 4])
    layout = bytes([(source_width << 4) | 0x04, 0x08])
    payload.extend(struct.pack("<H", flags) + selector + layout)
    if source_width:
        payload.extend(src_offset.to_bytes(source_width, "little"))
    payload.extend(length.to_bytes(length_width, "little"))
    return block(11, 0x2629, [block(1, 0x2628, [payload])])


def event(clip_id, timestamp, event_type=0x03, muted=False, secondary_prefix=0):
    payload = bytearray(35)
    payload[0] = 1 if muted else 0
    struct.pack_into("<I", payload, 2, clip_id)
    struct.pack_into("<Q", payload, 7, timestamp)
    payload[15] = event_type
    tail = (
        bytes([secondary_prefix, 0x01, 0x01])
        if event_type == 0x03 else b"\x01\x01\x01"
    )
    return block(3, 0x1050, [block(3, 0x104F, [payload]), bytearray(tail)])


def playlist(name, events):
    encoded = name.encode("utf-8")
    header = bytearray(
        struct.pack("<I", len(encoded))
        + encoded
        + struct.pack("<I", len(events))
    )
    return block(3, 0x1052, [header, *events, bytearray(8)])


def geometry(payload):
    return block(2, 0x262F, [bytearray(payload)])


def make_session(definitions, playlists, geometries=(), extra_clip_items=()):
    session = ProToolsSession.__new__(ProToolsSession)
    session.sample_rate = 48_000
    session.frame_rate_enum = 0x01
    session.is_bigendian = False
    session.file_path = r"Z:\missing\session.ptx"
    session._removed_offsets = []

    clip_items = [bytearray(struct.pack("<I", len(definitions)))]
    for index, item in enumerate(definitions):
        clip_items.append(item)
        if index < len(extra_clip_items):
            clip_items.append(extra_clip_items[index])
    clip_list = block(1, 0x262A, clip_items)
    track_map = block(
        2,
        0x1054,
        [bytearray(struct.pack("<I", len(playlists))), *playlists],
    )
    session.root_items = [clip_list, track_map]
    if geometries is not None:
        session.root_items.append(
            block(
                1,
                0x2630,
                [bytearray(struct.pack("<I", len(geometries))), *geometries],
            )
        )
    return session


class TimelineReadTests(unittest.TestCase):
    def test_zero_playlist_map_is_not_a_missing_or_malformed_map(self):
        for definitions in ([], [definition("BIN ONLY")]):
            session = make_session(definitions, [])
            self.assertEqual(session.get_tracks(), [])
            for include in (True, False):
                self.assertEqual(session.get_timeline_clips(include_fades=include), [])
            with self.assertRaises(ValueError):
                session._validated_main_timeline_events()
            session._root_blocks(0x1054)[0].items[0][0] = 1
            with self.assertRaisesRegex(ValueError, "track count"):
                session.get_timeline_clips()
            session.root_items.remove(session._root_blocks(0x1054)[0])
            with self.assertRaisesRegex(ValueError, "No main track map"):
                session.get_timeline_clips()

    def test_empty_map_still_checks_fade_catalogue(self):
        session = make_session([], [])
        session._root_blocks(0x2630)[0].items[0][0] = 1
        with self.assertRaisesRegex(ValueError, "geometry count"):
            session.get_timeline_clips()
        self.assertEqual(session.get_timeline_clips(include_fades=False), [])

    def test_uint24_fade_in_is_not_truncated_or_detached(self):
        for duration, shape in ((4_800, 1), (230_000, 2)):
            payload = bytearray(23)
            payload[5] = 0x30
            payload[8:11] = duration.to_bytes(3, "little")
            payload[11:13] = bytes((3, shape))
            s = make_session([definition("TAKE", 240_000)],
                             [playlist("TRACK", [event(0, 0, 1), event(0, 0)])],
                             [geometry(payload)])
            before = [root.to_bytes()[0] for root in s.root_items]
            fade = next(r for r in s.get_timeline_clips() if r["is_fade"])
            self.assertEqual((fade["start_samples"], fade["end_samples"]), (0, duration))
            with self.assertRaisesRegex(NotImplementedError, "attached fades"):
                s.move_clip("TAKE", 0, 0, 10, 0)
            with self.assertRaisesRegex(ValueError, "fade already exists"):
                s.add_fade("TRACK", "TAKE", 0, 0, 0, 0, fade_type="in", duration_ff=1)
            self.assertEqual([root.to_bytes()[0] for root in s.root_items], before)

    def test_uint24_fade_in_rejects_wrong_markers_padding_and_zero_duration(self):
        for index in (0, 5, 7, 9, 11, 12, 22):
            payload = bytearray(23)
            payload[5], payload[9], payload[11], payload[12] = 0x30, 1, 3, 2
            payload[index] = 0 if payload[index] else 1
            s = make_session([definition("TAKE")],
                             [playlist("TRACK", [event(0, 0, 1), event(0, 0)])],
                             [geometry(payload)])
            with self.assertRaisesRegex(ValueError, "Fade In"):
                s.get_timeline_clips()
            self.assertEqual(len(s.get_timeline_clips(False)), 1)

    def test_uint24_fade_out_native_extents_at_25_and_23976(self):
        for rate, start, duration in (
            (0x02, 1_728_000_000, 96_192),
            (0x09, 1_729_728_000, 96_096),
        ):
            with self.subTest(rate=rate):
                payload = bytearray.fromhex(
                    "0000000000330000c07701c07701020200000000000000000000000000"
                )
                payload[8:11] = payload[11:14] = duration.to_bytes(3, "little")
                session = make_session(
                    [definition("TAKE", length=192_192)],
                    [playlist("TRACK", [event(0, start), event(0, start + 192_192, event_type=1)])],
                    [geometry(payload)],
                )
                session.frame_rate_enum = rate
                before = [root.to_bytes()[0] for root in session.root_items]
                result = session.get_timeline_clips()
                fade = next(item for item in result if item["is_fade"])
                self.assertEqual(fade["start_samples"], start + 192_192 - duration)
                self.assertEqual(fade["length_samples"], duration)
                self.assertEqual(fade["end_samples"], start + 192_192)
                self.assertEqual(fade["clip_name"], "TAKE")
                self.assertEqual([root.to_bytes()[0] for root in session.root_items], before)

    def test_uint24_fade_out_requires_observed_width_marker_and_repeated_duration(self):
        original = bytes.fromhex(
            "0000000000330000c07701c07701020200000000000000000000000000"
        )
        variants = []
        for offset, value in ((5, 0), (5, 0x32), (5, 0x23), (14, 1), (11, 0)):
            payload = bytearray(original)
            payload[offset] = value
            variants.append(payload)
        zero = bytearray(original)
        zero[8:14] = bytes(6)
        variants.append(zero)
        for payload in variants:
            with self.subTest(payload=payload.hex()):
                session = make_session(
                    [definition("TAKE", length=192_192)],
                    [playlist("TRACK", [event(0, 0), event(0, 192_192, event_type=1)])],
                    [geometry(payload)],
                )
                before = [root.to_bytes()[0] for root in session.root_items]
                with self.assertRaises(ValueError):
                    session.get_timeline_clips()
                self.assertEqual([root.to_bytes()[0] for root in session.root_items], before)
                self.assertEqual(len(session.get_timeline_clips(False)), 1)

    def test_uint24_fade_out_underflow_is_rejected(self):
        payload = bytes.fromhex(
            "0000000000330000c07701c07701020200000000000000000000000000"
        )
        session = make_session(
            [definition("TAKE", length=100)],
            [playlist("TRACK", [event(0, 0), event(0, 100, event_type=1)])],
            [geometry(payload)],
        )
        with self.assertRaisesRegex(ValueError, "before sample zero"):
            session.get_timeline_clips()

    def test_uint24_fade_out_keeps_move_duplicate_and_trim_guards(self):
        payload = bytes.fromhex(
            "0000000000330000c07701c07701020200000000000000000000000000"
        )
        operations = (
            lambda s: s.move_clip("TAKE", 0, 0, 5, 0),
            lambda s: s.duplicate_clip("TAKE", 0, 0, 5, 0),
            lambda s: s.trim_clip_start("TAKE", 100),
            lambda s: s.trim_clip_end("TAKE", 100),
        )
        for operation in operations:
            session = make_session(
                [definition("TAKE", length=192_192)],
                [playlist("TRACK", [event(0, 0), event(0, 192_192, event_type=1)])],
                [geometry(payload)],
            )
            session._removed_offsets = []
            before = [root.to_bytes()[0] for root in session.root_items]
            with self.assertRaisesRegex(NotImplementedError, "attached fades"):
                operation(session)
            self.assertEqual([root.to_bytes()[0] for root in session.root_items], before)
            self.assertEqual(session._removed_offsets, [])

    def test_unverified_compact_fade_out_and_other_lengths_stay_rejected(self):
        for length in (23, 25, 28, 30, 32, 35):
            with self.subTest(length=length):
                session = make_session(
                    [definition("TAKE", length=192_192)],
                    [playlist("TRACK", [event(0, 0), event(0, 192_192, event_type=1)])],
                    [geometry(bytes(length))],
                )
                with self.assertRaisesRegex(ValueError, "Unsupported 0x262f"):
                    session.get_timeline_clips()

    def test_existing_uint24_fade_out_prevents_duplicate_fade_without_mutation(self):
        payload = bytes.fromhex(
            "0000000000330000c07701c07701020200000000000000000000000000"
        )
        session = make_session(
            [definition("TAKE", length=240_000)],
            [playlist("TRACK", [event(0, 0), event(0, 240_000, event_type=1)])],
            [geometry(payload)],
        )
        session._removed_offsets = []
        before = [root.to_bytes()[0] for root in session.root_items]
        with self.assertRaisesRegex(ValueError, "fade already exists"):
            session.add_fade("TRACK", "TAKE", 0, 0, 5, 0, fade_type="out", duration_ff=1)
        self.assertEqual([root.to_bytes()[0] for root in session.root_items], before)
        self.assertEqual(session._removed_offsets, [])

    def test_clip_ids_are_ordinal_even_with_raw_items_between_definitions(self):
        session = make_session(
            [definition("FIRST"), definition("SECOND")],
            [playlist("TRACK", [event(1, 100)])],
            geometries=None,
            extra_clip_items=(bytearray(b"RAW"),),
        )

        result = session.get_timeline_clips()

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["clip_name"], "SECOND")

    def test_parent_length_uses_all_four_uint32_bytes(self):
        parent = definition("PARENT", length=0x01345678)
        session = make_session(
            [parent],
            [playlist("TRACK", [event(0, 100)])],
            geometries=None,
        )

        result = session.get_timeline_clips()

        self.assertEqual(result[0]["length_samples"], 0x01345678)

    def test_clip_group_macro_is_not_mislabeled_as_colliding_audio_id(self):
        macro = event(0, 100)
        macro.items[-1] = bytearray(b"\x00\x00\x01")
        session = make_session(
            [definition("ORDINARY")],
            [playlist("TRACK", [macro])],
            geometries=None,
        )

        self.assertEqual(session.get_timeline_clips(), [])

    def test_other_event_envelopes_keep_their_secondary_prefix_contract(self):
        session = make_session(
            [definition("ORDINARY")],
            [playlist("TRACK", [event(0, 100, secondary_prefix=1)])],
            geometries=None,
        )

        result = session.get_timeline_clips()

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["clip_name"], "ORDINARY")

    def test_native_fade_namespace_wins_over_colliding_clip_even_at_type_03(self):
        for version in (2, 3):
            with self.subTest(version=version):
                clip = event(0, 100)
                out = event(0, 192_100, secondary_prefix=1)
                for e in (clip, out):
                    e.block_type = version
                    e.items[0].block_type = 10
                    e.items[-1] = e.items[-1][:version]
                payload = bytes.fromhex(
                    "000000000022000080258025020100000000000000000000000000"
                )
                s = make_session([definition("ONE", 192_000)],
                                 [playlist("TRACK", [clip, out])], [geometry(payload)])
                before = [root.to_bytes()[0] for root in s.root_items]
                rows = s.get_timeline_clips()
                self.assertEqual([(r["is_fade"], r["start_samples"], r["end_samples"])
                                  for r in rows], [(False, 100, 192_100),
                                                   (True, 182_500, 192_100)])
                self.assertEqual(s.get_timeline_clips(False), rows[:1])
                self.assertEqual([root.to_bytes()[0] for root in s.root_items], before)
                if version == 2:
                    with self.assertRaisesRegex(ValueError, "secondary"):
                        s.mute_clip("ONE")
                else:
                    with self.assertRaisesRegex(NotImplementedError, "attached fades"):
                        s.move_clip("ONE", 0, 0, 8, 0)
                    self.assertEqual(s.mute_clip("ONE"), 1)
                    self.assertEqual(out.items[0].items[0][0], 0)

    def test_native_alternate_fade_with_missing_geometry_is_not_an_audio_clip(self):
        out = event(0, 1_000, secondary_prefix=1)
        out.items[0].block_type = 10
        s = make_session([definition("ONE")],
                         [playlist("TRACK", [event(0, 0), out])], geometries=None)
        with self.assertRaisesRegex(ValueError, "geometry list"):
            s.get_timeline_clips()
        self.assertEqual(len(s.get_timeline_clips(False)), 1)

    def test_native_type_01_muted_audio_is_not_a_fade(self):
        take = event(0, 1_000, muted=True)
        take.items[0].block_type = 10
        take.items[0].items[0][15] = 1
        s = make_session([definition("TAKE")], [playlist("TRACK", [take])], None)
        self.assertEqual(s.get_timeline_clips(False), s.get_timeline_clips())
        row, = s.get_timeline_clips()
        self.assertTrue(row["muted"])
        self.assertFalse(row["is_fade"])
        with self.assertRaisesRegex(ValueError, "alternate"):
            s.mute_clip("TAKE", False)

    def test_fade_extents_use_native_geometry_instead_of_parent_length(self):
        fade_in = bytearray(22)
        struct.pack_into("<H", fade_in, 8, 20)
        crossfade = bytearray(34)
        struct.pack_into("<H", crossfade, 8, 10)
        struct.pack_into("<H", crossfade, 10, 20)
        fade_out = bytearray(27)
        struct.pack_into("<H", fade_out, 8, 20)
        session = make_session(
            [
                definition("TAKE", length=1_000),
                definition("TAKE-01", length=400),
                definition("TAKE-02", length=600),
            ],
            [
                playlist(
                    "TRACK",
                    [
                        # Fade IDs index geometries, independently of clip IDs.
                        event(1, 100, event_type=0x01, muted=True),
                        event(0, 100),
                        event(0, 1_100, event_type=0x01, muted=True),
                        event(1, 1_600),
                        event(2, 2_000, event_type=0x01),
                        event(2, 2_000),
                    ],
                )
            ],
            [geometry(fade_out), geometry(fade_in), geometry(crossfade)],
        )
        file_links = block(
            1,
            0x1004,
            [block(1, 0x103A, [bytearray(b"Disk:Audio Files:TAKE.aif\x00")])],
        )
        session.root_items.append(file_links)

        result = session.get_timeline_clips()

        fades = [item for item in result if item["is_fade"]]
        self.assertEqual(
            [
                (item["start_samples"], item["length_samples"], item["end_samples"])
                for item in fades
            ],
            [(100, 20, 120), (1_080, 20, 1_100), (1_990, 20, 2_010)],
        )
        self.assertTrue(all(item["muted"] is False for item in fades))
        self.assertTrue(all(item["physical_filename"] == "TAKE.aif" for item in result))

    def test_events_are_sorted_globally_by_timestamp_not_track_name(self):
        session = make_session(
            [definition("CLIP")],
            [
                playlist("Z_TRACK", [event(0, 100)]),
                playlist("A_TRACK", [event(0, 200)]),
            ],
            geometries=None,
        )

        result = session.get_timeline_clips()

        self.assertEqual(
            [(item["track"], item["start_samples"]) for item in result],
            [("Z_TRACK", 100), ("A_TRACK", 200)],
        )

    def test_fade_geometry_count_mismatch_is_rejected(self):
        session = make_session(
            [definition("CLIP")],
            [playlist("TRACK", [event(0, 100, event_type=0x01)])],
            [],
        )

        with self.assertRaisesRegex(ValueError, "unknown geometry ID"):
            session.get_timeline_clips()

    def test_audio_only_read_skips_unneeded_fade_validation(self):
        session = make_session(
            [definition("CLIP")],
            [
                playlist(
                    "TRACK",
                    [event(0, 100), event(0, 200, event_type=0x01)],
                )
            ],
            [],
        )

        result = session.get_timeline_clips(include_fades=False)

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["clip_name"], "CLIP")

    def test_include_fades_must_be_boolean(self):
        session = make_session(
            [definition("CLIP")],
            [playlist("TRACK", [event(0, 100)])],
            geometries=None,
        )

        with self.assertRaisesRegex(TypeError, "include_fades"):
            session.get_timeline_clips(include_fades=1)

    def test_duplicate_geometry_id_is_rejected(self):
        fade_in = bytearray(22)
        fade_out = bytearray(27)
        session = make_session(
            [definition("CLIP")],
            [
                playlist(
                    "TRACK",
                    [
                        event(0, 100, event_type=0x01),
                        event(0, 100),
                        event(0, 1_100, event_type=0x01),
                    ],
                )
            ],
            [geometry(fade_in), geometry(fade_out)],
        )

        with self.assertRaisesRegex(ValueError, "Duplicate fade geometry ID"):
            session.get_timeline_clips()


if __name__ == "__main__":
    unittest.main()
