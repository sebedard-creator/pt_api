import math
import struct
import unittest

from pt_api import PTBlock, ProToolsSession


def make_block(block_type, content_type, items):
    block = PTBlock(block_type, content_type, 1)
    block.items = items
    return block


def initial_volume_payload():
    return bytearray.fromhex(
        "014601001400000000000100000002000000000000000000000000000000"
    )


def make_track_definition(internal_name="Audio 1", payload=None):
    internal_name = internal_name.encode("utf-8")
    name_payload = bytearray(
        struct.pack("<I", len(internal_name)) + internal_name
    )
    b2619 = make_block(4, 0x2619, [name_payload])
    volume = make_block(
        1,
        0x260A,
        [initial_volume_payload() if payload is None else bytearray(payload)],
    )
    b260d = make_block(3, 0x260D, [volume])
    definition = make_block(1, 0x261C, [b2619, b260d])
    return definition, volume, b260d


def make_timeline_track(name):
    visible_name = name.encode("utf-8")
    track_header = bytearray(
        struct.pack("<I", len(visible_name)) + visible_name + struct.pack("<I", 0)
    )
    return make_block(3, 0x1052, [track_header])


def make_session(payload=None):
    session = ProToolsSession.__new__(ProToolsSession)
    session.sample_rate = 48_000
    session.frame_rate_enum = 0x09
    session.is_bigendian = False
    session._removed_offsets = []

    timeline_track = make_timeline_track("VISIBLE TRACK")
    timeline = make_block(
        2,
        0x1054,
        [bytearray(struct.pack("<I", 1)), timeline_track],
    )
    definition, volume, _ = make_track_definition(payload=payload)

    session.root_items = [timeline, definition]
    return session, volume


def nodes(volume):
    payload = volume.items[0]
    count = struct.unpack_from("<I", payload, 10)[0]
    result = []
    for index in range(count):
        offset = 22 + (index * 6)
        result.append(
            (
                struct.unpack_from("<I", payload, offset)[0],
                struct.unpack_from("<h", payload, offset + 4)[0],
            )
        )
    return result


