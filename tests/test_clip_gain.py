import math
import struct
import unittest

from pt_api import PTBlock, ProToolsSession


def make_clip(name, clip_id):
    name_bytes = name.encode("utf-8")
    payload = bytearray(struct.pack("<I", len(name_bytes)) + name_bytes)
    payload.extend(b"\x00\x00\x30\x44\x08")
    payload.extend((48_000).to_bytes(3, "little"))
    # 0x44,0x08: two UInt32 reference fields, eight variable bytes,
    # then the fixed 39-byte suffix (including the index and terminator).
    payload.extend(bytes(8) + b"\xff" * 8)
    payload.extend(bytes.fromhex("feff00000000ffff04000400") + bytes(21))
    payload.extend(struct.pack("<i", -1))
    payload.extend(b"\x00\x00")

    b2628 = PTBlock(4, 0x2628, 1)
    b2628.items = [payload]
    definition_payload = bytearray(48)
    struct.pack_into("<I", definition_payload, 0, clip_id)
    definition = PTBlock(11, 0x2629, 1)
    definition.items = [b2628, definition_payload]
    return definition, b2628


def make_session(include_dictionary=True):
    session = ProToolsSession.__new__(ProToolsSession)
    session.is_bigendian = False
    clip_a, payload_a = make_clip("A", 0)
    clip_b, payload_b = make_clip("B", 1)

    clip_list = PTBlock(1, 0x262A, 1)
    clip_list.items = [bytearray(struct.pack("<I", 2)), clip_a, clip_b]
    session.root_items = [clip_list]

    dictionary = None
    if include_dictionary:
        dictionary = PTBlock(1, 0x2637, 1)
        dictionary.items = [bytearray(struct.pack("<I", 0))]
        session.root_items.append(dictionary)

    return session, dictionary, payload_a, payload_b


def gain_index(b2628):
    payload = b2628.items[0]
    return struct.unpack_from("<i", payload, len(payload) - 6)[0]


def gain_values(dictionary):
    payload = dictionary.items[0]
    count = struct.unpack_from("<I", payload, 0)[0]
    return [
        struct.unpack_from("<f", payload, 4 + (index * 30) + 26)[0]
        for index in range(count)
    ]


