"""Portable regression records for the JF Viguie marker profiles."""
import copy
import hashlib
from pathlib import Path
import struct
import tempfile
import unittest

from pt_api import ProToolsSession
from tests.test_loading import minimal_ptx
from tests.test_marker_population_flag import catalog
from tests.test_markers import make_session, marker_blocks


class MarkerProfiles(unittest.TestCase):
    def test_two_properties_match_reference_and_comments_survive_open_save(self):
        s, ruler = make_session()
        _, _, entries = catalog(s)
        s.add_marker("Z", 90, profile="modern")
        m = marker_blocks(ruler)[0]
        self.assertEqual(len(m.get_all_blocks(0x2506)), 2)
        self.assertEqual(entries[0].items[0][6], 1)
        oracle = copy.deepcopy(m)
        oracle.items[3][23:39] = bytes(16)
        # Reference geometry from the contributor, random UUID normalized.
        self.assertEqual(hashlib.sha256(oracle.to_bytes()[0]).hexdigest(),
                         "ba9573e76a930bc98421e5409de13a990b8f152afab9a17baeb12c52df75c61e")
        comment = "À" + "Z" * 88
        s.add_marker("Point", 24024, comment=comment)
        second = marker_blocks(ruler)[1]
        self.assertEqual(second.items[0][26+5+61:26+5+65], struct.pack("<I", 90))
        self.assertEqual(second.items[3][8:98], comment.encode())
        self.assertEqual(s.get_marker_color(1), (0, 219, 50))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "modern.ptx"
            path.write_bytes(minimal_ptx(middle=b"".join(b.to_bytes()[0] for b in s.root_items)))
            reloaded = ProToolsSession(path)
            self.assertEqual([r["comment"] for r in reloaded.get_markers(include_comments=True)],
                             ["", comment])
            self.assertEqual(reloaded.delete_marker(index=1), 1)
            reloaded.save(path)
            t = ProToolsSession(path)
            self.assertEqual(t.get_markers(include_comments=True)[0]["comment"], comment)
            self.assertEqual(t.delete_marker(index=2), 1)
            self.assertEqual(t._root_blocks(0x2519)[0].get_all_blocks(0x251c)[0].items[0][6], 0)
            t.save(path)
            self.assertEqual(ProToolsSession(path).get_markers(), [])

    def test_color_updates_primary_only_and_native_values_roundtrip(self):
        for profile in ("legacy", "modern"):
            s, ruler = make_session()
            idx = s.add_marker("Color", 91, profile=profile, comment="Coloré")
            m = marker_blocks(ruler)[0]
            before = copy.deepcopy(m)
            original = s.get_marker_color(idx)
            self.assertEqual(s.set_marker_color(idx, (11, 90, 255)), bytes.fromhex("01000b005a00ff"))
            self.assertEqual(s.get_marker_color(idx), (11, 90, 255))
            self.assertEqual(m.items[-3].to_bytes()[0], before.items[-3].to_bytes()[0])
            s.set_marker_color(idx, original)
            self.assertEqual(m.to_bytes()[0], before.to_bytes()[0])
            native = bytes.fromhex("01013402560378")
            self.assertEqual(s.set_marker_color(idx, native), native)
            self.assertEqual(s.get_marker_color(idx), (52, 86, 120))

    def test_wrong_color_or_profile_never_causes_a_partial_write(self):
        s, ruler = make_session()
        s.add_marker("M", 45, comment="é")
        before = ruler.to_bytes()[0]
        for color in ((0, True, 2), (-1, 1, 1), (1, 2, 256), (0, 1), bytes(7), b"\1"):
            with self.assertRaises(ValueError):
                s.set_marker_color(1, color)
        with self.assertRaises(ValueError):
            s.add_marker("Other", 321, profile="modern")
        with self.assertRaises(ValueError):
            s.add_marker("Other", 321, profile="unknown")
        with self.assertRaises(ValueError):
            s.get_marker_color(3)
        self.assertEqual(ruler.to_bytes()[0], before)
        m = marker_blocks(ruler)[0]
        m.items[-4].items[0][0] = 0
        with self.assertRaises(ValueError):
            s.set_marker_color(1, (1, 1, 1))

    def test_opaque_properties_are_readable_but_not_simple_editable_points(self):
        s, ruler = make_session()
        s.add_marker("M", 80, comment="Read", profile="modern")
        point = marker_blocks(ruler)[0]
        point.items[2].items[0][0] ^= 1
        original = ruler.to_bytes()[0]
        self.assertEqual(s.get_markers(include_comments=True)[0]["comment"], "Read")
        with self.assertRaisesRegex(ValueError, "two-property"):
            s.add_marker("N", 81)
        with self.assertRaisesRegex(ValueError, "two-property"):
            s.delete_marker(index=1)
        self.assertEqual(ruler.to_bytes()[0], original)
        point.items.insert(2, bytearray(b"unknown"))
        with self.assertRaisesRegex(ValueError, "mix property"):
            s.add_marker("N", 81)

    def test_inconsistent_modern_point_is_never_used_as_a_template(self):
        for corrupt in ("first", "last", "settings", "mirror", "extra", "time"):
            s, ruler = make_session()
            s.add_marker("M", 45, comment="ABC", profile="modern")
            m = marker_blocks(ruler)[0]
            if corrupt == "first":
                m.items[0][27 + 50] ^= 1
            elif corrupt == "last":
                m.items[0][-4] ^= 1
            elif corrupt == "settings":
                m.items[0][27 + 56] = 90
            elif corrupt == "mirror":
                m.items[3][8] ^= 1
            elif corrupt == "extra":
                m.items[1].items[0].append(1)
            else:
                m.items[0][11] ^= 1
            before = ruler.to_bytes()[0]
            with self.assertRaises(ValueError):
                s.get_markers(include_comments=True)
            with self.assertRaises(ValueError):
                s.delete_marker(index=1)
            with self.assertRaises(ValueError):
                s.add_marker("NEW", 2)
            self.assertEqual(ruler.to_bytes()[0], before)