class VolumeAutomationTests(unittest.TestCase):
    def test_ambiguous_sibling_flags_and_empty_volume_are_never_written(self):
        for case in ("duplicate", "flags", "reserved", "empty", "type", "nested"):
            with self.subTest(case=case):
                s, volume = make_session()
                state = s.root_items[1].items[1]
                if case == "duplicate":
                    state.items.append(make_block(1, 0x260a, [initial_volume_payload()]))
                elif case == "flags":
                    volume.items[0][14] = 4
                elif case == "reserved":
                    volume.items[0][20] = 1
                elif case == "empty":
                    volume.items[0] = bytearray.fromhex("014601000e00000000000000000002000000000000000000")
                elif case == "type":
                    volume.block_type = 3
                elif case == "nested":
                    s.root_items[1].items[1] = make_block(2, 0x260c, [state])
                before = [r.to_bytes()[0] for r in s.root_items]
                with self.assertRaises(ValueError):
                    s.add_volume_node("VISIBLE TRACK", 0, 0, 1, 0, 6)
                self.assertEqual([r.to_bytes()[0] for r in s.root_items], before)

    def test_principal_lane_must_not_fall_back_to_the_next_automation(self):
        from tests.test_volume_read import read_session, state

        for case in ("valid", "missing", "duplicate", "selector", "ownership"):
            with self.subTest(case=case):
                s = read_session()
                slots = s._root_blocks(0x2624)[0].get_all_blocks(0x261c)
                for slot, name in zip(slots, (b"FIRST", b"SECOND")):
                    slot.get_all_blocks(0x2619)[0].items[0] = struct.pack("<I", len(name)) + name
                g = state(s)
                target, sibling = g.items[4], g.items[6]
                if case == "missing": del g.items[4:6]
                elif case == "duplicate": g.items[4:4] = [sibling, bytes([1])]
                elif case == "selector": g.items[3] = bytes([0])
                elif case == "ownership":
                    parent = slots[0].get_all_blocks(0x261b)[0]
                    parent.items.remove(g)
                    slots[0].items.append(g)
                before = [r.to_bytes()[0] for r in s.root_items]
                if case == "valid":
                    self.assertEqual(s.add_volume_node("FIRST", 0, 0, 1, 0, 6), 2)
                    self.assertEqual(nodes(target), [(0, 0), (48048, 60)])
                else:
                    with self.assertRaises(ValueError):
                        s.add_volume_node("FIRST", 0, 0, 1, 0, 6)
                    self.assertEqual([r.to_bytes()[0] for r in s.root_items], before)
                self.assertEqual(nodes(sibling), [(0, 0)])

    def test_named_mixers_are_matched_by_identity_not_playlist_or_slot_order(self):
        from tests.test_volume_read import read_session, state

        s = read_session()
        slots = s._root_blocks(0x2624)[0]
        slots.items[1:] = reversed(slots.items[1:])
        for row in slots.items[1:]:
            row.get_all_blocks(0x2619)[0].items[0] = struct.pack("<I", 3) + b"OLD"
        s.add_volume_node("FIRST", 0, 0, 1, 0, 6)
        self.assertEqual(nodes(state(s, 0).items[4]), [(0, 0)])
        self.assertEqual(nodes(state(s, 1).items[4]), [(0, 0), (48_048, 60)])
        previous = slots.to_bytes()[0]
        with self.assertRaises(ValueError):
            s.add_volume_node("OLD", 0, 0, 1, 0, 3)
        self.assertEqual(previous, slots.to_bytes()[0])

    def test_missing_or_ambiguous_identity_cannot_fall_back_to_ordinals(self):
        from tests.test_volume_read import read_session

        for case in ("unlinked", "duplicate", "absent"):
            with self.subTest(case=case):
                s = read_session()
                root = s._root_blocks(0x2107)[0]
                if case == "absent":
                    s.root_items.remove(root)
                else:
                    value = bytearray(root.items[1].items[0])
                    value[-24:-16] = (b"bad-link" if case == "unlinked"
                                      else root.items[2].items[0][-24:-16])
                    root.items[1].items[0] = value
                before = [b.to_bytes()[0] for b in s.root_items]
                with self.assertRaises(ValueError):
                    s.add_volume_node("FIRST", 0, 0, 1, 0, 6)
                self.assertEqual(before, [b.to_bytes()[0] for b in s.root_items])

    def test_visible_timeline_name_maps_to_stale_internal_name(self):
        session, volume = make_session()

        count = session.add_volume_node("VISIBLE TRACK", 0, 0, 1, 0, 6.0)

        self.assertEqual(count, 2)
        self.assertEqual(nodes(volume), [(0, 0), (48_048, 60)])
        payload = volume.items[0]
        self.assertEqual(struct.unpack_from("<I", payload, 4)[0], 26)
        self.assertEqual(struct.unpack_from("<I", payload, 16)[0], 1)
        self.assertEqual(payload[-2:], b"\x00\x00")

    def test_existing_timestamp_is_updated_without_duplicate(self):
        session, volume = make_session()
        session.add_volume_node("VISIBLE TRACK", 0, 0, 1, 0, 6.0)

        count = session.add_volume_node("VISIBLE TRACK", 0, 0, 1, 0, -3.0)

        self.assertEqual(count, 2)
        self.assertEqual(nodes(volume), [(0, 0), (48_048, -30)])

    def test_inconsistent_node_count_is_rejected_without_mutation(self):
        payload = initial_volume_payload()
        struct.pack_into("<I", payload, 10, 2)
        session, volume = make_session(payload)
        original = bytes(volume.items[0])

        with self.assertRaisesRegex(ValueError, "node count"):
            session.add_volume_node("VISIBLE TRACK", 0, 0, 1, 0, 6.0)

        self.assertEqual(volume.items[0], original)

    def test_non_finite_value_is_rejected(self):
        session, _ = make_session()

        with self.assertRaisesRegex(ValueError, "finite"):
            session.add_volume_node("VISIBLE TRACK", 0, 0, 1, 0, math.nan)

    def test_visible_name_takes_priority_over_another_stale_internal_name(self):
        session, first_volume = make_session()
        timeline = session.root_items[0]
        timeline.items.append(make_timeline_track("SECOND TRACK"))
        struct.pack_into("<I", timeline.items[0], 0, 2)
        second_definition, second_volume, _ = make_track_definition("VISIBLE TRACK")
        session.root_items.append(second_definition)

        session.add_volume_node("VISIBLE TRACK", 0, 0, 1, 0, 6.0)

        self.assertEqual(nodes(first_volume), [(0, 0), (48_048, 60)])
        self.assertEqual(nodes(second_volume), [(0, 0)])

    def test_nested_260a_cannot_shadow_the_first_direct_volume_playlist(self):
        session, volume = make_session()
        b260d = session.root_items[1].get_all_blocks(0x260D)[0]
        decoy = make_block(1, 0x260A, [initial_volume_payload()])
        b260d.items.insert(0, make_block(2, 0x260C, [decoy]))

        session.add_volume_node("VISIBLE TRACK", 0, 0, 1, 0, 6.0)

        self.assertEqual(nodes(volume), [(0, 0), (48_048, 60)])
        self.assertEqual(nodes(decoy), [(0, 0)])

    def test_ambiguous_260d_is_rejected_without_mutation(self):
        session, volume = make_session()
        original = bytes(volume.items[0])
        duplicate_volume = make_block(1, 0x260A, [initial_volume_payload()])
        session.root_items[1].items.append(make_block(3, 0x260D, [duplicate_volume]))

        with self.assertRaisesRegex(ValueError, "unambiguous 0x260d"):
            session.add_volume_node("VISIBLE TRACK", 0, 0, 1, 0, 6.0)

        self.assertEqual(bytes(volume.items[0]), original)

    def test_invalid_fixed_payload_fields_are_rejected_without_mutation(self):
        for label, mutate, message in (
            ("identifier", lambda payload: payload.__setitem__(0, 0xFF), "identifier"),
            (
                "declared size",
                lambda payload: struct.pack_into("<I", payload, 4, 999),
                "payload size",
            ),
            ("terminator", lambda payload: payload.__setitem__(-1, 0xFF), "terminator"),
        ):
            with self.subTest(label=label):
                session, volume = make_session()
                mutate(volume.items[0])
                original = bytes(volume.items[0])

                with self.assertRaisesRegex(ValueError, message):
                    session.add_volume_node("VISIBLE TRACK", 0, 0, 1, 0, 6.0)

                self.assertEqual(bytes(volume.items[0]), original)

    def test_boolean_value_is_rejected(self):
        session, volume = make_session()
        original = bytes(volume.items[0])

        with self.assertRaises(TypeError):
            session.add_volume_node("VISIBLE TRACK", 0, 0, 1, 0, True)

        self.assertEqual(bytes(volume.items[0]), original)

    def test_unrepresentable_numeric_values_are_rejected_without_mutation(self):
        session, volume = make_session()
        original = bytes(volume.items[0])

        with self.assertRaisesRegex(ValueError, "signed Int16"):
            session.add_volume_node("VISIBLE TRACK", 0, 0, 1, 0, 1e308)
        self.assertEqual(bytes(volume.items[0]), original)

        with self.assertRaises(TypeError):
            session.add_volume_node("VISIBLE TRACK", 0, 0, 1, 0, 10**1000)
        self.assertEqual(bytes(volume.items[0]), original)


if __name__ == "__main__":
    unittest.main()
