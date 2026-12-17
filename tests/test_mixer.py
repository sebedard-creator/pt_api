"""Portable mixer structures; positions and numeric codes use explicit oracles."""
from pathlib import Path
import struct
import tempfile
import unittest

from pt_api import ProToolsSession
from tests.test_loading import generic_block as block, minimal_ptx


def string(value):
    b = value.encode("utf-8")
    return struct.pack("<I", len(b)) + b


def u32(i):
    return struct.pack("<I", i)


def table(typ, elements):
    return block(1, typ, u32(len(elements)) + b"".join(elements))


def curve(nodes, wide=False, ticks=False):
    size = 4 if wide else 2
    value_type = "<i" if wide else "<h"
    data = struct.pack("<HIHHQ", ticks, len(nodes), size, len(nodes) - 1, 10**12 if ticks else 0)
    data += struct.pack(value_type, nodes[0][1])
    data += b"".join(u32(t) + struct.pack(value_type, v) for t, v in nodes[1:]) + bytes(2)
    frame = b"\x01\x46\x01\x00" + u32(len(data) - 2) + data
    return block(1, 0x260b if wide else 0x260a, frame)


def parameter(name, index, nodes, steps=0, ticks=False, bypass=False, enabled=True):
    label = (string(name) + u32(index) + bytes([bypass, int(steps == 0), enabled])
             + u32(steps) + bytes(1) + string("key" + str(index)))
    return block(2, 0x260f, bytes([1]) + curve(nodes, True, ticks) + label)


def controls(gain, mode, code=b"abcd1234MONO"):
    raw = (b"\xff"*4 + code + b"elckComplete Controls State".ljust(36, b"\0")
           + b"\x01"*4 + b"d_Gain\0\0" + struct.pack(">d", gain)
           + b"l_Order\0" + struct.pack(">i", mode) + bytes(4))
    return u32(1) + u32(len(raw)) + struct.pack(">I", len(raw)) + raw


def mixer_ptx(*, multi=False, param_rows=None, groups=None, no_plugins=False,
              other_id=b"12345678", duplicate_name=False, legacy=False,
              main_volume=False, state_pair=None, split=False, no_state=False,
              catalog_type=3, channel_count=2):
    # No project's titles, identifiers or plug-in state are embedded here.
    plugin_code = b"abcd1234MONO"
    catalog = bytes([catalog_type]) + string("Filter")
    catalog += b"dcba4321RETS" + bytes(7) + string("test.filter") + bytes(12)
    catalog = table(0x1018, [block(9, 0x1017, catalog)])
    if param_rows is None:
        param_rows = [
            parameter("Gain", 22, [(0, 578_169_170), (96_000, 858_993_459),
                                    (192_000, 578_169_170)]),
            parameter("Switch", 2, [(0, 1), (24_000_000, 0)], 2, True),
        ]
    state = bytes(4) + plugin_code + block(64, 0x260d, b"opaque")
    state = u32(1) + u32(len(state)) + struct.pack(">I", len(state)) + state
    if split:
        state = u32(10) + state[4:-4]*10 + bytes(4)
    if no_state:
        state = bytes(8)
    descriptor = block(10, 0x2613, bytes(2) + block(2, 0x1038, state) + b"\1\0\xff\xff"
                       + block(9, 0x260e, bytes(59)) + bytes(326))
    selected = block(1, 0x2615, block(1, 0x2626) + bytes(2) + descriptor)
    insert = block(1, 0x2616, selected + bytes(1) + table(0x2614, param_rows))
    if split:
        groups_of_channels = b"\x08" + (b"\1" + table(0x2614, []))*8
        groups_of_channels += b"\x02" + (b"\0" + table(0x2614, []))*2
        insert = block(3, 0x2618, selected + groups_of_channels + b"\0")
    elif multi:
        insert = block(1, 0x2617, insert + bytes([channel_count]))
    empty = block(1, 0x2625, block(1, 0x2626))
    chain = [empty] * 11
    if not no_plugins:
        chain[10 if no_state else 4] = insert
    if groups is None:
        groups = {0: send("Verb"), 9: send("Cue", -35, pre=True, automated=True)}
    tracks = []
    names = []
    for i, (key, title) in enumerate([(b"AB"+bytes.fromhex("5aba00000000"), "Now"),
                                       (other_id, "Now" if duplicate_name else "Other")]):
        tail = bytes(4) + u32(42) + key
        names.append(block(1, 0x210b, bytes(4) + string(title) + tail + bytes(16)))
        identity = block(9, 0x2619, string("STALE") + bytes(80) + block(1, 0x4301)
                         + tail + bytes(2))
        owner = block(3, 0x102d, identity + bytes(7)) + bytes(4)
        if state_pair is None:
            slots = b"".join(chain) if not i else empty * 11
        else:
            instance = block(10, 0x2613, bytes(2) + block(2, 0x1038, state_pair[i]))
            selector = block(1, 0x2615, block(1, 0x2626) + bytes(2) + instance)
            active = block(1, 0x2616, selector + bytes(1) + table(0x2614, param_rows))
            if multi and i:
                active = block(1, 0x2617, active + b"\x02")
            slots = empty * (4 + i) + active + empty * (6 - i)
        owner += block(1, 0x2627, b"\x0b\0" + slots)
        owner += send("Output", 0, main=main_volume)
        if not legacy:
            owner += u32(10)
            for slot in range(10):
                if slot:
                    owner += struct.pack("<H", slot)
                owner += groups.get(slot, empty_send()) if not i else empty_send()
        tracks.append(block(6, 0x261c, block(15, 0x261b, owner)))
    # Metadata order differs deliberately; the stable ID is the only join.
    metadata = block(5, 0x2107, bytes(8) + b"\1" + u32(2) + b"".join(reversed(names)))
    return minimal_ptx(middle=metadata + catalog + table(0x2624, tracks))


