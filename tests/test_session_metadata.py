"""Frame-count metadata and catalog readers; no external media or DAW required."""
from pathlib import Path
import struct
import tempfile
import unittest

from pt_api import ProToolsSession
from tests.test_loading import generic_block as block, minimal_ptx
from tests.test_timecode_exact_rates import RATES


def metadata(frames=0, exact=9, secondary=None):
    # Native profile with two duration labels separate from the two origins.
    family = {10: 2, 11: 3, 12: 5, 13: 7, 14: 8, 15: 9, 16: 1, 17: 2,
              18: 3, 19: 5, 20: 7, 21: 8}.get(exact, exact)
    secondary = exact if secondary is None else secondary
    label = b"24:00:00:00"
    tail = label + (b"0" if exact >= 18 else b"")
    return (struct.pack("<I5xIIIII", family, frames, 0, 1, family, len(label))
            + label + struct.pack("<IIII", exact, frames, secondary, len(tail)) + tail)


class MetadataTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "session.ptx"

    def load(self, raw=None, body=b""):
        prefix = block(1, 0x1028, struct.pack("<HI", 0, 48000))
        rate = block(5, 0x204d, metadata() if raw is None else raw)
        self.path.write_bytes(minimal_ptx(middle=prefix + rate + body, include_metadata=False))
        return ProToolsSession(self.path)

    def test_start_changes_only_the_two_counts_and_restores_every_byte(self):
        for enum, fps in [(1, 24), (2, 25), (3, 30), (7, 30), (9, 24)]:
            with self.subTest(enum=enum):
                raw = metadata(fps * 3600, enum, secondary=7)
                session = self.load(raw, block(1, 0x104f, bytes(range(35))))
                original = self.path.read_bytes()
                self.assertEqual(session.get_session_start(),
                                 dict(frames=fps * 3600, fps=fps, timecode="01:00:00:00"))
                frames = 36000 * fps + 23
                self.assertEqual(session.set_session_start("10:00:00:23"), frames)
                self.assertEqual(session.get_session_start()["frames"], frames)
                session.save(self.path)
                self.assertEqual(self.path.read_bytes(),
                                 original.replace(raw, metadata(frames, enum, secondary=7)))
                session = ProToolsSession(self.path)
                self.assertEqual(session.get_session_start()["timecode"], "10:00:00:23")
                session.set_session_start(frames=3600 * fps)
                session.save(self.path)
                self.assertEqual(self.path.read_bytes(), original)

    def test_unsupported_rate_origins_are_not_inferred_from_the_rate_family(self):
        for enum, _, fps, drop in RATES:
            if fps <= 30 and not drop:
                continue
            s = self.load(metadata(exact=enum))
            self.assertEqual(s.get_session_start()["timecode"], "00:00:00:00")
            with self.assertRaises(NotImplementedError):
                s.set_session_start(frames=90)
            with self.assertRaises(NotImplementedError):
                self.load(metadata(90, enum)).get_session_start()

    def test_bad_arguments_or_inconsistent_payload_leave_the_record_intact(self):
        s = self.load()
        for kwargs in ({}, {"frames": True}, {"frames": -1}, {"frames": 2**32},
                       {"timecode": "00:00:00:24"}, {"timecode": "10:61:00:00"},
                       {"timecode": "0:1:2"}, {"timecode": 4}, {"timecode": "1:-1:2:3"},
                       {"timecode": "1:2:3:4", "frames": 2}):
            with self.assertRaises((TypeError, ValueError)):
                s.set_session_start(**kwargs)
        self.assertEqual(s.get_session_start()["frames"], 0)
        for index in (4, 9, 13, 25, 31, 44, 52, 58):
            raw = bytearray(metadata())
            raw[index] ^= 1
            s = self.load(raw)
            with self.assertRaises(ValueError):
                s.get_session_start()
            with self.assertRaises(ValueError):
                s.set_session_start(frames=12)
            self.assertEqual(s._root_blocks(0x204d)[0].items[0], raw)
        with self.assertRaises(ValueError):
            self.load(metadata()[:44]).get_session_start()
