"""Compact display/slot family. All examples are synthetic and contain no media."""
import itertools
import struct
import unittest

from tests.test_anonymous_mono_playlists import anonymous_session, snapshot
from tests.test_get_tracks import block, make_native_deletion_profile, playlist


NAMES = ("Été", "VO", "VO-2", "終")


def compact_template():
    s = anonymous_session(NAMES)
    old = make_native_deletion_profile(NAMES)
    tracks = s._root_blocks(0x1054)[0]
    tracks.block_type = 1
    tracks.items[1:] = [playlist(n) for n in NAMES]
    catalog = s._root_blocks(0x1015)[0]
    catalog.block_type = 1
    for i, d in enumerate(catalog.items[1:]):
        d.block_type = 6
        data = d.items[0]
        data[-24:-16] = struct.pack("<Q", 0x555500 + i)  # playlist, not slot ID
        del data[-9:]
    display = s._root_blocks(0x2519)[0]
    display.block_type = 7
    for mirror in display.get_all_blocks(0x251a):
        mirror.block_type = 7
    aggregate = bytearray(struct.pack("<IHIIHIH", 1, 0, 0, 1, 3, len(NAMES), 0))
    aggregate.extend(bytes(4).join(m.items[0][2:-23] for m in display.items[1:1+len(NAMES)]))
    display.items[0] = aggregate + bytes(2)
    display.items.extend([bytearray(16), block(1, 0x2716, [])])
    for i, slot in enumerate(s._root_blocks(0x2624)[0].items[1:]):
        slot.block_type = 3
        slot.items.extend([
            bytearray(struct.pack("<IHHI", i, 1, i, 0xffff0000)), block(1, 0x200b, []),
            bytearray(bytes(4) + bytes([2 if i else 0]) + bytes(12) + struct.pack("<IB", i, 1)),
        ])
    for kind in (0x2587, 0x202b):
        s.root_items.extend(old._root_blocks(kind))
    for state in s._root_blocks(0x2587)[0].get_all_blocks(0x2589):
        state.block_type = 7
        state.items[0][4] = 0x61
        state.items.append(bytearray(b"independent data"))
    return s


class CompactDeletion(unittest.TestCase):
    def test_every_nonempty_subset_keeps_names_and_correlated_slots(self):
        for n in range(1, len(NAMES)):
            for drop in itertools.combinations(NAMES, n):
                with self.subTest(drop=drop):
                    s = compact_template()
                    self.assertEqual(s.delete_tracks(drop), list(drop))
                    kept = [name for name in NAMES if name not in drop]
                    self.assertEqual(s.get_tracks(), kept)
                    self.assertEqual(s._validated_audio_track_identities(len(kept), reading_playlists=True),
                                     [(name, 1) for name in kept])
                    for i, name in enumerate(kept):
                        old = NAMES.index(name)
                        slot = s._root_blocks(0x2624)[0].items[1+i]
                        self.assertEqual(slot.items[-1], bytes(4) + bytes([2 if old else 0])
                                         + bytes(12) + struct.pack("<IB", i, 1))
                        data = s._root_blocks(0x1015)[0].items[1+i].items[0]
                        self.assertEqual(data[-15:-7], struct.pack("<Q", 0x555500 + old))
                    alternate = compact_template()
                    for name in reversed(drop):
                        alternate.delete_tracks([name])
                    self.assertEqual(snapshot(s), snapshot(alternate))

    def test_inconsistent_mirrors_and_mixed_profiles_fail_atomically(self):
        def damage(s, fault):
            if fault == "state":
                s._root_blocks(0x2587)[0].get_all_blocks(0x2589)[1].items[1][0] ^= 1
            elif fault == "identity":
                s._root_blocks(0x2519)[0].items[0][-4] ^= 1
            elif fault == "counter":
                s._root_blocks(0x2519)[0].items[0][16] += 1
            elif fault == "family":
                s._root_blocks(0x2519)[0].block_type = 8
            elif fault == "ordinal":
                s._root_blocks(0x2624)[0].items[1].items[-1][-5] += 1
            elif fault == "suffix":
                s._root_blocks(0x2624)[0].items[2].items[-1].extend(bytes(2))
            elif fault == "descriptor":
                s._root_blocks(0x1015)[0].items[1].items[0][-25] += 1
            elif fault == "occupied":
                s._root_blocks(0x1054)[0].items[2] = playlist(NAMES[1], 1, [block(1, 0x1050, [])])

        for fault in ("state", "identity", "counter", "family", "ordinal",
                      "suffix", "descriptor", "occupied"):
            with self.subTest(fault=fault):
                s = compact_template()
                damage(s, fault)
                before = snapshot(s)
                with self.assertRaises((ValueError, NotImplementedError)):
                    s.delete_tracks([NAMES[0]])
                self.assertEqual(snapshot(s), before)
                self.assertFalse(s._removed_offsets)
                self.assertFalse(s._removed_block_types)