def pan_empty():
    return block(2, 0x260c, bytes(14))


def empty_send():
    return block(6, 0x260d, block(14, 0x1029, bytes(279)) + bytes(5) + pan_empty()*2
                 + bytes(9) + block(2, 0x485a, bytes(5)))


def send(name, level=-120, pre=False, automated=False, mismatch=False, ticks=False, main=False):
    snap = bytearray(279)
    snap[0] = int(not pre)
    struct.pack_into("<i", snap, 1, level)
    struct.pack_into("<i", snap, 87, level + int(mismatch))
    route = block(9, 0x260e, bytes(36) + string(name) + bytes(19))
    volume = [(0, level)]
    if automated:
        volume.append((3_840_000, 0))
    extra = b"\x01" + curve([(0, -1440)]) if main else b"\x00"
    return block(6, 0x260d, block(14, 0x1029, snap) + b"\1\0" + route
                 + b"\1" + curve(volume, ticks=ticks) + b"\1" + curve([(0, 0)], ticks=ticks)
                 + extra + pan_empty()*2 + bytes(9) + block(2, 0x485a, bytes(5)))


class MixerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "mix.ptx"
        self.output = self.path.with_name("out.ptx")

    def load(self, **options):
        self.path.write_bytes(mixer_ptx(**options))
        return ProToolsSession(self.path)

    def assertUnchanged(self, session):
        session.save(self.output)
        self.assertEqual(self.output.read_bytes(), self.path.read_bytes())

    def test_insert_uses_current_name_keeps_slot_gaps_and_opaque_state(self):
        s = self.load()
        row, = s.get_track_inserts()
        self.assertEqual((row["track"], row["track_index"], row["slot"]), ("Now", 0, 4))
        self.assertEqual((row["plugin_name"], row["plugin_id"]), ("Filter", "test.filter"))
        self.assertEqual(bytes.fromhex(row["catalog_code"]), b"abcd1234STER")
        self.assertEqual(bytes.fromhex(row["state_code"]), b"abcd1234MONO")
        self.assertFalse(row["multi_mono"])
        self.assertEqual(s.get_track_inserts("Other"), [])
        with self.assertRaisesRegex(ValueError, "track name"):
            s.get_track_inserts("STALE")
        self.assertUnchanged(s)

    def test_channel_wrappers_split_states_and_empty_processor_state(self):
        for count in (2, 6, 8, 10):
            s = self.load(multi=True, channel_count=count, catalog_type=8)
            row, = s.get_track_inserts()
            self.assertEqual((row["multi_mono_channels"], row["state_count"]), (count, 1))
            self.assertUnchanged(s)
        s = self.load(multi=True, channel_count=4)
        with self.assertRaises(ValueError):
            s.get_track_inserts()
        s = self.load(split=True)
        row, = s.get_track_inserts()
        self.assertEqual((row["multi_mono_channels"], row["state_count"]), (10, 10))
        self.assertEqual(s.get_plugin_automation(), [])
        self.assertUnchanged(s)
        split = s._root_blocks(0x2624)[0].get_all_blocks(0x2618)[0]
        split.items[17][0] = 8
        with self.assertRaises(ValueError):
            s.get_track_inserts()
        s = self.load(no_state=True, param_rows=[])
        row, = s.get_track_inserts()
        self.assertEqual((row["slot"], row["state_count"], row["state_code"]), (10, 0, None))
        self.assertEqual(s.get_plugin_automation(), [])
        with self.assertRaises(NotImplementedError):
            s.get_plugin_state("Now", 10)
        self.assertUnchanged(s)

    def test_protected_parameters_and_unresolved_automation_codes_are_preserved(self):
        for flags in (dict(bypass=True), dict(enabled=False)):
            s = self.load(param_rows=[parameter("X", 7, [(0, 0), (1, 0)], **flags)])
            with self.assertRaises(NotImplementedError):
                s.set_plugin_automation_value("Now", 4, 7, 1, .8)
            self.assertUnchanged(s)
        raw, = struct.unpack("<i", bytes.fromhex("655cdfd2"))
        s = self.load(param_rows=[parameter("X", 7, [(0, raw), (1, 0)])])
        first = s.get_plugin_automation()[0]["nodes"][0]
        self.assertEqual(first, dict(position=0, raw=raw, value=None))
        for position, value in ((0, 0.5), (1, .5 + raw / 2**31)):
            with self.assertRaises(NotImplementedError):
                s.set_plugin_automation_value("Now", 4, 7, position, value)
        self.assertUnchanged(s)

    def test_copy_named_controls_matches_independent_target_and_keeps_automation(self):
        src, dst = controls(-3.5, 2), controls(5.5, 1)
        s = self.load(state_pair=(src, dst))
        old = s.get_plugin_automation()
        returned = s.get_plugin_state("Now", 4)
        self.assertEqual(returned, {"d_Gain": -3.5, "l_Order": 2})
        returned["d_Gain"] = 200
        self.assertEqual(s.copy_plugin_state("Now", 4, "Other", 5), 2)
        self.assertEqual(s.get_plugin_state("Other", 5), {"d_Gain": -3.5, "l_Order": 2})
        s.save(self.output)
        self.assertEqual(self.output.read_bytes(), mixer_ptx(state_pair=(src, src)))
        restored = ProToolsSession(self.output)
        self.assertEqual(restored.get_plugin_automation(), old)
        self.assertEqual(restored.copy_plugin_state("Other", 5, "Other", 5), 2)
        self.assertEqual(restored.get_plugin_state("Now", 4), restored.get_plugin_state("Other", 5))

    def test_controls_refuse_unverified_chunks_and_mismatches_before_changes(self):
        original = controls(0, 0)
        for bad in (controls(1, 0, b"abcd1234STER"), controls(float("nan"), 0),
                    original.replace(b"l_Order", b"l_Other"), original[:-1] + b"x",
                    original.replace(b"d_Gain\0\0", b"d_Gain\0x"),
                    original.replace(b"l_Order", b"d_Gain\0"),
                    original[:8] + struct.pack(">I", len(original) - 16) + original[12:]):
            with self.subTest(bad=bad[-32:]):
                s = self.load(state_pair=(original, bad))
                with self.assertRaises((NotImplementedError, ValueError)):
                    s.copy_plugin_state("Now", 4, "Other", 5)
                self.assertUnchanged(s)
        s = self.load(state_pair=(original, original), multi=True)
        with self.assertRaises(NotImplementedError):
            s.copy_plugin_state("Now", 4, "Other", 5)
        self.assertUnchanged(s)
        s = self.load()
        with self.assertRaises(NotImplementedError):
            s.get_plugin_state("Now", 4)
        for name, slot in (("Now", 3), (None, 4), ("Other", True), ("Other", 11)):
            with self.assertRaises((TypeError, ValueError)):
                s.get_plugin_state(name, slot)
        self.assertUnchanged(s)

    def test_curves_keep_native_times_and_parameter_ids_not_ordinals(self):
        s = self.load()
        gain, switch = s.get_plugin_automation("Now", 4)
        self.assertEqual(gain["parameter_index"], 22)
        self.assertEqual(gain["timebase"], "samples")
        self.assertEqual([n["position"] for n in gain["nodes"]], [0, 96_000, 192_000])
        self.assertAlmostEqual(gain["nodes"][0]["value"], 0.769231)
        self.assertAlmostEqual(gain["nodes"][1]["value"], 0.9)
        self.assertEqual(switch["timebase"], "ticks")
        self.assertEqual(switch["nodes"][-1], {"position": 24_000_000, "value": 0, "raw": 0})
        self.assertUnchanged(s)

    def test_plugin_edit_is_fixed_size_roundtrip_and_only_its_value_changes(self):
        s = self.load()
        old = s.get_plugin_automation()
        original = self.path.read_bytes()
        args = ("Now", 4, 22, 96_000)
        self.assertEqual(s.set_plugin_automation_value(*args, 0.75), 0x20000000)
        self.assertEqual(s.set_plugin_automation_value("Now", 4, 2, 24_000_000, 1), 1)
        s.save(self.output)
        expected = original.replace(struct.pack("<Ii", 96_000, 858993459),
                                    struct.pack("<Ii", 96_000, 0x20000000))
        expected = expected.replace(struct.pack("<Ii", 24_000_000, 0),
                                    struct.pack("<Ii", 24_000_000, 1))
        self.assertEqual(self.output.read_bytes(), expected)
        s = ProToolsSession(self.output)
        gain, switch = s.get_plugin_automation()
        self.assertEqual(gain["nodes"][1]["value"], 0.75)
        self.assertEqual(switch["nodes"][1]["value"], 1)
        s.set_plugin_automation_value(*args, old[0]["nodes"][1]["value"])
        s.set_plugin_automation_value("Now", 4, 2, 24_000_000, 0)
        self.assertUnchanged(s)

    def test_curve_guardrails_do_not_mutate(self):
        s = self.load()
        for args in ((4, 0, 0, 0.5), (4, 2, 0, 2), (4, 2, 0, 0.1),
                     (4, 22, 1, .2), (4, 22, 0, 1.1), (4, 22, 0, float("nan")),
                     (True, 2, 0, 0), (4, 22, True, 0), (4, 2, 0, False), (4, 22, 0, True)):
            with self.subTest(args=args), self.assertRaises((TypeError, ValueError)):
                s.set_plugin_automation_value("Now", *args)
        self.assertUnchanged(s)
        for opts in (dict(multi=True), dict(param_rows=[parameter("Gain", 22, [(0, 0)])])):
            s = self.load(**opts)
            self.assertTrue(s.get_plugin_automation())
            with self.assertRaises(NotImplementedError):
                s.set_plugin_automation_value("Now", 4, 22, 0, 0.1)
            self.assertUnchanged(s)

    def test_invalid_descriptor_order_and_timestamps_are_rejected(self):
        for params in ([parameter("x", 1, [(0, 0)])] * 2,
                       [parameter("x", 1, [(0, 0), (1, 0), (1, 0)])],
                       [parameter("x", 1, [(0, 3)], steps=2)],
                       [parameter("x", 1, [(0, 1 << 30)])]):
            s = self.load(param_rows=params)
            with self.assertRaises(ValueError):
                s.get_plugin_automation()
            self.assertUnchanged(s)
        s = self.load()
        s._root_blocks(0x2624)[0].get_all_blocks(0x1038)[0].items[0][16] ^= 1
        with self.assertRaisesRegex(ValueError, "identity"):
            s.get_track_inserts()

    def test_automated_level_rejected_before_pre_post_change(self):
        s = self.load()
        with self.assertRaisesRegex(NotImplementedError, "automated"):
            s.set_track_send("Now", 9, level_db=-7.5, pre_fader=False)
        self.assertUnchanged(s)
        s.set_track_send("Now", 9, pre_fader=False)
        s.save(self.output)
        expected = mixer_ptx(groups={0: send("Verb"), 9: send("Cue", -35, automated=True)})
        self.assertEqual(self.output.read_bytes(), expected)

    def test_send_level_matches_independently_built_target_and_never_changes_output(self):
        for ticks in (True, False):
            s = self.load(groups={0: send("Verb", ticks=ticks), 9: send("Cue")})
            rows = s.get_track_sends()
            self.assertEqual([r["slot"] for r in rows], [0, 9])
            self.assertEqual(rows[0]["timebase"], "ticks" if ticks else "samples")
            self.assertEqual(s.get_track_sends("Other"), [])
            s.set_track_send("Now", 0, level_db=-5)
            s.save(self.output)
            expected = mixer_ptx(groups={0: send("Verb", -50, ticks=ticks), 9: send("Cue")})
            self.assertEqual(self.output.read_bytes(), expected)
            s = ProToolsSession(self.output)
            self.assertEqual(s.get_track_sends("Now")[0]["level_db"], -5)
            s.set_track_send("Now", 0, level_db=-12)
            self.assertUnchanged(s)

    def test_volume_node_selects_only_the_main_lane_among_eleven_states(self):
        session = self.load(main_volume=True)
        sends = session.get_track_sends()
        states = session._root_blocks(0x2624)[0].get_all_blocks(0x260d)
        before = [state.to_bytes()[0] for state in states]
        self.assertEqual(session.add_volume_node("Now", 0, 0, 1, 0, -1), 2)
        self.assertNotEqual(before[0], states[0].to_bytes()[0])
        self.assertEqual(before[1:], [state.to_bytes()[0] for state in states[1:]])
        session.save(self.output)
        result = ProToolsSession(self.output)
        self.assertEqual(sends, result.get_track_sends())
        primary = result._root_blocks(0x2624)[0].get_all_blocks(0x260d)[0]
        self.assertEqual(struct.unpack_from("<h", primary.items[4].items[0], 32)[0], -10)
        self.assertEqual(primary.items[6].to_bytes()[0], curve([(0, 0)]))

        session = self.load()
        with self.assertRaises(ValueError):
            session.add_volume_node("Now", 0, 0, 1, 0, -1)
        self.assertUnchanged(session)

    def test_no_fallback_to_the_main_output_or_wrong_ordinal(self):
        s = self.load(legacy=True)
        self.assertEqual(s.get_track_sends(), [])
        with self.assertRaisesRegex(ValueError, "occupied"):
            s.set_track_send("Now", 0, level_db=-3)
        self.assertUnchanged(s)
        s = self.load()
        for slot, kwargs in ((True, {"level_db": -1}), (0, {"pre_fader": 1}),
                             (1, {"level_db": 0}), (0, {"level_db": float("nan")}),
                             (0, {"level_db": -200}), (0, {})):
            with self.assertRaises((TypeError, ValueError)):
                s.set_track_send("Now", slot, **kwargs)
        self.assertUnchanged(s)
        s._root_blocks(0x2624)[0].get_all_blocks(0x261b)[0].items[6][0] = 9
        with self.assertRaisesRegex(ValueError, "ordinal"):
            s.get_track_sends()
        s = self.load(groups={1: send("Cue", mismatch=True)})
        with self.assertRaisesRegex(ValueError, "mirrors"):
            s.set_track_send("Now", 1, level_db=-6)
        self.assertUnchanged(s)

    def test_ambiguous_name_or_unmatched_key_never_selects_a_mixer(self):
        for opts in (dict(duplicate_name=True), dict(other_id=bytes(8))):
            s = self.load(**opts)
            for read in (s.get_track_inserts, s.get_track_sends):
                with self.assertRaises(ValueError):
                    read("Now")
            self.assertUnchanged(s)
