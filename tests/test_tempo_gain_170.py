"""Independent native oracles plus bounded structural/editor regressions."""
import copy
from fractions import Fraction
import hashlib
from pathlib import Path
import random
import struct
import tempfile
import unittest

from pt_api import ProToolsSession
from tests.test_get_clips import block
from tests.test_clip_gain import make_session as gain_session, gain_index
from tests.test_loading import minimal_ptx, PREFIX_0002, SESSION_METADATA


TEMPO_RECORD = bytes.fromhex(
    "436f6e737401002e000000544d530100140000000001000000000000000000"
    "10a5d4e800000000010000000000005e4000a60e00000000000000000000"
)
METER = bytes.fromhex(
    "4d65746572020074000000020000000010a5d4e8000000010000000400000004000000"
    "0100030000000000020000000300000000d079d6e8000000090000000300000004000000"
    "010003000000000002000000030000000100000001000000000000000000000009000000"
    "0100000000000000000000000010a5d4e8000000"
)


def make_musical_session(changes=((0, 120.0),), meter=None, sample_rate=48000):
    s = ProToolsSession.__new__(ProToolsSession)
    s.sample_rate = sample_rate
    s.is_bigendian = False
    records = []
    for i, (ticks, bpm) in enumerate(changes):
        r = bytearray(TEMPO_RECORD)
        r[21] = r[39] = 0 if i else 1
        r[30:35] = (1000000000000 + ticks).to_bytes(5, "little")
        struct.pack_into("<d", r, 40, bpm)
        records.append(r)
    raw = (b"Tempo\x02\x00" + struct.pack("<II", 61 * len(records) + 4, len(records))
           + bytes(4) + b"".join(records) + bytes(5) + struct.pack("<d", sample_rate))
    if meter is None:
        meter = bytes.fromhex("4d6574657202000c000000000000000010a5d4e8000000")
    s.root_items = [block(2, 0x2718, [block(3, 0x2028, [bytearray(raw)])]),
                    block(1, 0x2029, [bytearray(meter)]),
                    block(3, 0x2028, [bytearray(raw)]),
                    block(1, 0x2719, [block(1, 0x2029, [bytearray(meter)])])]
    return s


def snapshot(s):
    return [b.to_bytes()[0] for b in s.root_items]


class PortableMusicAndGainTests(unittest.TestCase):
    """Exercise the PTX reader and relocation, not just in-memory fixtures."""

    def test_music_and_gain_grow_then_shrink_without_losing_mirrors_or_pointers(self):
        music = make_musical_session()
        gain, _, _, _ = gain_session()
        blocks = music.root_items + gain.root_items + [block(1, 0x7012, [b"UNCHANGED"])]
        targets = []
        body = bytearray()
        for b in blocks:
            targets.append(31 + len(SESSION_METADATA) + len(body))
            body.extend(b.to_bytes()[0])
        pointers = struct.pack(">H", len(targets)) + b"".join(
            PREFIX_0002 + struct.pack("<I", offset) + bytes(3) for offset in targets)
        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder) / "input.ptx"
            out = src.with_name("roundtrip.ptx")
            original = minimal_ptx(pointers, middle=body)
            src.write_bytes(original)
            s = ProToolsSession(src)
            for n in (276, 1, 90):
                tempos = [(i * 960000, 90.0 + i / 10) for i in range(n)]
                s.set_tempo_map({"position_ticks": ticks, "bpm": bpm} for ticks, bpm in tempos)
                meters = [(1, 4), (9, 3)] if n > 1 else [(1, 4)]
                s.set_meter_map({"bar": bar, "numerator": top, "denominator": 4}
                                for bar, top in meters)
                nodes = [(i * 90, i / 4 - 3) for i in range(n)]
                s.set_clip_gain_automation("A", nodes)
                s.save(out)
                saved = out.read_bytes()
                s.save(out)
                self.assertEqual(out.read_bytes(), saved)
                s = ProToolsSession(out)
                self.assertEqual([(r["position_ticks"], r["bpm"]) for r in s.get_tempo_map()], tempos)
                self.assertEqual([(r["bar"], r["numerator"]) for r in s.get_meter_map()], meters)
                self.assertEqual([(r["source_sample"], r["db"])
                                  for r in s.get_clip_gain_automation("A")], nodes)
                self.assertEqual(s.get_clip_gain_automation("B"), [{"source_sample": 0, "db": 0.0}])
                for parent, child in ((0x2718, 0x2028), (0x2719, 0x2029)):
                    nested, = s._root_blocks(parent)[0].get_all_blocks(child)
                    root, = s._root_blocks(child)
                    self.assertEqual(nested.to_bytes()[0], root.to_bytes()[0])
                table = s._root_blocks(0x0002)[0].items[0]
                self.assertEqual(struct.unpack_from(">H", table)[0], len(blocks))
                for i, b in enumerate(blocks):
                    actual = struct.unpack_from("<I", table, 10 + 15 * i)[0]
                    self.assertEqual(actual, s._root_blocks(b.content_type)[0].original_offset)
                self.assertEqual(s._root_blocks(0x7012)[0].items[0], b"UNCHANGED")
                self.assertEqual(src.read_bytes(), original)


