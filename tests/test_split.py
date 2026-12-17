import copy
from pathlib import Path
import struct
import tempfile
import unittest

from pt_api import PTBlock, ProToolsSession
from tests.test_loading import minimal_ptx


def block(block_type, content_type, items, original_offset=-1):
    result = PTBlock(block_type, content_type, 1)
    result.items = items
    result.original_offset = original_offset
    return result


def clip_definition(name, clip_id, length=480_000):
    encoded = name.encode("utf-8")
    selector = b"\x40" if length > 0xFFFFFF else b"\x30"
    clip_payload = bytearray(
        struct.pack("<I", len(encoded))
        + encoded
        + b"\x00\x00" + selector + b"\x44\x00"
        + length.to_bytes(selector[0] >> 4, "little")
        + struct.pack("<I", 0x67198E00)
        + struct.pack("<I", 0x67198E00)
        + bytes.fromhex("feff00000000ffff04000400") + bytes(21)
        + struct.pack("<iH", -1, 0)
    )
    identity = bytearray(48)
    identity[22] = 0xff
    struct.pack_into("<I", identity, 0, clip_id)
    media = bytearray(104)
    struct.pack_into("<I", media, 96, clip_id)
    return block(
        11,
        0x2629,
        [block(4, 0x2628, [clip_payload]), identity, block(1, 0x4403, []), media],
    )


def event(clip_id, timestamp=0, event_type=0x03, original_offset=-1):
    payload = bytearray(35)
    struct.pack_into("<I", payload, 2, clip_id)
    struct.pack_into("<Q", payload, 7, timestamp)
    payload[15] = event_type
    tail = b"\x00\x01\x01" if event_type == 0x03 else b"\x01\x01\x01"
    return block(
        3,
        0x1050,
        [block(3, 0x104F, [payload]), bytearray(tail)],
        original_offset=original_offset,
    )


def make_session(existing_suffixes=(), length=480_000, timeline_events=None):
    session = ProToolsSession.__new__(ProToolsSession)
    session.sample_rate = 48_000
    session.frame_rate_enum = 0x01
    session.is_bigendian = False
    session._removed_offsets = []

    definitions = [clip_definition("CLIP", 0, length)]
    for suffix in existing_suffixes:
        definitions.append(clip_definition(f"CLIP-{suffix:02d}", len(definitions), 100))
    clip_list = block(
        1,
        0x262A,
        [bytearray(struct.pack("<I", len(definitions))), *definitions],
    )

    if timeline_events is None:
        timeline_events = [event(0, original_offset=500)]
    track_name = b"AUDIO TRACK"
    playlist = block(
        3,
        0x1052,
        [
            bytearray(
                struct.pack("<I", len(track_name))
                + track_name
                + struct.pack("<I", len(timeline_events))
            ),
            *timeline_events,
            bytearray(b"TRAILER!"),
        ],
    )
    track_map = block(2, 0x1054, [bytearray(struct.pack("<I", 1)), playlist])
    session.root_items = [clip_list, track_map]
    return session, clip_list, playlist


def definition_name(definition):
    payload = next(
        child.items[0] for child in definition.items
        if isinstance(child, PTBlock) and child.content_type == 0x2628
    )
    length = struct.unpack_from("<I", payload, 0)[0]
    return payload[4:4 + length].decode("utf-8")


def timeline_info(playlist):
    result = []
    for item in playlist.items:
        if not isinstance(item, PTBlock) or item.content_type != 0x1050:
            continue
        payload = next(
            child.items[0] for child in item.items
            if isinstance(child, PTBlock) and child.content_type == 0x104F
        )
        result.append(
            (
                struct.unpack_from("<I", payload, 2)[0],
                struct.unpack_from("<Q", payload, 7)[0],
                item.original_offset,
            )
        )
    return result