class ClipGainTests(unittest.TestCase):
    def test_legacy_empty_gain_is_read_only_and_never_guesses_an_index(self):
        def legacy():
            s, d, a, b = make_session()
            for definition in s.root_items[0].items[1:]:
                definition.block_type = 6
                region = definition.items[0]
                region.block_type = 2
                del region.items[0][-2:]
            return s, d, a, b

        s, d, a, b = legacy()
        before = [root.to_bytes()[0] for root in s.root_items]
        self.assertEqual(s.get_clip_gain_automation("A"), [{"source_sample": 0, "db": 0.0}])
        with self.assertRaises(NotImplementedError):
            s.set_clip_gain("A", 1)
        with self.assertRaises(NotImplementedError):
            s.set_clip_gain_automation("A", [(0, 1), (48, -1)])
        self.assertEqual([root.to_bytes()[0] for root in s.root_items], before)
        for pos in (-1, -5, -6, -17, -37):
            s, _, _, b = legacy()
            b.items[0][pos] ^= 1
            with self.subTest(pos=pos), self.assertRaises(ValueError):
                s.get_clip_gain_automation("A")
        s, _, _, _ = legacy()
        with self.assertRaises(NotImplementedError):
            s._validated_clip_gain_links(1, reading=True)

    def test_no_gain_access_by_guessing_an_index_at_the_end_of_an_unknown_layout(self):
        for variant in ("uuid_tail", "trimmed", "clobbered", "short_neighbor",
                        "opaque_tail", "extra_raw", "wrong_type", "wrong_dictionary"):
            for op in ("get", "static", "curve"):
                with self.subTest(variant=variant, op=op):
                    s, d, a, b = make_session()
                    if variant == "uuid_tail":
                        # A plausible -1 at -6 must not make this UUID editable.
                        a.items[0].extend(bytes(10) + b"\xff" * 4 + bytes(2))
                    elif variant == "trimmed": del a.items[0][-7]
                    elif variant == "clobbered": a.items[0][-1] = 1
                    elif variant == "short_neighbor": del b.items[0][-20:-6]
                    elif variant == "opaque_tail": a.items[0][9] = 0x10
                    elif variant == "extra_raw": b.items.append(bytearray(1))
                    elif variant == "wrong_type": a.block_type = 5
                    elif variant == "wrong_dictionary": d.block_type = 2
                    before = [root.to_bytes()[0] for root in s.root_items]
                    with self.assertRaises((ValueError, NotImplementedError)):
                        if op == "get": s.get_clip_gain_automation("A")
                        elif op == "static": s.set_clip_gain("A", 6)
                        else: s.set_clip_gain_automation("A", [(0, 6)])
                    self.assertEqual([root.to_bytes()[0] for root in s.root_items], before)

    def test_writers_reject_immutable_target_before_changing_dictionary(self):
        for operation in ("static", "curve"):
            s, d, a, _ = make_session()
            a.items = tuple(a.items)
            with self.assertRaises(ValueError):
                if operation == "static": s.set_clip_gain("A", -1)
                else: s.set_clip_gain_automation("A", [(0, -1)])
            self.assertEqual(gain_values(d), [])
            self.assertEqual(gain_index(a), -1)

    def test_big_endian_edit_never_writes_little_endian_gain_records(self):
        s, d, a, _ = make_session()
        s.is_bigendian = True
        with self.assertRaises(NotImplementedError): s.set_clip_gain("A", 3)
        self.assertEqual(gain_values(d), [])
        self.assertEqual(gain_index(a), -1)

    def test_static_nonzero_metadata_is_read_only_and_does_not_hide_other_gains(self):
        s, d, a, _ = make_session()
        d.items[0] = bytearray.fromhex(
            "01000000 014601001600000000000100000004000000149e040000000000d889ddc0"
        )
        struct.pack_into("<i", a.items[0], -6, 0)
        before = [root.to_bytes()[0] for root in s.root_items]
        self.assertEqual(s.get_clip_gain_automation("A"),
                         [{"source_sample": 0, "db": -6.923076629638672}])
        self.assertEqual(s.get_clip_gain_automation("B"), [{"source_sample": 0, "db": 0}])
        for name in ("A", "B"):
            with self.assertRaises(ValueError): s.set_clip_gain(name, 6)
            with self.assertRaises(ValueError): s.set_clip_gain_automation(name, [(0, 3)])
        self.assertEqual([root.to_bytes()[0] for root in s.root_items], before)
        for offset in (8, 10, 14, 16, 22):
            d.items[0][4 + offset] ^= 1
            with self.assertRaises(ValueError): s.get_clip_gain_automation("A")
            d.items[0][4 + offset] ^= 1

    def test_duplicate_names_can_be_selected_explicitly_without_bypassing_name_checks(self):
        s, d, a, b = make_session()
        b.items[0][4] = ord("A")
        for action in (s.get_clip_gain_automation, lambda name, **kw: s.set_clip_gain(name, 6, **kw),
                       lambda name, **kw: s.set_clip_gain_automation(name, [(0, 2)], **kw)):
            with self.assertRaisesRegex(ValueError, "ambiguous"):
                action("A")
            for name, index in (("A", -1), ("A", 2), ("B", 1), ("", 1), ("A", True), ("A", "1")):
                with self.assertRaises((TypeError, ValueError)):
                    action(name, clip_id=index)
        self.assertEqual(gain_values(d), [])
        self.assertEqual(s.set_clip_gain("A", 3, clip_id=1), 0)
        self.assertEqual(gain_index(a), -1)
        self.assertEqual(gain_index(b), 0)
        self.assertEqual(s.set_clip_gain_automation("A", [(0, 0), (99, -5)], clip_id=0), 1)
        self.assertEqual(s.get_clip_gain_automation("A", clip_id=1), [{"source_sample": 0, "db": 3}])
        self.assertEqual(s.get_clip_gain_automation("A", clip_id=0)[1], {"source_sample": 99, "db": -5})

    def test_opaque_static_origin_is_preserved_on_linked_edits_and_unrelated_edits(self):
        s, d, a, b = make_session()
        for region in (a, b):
            region.items[0][6] = 0x30
            region.items[0][10:10] = (96_000).to_bytes(3, "little")
        s.set_clip_gain("A", 3)
        struct.pack_into("<I", d.items[0], 4 + 18, 48_000)
        before = bytes(d.items[0][4:])
        self.assertEqual(s.set_clip_gain("B", 4), 1)
        self.assertEqual(d.items[0][4:34], before)
        self.assertEqual(s.set_clip_gain("A", 5), 0)
        self.assertEqual(d.items[0][4:30], before[:26])
        self.assertEqual(s.get_clip_gain_automation("A"), [{"source_sample": 0, "db": 5}])
        self.assertEqual(s.get_clip_gain_automation("B"), [{"source_sample": 0, "db": 4}])
        original = bytes(d.items[0])
        with self.assertRaises(NotImplementedError):
            s.set_clip_gain_automation("A", [(0, 0), (96_000, 3)])
        self.assertEqual(d.items[0], original)
        struct.pack_into("<i", b.items[0], -6, 0)
        self.assertEqual(s.set_clip_gain("A", 6), 2)
        self.assertEqual(d.items[0][-30:-4], before[:26])
        self.assertEqual(s.get_clip_gain_automation("B"), [{"source_sample": 0, "db": 5}])

    def test_compact_type_five_gain_link_precedes_matching_identity(self):
        from tests.test_loading import minimal_ptx
        from pathlib import Path
        import tempfile

        s, _, a, _ = make_session()
        definition = s.root_items[0].items[1]
        a.block_type = 5
        suffix = bytes.fromhex("feff00000000ffff04000400") + bytes(21)
        identity = bytes(range(1, 11)) + bytes.fromhex("ffffffff0000")
        a.items[0] = bytearray(struct.pack("<I", 1) + b"A" + b"\0\0\x30\0\0"
                               + (288000).to_bytes(3, "little") + suffix
                               + bytes.fromhex("ffffffff0000") + identity)
        definition.items[1][22:39] = b"\xff" + identity
        definition.items.extend([PTBlock(1, 0x4403, 2), bytearray(104)])
        self.assertEqual(s.get_clip_gain_automation("A"), [{"source_sample": 0, "db": 0}])
        for offset in (-1, -17, -23, -54):
            a.items[0][offset] ^= 1
            before = [root.to_bytes()[0] for root in s.root_items]
            with self.assertRaises(ValueError):
                s.set_clip_gain("A", -5)
            with self.assertRaises(ValueError):
                s.get_clip_gain_automation("A")
            self.assertEqual(before, [root.to_bytes()[0] for root in s.root_items])
            a.items[0][offset] ^= 1
        with self.assertRaises(ValueError):
            s._clip_gain_link(definition, 0)  # No implicit extension to a split or trim.
        samples = [(0, -3.5), (48_000, 1.5), (144_000, -6), (240_000, 0)]
        self.assertEqual(s.set_clip_gain_automation("A", samples), 0)
        self.assertEqual(a.items[0][-16:], identity)
        self.assertEqual(a.items[0][-22:-16], bytes(6))
        self.assertEqual(s.set_clip_gain("B", -1), 1)
        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder) / "source.ptx"
            out = Path(folder) / "output.ptx"
            src.write_bytes(minimal_ptx(middle=b"".join(b.to_bytes()[0] for b in s.root_items)))
            session = ProToolsSession(src)
            self.assertEqual([(r["source_sample"], r["db"])
                              for r in session.get_clip_gain_automation("A")], samples)
            session.set_clip_gain_automation("A", [(0, 2)])
            session.save(out)
            session = ProToolsSession(out)
            self.assertEqual(session.get_clip_gain_automation("B")[0]["db"], -1)
            self.assertEqual(session.set_clip_gain_automation("A", samples), 0)
            session.save(out)
            self.assertEqual(out.read_bytes(), src.read_bytes())

    def test_first_gain_creates_one_point_and_links_clip(self):
        session, dictionary, clip_a, _ = make_session()

        index = session.set_clip_gain("A", 6.0)

        self.assertEqual(index, 0)
        self.assertEqual(gain_index(clip_a), 0)
        self.assertEqual(gain_values(dictionary), [6.0])

    def test_second_gain_updates_existing_point_without_orphan(self):
        session, dictionary, clip_a, _ = make_session()
        session.set_clip_gain("A", 6.0)
        original_metadata = bytes(dictionary.items[0][4:30])

        index = session.set_clip_gain("A", -10.0)

        self.assertEqual(index, 0)
        self.assertEqual(gain_index(clip_a), 0)
        self.assertEqual(struct.unpack_from("<I", dictionary.items[0], 0)[0], 1)
        self.assertEqual(bytes(dictionary.items[0][4:30]), original_metadata)
        self.assertEqual(gain_values(dictionary), [-10.0])

    def test_two_clips_keep_independent_points_when_one_is_updated(self):
        session, dictionary, clip_a, clip_b = make_session()
        session.set_clip_gain("A", 6.0)
        session.set_clip_gain("B", -3.0)
        session.set_clip_gain("A", -10.0)

        self.assertEqual(gain_index(clip_a), 0)
        self.assertEqual(gain_index(clip_b), 1)
        self.assertEqual(gain_values(dictionary), [-10.0, -3.0])

    def test_shared_point_is_cloned_before_one_clip_is_updated(self):
        session, dictionary, clip_a, clip_b = make_session()
        session.set_clip_gain("A", 6.0)
        struct.pack_into("<i", clip_b.items[0], len(clip_b.items[0]) - 6, 0)

        index = session.set_clip_gain("A", -10.0)

        self.assertEqual(index, 1)
        self.assertEqual(gain_index(clip_a), 1)
        self.assertEqual(gain_index(clip_b), 0)
        self.assertEqual(gain_values(dictionary), [6.0, -10.0])

    def test_missing_dictionary_and_non_finite_value_are_rejected(self):
        session, _, _, _ = make_session(include_dictionary=False)
        with self.assertRaisesRegex(ValueError, "No Clip Gain dictionary"):
            session.set_clip_gain("A", 6.0)

        session, dictionary, _, _ = make_session()
        with self.assertRaisesRegex(ValueError, "finite"):
            session.set_clip_gain("A", float("nan"))
        self.assertEqual(gain_values(dictionary), [])

    def test_ambiguous_clip_name_is_rejected_without_mutation(self):
        session, dictionary, clip_a, clip_b = make_session()
        clip_b.items[0][4:5] = b"A"
        before = (bytes(dictionary.items[0]), bytes(clip_a.items[0]), bytes(clip_b.items[0]))

        with self.assertRaisesRegex(ValueError, "ambiguous"):
            session.set_clip_gain("A", 6.0)

        self.assertEqual(
            (bytes(dictionary.items[0]), bytes(clip_a.items[0]), bytes(clip_b.items[0])),
            before,
        )

    def test_multiple_dictionaries_and_invalid_other_index_are_rejected(self):
        session, dictionary, clip_a, clip_b = make_session()
        duplicate = PTBlock(1, 0x2637, 1)
        duplicate.items = [bytearray(struct.pack("<I", 0))]
        session.root_items.append(duplicate)

        with self.assertRaisesRegex(ValueError, "multiple root 0x2637"):
            session.set_clip_gain("A", 6.0)
        self.assertEqual(gain_index(clip_a), -1)
        self.assertEqual(gain_values(dictionary), [])

        session.root_items.remove(duplicate)
        struct.pack_into("<i", clip_b.items[0], len(clip_b.items[0]) - 6, 42)
        before = bytes(dictionary.items[0])
        with self.assertRaisesRegex(ValueError, "invalid Clip Gain index"):
            session.set_clip_gain("A", 6.0)
        self.assertEqual(bytes(dictionary.items[0]), before)
        self.assertEqual(gain_index(clip_a), -1)

    def test_boolean_gain_is_rejected(self):
        session, dictionary, _, _ = make_session()

        with self.assertRaises(TypeError):
            session.set_clip_gain("A", True)
        self.assertEqual(gain_values(dictionary), [])

    def test_numeric_negative_infinity_uses_the_pro_tools_sentinel(self):
        session, dictionary, _, _ = make_session()

        session.set_clip_gain("A", -math.inf)

        self.assertAlmostEqual(gain_values(dictionary)[0], -290.21057, places=4)

    def test_values_outside_float32_are_rejected_without_mutation(self):
        session, dictionary, clip_a, _ = make_session()
        original_clip = bytes(clip_a.items[0])

        with self.assertRaisesRegex(ValueError, "Float32"):
            session.set_clip_gain("A", 1e100)

        self.assertEqual(gain_values(dictionary), [])
        self.assertEqual(bytes(clip_a.items[0]), original_clip)

        with self.assertRaises(TypeError):
            session.set_clip_gain("A", 10**1000)
        self.assertEqual(gain_values(dictionary), [])


if __name__ == "__main__":
    unittest.main()
