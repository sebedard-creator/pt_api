"""Portable spatial mixer records. No media or third-party sessions required."""
from pathlib import Path
import struct
import tempfile
import unittest

from pt_api import ProToolsSession
from tests.test_loading import generic_block as block, minimal_ptx
from tests.test_mixer import curve, empty_send, pan_empty, string, table, u32


def bus(label, key, base, first, extra, suffix, old, parent=bytes(16)):
    channels = lambda ids: u32(len(ids)) + b"".join(struct.pack("<H", i) for i in ids)
    header = bytes([2, base]) + string(label) + channels(first)
    header += bytes(8) + u32(42) + key + parent
    tail = b"\xff\0" + bytes([extra[0]]) + channels(extra[1]) + suffix
    return block(12 if old else 14, 0x2602, header + block(1, 0x2601, bytes(4)) + tail)


def path(label, key, fmt, old, obj=-1, renderer=-1, code=12, assignment=None):
    # The numeric session index deliberately differs from the bus ordinal.
    payload = u32(9) + u32(0) + u32(42) + key + bytes(16) + string(label)
    payload += fmt + struct.pack("<qBiBB", obj, 0, renderer, 0, code)
    payload += bytes([fmt[1] if assignment is None else assignment])
    return block(8 if old else 9, 0x260e, payload + (b"" if old else b"\0"))


def environment(owner, buses, old):
    identity = bytes(4) + u32(42) + b"abcdefgh"
    meta = block(1, 0x210b, bytes(4) + string("Track") + identity + bytes(16))
    metadata = block(5, 0x2107, bytes(9) + u32(1) + meta)
    title = block(9, 0x2619, string("Previous") + bytes(80) + block(1, 0x4301)
                  + identity + bytes(2))
    chain = block(1, 0x2627, b"\x0b\0" + 11*block(1, 0x2625, block(1, 0x2626)))
    mixer = block(3, 0x102d, title) + bytes(4) + chain + owner
    tracks = table(0x2624, [block(6, 0x261e, block(11 if old else 15, 0x261b, mixer))])
    return minimal_ptx(middle=metadata + table(0x2603, buses) + tracks)


def panner(state, old, side, x, y, z, automated=False):
    values = [x, x, y, 100, 100, 100, 100, 100, z, 0, 1, 0, 0, 0]
    for origin in (13, 99):
        struct.pack_into("<7i", state, origin + side*28, *values[:7])
    struct.pack_into("<i", state, 79 + 4*side, 100)
    struct.pack_into("<2i", state, 155 + 48*side, z, z)
    items = []
    for index, v in enumerate(values):
        points = [(0, v)]
        if automated and index == 2:
            points.append((12, 42))
        items.append(b"\1" + curve(points))
    return block(2, 0x260c, b"".join(items))