class SplitClipTests(unittest.TestCase):
    def test_subclip_checks_entire_catalog_without_rescanning_it_per_name(self):
        class CountingList(list):
            passes = 0

            def __iter__(self):
                self.passes += 1
                return super().__iter__()

        session, root, _ = make_session(range(1, 257))
        root.items = CountingList(root.items)
        with self.assertRaisesRegex(ValueError, "already exists"):
            session.create_subclip(0, "CLIP-256", 10, 100)
        self.assertLess(root.items.passes, 10)
        self.assertEqual(len(root.items), 258)
        # Do not use a stale name cache if the live tree changes.
        session.rename_clip("CLIP-256", "RENAMED")
        root.items.passes = 0
        self.assertEqual(session.create_subclip(0, "CLIP-256", 10, 100), 257)
        self.assertLess(root.items.passes, 10)

    def test_six_minute_native_attributes_and_placement_after_two_disk_cycles(self):
        # Attribute bytes only, from native LE 48 kHz / 23.976 edit pairs.
        # No names, identifiers, PTX files or media from those sessions.
        expected = {
            "split": [
                "0100304408e05407008e1967008e1967fffffffffffffffffeff00000000ffff"
                "04000400000000000000000000000000000000000000000000ffffffff0000",
                "0130404408e05407a09a0001e0e22067e0e22067fffffffffffffffffeff0000"
                "0000ffff04000400000000000000000000000000000000000000000000ffffffff0000",
            ],
            "trim": [
                "0140304408a09a0001e05407a0281a68a0281a68fffffffffffffffffeff0000"
                "0000ffff04000400000000000000000000000000000000000000000000ffffffff0000",
            ],
        }
        for edit, attributes in expected.items():
            with self.subTest(edit=edit), tempfile.TemporaryDirectory() as folder:
                initial, _, _ = make_session(length=17297280, timeline_events=[event(0, 1729728000)])
                raw = b"".join(root.to_bytes()[0] for root in initial.root_items)
                path = Path(folder) / "source.ptx"
                path.write_bytes(minimal_ptx(middle=raw))
                s = ProToolsSession(path)
                if edit == "split":
                    s.split_clip("AUDIO TRACK", "CLIP", 10, 0, 10, 0)
                    bounds = [(1729728000, 480480, 0), (1730208480, 16816800, 480480)]
                else:
                    s.trim_clip_start("CLIP", 16816800)
                    bounds = [(1746544800, 480480, 16816800)]
                saved = None
                for _ in range(2):
                    out = path.with_name("edited.ptx")
                    s.save(out)
                    if saved is not None:
                        self.assertEqual(out.read_bytes(), saved)
                    saved = out.read_bytes()
                    s = ProToolsSession(out)
                    rows = s.get_timeline_clips(False)
                    self.assertEqual([(row["start_samples"], row["length_samples"],
                                       row["src_offset_samples"]) for row in rows], bounds)
                    children = s._root_blocks(0x262a)[0].get_all_blocks(0x2629)[1:]
                    self.assertEqual(len(children), len(attributes))
                    for child, reference in zip(children, attributes):
                        payload = child.items[0].items[0]
                        start = 4 + struct.unpack_from("<I", payload)[0]
                        self.assertEqual(payload[start:], bytes.fromhex(reference))
                        (_, _, identity), (_, _, link) = s._validated_2629_fixed_records(child)
                        self.assertEqual(identity[:4], link[96:100])
                        self.assertEqual(identity[:4], bytes(4))

    def test_appending_cannot_activate_a_dangling_placement(self):
        for hidden in (True, False):
            for op in ("split", "bin", "trim"):
                with self.subTest(hidden=hidden, op=op):
                    ghost = event(2 if op == "split" else 1, timestamp=600000)
                    s, _, _ = make_session(timeline_events=[event(0)] + ([] if hidden else [ghost]))
                    if hidden:
                        s.root_items.append(block(1, 0x2428, [block(3, 0x1052, [ghost])]))
                    before = [x.to_bytes()[0] for x in s.root_items]
                    with self.assertRaisesRegex(ValueError, "dangling audio event"):
                        if op == "split":
                            s.split_clip("AUDIO TRACK", "CLIP", 0, 0, 5, 0)
                        elif op == "trim":
                            s.trim_clip_end("CLIP", 100)
                        else:
                            s.create_subclip(0, "BIN", 0, 100)
                    self.assertEqual([x.to_bytes()[0] for x in s.root_items], before)
                    self.assertEqual([p["clip_name"] for p in s.get_timeline_clips(False)], ["CLIP"])

    def test_unrelated_dangling_ids_and_group_ids_do_not_block_bin_creation(self):
        group = event(1)
        group.items[1] = bytes((0, 0, 1))
        s, _, _ = make_session(timeline_events=[event(0), group, event(2)])
        before = s.get_timeline_clips(False)
        self.assertEqual(s.create_subclip(0, "BIN", 0, 100), 1)
        self.assertEqual(s.get_timeline_clips(False), before)

    def test_low_timestamp_byte_is_not_part_of_the_uint24_length(self):
        session, clips, _ = make_session(length=48_000)
        root = clips.items[1].items[0].items[0]
        a = 4 + len("CLIP")
        struct.pack_into("<II", root, a + 8, 0x67198e64, 0x76543210)
        before = clips.to_bytes(False, 20)[0]
        with self.assertRaisesRegex(ValueError, "spans the cut"):
            session.split_clip("AUDIO TRACK", "CLIP", 0, 0, 5, 0)
        self.assertEqual(session.root_items[0].to_bytes(False, 20)[0], before)
        session.split_clip("AUDIO TRACK", "CLIP", 0, 0, 0, 1)
        left = session.root_items[0].items[2].items[0].items[0]
        self.assertEqual(struct.unpack_from("<II", left, 4 + len("CLIP-01") + 8),
                         (0x67198e64, 0x76543210))
        self.assertEqual(sum(session._audio_clip_info_by_id(i)["length"] for i in (1, 2)), 48_000)

    def test_split_shares_media_and_source_gain_but_not_identity_or_later_edits(self):
        s, clips, _ = make_session()
        s.root_items.append(block(1, 0x2637, [bytearray(4)]))
        s.set_clip_gain_automation("CLIP", [(0, -3), (240100, 6)])
        expected = s.get_clip_gain_automation("CLIP")
        parent = clips.items[1]
        parent.items[1] = bytes(parent.items[1])
        s.split_clip("AUDIO TRACK", "CLIP", 0, 0, 5, 0)
        uuids = {parent.items[1][23:39]}
        for child in clips.items[2:]:
            identity = child.items[1]
            self.assertEqual(identity[:23], parent.items[1][:23])
            self.assertEqual(identity[39:], parent.items[1][39:])
            self.assertEqual(child.items[-1], parent.items[-1])
            self.assertEqual((identity[29] >> 4, identity[31] >> 6), (4, 2))
            uuids.add(identity[23:39])
            self.assertEqual(s.get_clip_gain_automation(definition_name(child)), expected)
        self.assertEqual(len(uuids), 3)
        s.set_clip_gain_automation("CLIP-02", [(0, -9)])
        self.assertEqual(s.get_clip_gain_automation("CLIP-02"), [{"source_sample": 0, "db": -9}])
        for name in ("CLIP", "CLIP-01"):
            self.assertEqual(s.get_clip_gain_automation(name), expected)

    def test_invalid_media_or_gain_reference_cannot_be_propagated(self):
        for defect in ("media", "missing", "invalid"):
            s, clips, _ = make_session()
            if defect == "media":
                clips.items[1].items[-1][96] = 42
            else:
                struct.pack_into("<i", clips.items[1].items[0].items[0], -6, 0)
                if defect == "invalid":
                    s.root_items.append(block(1, 0x2637, [bytearray(4)]))
            before = [x.to_bytes(False, 20)[0] for x in s.root_items]
            for operation in (lambda: s.create_subclip(0, "COPY", 0, 100),
                              lambda: s.split_clip("AUDIO TRACK", "CLIP", 0, 0, 5, 0)):
                with self.subTest(defect=defect), self.assertRaisesRegex(ValueError, "media|Gain"):
                    operation()
                self.assertEqual([x.to_bytes(False, 20)[0] for x in s.root_items], before)

    def test_user_timestamp_sentinel_does_not_overflow_existing_split(self):
        session, clip_list, playlist = make_session()
        payload = next(
            item.items[0] for item in clip_list.items[1].items
            if isinstance(item, PTBlock) and item.content_type == 0x2628
        )
        offset = 4 + struct.unpack_from("<I", payload, 0)[0]
        struct.pack_into("<I", payload, offset + 12, 0xFFFFFFFF)
        original = bytes(payload)
        self.assertEqual(session.split_clip("AUDIO TRACK", "CLIP", 0, 0, 5, 0), (0, 1, 2, 240_000))
        self.assertEqual(bytes(payload), original)
        left = clip_list.items[2].items[0].items[0]
        self.assertEqual(struct.unpack_from("<I", left, 4 + len("CLIP-01") + 12)[0], 0xffffffff)
        self.assertEqual(timeline_info(playlist), [(1, 0, 500), (2, 240_000, -1)])

    def test_user_timestamp_sentinel_does_not_overflow_existing_subclip(self):
        session, clip_list, _ = make_session()
        payload = next(
            item.items[0] for item in clip_list.items[1].items
            if isinstance(item, PTBlock) and item.content_type == 0x2628
        )
        offset = 4 + struct.unpack_from("<I", payload, 0)[0]
        struct.pack_into("<I", payload, offset + 12, 0xFFFFFFFF)
        original = bytes(payload)
        self.assertEqual(session.create_subclip(0, "SENTINEL_SUBCLIP", 48_000, 48_000), 1)
        self.assertEqual(bytes(payload), original)
        info = session._audio_clip_info_by_id(1)
        self.assertEqual(info["src_offset"], 48_000)
        self.assertEqual(info["length"], 48_000)

    def test_split_creates_two_contiguous_subclips_and_preserves_original_event(self):
        session, clip_list, playlist = make_session()

        result = session.split_clip("AUDIO TRACK", "CLIP", 0, 0, 5, 0)

        self.assertEqual(result, (0, 1, 2, 240_000))
        definitions = [
            item for item in clip_list.items
            if isinstance(item, PTBlock) and item.content_type == 0x2629
        ]
        self.assertEqual(struct.unpack("<I", clip_list.items[0])[0], 3)
        self.assertEqual([definition_name(item) for item in definitions], [
            "CLIP", "CLIP-01", "CLIP-02"
        ])
        self.assertEqual(timeline_info(playlist), [(1, 0, 500), (2, 240_000, -1)])
        header = playlist.items[0]
        count_offset = 4 + struct.unpack_from("<I", header, 0)[0]
        self.assertEqual(struct.unpack_from("<I", header, count_offset)[0], 2)
        self.assertEqual(playlist.items[-1], b"TRAILER!")
        left_payload = next(
            item.items[0] for item in definitions[-2].items
            if isinstance(item, PTBlock) and item.content_type == 0x2628
        )
        left_name_length = struct.unpack_from("<I", left_payload, 0)[0]
        left_offset = 4 + left_name_length
        self.assertEqual(
            left_payload[left_offset + 8:left_offset + 16],
            bytes.fromhex("008e1967008e1967"),
        )

    def test_existing_suffixes_advance_to_next_native_pair(self):
        session, clip_list, _ = make_session(existing_suffixes=(1, 2))

        session.split_clip("AUDIO TRACK", "CLIP", 0, 0, 5, 0)

        definitions = [
            item for item in clip_list.items
            if isinstance(item, PTBlock) and item.content_type == 0x2629
        ]
        self.assertEqual(
            [definition_name(item) for item in definitions[-2:]],
            ["CLIP-03", "CLIP-04"],
        )

    def test_long_right_fragment_uses_verified_uint32_length_layout(self):
        session, clip_list, _ = make_session(length=17_280_000)

        session.split_clip("AUDIO TRACK", "CLIP", 0, 0, 10, 0)

        definitions = [
            item for item in clip_list.items
            if isinstance(item, PTBlock) and item.content_type == 0x2629
        ]
        right_payload = next(
            item.items[0] for item in definitions[-1].items
            if isinstance(item, PTBlock) and item.content_type == 0x2628
        )
        name_length = struct.unpack_from("<I", right_payload, 0)[0]
        offset = 4 + name_length
        self.assertEqual(right_payload[offset:offset + 5], b"\x01\x30\x40\x44\x08")
        self.assertEqual(
            int.from_bytes(right_payload[offset + 5:offset + 8], "little"),
            480_000,
        )
        self.assertEqual(
            struct.unpack_from("<I", right_payload, offset + 8)[0],
            16_800_000,
        )

    def test_source_offset_over_24_bits_is_rejected_without_mutation(self):
        session, _, _ = make_session(length=17_280_000)
        before = copy.deepcopy(session.root_items)

        with self.assertRaisesRegex(ValueError, "source offset.*24-bit"):
            session.split_clip("AUDIO TRACK", "CLIP", 0, 5, 50, 0)

        self.assertEqual(
            [item.to_bytes(False, 20)[0] for item in session.root_items],
            [item.to_bytes(False, 20)[0] for item in before],
        )

    def test_attached_fade_is_rejected_without_mutation(self):
        audio = event(0, original_offset=500)
        fade = event(0, timestamp=0, event_type=0x01, original_offset=600)
        session, _, _ = make_session(timeline_events=[fade, audio])
        geometry = bytearray(22)
        struct.pack_into("<H", geometry, 8, 24_000)
        session.root_items.append(
            block(
                1,
                0x2630,
                [bytearray(struct.pack("<I", 1)), block(2, 0x262F, [geometry])],
            )
        )
        before = copy.deepcopy(session.root_items)

        with self.assertRaisesRegex(NotImplementedError, "attached fades"):
            session.split_clip("AUDIO TRACK", "CLIP", 0, 0, 5, 0)

        self.assertEqual(
            [item.to_bytes(False, 20)[0] for item in session.root_items],
            [item.to_bytes(False, 20)[0] for item in before],
        )

    def test_late_failure_rolls_back_session_tree(self):
        session, _, _ = make_session()
        before = copy.deepcopy(session.root_items)

        def fail_after_mutation(*args):
            session.root_items[0].items[0] = bytearray(struct.pack("<I", 99))
            session._removed_offsets.append(123)
            raise RuntimeError("late failure")

        session._split_clip_impl = fail_after_mutation
        with self.assertRaisesRegex(RuntimeError, "late failure"):
            session.split_clip("AUDIO TRACK", "CLIP", 0, 0, 5, 0)

        self.assertEqual(
            [item.to_bytes(False, 20)[0] for item in session.root_items],
            [item.to_bytes(False, 20)[0] for item in before],
        )
        self.assertEqual(session._removed_offsets, [])

    def test_group_macro_with_colliding_id_is_not_split(self):
        macro = event(0, original_offset=500)
        macro.items[-1] = bytearray(b"\x00\x00\x01")
        session, _, _ = make_session(timeline_events=[macro])
        before = copy.deepcopy(session.root_items)

        with self.assertRaisesRegex(ValueError, "Could not find an instance"):
            session.split_clip("AUDIO TRACK", "CLIP", 0, 0, 5, 0)

        self.assertEqual(
            [item.to_bytes(False, 20)[0] for item in session.root_items],
            [item.to_bytes(False, 20)[0] for item in before],
        )


if __name__ == "__main__":
    unittest.main()