class TempoMap170Tests(unittest.TestCase):
    def test_bpm_unit_is_not_always_a_quarter_note(self):
        for unit, beat in ((240_000, Fraction(1, 4)), (360_000, Fraction(3, 8))):
            s = make_musical_session(((0, 200.0), (unit, 120.0)))
            for b in (s._root_blocks(0x2028)[0], s.root_items[0].items[0]):
                struct.pack_into("<I", b.items[0], 19 + 48, unit)
            self.assertEqual(s.get_tempo_map()[0]["beat_length_ticks"], unit)
            self.assertEqual(s.beats_to_samples(beat), 14_400)
            self.assertEqual(s.beats_to_samples(beat + 1), 38_400)
            self.assertEqual(s.samples_to_beats(38_400), float(beat + 1))
            before = snapshot(s)
            with self.assertRaisesRegex(ValueError, "framing"):
                s.set_tempo_map([{"position_ticks": 0, "bpm": 120}])
            self.assertEqual(snapshot(s), before)

    def test_nonquarter_tempo_changes_only_bpm_and_retains_all_native_pulses(self):
        for unit in (240000, 360000):
            s = make_musical_session(((0, 200), (unit, 120)), sample_rate=44100)
            blocks = [s._root_blocks(0x2028)[0], s.root_items[0].items[0]]
            for b in blocks:
                struct.pack_into("<I", b.items[0], 67, unit)
            before = snapshot(s)
            data = s.get_tempo_map()
            for wrong in (data[:1], data + [dict(position_ticks=2*unit, bpm=120)],
                          [data[0], dict(data[1], position_ticks=unit+1)],
                          [dict(data[0], beat_length_ticks=960000), data[1]],
                          [data[0], dict(data[1], beat_length_ticks=960000.0)]):
                with self.assertRaises((TypeError, ValueError)):
                    s.set_tempo_map(wrong)
                self.assertEqual(snapshot(s), before)
            expected = bytearray(blocks[0].items[0])
            struct.pack_into("<d", expected, 59, 100)
            s.set_tempo_map([dict(data[0], bpm=100), data[1]])
            for b in blocks:
                self.assertEqual(b.items[0], expected)
            self.assertEqual(s.beats_to_samples(Fraction(unit, 960000)), 26460)
            s.set_tempo_map(data)
            self.assertEqual(snapshot(s), before)
        s = make_musical_session()
        with self.assertRaises(ValueError):
            s.set_tempo_map([dict(position_ticks=0, bpm=90, beat_length_ticks=360000)])

    def test_sample_and_tick_anchors_share_one_tempo_pass_without_moving_audio(self):
        from tests.test_timeline_read import definition, event, geometry, make_session, playlist
        from unittest.mock import patch

        base = (1 << 62) + 10**12
        curve = bytearray(22)
        curve[8] = 50
        s = make_session([definition("TICK"), definition("SAMPLE")], [playlist("ONE", [
            event(0, base + 7_680_000, 1), event(0, base + 7_680_000), event(1, 96_000),
        ])], [geometry(curve)])
        s.root_items.extend(make_musical_session(((0, 500),)).root_items)
        before = snapshot(s)
        with patch.object(s, "get_tempo_map", wraps=s.get_tempo_map) as read:
            rows = s.get_timeline_clips()
        self.assertEqual(read.call_count, 1)
        self.assertEqual([r["start_samples"] for r in rows], [46080, 46080, 96000])
        self.assertEqual([r["length_samples"] for r in rows], [50, 1000, 1000])
        for name in ("SAMPLE", "TICK"):
            with self.assertRaisesRegex(NotImplementedError, "tick-based"):
                s.move_clip(name, 0, 0, 10, 0)
        self.assertEqual(snapshot(s), before)
        s.set_tempo_map([{"position_ticks": 0, "bpm": 120},
                         {"position_ticks": 3_840_000, "bpm": 60}])
        rows = s.get_timeline_clips(False)
        self.assertEqual([r["start_samples"] for r in rows], [96000, 288000])

    def test_tick_audio_never_falls_back_to_huge_raw_sample_numbers(self):
        from tests.test_timeline_read import definition, event, make_session, playlist

        for ticks in (0, -1):
            base = (1 << 62) + 10**12
            s = make_session([definition("TICK")], [playlist("ONE", [event(0, base+ticks)])])
            if ticks < 0:
                s.root_items.extend(make_musical_session().root_items)
            with self.assertRaises(ValueError):
                s.get_timeline_clips(False)

    def test_map_float_positions_preserve_half_sample_ties_but_not_round_subticks(self):
        for bpm, ticks in ((120, 20), (120, 15360060), (120, 69120000060),
                           (90, 135), (150, 125), (180, 270)):
            with self.subTest(bpm=bpm, ticks=ticks):
                s = make_musical_session(((0, bpm), (ticks, 60)))
                change = s.get_tempo_map()[1]
                exact = Fraction(ticks, 960000)
                expected = int(exact * 2880000 / bpm + Fraction(1, 2))
                self.assertEqual(s.beats_to_samples(change["beats"]), expected)
                self.assertEqual(s.beats_to_samples(exact), expected)
                self.assertEqual(s.beats_to_samples((ticks - 0.125) / 960000), expected - 1)
                self.assertEqual(s.beats_to_samples(exact - Fraction(1, 10**16)), expected - 1)
        s = make_musical_session()
        self.assertEqual(s.bar_beat_to_samples(1, 960100 / 960000), 3)
        self.assertEqual(s.bar_beat_to_samples(1, (960100 - 0.125) / 960000), 2)

    def test_long_ramp_full_clock_range_and_no_early_rounding(self):
        # Exercise tick values across many high-byte transitions, including
        # the final representable UInt40 position.
        limit = 0xffffffffff - 1000000000000
        positions = [i * limit // 275 for i in range(276)]
        changes = [(p, 90 + i * 30 / 275) for i, p in enumerate(positions)]
        s = make_musical_session(changes)
        expected = sum(Fraction(end - start, 960000) * 2880000 / Fraction(bpm)
                       for (start, bpm), end in zip(changes, positions[1:]))
        last = int(expected + Fraction(1, 2))
        self.assertEqual(len(s.get_tempo_map()), 276)
        self.assertEqual(s.beats_to_samples(Fraction(limit, 960000)), last)
        for sample in (0, 1, last - 1, last, last + 1):
            self.assertEqual(s.beats_to_samples(s.samples_to_beats(sample)), sample)
            self.assertEqual(s.bar_beat_to_samples(**s.samples_to_bar_beat(sample)), sample)
        # A half-sample tie reached via three fractional segments.
        s = make_musical_session(((0, 90), (5, 60), (10, 180)))
        self.assertEqual(s.beats_to_samples(Fraction(15, 960000)), 1)
        self.assertEqual(s.beats_to_samples(Fraction(14, 960000)), 0)

    def test_isolated_complete_map_is_readable_but_cannot_be_written(self):
        for missing in (0x2718, 0x2028, 0x2719, 0x2029):
            s = make_musical_session()
            s.root_items.remove(s._root_blocks(missing)[0])
            before = snapshot(s)
            self.assertEqual(s.bar_beat_to_samples(3), 192000)
            with self.assertRaises(ValueError):
                if missing in (0x2718, 0x2028): s.set_tempo_map(s.get_tempo_map())
                else: s.set_meter_map(s.get_meter_map())
            self.assertEqual(snapshot(s), before)

    def test_varied_maps_exact_integration_and_integer_sample_roundtrips(self):
        rng = random.Random(170)
        for _ in range(35):
            positions = [0] + sorted(rng.sample(range(1, 60000000), rng.randrange(1, 25)))
            changes = [(p, rng.choice((59.94, 72.5, 90, 120, 123.456, 150)))
                       for p in positions]
            s = make_musical_session(changes)
            for ticks in rng.sample(range(70000000), 8):
                total = Fraction(0)
                for i, (left, bpm) in enumerate(changes):
                    if left >= ticks: break
                    right = min(ticks, changes[i + 1][0]) if i + 1 < len(changes) else ticks
                    total += Fraction(right - left, 960000) * 2880000 / Fraction(bpm)
                expected = (2 * total.numerator + total.denominator) // (2 * total.denominator)
                self.assertEqual(s.beats_to_samples(Fraction(ticks, 960000)), expected)
                self.assertEqual(s.beats_to_samples(s.samples_to_beats(expected)), expected)

    def test_input_iterator_failure_keeps_both_maps_unmodified(self):
        def broken():
            yield {"position_ticks": 0, "bpm": 90}
            raise RuntimeError("Caller iterator failed")
        s = make_musical_session()
        before = snapshot(s)
        with self.assertRaisesRegex(RuntimeError, "Caller iterator failed"):
            s.set_tempo_map(broken())
        self.assertEqual(snapshot(s), before)

    def test_native_counter_oracles_constant_and_step(self):
        for changes, expected in (
            (((0, 120),), [0, 384000, 768000]),
            (((0, 90),), [0, 512000, 1024000]),
            (((0, 120), (15360000, 60), (30720000, 90)), [0, 384000, 1152000]),
        ):
            s = make_musical_session(changes)
            before = snapshot(s)
            self.assertEqual([s.bar_beat_to_samples(b) for b in (1, 5, 9)], expected)
            self.assertEqual(snapshot(s), before)

    def test_exact_arithmetic_rounds_once_and_handles_other_sample_rates(self):
        s = make_musical_session(((0, 90), (960000, 120)))
        self.assertEqual(s.beats_to_samples(2), 56000)
        self.assertEqual(s.samples_to_beats(56000), 2.0)
        s = make_musical_session(((0, 90), (960000, 120)), sample_rate=44100)
        self.assertEqual(s.beats_to_samples(2), 51450)
        s = make_musical_session(((0, 90), (960000, 120)), sample_rate=96000)
        self.assertEqual(s.beats_to_samples(2), 112000)
        s = make_musical_session(((0, 120),))
        self.assertEqual(s.beats_to_samples(Fraction(1, 48000)), 1)
        for sample in (0, 1, 23999, 24000, 123456789):
            self.assertEqual(s.beats_to_samples(s.samples_to_beats(sample)), sample)

    def test_44100_edits_match_independent_native_blocks_after_save_and_reload(self):
        s = make_musical_session(sample_rate=44100)
        info = SESSION_METADATA.replace(struct.pack("<I", 48000), struct.pack("<I", 44100))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "music.ptx"
            path.write_bytes(minimal_ptx(middle=info + b"".join(snapshot(s)), include_metadata=False))
            s = ProToolsSession(path)
            s.set_tempo_map([dict(position_ticks=0, bpm=120),
                             dict(position_ticks=3840000, bpm=140)])
            s.set_meter_map([dict(bar=1, numerator=4, denominator=4),
                             dict(bar=2, numerator=3, denominator=4)])
            s.save(path)
            reopened = ProToolsSession(path)
        self.assertEqual(reopened.sample_rate, 44100)
        self.assertEqual(reopened.bar_beat_to_samples(2), 88200)
        self.assertEqual(reopened.bar_beat_to_samples(3), 144900)
        self.assertEqual(reopened.samples_to_bar_beat(144900), dict(bar=3, beat=1))
        for parent, code, digest in (
                (0x2718, 0x2028, "f5bf2204f437524408a7d00d621cfbf33d38e8bddd6ec64113b0466b6a480424"),
                (0x2719, 0x2029, "15b76121c99e0f5945c4e6cdfe71123964ae263fa8e9498446a3f16051bbfc37")):
            nested, = reopened._root_blocks(parent)[0].get_all_blocks(code)
            root, = reopened._root_blocks(code)
            for item in (nested, root):
                self.assertEqual(hashlib.sha256(item.to_bytes()[0]).hexdigest(), digest)

    def test_rate_trailer_must_match_session_and_does_not_enable_new_writers(self):
        s = make_musical_session(sample_rate=96000)
        before = snapshot(s)
        self.assertEqual(s.beats_to_samples(1), 48000)
        with self.assertRaises(NotImplementedError):
            s.set_tempo_map([{"position_ticks": 0, "bpm": 90}])
        with self.assertRaises(NotImplementedError):
            s.set_meter_map([dict(bar=1, numerator=3, denominator=4)])
        s.sample_rate = 48000
        with self.assertRaises(ValueError):
            s.get_tempo_map()
        self.assertEqual(snapshot(s), before)

    def test_readers_never_choose_between_conflicting_or_duplicate_copies(self):
        for variant in ("divergent", "duplicate", "empty", "malformed"):
            s = make_musical_session()
            mirror = s._root_blocks(0x2028)[0]
            if variant == "divergent":
                struct.pack_into("<d", mirror.items[0], 59, 90)
            elif variant == "duplicate":
                s.root_items.append(copy.deepcopy(mirror))
            elif variant == "empty":
                mirror.items.clear()
            else:
                mirror.items.append(bytearray(1))
            before = snapshot(s)
            for read in (s.get_tempo_map, lambda: s.beats_to_samples(0),
                         lambda: s.samples_to_beats(48000)):
                with self.assertRaises(ValueError, msg=variant):
                    read()
            self.assertEqual(snapshot(s), before)

    def test_map_edit_round_trip_is_local_and_preserves_transport_payload(self):
        s = make_musical_session()
        s.root_items[0].items.append(bytearray(b"TRANSPORT"))
        sibling = s.root_items[1].to_bytes()[0]
        changes = [{"position_ticks": 0, "bpm": 120},
                   {"position_ticks": 15360000, "bpm": 60},
                   {"position_ticks": 30720000, "bpm": 90}]
        self.assertEqual(s.set_tempo_map(changes), 3)
        self.assertEqual([r["bpm"] for r in s.get_tempo_map()], [120, 60, 90])
        self.assertEqual(s._validated_tempo_payload()[1],
                         s._root_blocks(0x2028)[0].items[0])
        self.assertEqual(s.root_items[0].items[-1], b"TRANSPORT")
        self.assertEqual(s.root_items[1].to_bytes()[0], sibling)
        before = snapshot(s)
        s.set_tempo_map(s.get_tempo_map())
        self.assertEqual(snapshot(s), before)

    def test_writer_requires_matching_complete_unique_root_mirror_before_mutation(self):
        for variant in ("missing", "duplicate", "different", "type", "items", "raw"):
            s = make_musical_session()
            mirror = s._root_blocks(0x2028)[0]
            if variant == "missing": s.root_items.remove(mirror)
            elif variant == "duplicate": s.root_items.append(copy.deepcopy(mirror))
            elif variant == "different": mirror.items[0][59] ^= 1
            elif variant == "type": mirror.block_type = 1
            elif variant == "items": mirror.items.append(bytearray(b"opaque"))
            elif variant == "raw": mirror.items[0] = block(1, 0x1234, [])
            before = snapshot(s)
            with self.assertRaises(ValueError):
                s.set_tempo_map([{"position_ticks": 0, "bpm": 90}])
            self.assertEqual(snapshot(s), before, variant)

    def test_non_finite_negative_boolean_or_bad_maps_never_mutate(self):
        for bad in (float("nan"), float("inf"), -1, True, "1"):
            s = make_musical_session()
            before = snapshot(s)
            for method in (s.beats_to_samples, s.samples_to_beats):
                with self.assertRaises((TypeError, ValueError)):
                    method(bad)
            self.assertEqual(snapshot(s), before)
        cases = ([], [{"position_ticks": 1, "bpm": 120}],
                 [{"position_ticks": 0, "bpm": 0}],
                 [{"position_ticks": 0, "bpm": float("nan")}],
                 [{"position_ticks": True, "bpm": 120}],
                 [{"position_ticks": 0, "bpm": 120}, {"position_ticks": 0, "bpm": 90}],
                 [{"position_ticks": 0, "bpm": 120}, {"position_ticks": 2**40, "bpm": 90}])
        for changes in cases:
            s = make_musical_session()
            before = snapshot(s)
            with self.assertRaises((TypeError, ValueError, OverflowError)):
                s.set_tempo_map(changes)
            self.assertEqual(snapshot(s), before)

    def test_reader_validates_whole_records_header_and_tail(self):
        for offset in (0, 5, 7, 11, 15, 19, 26, 39, 40, 58, 67, 92):
            s = make_musical_session()
            raw = s.root_items[0].items[0].items[0]
            raw[offset] ^= 1
            s._root_blocks(0x2028)[0].items[0] = bytearray(raw)
            before = snapshot(s)
            with self.assertRaises(ValueError):
                s.get_tempo_map()
            self.assertEqual(snapshot(s), before)
        for removed in (1, 13, 26, 43):
            s = make_musical_session()
            s.root_items[0].items[0].items[0] = s.root_items[0].items[0].items[0][:-removed]
            s._root_blocks(0x2028)[0].items[0] = s.root_items[0].items[0].items[0][:]
            with self.assertRaises(ValueError):
                s.get_tempo_map()

    def test_empty_or_ambiguous_containers_and_overflow(self):
        s = make_musical_session()
        s.root_items = []
        self.assertEqual(s.get_tempo_map(), [])
        for method in (s.beats_to_samples, s.samples_to_beats):
            with self.assertRaises(ValueError): method(0)
        s = make_musical_session()
        s.root_items.append(copy.deepcopy(s.root_items[0]))
        with self.assertRaises(ValueError): s.get_tempo_map()
        with self.assertRaises(OverflowError):
            make_musical_session().beats_to_samples(10**30)
        self.assertGreater(make_musical_session().samples_to_bar_beat(2**64 - 1)["bar"], 0)


class MeterMap170Tests(unittest.TestCase):
    def test_short_bar_and_long_clock_mixed_meters_are_read_only(self):
        # The first change shortens bar 2 to half a quarter. The long gap
        # crosses the UInt40 boundary without changing the record width.
        rows = [(0, 1, 4, 4), (4_320_000, 3, 2, 4),
                (192_004_320_000, 100003, 3, 8),
                (192_005_760_000, 100004, 5, 2),
                (192_015_360_000, 100005, 6, 16)]
        fixed_tail = METER[35:51]
        meter = (METER[:7] + struct.pack("<II", 12 + 52 * len(rows), len(rows))
                 + b"".join(struct.pack("<QIII", 10**12+t, b, n, d) + fixed_tail
                            for t, b, n, d in rows)
                 + b"".join(struct.pack("<IIQ", b, 1, 0) for _, b, _, _ in rows)
                 + METER[-8:])
        s = make_musical_session(((0, 113.5),), meter=meter)
        before = snapshot(s)
        self.assertEqual([r["position_ticks"] for r in s.get_meter_map()],
                         [t for t, _, _, _ in rows])
        with self.assertRaisesRegex(ValueError, "shortened bar"):
            s.bar_beat_to_samples(2, Fraction(3, 2))
        for tick, bar, top, bottom in rows:
            for beat in range(1, top + 1):
                expected = Fraction(tick + (beat-1) * (3_840_000 // bottom), 960_000)
                sample = s.bar_beat_to_samples(bar, beat)
                self.assertEqual(sample, s.beats_to_samples(expected))
                self.assertEqual(s.samples_to_bar_beat(sample),
                                 {"bar": bar, "beat": float(beat)})
                if beat == 1 and bar > 1:
                    self.assertEqual(s.samples_to_bar_beat(sample-1)["bar"], bar-1)
        with self.assertRaisesRegex(NotImplementedError, "shortened bars are read-only"):
            s.set_meter_map([{"bar": 1, "numerator": 4, "denominator": 4}])
        self.assertEqual(snapshot(s), before)

    def test_whole_missing_bar_is_not_a_pickup(self):
        changed = bytearray(METER)
        struct.pack_into("<Q", changed, 51, 10**12 + 7 * 3_840_000)
        with self.assertRaisesRegex(ValueError, "bar numbers"):
            make_musical_session(meter=changed).get_meter_map()

    def test_native_4_to_3_quarters_counter_oracle(self):
        s = make_musical_session(meter=METER)
        self.assertEqual([s.bar_beat_to_samples(b) for b in (1, 9, 13)],
                         [0, 768000, 1056000])
        self.assertEqual(s.get_meter_map()[1]["bar"], 9)
        self.assertEqual(s.get_meter_map()[1]["numerator"], 3)
        self.assertEqual(s.bar_beat_to_samples(9, Fraction(3, 2)), 780000)

    def test_default_expansion_reconstructs_complete_native_payload(self):
        s = make_musical_session()
        before = snapshot(s)
        self.assertEqual(s.set_meter_map(s.get_meter_map()), 1)
        self.assertEqual(snapshot(s), before)
        tempo_before = s.root_items[0].to_bytes()[0]
        s.set_meter_map([{"bar": 1, "numerator": 4, "denominator": 4},
                         {"bar": 9, "numerator": 3, "denominator": 4}])
        self.assertEqual(s.root_items[1].items[0], METER)
        self.assertEqual(s.root_items[3].items[0].items[0], METER)
        self.assertIsNot(s.root_items[1].items[0], s.root_items[3].items[0].items[0])
        self.assertEqual(s.root_items[0].to_bytes()[0], tempo_before)
        s.set_meter_map(s.get_meter_map())
        self.assertEqual(s.root_items[1].items[0], METER)

    def test_unverified_meter_pairs_never_mutate(self):
        for case in ("missing", "different", "duplicate", "extra_map", "wrong_type",
                     "wrong_container", "nonflat", "immutable"):
            s = make_musical_session()
            container = s._root_blocks(0x2719)[0]
            nested = container.items[0]
            if case == "missing": s.root_items.remove(container)
            elif case == "different": nested.items[0] = bytearray(METER)
            elif case == "duplicate": s.root_items.append(copy.deepcopy(container))
            elif case == "extra_map": container.items.append(copy.deepcopy(nested))
            elif case == "wrong_type": nested.block_type = 2
            elif case == "wrong_container": container.block_type = 2
            elif case == "nonflat": nested.items.append(bytearray(1))
            elif case == "immutable": nested.items = tuple(nested.items)
            before = snapshot(s)
            if case in ("different", "duplicate", "extra_map", "nonflat"):
                with self.assertRaises(ValueError, msg=case):
                    s.bar_beat_to_samples(2)
            with self.assertRaises((ValueError, NotImplementedError), msg=case):
                s.set_meter_map([{"bar": 1, "numerator": 3, "denominator": 4}])
            self.assertEqual(snapshot(s), before)

    def test_mirror_clock_header_and_unsupported_denominator_are_rejected(self):
        for offset in (0, 5, 7, 11, 15, 20, 23, 27, 31, 35, 87, 95, 119):
            s = make_musical_session(meter=METER)
            s.root_items[1].items[0][offset] ^= 1
            s.root_items[3].items[0].items[0][offset] ^= 1
            with self.assertRaises(ValueError): s.get_meter_map()
        s = make_musical_session()
        before = snapshot(s)
        for change in ({"bar": 1, "numerator": 3, "denominator": 8},
                       {"bar": 2, "numerator": 3, "denominator": 4},
                       {"bar": 1, "numerator": 0, "denominator": 4},
                       {"bar": 1, "numerator": 4, "denominator": 4, "position_ticks": 1}):
            with self.assertRaises((ValueError, NotImplementedError)):
                s.set_meter_map([change])
            self.assertEqual(snapshot(s), before)

    def test_variable_numerators_bars_and_record_counts_are_data_not_whitelists(self):
        s = make_musical_session()
        s.set_meter_map([{"bar": 1, "numerator": 5, "denominator": 4},
                         {"bar": 3, "numerator": 7, "denominator": 4},
                         {"bar": 12, "numerator": 4, "denominator": 4}])
        self.assertEqual(s.bar_beat_to_samples(3), 240000)
        self.assertEqual(s.bar_beat_to_samples(12), 1752000)
        with self.assertRaises(ValueError): s.bar_beat_to_samples(3, 8)


class ClipGainAutomation170Tests(unittest.TestCase):
    def test_record_counts_widths_and_unshared_replacement(self):
        s, dictionary, a, b = gain_session()
        self.assertEqual(s.get_clip_gain_automation("A"), [{"source_sample": 0, "db": 0.0}])
        for count in (1, 2, 3, 4, 5, 20):
            nodes = [(i * 48000, i / 2) for i in range(count)]
            self.assertEqual(s.set_clip_gain_automation("A", nodes), 0)
            self.assertEqual(gain_index(a), 0)
            self.assertEqual(gain_index(b), -1)
            actual = s.get_clip_gain_automation("A")
            self.assertEqual([(r["source_sample"], r["db"]) for r in actual], nodes)
            before = snapshot(s)
            s.set_clip_gain_automation("A", actual)
            self.assertEqual(snapshot(s), before)
            self.assertEqual(struct.unpack_from("<I", dictionary.items[0])[0], 1)

    def test_shared_record_is_cloned_and_other_definition_preserved(self):
        s, _, a, b = gain_session()
        s.set_clip_gain_automation("A", [(0, 0), (100, -6)])
        struct.pack_into("<i", b.items[0], len(b.items[0]) - 6, 0)
        other_before = bytes(b.items[0])
        self.assertEqual(s.set_clip_gain_automation("A", [(0, 3), (50, 6), (200, 0)]), 1)
        self.assertEqual(bytes(b.items[0]), other_before)
        self.assertEqual(s.get_clip_gain_automation("B"),
                         [{"source_sample": 0, "db": 0.0}, {"source_sample": 100, "db": -6.0}])
        self.assertEqual(gain_index(a), 1)

    def test_invalid_nodes_and_failed_iterator_do_not_mutate(self):
        cases = ([], [(1, 0)], [(0, 0), (0, -6)], [(0, 0), (-1, 3)],
                 [(0, float("nan"))], [(0, float("inf"))], [(0, -float("inf"))],
                 [(True, 0)], [(0, True)], [(0, 1e100)], [(0, 0), (2**32, 1)],
                 [{"sample": 0, "db": 1}])
        for nodes in cases:
            s, _, _, _ = gain_session()
            before = snapshot(s)
            with self.assertRaises((ValueError, TypeError)):
                s.set_clip_gain_automation("A", nodes)
            self.assertEqual(snapshot(s), before)
        def failed():
            yield (0, 0)
            raise RuntimeError("caller failed")
        s, _, _, _ = gain_session()
        before = snapshot(s)
        with self.assertRaises(RuntimeError): s.set_clip_gain_automation("A", failed())
        self.assertEqual(snapshot(s), before)

    def test_finite_native_values_are_not_clamped_to_display_limits(self):
        s, _, _, _ = gain_session()
        for value in (-183, 177, -0.048389434814453125):
            s.set_clip_gain_automation("A", [(0, value)])
            self.assertEqual(s.get_clip_gain_automation("A")[0]["db"], value)


FIXTURES = Path(__file__).parent / "fixtures" / "tempo_gain_170"


@unittest.skipUnless((FIXTURES / "00_tempo_120.ptx").is_file(), "Private lot1 native references absent")
class NativeTempoGain170Tests(unittest.TestCase):
    def load(self, case):
        return ProToolsSession(str(FIXTURES / (case + ".ptx")))

    def test_all_supplied_counter_oracles_and_76_step_ramp(self):
        for case, bars, samples in (
            ("00_tempo_120", (1, 5, 9), (0, 384000, 768000)),
            ("01_tempo_90", (1, 5, 9), (0, 512000, 1024000)),
            ("02_tempo_paliers", (1, 5, 9), (0, 384000, 1152000)),
            ("03_tempo_rampe", (1, 5, 9), (0, 477739, 891589)),
            ("04_mesure_3_4", (1, 9, 13), (0, 768000, 1056000)),
        ):
            s = self.load(case)
            self.assertEqual([s.bar_beat_to_samples(b) for b in bars], list(samples), case)
            self.assertEqual([s.samples_to_bar_beat(v) for v in samples],
                             [{"bar": b, "beat": 1.0} for b in bars])
        ramp = self.load("03_tempo_rampe").get_tempo_map()
        self.assertEqual(len(ramp), 76)
        self.assertEqual((ramp[0]["bpm"], ramp[-1]["bpm"]), (90, 120))

    def test_tempo_meter_writers_reconstruct_exact_native_target_payloads(self):
        for case in ("01_tempo_90", "02_tempo_paliers", "03_tempo_rampe"):
            s, target = self.load("00_tempo_120"), self.load(case)
            s.set_tempo_map(target.get_tempo_map())
            self.assertEqual(s._validated_tempo_payload()[1], target._validated_tempo_payload()[1])
            self.assertEqual(s._root_blocks(0x2028)[0].to_bytes()[0],
                             target._root_blocks(0x2028)[0].to_bytes()[0])
        s, target = self.load("00_tempo_120"), self.load("04_mesure_3_4")
        before = snapshot(s)
        s.set_meter_map(target.get_meter_map())
        changed = {s.root_items[i].content_type for i, (a, b) in
                   enumerate(zip(before, snapshot(s))) if a != b}
        self.assertEqual(changed, {0x2029, 0x2719})
        self.assertEqual(s._validated_meter_payload()[1], target._validated_meter_payload()[1])
        for session in (s, target):
            nested = session._root_blocks(0x2719)[0].get_all_blocks(0x2029)
            self.assertEqual(len(nested), 1)
            self.assertEqual(nested[0].to_bytes()[0], target._root_blocks(0x2029)[0].to_bytes()[0])

    @unittest.skipUnless((FIXTURES / "candidates" / "03_meter_3_4.ptx").is_file(),
                         "Original single-copy candidates absent")
    def test_old_single_copy_outputs_cannot_pass_api_readback(self):
        for case, reader in (("01_tempo_paliers", "get_tempo_map"),
                             ("02_tempo_rampe", "get_tempo_map"),
                             ("03_meter_3_4", "get_meter_map")):
            s = self.load("candidates/" + case)
            before = snapshot(s)
            with self.assertRaises(ValueError, msg=case):
                getattr(s, reader)()
            self.assertEqual(snapshot(s), before)

    def test_tempo_writer_changes_both_maps_and_no_unrelated_root(self):
        s, target = self.load("00_tempo_120"), self.load("03_tempo_rampe")
        before = snapshot(s)
        s.set_tempo_map(target.get_tempo_map())
        changed = [i for i, (old, new) in enumerate(zip(before, snapshot(s))) if old != new]
        self.assertEqual([s.root_items[i].content_type for i in changed], [0x2718, 0x2028])
        self.assertEqual(s._validated_tempo_payload()[1], s._root_blocks(0x2028)[0].items[0])
        # The first failed candidate modified only the nested copy. Refuse to
        # silently repair such an inconsistent input when editing another map.
        s._root_blocks(0x2028)[0].items[0] = bytearray(
            self.load("00_tempo_120")._validated_tempo_payload()[1])
        before = snapshot(s)
        with self.assertRaises(ValueError): s.set_tempo_map(target.get_tempo_map())
        self.assertEqual(snapshot(s), before)

    @unittest.skipUnless((FIXTURES / "returned_v2" / "02_tempo_rampe_v2.ptx").is_file(),
                         "Native saved corrected tempo outputs absent")
    def test_corrected_tempo_maps_survive_native_save_and_two_api_cycles(self):
        base = self.load("00_tempo_120")
        for name, case in (("01_tempo_paliers_v2", "02_tempo_paliers"),
                           ("02_tempo_rampe_v2", "03_tempo_rampe")):
            path = FIXTURES / "returned_v2" / (name + ".ptx")
            s = ProToolsSession(str(path))
            self.assertEqual(s.get_tempo_map(), self.load(case).get_tempo_map())
            self.assertEqual(s._validated_tempo_payload()[1], s._root_blocks(0x2028)[0].items[0])
            self.assertEqual(s.get_tracks(), base.get_tracks())
            self.assertEqual(s.get_timeline_clips(False), base.get_timeline_clips(False))
            for clip in ("MEDIA-01", "MEDIA_01-01"):
                self.assertEqual(s.get_clip_gain_automation(clip), base.get_clip_gain_automation(clip))
            with tempfile.TemporaryDirectory() as folder:
                output = Path(folder) / "noop.ptx"
                for _ in range(2):
                    s.save(str(output))
                    self.assertEqual(output.read_bytes(), path.read_bytes())
                    s = ProToolsSession(str(output))

    @unittest.skipUnless((FIXTURES / "returned_v1" / "04_clip_gain.ptx").is_file(),
                         "Native saved first outputs absent")
    def test_confirmed_meter_and_gain_survive_native_save(self):
        base = self.load("00_tempo_120")
        meter = ProToolsSession(str(FIXTURES / "returned_v1" / "03_meter_3_4.ptx"))
        gain = ProToolsSession(str(FIXTURES / "returned_v1" / "04_clip_gain.ptx"))
        self.assertEqual(meter.get_meter_map(), self.load("04_mesure_3_4").get_meter_map())
        self.assertEqual(gain.get_clip_gain_automation("MEDIA-01"),
                         [{"source_sample": 0, "db": -3.0},
                          {"source_sample": 48000, "db": -6.0}])
        self.assertEqual(gain.get_clip_gain_automation("MEDIA_01-01"),
                         self.load("11_gain_cinq_points").get_clip_gain_automation("MEDIA_01-01"))
        for s in (meter, gain):
            self.assertEqual(s.get_timeline_clips(False), base.get_timeline_clips(False))
            self.assertEqual(s.get_tracks(), base.get_tracks())
            with tempfile.TemporaryDirectory() as folder:
                output = Path(folder) / "noop.ptx"
                before = Path(s.file_path).read_bytes()
                s.save(str(output))
                self.assertEqual(output.read_bytes(), before)

    def test_gain_coordinates_remain_source_relative_after_move_and_trim(self):
        base = self.load("00_tempo_120").get_clip_gain_automation("MEDIA_01-01")
        for case in ("12_gain_deplace", "13_gain_trim_head"):
            self.assertEqual(self.load(case).get_clip_gain_automation("MEDIA_01-01"), base)
        row = next(r for r in self.load("13_gain_trim_head").get_timeline_clips(False)
                   if r["clip_name"] == "MEDIA_01-01")
        self.assertEqual((row["start_samples"], row["end_samples"], row["src_offset_samples"]),
                         (1730256480, 1731563834, 48000))

    def test_virtual_trims_retain_static_and_source_curves_on_disk(self):
        native = self.load("13_gain_trim_head")
        for case in ("00_tempo_120", "11_gain_cinq_points"):
            s = self.load(case)
            s.fill_anonymous_playlist_names()
            expected = s.get_clip_gain_automation("MEDIA_01-01")
            if case == "00_tempo_120":
                self.assertEqual(expected, native.get_clip_gain_automation("MEDIA_01-01"))
            dictionary = bytes(s._root_blocks(0x2637)[0].items[0])
            s.trim_clip_end("MEDIA-01", 100)
            s.trim_clip_start("MEDIA_01-01", 48000)
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "trim.ptx"
                s.save(str(path))
                r = ProToolsSession(str(path))
            self.assertEqual(r._root_blocks(0x2637)[0].items[0], dictionary)
            self.assertEqual(r.get_clip_gain_automation("MEDIA-01-tE"),
                             [{"source_sample": 0, "db": -3.0}])
            self.assertEqual(r.get_clip_gain_automation("MEDIA_01-01-tS"), expected)
            row = next(x for x in r.get_timeline_clips(False) if x["clip_name"] == "MEDIA_01-01-tS")
            self.assertEqual((row["start_samples"], row["end_samples"], row["src_offset_samples"]),
                             (1730256480, 1731563834, 48000))
            r.set_clip_gain("MEDIA-01-tE", -12)
            self.assertEqual(r.get_clip_gain_automation("MEDIA-01")[0]["db"], -3.0)
            r.set_clip_gain_automation("MEDIA_01-01-tS", [(0, 1)])
            self.assertEqual(r.get_clip_gain_automation("MEDIA_01-01"), expected)

    def test_gain_two_and_five_point_writer_matches_native_record(self):
        for case, count in (("10_gain_deux_points", 2), ("11_gain_cinq_points", 5)):
            s, target = self.load("00_tempo_120"), self.load(case)
            nodes = target.get_clip_gain_automation("MEDIA_01-01")
            self.assertEqual(len(nodes), count)
            s.set_clip_gain_automation("MEDIA_01-01", nodes)
            self.assertEqual(s.get_clip_gain_automation("MEDIA_01-01"), nodes)
            target_id = target._resolve_unique_clip_id("MEDIA_01-01")
            s_id = s._resolve_unique_clip_id("MEDIA_01-01")
            _, _, sr = s._validated_clip_gain_dictionary()
            _, _, tr = target._validated_clip_gain_dictionary()
            self.assertEqual(sr[s._validated_clip_gain_links(len(sr))[s_id][2]][1],
                             tr[target._validated_clip_gain_links(len(tr))[target_id][2]][1])

    def test_all_native_inputs_save_identically_and_candidates_reload(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "output.ptx"
            for path in FIXTURES.glob("*.ptx"):
                s = ProToolsSession(str(path))
                before = path.read_bytes()
                s.get_tempo_map()
                s.get_meter_map()
                s.get_clip_gain_automation("MEDIA_01-01")
                s.save(str(output))
                self.assertEqual(output.read_bytes(), before, path.name)
            for kind in ("tempo", "meter", "gain"):
                s = self.load("00_tempo_120")
                if kind == "tempo": s.set_tempo_map(self.load("03_tempo_rampe").get_tempo_map())
                elif kind == "meter": s.set_meter_map(self.load("04_mesure_3_4").get_meter_map())
                else: s.set_clip_gain_automation("MEDIA_01-01", [(0, 0), (96000, -6), (192000, 3)])
                expected = (s.get_tempo_map(), s.get_meter_map(), s.get_clip_gain_automation("MEDIA_01-01"))
                s.save(str(output))
                r = ProToolsSession(str(output))
                self.assertEqual((r.get_tempo_map(), r.get_meter_map(), r.get_clip_gain_automation("MEDIA_01-01")), expected)
                saved = output.read_bytes()
                r.save(str(output))
                self.assertEqual(output.read_bytes(), saved)


if __name__ == "__main__":
    unittest.main()