def spatial_ptx(kind="object", x=-60, y=70, z=0, automated=False,
                bad_mirror=False, bad_route=False, old_send=None):
    old = kind not in {"modern", "dual", "bed"}
    state = bytearray(279)
    state[0] = 1
    stereo = kind in {"modern", "dual", "bed", "wide"}
    if stereo:
        state[69:72] = b"\1\1\1"
    pair = panner(state, old, 0, x, y, z, automated and not stereo)
    pair += panner(state, old, 1, -x, y, z, automated) if stereo else pan_empty()
    if bad_mirror:
        state[207 if stereo else 159] ^= 1
    key = b"destinaZ"
    buses, outputs = [], []

    def mono(title, uid, idx, channel, ident):
        label = string("input" if old else title)
        meta = b"\1\0" + label + u32(idx) + b"\1\0" + bytes(6) + b"\1\0"
        meta += label + string("Group") + u32(ident) + b"\x0c" + bytes(5)
        meta += b"" if old else b"\1\1" + bytes(8)
        return bus(title, uid, 0, [channel], (0, []), meta, old)

    if kind == "object":
        buses.append(mono("A", key, 3, 2, 29))
        outputs.append(path("A", key, bytes(2), old, 3, 28 if bad_route else 29))
    elif old:
        width, fmt = (6, b"\x0a\x14") if kind == "wide" else (4, b"\x0a\x0e")
        code = 0x24 if width == 6 else 0x20
        extra = bytes(12) + bytes([code]) + u32(width)
        extra += b"".join(struct.pack("<H", 10+i) for i in range(width))
        buses.append(bus("B", key, 10, range(8), (17, [8, 9]), extra, old))
        outputs.append(path("B", key, fmt, old, assignment=code - int(bad_route)))
    else:
        label = string("Path") + string("Mix")
        extra = bytes(10) + b"\1\0" + label + u32(10) + b"\x11\x11" + bytes(6)
        extra += label + b"\0\xff\xff" + u32(10) + b"\x11" + u32(10)
        buses.append(bus("Path", key, 14, range(8), (17, [8, 9]), extra, old))
        if kind == "bed":
            outputs.append(path("Path", key, b"\x0e\x11", old, renderer=10, code=17))
        else:
            outputs.append(path("Path", key, b"\x0e\x11", old))
        if kind == "dual":
            buses.append(mono("L", b"leftpair", 7, 75, 17))
            buses.append(mono("R", b"rghtpair", 8, 76, 18))
            buses.append(bus("Stereo", b"bothpair", 1, [75, 76], (1, []), bytes(21), old))
            outputs.insert(0, path("Stereo", b"bothpair", b"\1\1", old, 7, 17 + int(bad_route)))
    main = block(13 if old else 14, 0x1029, state)
    main += struct.pack("<H", len(outputs)) + b"".join(outputs)
    main += b"".join(b"\1" + curve([(0, v)]) for v in (0, 0, -1440)) + pair
    after = 2 if kind in ("object", "dual") else 1
    main += (b"\1" + curve([(0, 0)]))*after + bytes(9 - after)
    if not old:
        main += block(2, 0x485a, bytes(5))
    owner = block(5 if old else 6, 0x260d, main)
    if not old:
        owner += u32(10) + empty_send()
        for i in range(1, 10):
            owner += struct.pack("<H", i) + empty_send()
    elif old_send is not None:
        buses.append(bus("Send", b"otherbus", 0, [88], (0, []), bytes(17), True))
        aux = block(13, 0x1029, bytes(279)) + b"\1\0" + path("Send", b"otherbus", bytes(2), True)
        aux += (b"\1" + curve([(0, 0)]))*2 + b"\0" + pan_empty()*2
        aux += b"\1" + curve([(0, 0)]) + bytes(8)
        owner += struct.pack("<HH", 1, old_send) + block(5, 0x260d, aux) + bytes(8)
    else:
        owner += bytes(8)
    return environment(owner, buses, old)


class SpatialMixTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.input = Path(tmp.name) / "in.ptx"
        self.output = Path(tmp.name) / "out.ptx"

    def load(self, **kw):
        self.input.write_bytes(spatial_ptx(**kw))
        return ProToolsSession(self.input)

    def test_route_identity_and_renderer_numbers_are_not_derived_from_bus_index(self):
        s = self.load()
        route, = s.get_mixer_routes("Track")[0]["routes"]
        self.assertEqual((route["role"], route["bus_index"], route["route_index"],
                          route["object_index"], route["renderer_channel"], route["category"]),
                         ("object", 0, 9, 3, 29, "Group"))
        s = self.load(kind="dual")
        obj, bus = s.get_mixer_routes()[0]["routes"]
        self.assertEqual((obj["role"], obj["channels"], bus["role"]),
                         ("object", [75, 76], "bus"))
        s = self.load(kind="bed")
        bed, = s.get_mixer_routes()[0]["routes"]
        self.assertEqual((bed["role"], bed["renderer_channel"], bed["channels"]),
                         ("bed", 10, list(range(10))))
        with self.assertRaises(NotImplementedError):
            s.set_spatial_pan("Track", elevation=12)

    def test_mono_xyz_result_matches_an_independently_constructed_session(self):
        for kind, width in (("object", 1), ("large", 14)):
            s = self.load(kind=kind)
            r, = s.get_mixer_panners()
            self.assertEqual(len(r["routes"][0]["channels"]), width)
            self.assertEqual(s.set_spatial_pan("Track", x=-60, y=70, elevation=0), 0)
            self.assertEqual(s.set_spatial_pan("Track", x=45, y=-68, elevation=100), 1)
            s.save(self.output)
            self.assertEqual(self.output.read_bytes(), spatial_ptx(kind, 45, -68, 100))
            s = ProToolsSession(self.output)
            lanes = s.get_mixer_panners()[0]["lanes"]
            self.assertEqual(lanes[8]["snapshots"], [100, 100])
            self.assertEqual(lanes[0]["nodes"], [{"position": 0, "value": 45}])
            self.assertEqual(lanes[1]["nodes"], lanes[0]["nodes"])
            s.set_spatial_pan("Track", x=-60, y=70, elevation=0)
            s.save(self.output)
            self.assertEqual(self.output.read_bytes(), self.input.read_bytes())

    def test_linked_stereo_spatial_banks_update_together(self):
        for kind in ("modern", "dual", "wide"):
            s = self.load(kind=kind)
            if kind == "wide":
                s.set_spatial_pan("Track", y=-10, elevation=70)
                target = spatial_ptx(kind, y=-10, z=70)
            else:
                s.set_spatial_pan("Track", x=-25, y=10)
                target = spatial_ptx(kind, x=-25, y=10)
            s.save(self.output)
            self.assertEqual(self.output.read_bytes(), target)

    def test_no_partial_change_on_bad_second_bank_or_unverified_path(self):
        for opts, patch in ((dict(kind="wide", automated=True), dict(y=10)),
                            (dict(kind="dual", bad_mirror=True), dict(x=-75)),
                            (dict(kind="modern"), dict(elevation=90)),
                            (dict(kind="wide"), dict(x=-24)),
                            (dict(kind="modern"), dict(y=-10)),
                            (dict(), dict(elevation=101)), (dict(), dict(y=False)),
                            (dict(), dict(x=1.5)), (dict(), {})):
            s = self.load(**opts)
            with self.subTest(opts=opts, changes=patch), self.assertRaises(
                    (TypeError, ValueError, NotImplementedError)):
                s.set_spatial_pan("Track", **patch)
            s.save(self.output)
            self.assertEqual(self.output.read_bytes(), self.input.read_bytes())

    def test_route_and_channel_lists_are_verified_before_any_edit(self):
        for kind in ("object", "dual", "wide", "large"):
            with self.subTest(kind=kind):
                s = self.load(kind=kind, bad_route=True)
                with self.assertRaises(ValueError):
                    s.get_mixer_routes()
                with self.assertRaises(ValueError):
                    s.set_spatial_pan("Track", y=18)
                s.save(self.output)
                self.assertEqual(self.output.read_bytes(), self.input.read_bytes())

    def test_sparse_send_j_never_appears_as_a_or_the_main_output(self):
        s = self.load(old_send=9)
        send, = s.get_track_sends()
        self.assertEqual((send["slot"], send["destination"]), (9, "Send"))
        self.assertEqual(s.get_mixer_routes(send_slot=0), [])
        route, = s.get_mixer_routes(send_slot=9)[0]["routes"]
        self.assertEqual(route["destination"], "Send")
        self.assertEqual(s.get_mixer_panners(send_slot=9), [])
        with self.assertRaises(ValueError):
            s.set_track_send("Track", 0, level_db=-3)
        s.set_track_send("Track", 9, level_db=-3)
        self.assertEqual(s.get_track_sends()[0]["level_db"], -3)
        self.assertEqual(s.get_mixer_routes()[0]["routes"][0]["destination"], "A")
        s = self.load(old_send=10)
        with self.assertRaises(ValueError):
            s.get_track_sends()
