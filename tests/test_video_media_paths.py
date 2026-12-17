"""Stored catalogs, aliases and video placements. No real media required."""
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from pt_api import ProToolsSession
from tests.test_loading import generic_block as block, minimal_ptx
from tests.test_session_metadata import metadata
from tests.test_timeline_read import definition, event, make_session, playlist
from tests.test_timeline_read import block as node


def u32(value):
    return struct.pack("<I", value)


def text(name):
    data = name.encode()
    return u32(len(data)) + data


def graph(nodes):
    return block(1, 0x103a, u32(len(nodes)) + b"".join(
        bytes([kind]) + u32(parent) + text(name) + bytes(4) for kind, parent, name in nodes))


def catalog(kind, nodes, order):
    return block(2, kind, u32(len(order)) + graph(nodes)
                 + b"".join(block(9, kind-1, u32(i)) for i in order))


def video_region(name, source=17983, offset=206, length=223):
    attributes = (bytes.fromhex("0112102208") + struct.pack("<BBHH", offset, length, source, source)
                  + b"\xff" * 8 + bytes.fromhex("feff00000000ffff04000400")
                  + bytes(21) + b"\xff" * 4 + bytes(2))
    return block(1, 0x262d, block(4, 0x2628, text(name) + attributes) + bytes(5))


def video_event(index, frames, clock=0x10):
    data = bytearray(35)
    struct.pack_into("<I", data, 2, index)
    data[7:14] = frames.to_bytes(7, "little")
    data[14:18] = bytes((clock, 3, 254, 255))
    return block(1, 0x1051, block(10, 0x104f, data))


def video_track(events):
    return block(1, 0x1055, u32(1) + block(1, 0x1053, text("Edit") + u32(len(events))
                                          + b"".join(events)))


class CatalogTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "session.ptx"

    def load(self, body):
        header = block(1, 0x1028, struct.pack("<HI", 0, 48000))
        rate = block(5, 0x204d, metadata(90_000, 2))
        self.path.write_bytes(minimal_ptx(middle=header + rate + body, include_metadata=False))
        return ProToolsSession(self.path)

    def test_catalog_and_mount_references_are_structured_not_scanned(self):
        catalogs = catalog(0x1004, [(1, 2, "Sons"), (2, 0, "take.wav"),
                                     (0, 0xffffffff, "Audio")], [1])
        catalogs += catalog(0x1006, [(0, 0xffffffff, "Vidéo"), (2, 0, "take.mov")], [1])
        alias = block(1, 0xf3c, text("Audio") + bytes(4) + text("/Volumes/Audio/"))
        aliases = block(1, 0xf3d, u32(1) + alias)
        s = self.load(catalogs + aliases + block(1, 0x104f, b"/Volumes/not-a-drive/file"))
        original = self.path.read_bytes()
        with patch("os.listdir", side_effect=AssertionError("No disk probing")):
            self.assertEqual(s.get_referenced_volumes(), ["/Volumes/Audio", "Vidéo"])
        s.save(self.path)
        self.assertEqual(original, self.path.read_bytes())
        self.assertEqual(self.load(b"").get_referenced_volumes(), [])

    def test_cycles_bad_types_counts_and_parents_fail_without_partial_results(self):
        for nodes in ([(1, 1, "a"), (1, 0, "b")], [(2, 4, "x")],
                      [(0, 3, "disk")], [(1, 1, "a"), (2, 0, "b")], [(9, 0, "bad")]):
            with self.assertRaises(ValueError):
                self.load(catalog(0x1004, nodes, [])).get_referenced_volumes()
        with self.assertRaises(ValueError):
            self.load(block(3, 0x1004, u32(0) + block(1, 0x103a, u32(1)))).get_referenced_volumes()
        bad = block(1, 0xf3c, text("Music") + bytes(4) + text("/Volumes/Other/"))
        with self.assertRaises(ValueError):
            self.load(block(1, 0xf3d, u32(1) + bad)).get_referenced_volumes()

    def test_graph_order_file_counts_and_volume_counts_are_checked(self):
        nodes = [(0, 0xffffffff, "Disk"), (2, 0, "A.mov")]
        primary = graph(nodes)
        leaf = block(9, 0x1005, u32(1))
        for bad in (primary + primary + leaf, leaf + primary,
                    graph(nodes + [(2, 0, "B.mov")]) + leaf):
            s = self.load(block(2, 0x1006, u32(1) + bad))
            with self.assertRaises(ValueError):
                s._catalog_media_paths(0x1006)
        # A secondary graph following the entries is not the primary graph.
        s = self.load(block(2, 0x1006, u32(1) + primary + leaf + graph([])))
        self.assertEqual(s._catalog_media_paths(0x1006), [("A.mov", ["Disk", "A.mov"])])
        with self.assertRaisesRegex(ValueError, "volume reference count"):
            self.load(block(1, 0x0f3d, u32(1))).get_referenced_volumes()

    def test_ambiguous_filename_is_disambiguated_only_by_media_entry(self):
        items = [(1, 3, "one"), (2, 0, "Take.wav"), (2, 4, "Take.wav"),
                 (0, 0xffffffff, "Disk"), (1, 3, "two")]
        clip = definition("Editorial")
        clip.items.extend([bytes(48), node(1, 0x4403, [bytes(4)]), bytes(104)])
        data = make_session([clip], [playlist("Track", [event(0, 10)])], geometries=None)
        s = self.load(catalog(0x1004, items, [2, 1])
                      + b"".join(b.to_bytes()[0] for b in data.root_items))
        self.assertNotIn("physical_path", s.get_timeline_clips()[0])
        row, = s.get_timeline_clips(include_paths=True)
        self.assertEqual(row["physical_path"], "Disk/two/Take.wav")
        self.assertEqual(row["physical_filename"], "Take.wav")
        with self.assertRaises(TypeError):
            s.get_timeline_clips(include_paths=1)
        with self.assertRaises(ValueError):
            s._validated_physical_audio_catalog()

    def test_multifilm_names_offsets_and_positions_use_the_definition_not_the_file_index(self):
        media = catalog(0x1006, [(0, 0xffffffff, "Disk"), (2, 0, "B.mov"), (2, 0, "A.mov")], [1, 2])
        regions = block(1, 0x262e, u32(2) + video_region("A-01") + video_region("B"))
        body = media + regions + video_track([video_event(1, 250), video_event(0, 0), video_event(1, 501)])
        hidden = block(1, 0x2430, video_track([video_event(0, 375)]))
        s = self.load(body + hidden)
        original = self.path.read_bytes()
        clips = s.get_video_clips()
        self.assertEqual([c["timecode"] for c in clips], ["01:00:00:00", "01:00:10:00", "01:00:20:01"])
        self.assertEqual([c["name"] for c in clips], ["A.mov", "B.mov", "B.mov"])
        self.assertEqual((clips[0]["source_offset_frames"], clips[0]["length_frames"],
                          clips[0]["source_start_frames"]), (206, 223, 17983))
        s.save(self.path)
        self.assertEqual(original, self.path.read_bytes())
        s.set_session_start(frames=0)
        self.assertEqual(s.get_video_clips()[1]["timecode"], "00:00:10:00")

    def test_unknown_or_ambiguous_media_never_causes_guessing(self):
        self.assertEqual(self.load(b"").get_video_clips(), [])
        region = block(1, 0x262e, u32(1) + video_region("B-01"))
        data = catalog(0x1006, [(0, 0xffffffff, "Disk"), (2, 0, "B.mov"), (2, 0, "B.mp4")], [1, 2])
        for prefix in (b"", data):
            row, = self.load(prefix + region + video_track([video_event(0, 0)])).get_video_clips()
            self.assertIsNone(row["physical_filename"])
            self.assertEqual(row["name"], "B-01")
        for ev in (video_event(1, 0), video_event(0, 0, 0)):
            with self.assertRaises(ValueError):
                self.load(region + video_track([ev])).get_video_clips()
