"""Structured PTX pointer tables; all sessions here are generated in memory."""
from pathlib import Path
import struct
import tempfile
import unittest

from pt_api import ProToolsSession, PTBlock, _PointerTable
from tests.test_loading import generic_block, minimal_ptx, SESSION_METADATA


def u32(n):
    return struct.pack("<I", n)


def group(path, *vectors):
    header = b"".join(struct.pack("<HIBI", *part) for part in path)
    body = b"".join(struct.pack("<BHH", 1, len(v)*4, len(v)) +
                    b"".join(map(u32, v)) + bytes(6) for v in vectors)
    return u32(len(path)) + header + u32(len(vectors)) + body


def table(*groups):
    return bytearray(u32(len(groups)) + b"".join(groups))


ROOT = (3, 0xffffffff, 0, 0)
FIRST = 31 + len(SESSION_METADATA)


def deletion_fixture(ids, exchange=None, *, compact=False):
    """Independent grouped table, using original addresses even after deletion."""
    def block(kind, at, *items):
        b = PTBlock(1, kind)
        b.original_offset = at
        b.items = list(items)
        return b

    def path(kind, ordinal=0, flag=1):
        return kind, 0xffffffff, flag, ordinal

    a, b = 100, 200
    first = [1000 + i for i in ids]
    second = [2000 + i for i in ids]
    slots = [3000 + i for i in ids]
    mixer = [block(0x261c, at, block(0x261b, at+1000, block(0x2627, at+2000))) for at in slots]
    display = [block(0x251a, d) for d in first + second]
    roots = {0x2519: [block(0x2519, a, *display)], 0x2624: [block(0x2624, b, *mixer)]}
    refs = [group([ROOT], (31,)),
            group([path(0x2519)], (a,), *((v,) for v in second)),
            group([path(0x2519, flag=0), (0x251a, a, 0, 0)], tuple(first)),
            group([path(0x2624)], (b,), *((v,) for v in slots))]
    for i, (right, slot) in enumerate(zip(second, slots), 1):
        refs.append(group([path(0x2519, i), (0x251a, a, 0, 0)], (right,)))
        insert = slot + 2000
        refs.append(group([path(0x2624, i), (0x261c, b, 0, 0), (0x261b, slot, 0, 0),
                           (0x2627, slot+1000, 0, 0)], ((exchange or {}).get(insert, insert),)))
    parent = path(0x2519, len(ids))
    if compact:
        roots[0x2519][0].block_type = 7
        roots[0x2519][0].items.append(block(0x2716, 600))
    else:
        refs.append(group([parent, (0x251b, a, 1, 0)], *((i,) for i in range(500, 506))))
        for i in range(1, 6):
            refs.append(group([parent, (0x251b, a, 1, i), (0x251c, 500, 0, 0)], (500+i,)))
    refs.append(group([parent, (0x2716, a, 0, 0)], (600,)))
    return table(*refs), roots


def removed_tracks(ids):
    return {1000 * i + track: kind for track in ids for i, kind in enumerate(
        (0x251a, 0x251a, 0x261c, 0x261b, 0x2627), 1)}

class PointerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src = Path(tmp.name) / "in.ptx"
        self.dst = Path(tmp.name) / "out.ptx"

    def session(self, raw, middle=b""):
        self.src.write_bytes(minimal_ptx(raw, middle=middle))
        return ProToolsSession(self.src)

    @staticmethod
    def raw(session):
        return session._raw_0002_payload(session._root_blocks(2)[0])

    def test_track_vectors_are_compacted_by_identity_including_sequential_deletion(self):
        raw, _ = deletion_fixture(range(1, 91))
        for removed_ids in ([1], [2, 47, 90], list(range(2, 91))):
            kept = [i for i in range(1, 91) if i not in removed_ids]
            expected, roots = deletion_fixture(kept)
            removed = removed_tracks(removed_ids)
            self.assertEqual(_PointerTable.parse(raw).rebuild(raw, {}, set(removed), removed, roots),
                             expected)
        raw, _ = deletion_fixture([1, 3, 6])
        expected, roots = deletion_fixture([1, 6])
        removed = removed_tracks([3])
        self.assertEqual(_PointerTable.parse(raw).rebuild(raw, {}, set(removed), removed, roots),
                         expected)

    def test_compact_catalog_has_a_single_verified_counter_path(self):
        raw, _ = deletion_fixture([1, 2, 3], compact=True)
        expected, roots = deletion_fixture([2], compact=True)
        removed = removed_tracks([1, 3])
        index = _PointerTable.parse(raw)
        self.assertEqual(index.rebuild(raw, {}, set(removed), removed, roots), expected)
        roots[0x2519][0].items[-1].original_offset += 1
        with self.assertRaisesRegex(ValueError, "track-count mirror"):
            index.rebuild(raw, {}, set(removed), removed, roots)
        _, standard = deletion_fixture([2])
        with self.assertRaisesRegex(ValueError, "track-count mirror"):
            index.rebuild(raw, {}, set(removed), removed, standard)

    def test_real_address_on_wrong_retained_track_must_not_be_accepted(self):
        _, roots = deletion_fixture([1, 3])
        removed = removed_tracks([2])
        for changed in ({5001: 5003, 5003: 5001}, {5003: 5001}, {5002: 5003}):
            raw, _ = deletion_fixture([1, 2, 3], exchange=changed)
            before = bytes(raw)
            with self.assertRaises(ValueError):
                _PointerTable.parse(raw).rebuild(raw, {}, set(removed), removed, roots)
            self.assertEqual(raw, before)

    def test_large_run_append_and_purge_use_full_little_endian_counts(self):
        for count in (1, 255, 256, 257, 472):
            with self.subTest(count=count):
                items = [(i + 100,) for i in range(count)]
                raw = table(group([ROOT], *items), group([ROOT], (30, 31)))
                _PointerTable.parse(raw).append(raw, items[-1][0], 900)
                self.assertEqual(raw, table(group([ROOT], *items, (900,)),
                                            group([ROOT], (30, 31))))
                t = _PointerTable.parse(raw)
                self.assertEqual(t.rebuild(raw, {}, {900}, {}, {}),
                                 table(group([ROOT], *items), group([ROOT], (30, 31))))

    def test_large_session_is_saved_and_reopened(self):
        middle = generic_block(1, 0x4444, bytes(6)) * 472
        entries = [(FIRST + 15*i,) for i in range(472)]
        data = table(group([ROOT], *entries), group([ROOT], (31, FIRST)))
        session = self.session(data, middle)
        session.save(self.dst)
        self.assertEqual(self.src.read_bytes(), self.dst.read_bytes())
        self.assertEqual(self.raw(ProToolsSession(self.dst)), data)

    def test_references_are_relocated_once_even_if_the_destination_is_removed(self):
        data = table(group([ROOT], (100,), (200,), (300,)),
                     group([ROOT, (4, 200, 1, 300)], (200, 300)))
        t = _PointerTable.parse(data)
        self.assertEqual(t.rebuild(data, {200: 100, 300: 200}, {100}, {}, {}),
                         table(group([ROOT], (100,), (200,)),
                               group([ROOT, (4, 100, 1, 300)], (100, 200))))
        with self.assertRaisesRegex(ValueError, "parent"):
            t.rebuild(data, {}, {200}, {}, {})
        with self.assertRaisesRegex(ValueError, "vector"):
            t.rebuild(data, {}, {300}, {}, {})

    def test_every_vector_member_must_point_to_a_real_block(self):
        self.session(table(group([ROOT], (31, 31))))
        with self.assertRaisesRegex(ValueError, "unknown block"):
            self.session(table(group([ROOT], (31, 32))))

    def test_only_one_scalar_anchor_is_eligible_for_append(self):
        for vectors in ([(31, 32)], [(31,), (31,)], [(32,)], [(31,), (32, 33)]):
            data = table(group([ROOT], *vectors))
            original = bytes(data)
            with self.assertRaises(ValueError):
                _PointerTable.parse(data).append(data, 31, 82)
            self.assertEqual(data, original)

    def test_truncated_or_invalid_native_group_never_falls_back_to_scanning(self):
        original = table(group([ROOT], (31,)), group([ROOT], (31, 31)))
        for cut in range(8, len(original)):
            with self.subTest(cut=cut), self.assertRaisesRegex(ValueError, "0x0002"):
                _PointerTable.parse(original[:cut])
        for pos in (0, 4, 10, 14, 19, 23, 24, 26, 32, 37, 38):
            data = original[:]
            data[pos] ^= 0x80
            with self.subTest(pos=pos), self.assertRaisesRegex(ValueError, "0x0002"):
                self.session(data)
        with self.assertRaisesRegex(ValueError, "Trailing"):
            _PointerTable.parse(original + b"\0")

    @staticmethod
    def crossing(delta=0):
        # Aligned addresses straddle a depth and the root kind; the same
        # happens at padding + depth between groups of depth 2 and 3.
        a, b = 0x20000 + delta, 0x30000 + delta
        data = table(group([ROOT], (a,)), group([ROOT, (5, a, 0, 0)], (b,)),
                     group([ROOT, (5, a, 0, 0), (6, b, 0, 0)], (a, b)))
        body = (generic_block(1, 0x4444, bytes(a - FIRST - 9)) +
                generic_block(3, 0x2506, bytes(b - a - 9)) +
                generic_block(3, 0x2506, bytes(8)))
        return data, body

    def test_real_offsets_straddling_depth_and_kind_are_never_relocated(self):
        session = self.session(*self.crossing())
        session._root_blocks(0x4444)[0].items[0].extend(bytes(715))
        session.save(self.dst)
        expected, body = self.crossing(715)
        self.assertEqual(self.dst.read_bytes(), minimal_ptx(expected, middle=body))
        loaded = ProToolsSession(self.dst)
        self.assertFalse(loaded._damaged_pointer_table)
        self.assertEqual(self.raw(loaded), expected)

    def test_historical_collision_is_diagnostic_only_even_for_fixed_size_edits(self):
        data, body = self.crossing(715)
        for pos in (6, 36, 81):
            struct.pack_into("<H", data, pos, 715)
        session = self.session(data, body)
        self.assertTrue(session._damaged_pointer_table)
        session.save(self.dst)
        before = self.src.read_bytes()
        self.assertEqual(self.dst.read_bytes(), before)
        session._root_blocks(0x4444)[0].items[0][0] = 1
        with self.assertRaisesRegex(ValueError, "Damaged"):
            session.save(self.dst)
        self.assertEqual(self.dst.read_bytes(), before)
        session._root_blocks(0x4444)[0].items[0].extend(b"\1")
        with self.assertRaisesRegex(ValueError, "Damaged"):
            session.save(self.dst)
        self.assertEqual(self.dst.read_bytes(), before)
        for pos in (6, 36, 81):
            struct.pack_into("<H", data, pos, 714)
        with self.assertRaisesRegex(ValueError, "initial path"):
            self.session(data, body)
