import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pt_api import PTBlock, ProToolsSession, _clone_pro_tools_wave, _publish_new_wave


def block(block_type, content_type, items):
    result = PTBlock(block_type, content_type, 1)
    result.items = items
    return result


def filename_record(filename, suffix=b"EVAW"):
    encoded = filename.encode("utf-8")
    return (
        b"\x02\x00\x00\x00\x00"
        + struct.pack("<I", len(encoded))
        + encoded
        + suffix
    )


def media_entry(
    umid,
    ordinal=1,
    production_layout=False,
    detail_header_length=None,
    time_reference=0,
):
    media_info = bytearray(31)
    media_info[22:31] = b"\x2a" + umid[16:24]
    if detail_header_length is None:
        detail_header_length = 142 if production_layout else 151
    detail_header = bytearray(detail_header_length)
    struct.pack_into("<I", detail_header, detail_header_length - 51, time_reference)
    detail_tail = bytearray(58)
    detail_tail[18:50] = umid[:32]
    detail = block(
        0x23,
        0x2106,
        [
            detail_header,
            block(0x01, 0x4301, [bytearray(32)]),
            detail_tail,
        ],
    )
    return block(
        0x09,
        0x1003,
        [
            bytearray(struct.pack("<I", ordinal)),
            block(0x02, 0x1001, [media_info]),
            block(0x02, 0x1033, []),
            detail,
            bytearray(4),
        ],
    )


def clip_definition(
    name,
    time_reference,
    virtual_source_offset=None,
    virtual_length=120_000,
    premiere_virtual_marker=None,
    source_flags=None,
):
    encoded = name.encode("utf-8")
    payload = bytearray(struct.pack("<I", len(encoded)) + encoded)
    if virtual_source_offset is None:
        payload.extend(b"\x00\x00\x30\x44\x00")
        payload.extend((48_000).to_bytes(3, "little"))
        payload.extend(bytearray(40))
        struct.pack_into("<I", payload, 4 + len(encoded) + 8, time_reference)
        struct.pack_into("<I", payload, 4 + len(encoded) + 12, time_reference)
    else:
        if virtual_source_offset == 0:
            flags = 0x0001
            source_width = 0
        elif virtual_source_offset <= 0xFFFF:
            flags = 0x2001
            source_width = 2
        elif virtual_source_offset <= 0xFFFFFF:
            flags = 0x3001
            source_width = 3
        else:
            flags = 0x4001
            source_width = 4
        if source_flags is not None:
            source_width_by_flags = {
                0x0000: 0,
                0x0001: 0,
                0x2000: 2,
                0x2001: 2,
                0x3000: 3,
                0x3001: 3,
                0x4001: 4,
            }
            flags = source_flags
            source_width = source_width_by_flags[flags]
        if virtual_length <= 0xFF:
            width_selector, length_width = 0x10, 1
        elif virtual_length <= 0xFFFF:
            width_selector, length_width = 0x20, 2
        elif virtual_length <= 0xFFFFFF:
            width_selector, length_width = 0x30, 3
        else:
            width_selector, length_width = 0x40, 4
        layout_marker = ((flags >> 8) & 0xF0) | 0x04
        if premiere_virtual_marker is not None:
            layout_marker = premiere_virtual_marker
        payload.extend(struct.pack("<H", flags))
        payload.extend(bytes((width_selector, layout_marker, 0x08)))
        payload.extend(virtual_source_offset.to_bytes(source_width, "little"))
        payload.extend(virtual_length.to_bytes(length_width, "little"))
        payload.extend(struct.pack("<I", time_reference + virtual_source_offset))
        payload.extend(bytearray(b"\xff" * 16 + b"\x00" * 20))
    identity = bytearray(48)
    identity[22] = 0xFF
    identity[23:39] = bytes(range(16))
    media_link = bytearray(104)
    media_link[96] = 0
    return block(
        0x0B,
        0x2629,
        [
            block(0x04, 0x2628, [payload]),
            identity,
            block(0x01, 0x4403, [block(0x00, 0x1000, [bytearray(1)]), bytearray(1)]),
            media_link,
        ],
    )


def timeline_event(start_samples):
    payload = bytearray(35)
    struct.pack_into("<I", payload, 2, 0)
    struct.pack_into("<Q", payload, 7, start_samples)
    payload[15] = 0x03
    return block(
        0x01,
        0x1050,
        [block(0x0A, 0x104F, [payload]), bytearray(b"\x00\x01\x01")],
    )


def make_session(
    start_samples=1_000,
    source_time_reference=None,
    catalog_labels=("SHARE TO NETWORK",),
    physical_count=1,
    virtual_source_offset=None,
    filename_record_suffix=b"EVAW",
    detail_header_length=None,
    premiere_virtual_marker=None,
    source_flags=None,
    virtual_length=120_000,
):
    if source_time_reference is None:
        source_time_reference = start_samples
    source_filename = "Audio 1_01.wav"
    umid = bytearray(64)
    umid[:32] = bytes.fromhex(
        "06 0a 2b 34 01 01 01 05 01 01 0f 10 13 00 00 00 "
        "d7 5f 80 b7 ef 34 80 00 c5 c5 cb 5a cc e1 3e 00"
    )
    physical_names = [source_filename]
    physical_names.extend(
        "Filler {0:03d}.wav".format(index)
        for index in range(2, physical_count + 1)
    )
    names = bytearray(
        struct.pack("<I", physical_count + len(catalog_labels) + 2)
    )
    names.extend(b"\x01")
    names.extend(struct.pack("<I", physical_count + len(catalog_labels) + 1))
    names.extend(struct.pack("<I", len(b"Audio Files")))
    names.extend(b"Audio Files")
    names.extend(bytearray(4))
    for physical_name in physical_names:
        names.extend(filename_record(physical_name, filename_record_suffix))
    names.extend(b"\x00\xff\xff\xff\xff")
    for depth, label in enumerate(catalog_labels, start=1):
        encoded_label = label.encode("utf-8")
        names.extend(struct.pack("<I", len(encoded_label)))
        names.extend(encoded_label)
        names.extend(bytes((depth, depth + 1, depth + 2, depth + 3)))
        names.extend(b"\x01")
        names.extend(struct.pack("<I", physical_count + depth))
    session_stem = b"relink_before"
    names.extend(struct.pack("<I", len(session_stem)))
    names.extend(session_stem)
    names.extend(bytearray(4))

    catalog = block(
        0x03,
        0x1004,
        [
            bytearray(struct.pack("<I", physical_count)),
            block(0x01, 0x103A, [names]),
            *(
                media_entry(
                    umid,
                    ordinal,
                    production_layout=virtual_source_offset is not None,
                    detail_header_length=detail_header_length,
                    time_reference=source_time_reference,
                )
                for ordinal in range(1, physical_count + 1)
            ),
            bytearray(4),
            block(0x01, 0x103A, [bytearray(4)]),
        ],
    )
    clip_list = block(
        0x01,
        0x262A,
        [
            bytearray(struct.pack("<I", 1)),
            clip_definition(
                "Audio 1_01",
                source_time_reference,
                virtual_source_offset=virtual_source_offset,
                virtual_length=virtual_length,
                premiere_virtual_marker=premiere_virtual_marker,
                source_flags=source_flags,
            ),
        ],
    )
    track_name = b"Audio 1"
    playlist_header = bytearray(struct.pack("<I", len(track_name)) + track_name)
    playlist_header.extend(struct.pack("<I", 1))
    playlist = block(
        0x03,
        0x1052,
        [playlist_header, timeline_event(start_samples)],
    )
    track_map = block(
        0x01,
        0x1054,
        [bytearray(struct.pack("<I", 1)), playlist],
    )

    session = ProToolsSession.__new__(ProToolsSession)
    session.is_bigendian = False
    session.sample_rate = 48_000
    session.frame_rate_enum = 0x01
    session.root_items = [catalog, clip_list, track_map]
    session._removed_offsets = []
    return session, bytes(umid)


def riff_chunk(chunk_id, payload):
    result = bytearray(chunk_id + struct.pack("<I", len(payload)) + payload)
    if len(payload) & 1:
        result.append(0)
    return result


def write_pro_tools_wave(
    path,
    stem,
    umid,
    time_reference=1_000,
    production_regn=False,
):
    bext = bytearray(412)
    bext[256:265] = b"Pro Tools"
    bext[288:300] = b"SOURCE000001"
    bext[320:330] = b"2026-07-15"
    bext[330:338] = b"12:00:00"
    struct.pack_into("<Q", bext, 338, time_reference)
    bext[348:412] = umid
    minf = bytearray(16)
    regn = bytearray(92)
    regn[11:20] = b"\x2a" + umid[16:24]
    encoded_stem = stem.encode("utf-8")
    regn[60] = len(encoded_stem)
    regn[61:61 + len(encoded_stem)] = encoded_stem
    struct.pack_into("<Q", regn, 44, 0 if production_regn else time_reference)
    struct.pack_into("<Q", regn, 52, time_reference)
    if not production_regn:
        regn[76:80] = b"\x10\x20\x30\x40"
        regn[84:88] = b"\x10\x20\x30\x40"
    compact_umid = bytearray(24)
    compact_umid[7:16] = b"\x2a" + umid[16:24]
    body = bytearray(b"WAVE")
    body.extend(
        riff_chunk(
            b"fmt ",
            struct.pack("<HHIIHH", 1, 1, 48_000, 96_000, 2, 16),
        )
    )
    body.extend(riff_chunk(b"bext", bext))
    body.extend(riff_chunk(b"minf", minf))
    body.extend(riff_chunk(b"regn", regn))
    body.extend(riff_chunk(b"umid", compact_umid))
    body.extend(riff_chunk(b"data", b"\x01\x02\x03\x04"))
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)


def write_pcm_wave(path, data, sample_rate=48_000, channels=1, bits=16):
    block_align = channels * (bits // 8)
    body = bytearray(b"WAVE")
    body.extend(
        riff_chunk(
            b"fmt ",
            struct.pack(
                "<HHIIHH",
                1,
                channels,
                sample_rate,
                sample_rate * block_align,
                block_align,
                bits,
            ),
        )
    )
    body.extend(riff_chunk(b"data", data))
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)


def read_chunk(path, wanted):
    data = path.read_bytes()
    position = 12
    while position + 8 <= len(data):
        chunk_id = data[position:position + 4]
        size = struct.unpack_from("<I", data, position + 4)[0]
        payload = data[position + 8:position + 8 + size]
        if chunk_id == wanted:
            return payload
        position += 8 + size + (size & 1)
    raise AssertionError(f"Missing chunk {wanted!r}")


class RelinkTests(unittest.TestCase):
    def test_relink_matches_in_samples_but_never_rewrites_read_only_placements(self):
        from tests.test_tempo_gain_170 import make_musical_session

        for profile in ("tick", "alternate", "loop", "old"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as directory:
                session, umid = make_session()
                event = session.root_items[2].items[1].items[1]
                event.block_type = 3
                data = event.items[0].items[0]
                if profile == "tick":
                    session.root_items.extend(make_musical_session().root_items)
                    struct.pack_into("<Q", data, 7, (1 << 62) + 10**12 + 40_000)
                elif profile == "alternate":
                    data[15] = 1
                elif profile == "old":
                    event.block_type = 2
                    event.items[1].pop()
                else:
                    data[19:29] = bytes.fromhex("015a02003b0000002b24")
                    data.extend(bytes(66))
                before = [b.to_bytes()[0] for b in session.root_items]
                row, = session.get_timeline_clips(False)
                self.assertEqual(row["start_samples"], 1000)
                args = ("Audio 1", "Audio 1_01", row["start_samples"])
                status = session.get_relink_write_status(*args)
                self.assertFalse(status["supported"])
                self.assertEqual(status["code"], "unsupported_placement")
                source = Path(directory) / "Audio 1_01.wav"
                destination = Path(directory) / "Audio 1_02.wav"
                write_pro_tools_wave(source, source.stem, umid)
                with self.assertRaises(NotImplementedError):
                    session.relink_clip(*args, destination.stem, source, destination)
                self.assertFalse(destination.exists())
                self.assertEqual([b.to_bytes()[0] for b in session.root_items], before)

    def test_unrelated_alternate_placement_stays_byte_identical_during_relink(self):
        session, umid = make_session()
        playlist = session.root_items[2].items[1]
        extra = timeline_event(60_000)
        extra.block_type = 3
        extra.items[0].items[0][15] = 1
        playlist.items.append(extra)
        struct.pack_into("<I", playlist.items[0], 4 + len(b"Audio 1"), 2)
        before = extra.to_bytes()[0]
        args = ("Audio 1", "Audio 1_01", 1000)
        self.assertTrue(session.get_relink_write_status(*args)["supported"])
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "Audio 1_01.wav"
            destination = Path(directory) / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, umid)
            session.relink_clip(*args, destination.stem, source, destination)
        self.assertEqual(extra.to_bytes()[0], before)
        self.assertEqual([row["clip_name"] for row in session.get_timeline_clips()],
                         ["Audio 1_02", "Audio 1_01"])

    def test_concurrent_wav_creation_does_not_overwrite_or_retarget(self):
        session, umid = make_session(source_time_reference=800)
        before = [item.to_bytes()[0] for item in session.root_items]
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "Audio 1_01.wav"
            target = Path(folder) / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, umid, time_reference=800)
            original = source.read_bytes()

            def clone_then_compete(*args):
                result = _clone_pro_tools_wave(*args)
                target.write_bytes(b"another process")
                return result

            with patch("pt_api._clone_pro_tools_wave", side_effect=clone_then_compete):
                with self.assertRaises(FileExistsError):
                    session.relink_clip("Audio 1", source.stem, 1000, target.stem, source, target)
            self.assertEqual(target.read_bytes(), b"another process")
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual({source, target}, set(Path(folder).iterdir()))
        self.assertEqual(before, [item.to_bytes()[0] for item in session.root_items])
        self.assertEqual(session._removed_offsets, [])

    def test_new_definition_cannot_reuse_the_original_clip_name(self):
        session, umid = make_session(source_time_reference=800)
        before = [item.to_bytes()[0] for item in session.root_items]
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "Audio 1_01.wav"
            target = Path(folder) / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, umid, time_reference=800)
            with patch("pt_api._clone_pro_tools_wave") as clone:
                with self.assertRaisesRegex(ValueError, "already exists"):
                    session.relink_clip("Audio 1", source.stem, 1000, source.stem, source, target)
                clone.assert_not_called()
            self.assertEqual([source], list(Path(folder).iterdir()))
        self.assertEqual(before, [item.to_bytes()[0] for item in session.root_items])

    def test_posix_new_wav_uses_exclusive_publish_and_never_falls_back_to_replace(self):
        with patch("pt_api.os") as filesystem:
            filesystem.name = "posix"
            filesystem.link.side_effect = FileExistsError
            with self.assertRaises(FileExistsError):
                _publish_new_wave("prepared", "final")
            filesystem.link.assert_called_once_with("prepared", "final")
            filesystem.replace.assert_not_called()
            filesystem.rename.assert_not_called()
            filesystem.unlink.assert_not_called()

    def test_cleanup_failure_after_successful_link_does_not_report_failed_publish(self):
        with patch("pt_api.os") as filesystem:
            filesystem.name = "posix"
            filesystem.unlink.side_effect = PermissionError
            with self.assertLogs("pt_api", level="WARNING"):
                _publish_new_wave("prepared", "final")
            filesystem.link.assert_called_once_with("prepared", "final")
            filesystem.unlink.assert_called_once_with("prepared")

    def test_media_blockers_are_rejected_before_attempting_wav_clone(self):
        for defect in ("virtual173", "zero181", "identity", "sentinel", "short_info",
                       "short_tail", "duplicate_tail", "reversed", "counters"):
            with self.subTest(defect=defect), tempfile.TemporaryDirectory() as directory:
                session, umid = make_session(
                    source_time_reference=800,
                    virtual_source_offset=0 if defect == "zero181" else 100,
                    detail_header_length={"virtual173": 173, "zero181": 181}.get(defect),
                )
                cat, entries, names, _, _ = session._validated_physical_audio_catalog()
                identity = session._root_blocks(0x262a)[0].get_all_blocks(0x2629)[0].items[1]
                detail = entries[0].get_all_blocks(0x2106)[0]
                if defect == "identity":
                    identity[0] = 3
                elif defect == "sentinel":
                    identity[22] = 0
                elif defect == "short_info":
                    cat.get_all_blocks(0x1001)[0].items[0].pop()
                elif defect == "short_tail":
                    detail.items[-1].pop()
                elif defect == "duplicate_tail":
                    detail.items.append(bytes(58))
                elif defect == "reversed":
                    detail.items.reverse()
                elif defect == "counters":
                    names.items[0][0] += 1
                args = ("Audio 1", "Audio 1_01", 1000)
                before = [item.to_bytes()[0] for item in session.root_items]
                self.assertFalse(session.get_relink_write_status(*args)["supported"])
                source = Path(directory) / "Audio 1_01.wav"
                destination = Path(directory) / "Audio 1_02.wav"
                write_pro_tools_wave(source, source.stem, umid, time_reference=800)
                wav = source.read_bytes()
                with patch("pt_api._clone_pro_tools_wave") as clone:
                    with self.assertRaises(ValueError):
                        session.relink_clip(*args, "Audio 1_02", source, destination)
                    clone.assert_not_called()
                self.assertEqual([source], list(Path(directory).iterdir()))
                self.assertEqual(source.read_bytes(), wav)
                self.assertEqual([item.to_bytes()[0] for item in session.root_items], before)

    def test_preflight_never_advertises_unwritable_reference_geometry(self):
        for case in ("no_virtual_field", "truncated", "negative", "overflow",
                     "before_source", "late", "root_mismatch", "nonflat"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                start = {"late": 2**32, "before_source": 99, "overflow": 0xffffffff}.get(case, 1000)
                session, umid = make_session(
                    start_samples=start, source_time_reference=800,
                    virtual_source_offset=None if case == "root_mismatch" else 100)
                block = session._root_blocks(0x262a)[0].get_all_blocks(0x2628)[0]
                raw = block.items[0]
                a = 4 + struct.unpack_from("<I", raw)[0]
                # Widths in this fixture: UInt16 offset + UInt24 length.
                if case == "no_virtual_field": raw[a + 4] = 0
                elif case == "truncated": del raw[a + 13:]
                elif case == "negative": struct.pack_into("<I", raw, a + 10, 799)
                elif case == "overflow": struct.pack_into("<I", raw, a + 10, 901)
                elif case == "root_mismatch": raw[a + 8] ^= 1
                elif case == "nonflat": block.items.append(bytearray(1))
                before = [item.to_bytes()[0] for item in session.root_items]
                args = ("Audio 1", "Audio 1_01", start)
                status = session.get_relink_write_status(*args)
                self.assertFalse(status["supported"])
                self.assertEqual([item.to_bytes()[0] for item in session.root_items], before)
                source = Path(directory) / "Audio 1_01.wav"
                destination = Path(directory) / "Audio 1_02.wav"
                write_pro_tools_wave(source, source.stem, umid, time_reference=800)
                original_wav = source.read_bytes()
                with self.assertRaises((ValueError, OverflowError)):
                    session.relink_clip(*args, "Audio 1_02", source, destination)
                self.assertFalse(destination.exists())
                self.assertEqual(source.read_bytes(), original_wav)
                self.assertEqual([item.to_bytes()[0] for item in session.root_items], before)

    def test_zero_offset_virtual_clip_still_requires_verified_media(self):
        for size, expected in ((151, True), (173, False)):
            s, _ = make_session(virtual_source_offset=0, detail_header_length=size)
            status = s.get_relink_write_status("Audio 1", "Audio 1_01", 1000)
            self.assertEqual(status["supported"], expected)
            self.assertEqual(status["code"], "not_virtual_media" if expected else "premiere_virtual_media")

    def test_preflight_bad_catalogue_or_identity_returns_negative_status(self):
        for case in ("count", "identity", "ordinal", "unknown_header"):
            s, _ = make_session(virtual_source_offset=120)
            cat = s._root_blocks(0x1004)[0]
            if case == "count": cat.items[0][0] += 1
            elif case == "ordinal": cat.get_all_blocks(0x1003)[0].items[0][0] += 1
            elif case == "identity": s._root_blocks(0x262a)[0].get_all_blocks(0x2629)[0].items[1].pop()
            elif case == "unknown_header":
                payload = s._root_blocks(0x262a)[0].get_all_blocks(0x2628)[0].items[0]
                payload[4 + struct.unpack_from("<I", payload)[0] + 2] = 0xff
            before = [item.to_bytes()[0] for item in s.root_items]
            self.assertFalse(s.get_relink_write_status("Audio 1", "Audio 1_01", 1000)["supported"], case)
            self.assertEqual([item.to_bytes()[0] for item in s.root_items], before)

    def test_uint8_reader_extension_does_not_authorize_relink(self):
        session, umid = make_session(virtual_source_offset=100)
        raw = session._root_blocks(0x262a)[0].get_all_blocks(0x2628)[0].items[0]
        a = 4 + struct.unpack_from('<I', raw)[0]
        struct.pack_into('<H', raw, a, 0x1001)
        raw[a + 3] = 0x44
        del raw[a + 6]  # Convert the fixture's UInt16 offset 100 to UInt8.
        original_tree = [item.to_bytes()[0] for item in session.root_items]
        status = session.get_relink_write_status('Audio 1', 'Audio 1_01', 1000)
        self.assertFalse(status['supported'])
        self.assertEqual(status['code'], 'unsupported_clip_layout')
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'Audio 1_01.wav'
            destination = Path(directory) / 'Audio 1_02.wav'
            write_pro_tools_wave(source, source.stem, umid)
            source_bytes = source.read_bytes()
            with self.assertRaisesRegex(ValueError, 'verified root or production-virtual'):
                session.relink_clip('Audio 1', 'Audio 1_01', 1000,
                                   'Audio 1_02', source, destination)
            self.assertFalse(destination.exists())
            self.assertEqual(source.read_bytes(), source_bytes)
        self.assertEqual([item.to_bytes()[0] for item in session.root_items], original_tree)

    def test_relink_reassembles_false_block_inside_1001_identity(self):
        session, source_umid = make_session()
        _, media_entries, _, _, _ = session._validated_physical_audio_catalog()
        media_info = next(
            child for child in media_entries[0].items
            if isinstance(child, PTBlock) and child.content_type == 0x1001
        )
        payload = bytearray(media_info.items[0])
        false_block = PTBlock(0x06, 0x0000, 0)
        false_block.items = []
        serialized, _ = false_block.to_bytes(False, 0)
        self.assertEqual(len(serialized), 7)
        payload[7:14] = serialized
        media_info.items = [payload[:7], false_block, payload[14:]]

        with tempfile.TemporaryDirectory() as directory:
            audio_dir = Path(directory)
            source = audio_dir / "Audio 1_01.wav"
            destination = audio_dir / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, source_umid)

            session.relink_clip(
                "Audio 1",
                "Audio 1_01",
                1_000,
                "Audio 1_02",
                source,
                destination,
            )

            _, updated_entries, _, _, _ = (
                session._validated_physical_audio_catalog()
            )
            cloned_info = next(
                child for child in updated_entries[-1].items
                if isinstance(child, PTBlock) and child.content_type == 0x1001
            )
            self.assertEqual(len(cloned_info.items), 1)
            self.assertEqual(len(cloned_info.items[0]), 31)

    def test_relink_preserves_zero_filename_record_suffix_variant(self):
        session, source_umid = make_session(
            filename_record_suffix=b"\x00" * 4,
        )
        with tempfile.TemporaryDirectory() as directory:
            audio_dir = Path(directory)
            source = audio_dir / "Audio 1_01.wav"
            destination = audio_dir / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, source_umid)

            session.relink_clip(
                "Audio 1",
                "Audio 1_01",
                1_000,
                "Audio 1_02",
                source,
                destination,
            )

            _, entries, name_block, names, insertion_offset = (
                session._validated_physical_audio_catalog()
            )
            self.assertEqual(len(entries), 2)
            self.assertEqual(names, ["Audio 1_01.wav", "Audio 1_02.wav"])
            self.assertEqual(
                name_block.items[0][insertion_offset - 4:insertion_offset],
                b"\x00" * 4,
            )

    def test_relink_clones_media_and_retargets_only_the_requested_placement(self):
        session, source_umid = make_session(source_time_reference=800)
        with tempfile.TemporaryDirectory() as directory:
            audio_dir = Path(directory)
            source = audio_dir / "Audio 1_01.wav"
            destination = audio_dir / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, source_umid, time_reference=800)

            result = session.relink_clip(
                "Audio 1",
                "Audio 1_01",
                1_000,
                "REGION TWO",
                source,
                destination,
            )

            self.assertEqual(result["clip_id"], 1)
            self.assertEqual(result["physical_index"], 1)
            self.assertTrue(destination.exists())
            self.assertEqual(read_chunk(source, b"data"), read_chunk(destination, b"data"))
            source_bext = read_chunk(source, b"bext")
            destination_bext = read_chunk(destination, b"bext")
            self.assertNotEqual(source_bext[348:412], destination_bext[348:412])
            self.assertEqual(source_bext[288:294], destination_bext[288:294])
            self.assertNotEqual(source_bext[294:298], destination_bext[294:298])
            self.assertEqual(source_bext[298:320], destination_bext[298:320])
            self.assertEqual(
                struct.unpack_from("<Q", destination_bext, 338)[0],
                1_000,
            )
            destination_regn = read_chunk(destination, b"regn")
            self.assertEqual(struct.unpack_from("<Q", destination_regn, 44)[0], 1_000)
            self.assertEqual(struct.unpack_from("<Q", destination_regn, 52)[0], 1_000)
            self.assertEqual(destination_regn[76:80], destination_regn[84:88])
            self.assertNotEqual(destination_regn[76:80], b"\x10\x20\x30\x40")
            self.assertEqual(len(session.get_clips()), 2)
            timeline = session.get_timeline_clips(include_fades=False)
            self.assertEqual(timeline[0]["clip_name"], "REGION TWO")
            self.assertEqual(timeline[0]["physical_filename"], "Audio 1_02.wav")
            clip_list = session._root_blocks(0x262A)[0]
            definitions = [
                item for item in clip_list.items
                if isinstance(item, PTBlock) and item.content_type == 0x2629
            ]
            new_name_block = next(
                item for item in definitions[1].items
                if isinstance(item, PTBlock) and item.content_type == 0x2628
            )
            new_payload = new_name_block.items[0]
            timestamp_offset = 4 + len(b"REGION TWO") + 8
            self.assertEqual(
                struct.unpack_from("<II", new_payload, timestamp_offset),
                (1_000, 1_000),
            )
            new_identity = next(
                item for item in definitions[1].items
                if isinstance(item, (bytes, bytearray)) and len(item) == 48
            )
            self.assertEqual(new_identity[22], 0xFF)
            self.assertNotEqual(new_identity[23:39], bytes(range(16)))
            new_media_entry = [
                item for item in session._root_blocks(0x1004)[0].items
                if isinstance(item, PTBlock) and item.content_type == 0x1003
            ][1]
            detail = next(
                item for item in new_media_entry.items
                if isinstance(item, PTBlock) and item.content_type == 0x2106
            )
            detail_header = next(
                item for item in detail.items
                if isinstance(item, (bytes, bytearray)) and len(item) == 151
            )
            self.assertEqual(struct.unpack_from("<I", detail_header, 100)[0], 1_000)
            first_filetime = struct.unpack_from("<Q", detail_header, 29)[0]
            second_filetime = struct.unpack_from("<Q", detail_header, 105)[0]
            self.assertEqual(first_filetime % 10_000_000, 0)
            self.assertEqual(second_filetime, first_filetime - 10_000_000)
            _, _, updated_names, _, insertion_offset = (
                session._validated_physical_audio_catalog()
            )
            counter_offsets = session._decode_1004_catalog_trailer(
                updated_names.items[0], insertion_offset, 2
            )
            self.assertEqual(
                [
                    struct.unpack_from("<I", updated_names.items[0], offset)[0]
                    for offset in counter_offsets
                ],
                [3],
            )

    def test_relink_preserves_a_variable_2106_prefix(self):
        session, source_umid = make_session(
            source_time_reference=800,
            detail_header_length=173,
        )
        source_detail = next(
            item for item in session._root_blocks(0x1004)[0].items
            if isinstance(item, PTBlock) and item.content_type == 0x1003
        )
        source_detail = next(
            item for item in source_detail.items
            if isinstance(item, PTBlock) and item.content_type == 0x2106
        )
        source_header = next(
            item for item in source_detail.items
            if isinstance(item, (bytes, bytearray)) and len(item) == 173
        )
        source_header[48:80] = b"Adobe Premiere Pro 2025.0 (Mac)!"
        preserved_prefix = bytes(source_header[48:80])

        with tempfile.TemporaryDirectory() as directory:
            audio_dir = Path(directory)
            source = audio_dir / "Audio 1_01.wav"
            destination = audio_dir / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, source_umid, time_reference=800)

            session.relink_clip(
                "Audio 1",
                "Audio 1_01",
                1_000,
                "REGION TWO",
                source,
                destination,
            )

        new_media = [
            item for item in session._root_blocks(0x1004)[0].items
            if isinstance(item, PTBlock) and item.content_type == 0x1003
        ][1]
        detail = next(
            item for item in new_media.items
            if isinstance(item, PTBlock) and item.content_type == 0x2106
        )
        header = next(
            item for item in detail.items
            if isinstance(item, (bytes, bytearray)) and len(item) == 173
        )
        self.assertEqual(bytes(header[48:80]), preserved_prefix)
        self.assertEqual(
            struct.unpack_from("<I", header, len(header) - 51)[0], 1_000
        )

    def test_relink_write_status_skips_variable_header_virtual_media(self):
        session, _ = make_session(
            start_samples=1_000_000,
            source_time_reference=800,
            virtual_source_offset=120_000,
            detail_header_length=173,
            premiere_virtual_marker=0x04,
        )

        status = session.get_relink_write_status(
            "Audio 1",
            "Audio 1_01",
            1_000_000,
        )

        self.assertFalse(status["supported"])
        self.assertEqual(status["code"], "premiere_virtual_media")
        self.assertEqual(status["detail_header_length"], 173)

    def test_relink_write_status_accepts_verified_virtual_media(self):
        session, _ = make_session(
            start_samples=1_000_000,
            source_time_reference=800,
            virtual_source_offset=120_000,
            premiere_virtual_marker=0x84,
        )

        status = session.get_relink_write_status(
            "Audio 1",
            "Audio 1_01",
            1_000_000,
        )

        self.assertTrue(status["supported"])
        self.assertEqual(status["code"], "verified_virtual_media")

    def test_relink_write_status_validates_production_parent_media(self):
        for source_offset, source_flags in (
            (0, 0x0000),
            (12_000, 0x2000),
            (120_000, 0x3000),
        ):
            with self.subTest(
                source_offset=source_offset, source_flags=hex(source_flags)
            ):
                session, _ = make_session(
                    start_samples=1_000_000,
                    source_time_reference=800,
                    virtual_source_offset=source_offset,
                    source_flags=source_flags,
                )
                status = session.get_relink_write_status(
                    "Audio 1",
                    "Audio 1_01",
                    1_000_000,
                )
                self.assertTrue(status["supported"])
                self.assertEqual(status["code"], "verified_virtual_media")

    def test_timeline_reader_ignores_a_dangling_audio_event_without_mutation(self):
        session, _ = make_session()
        playlist = session._root_blocks(0x1054)[0].items[1]
        ghost = timeline_event(2_000)
        payload = ghost.items[0].items[0]
        struct.pack_into("<I", payload, 2, 1)
        ghost.items[1] = bytearray(b"\x01\x01\x01")
        playlist.items.append(ghost)
        header = bytearray(playlist.items[0])
        struct.pack_into("<I", header, 4 + len(b"Audio 1"), 2)
        playlist.items[0] = header
        before = repr(session.root_items)

        timeline = session.get_timeline_clips(include_fades=False)

        self.assertEqual(len(timeline), 1)
        self.assertEqual(repr(session.root_items), before)

    def test_hidden_dangling_event_cannot_be_purged_or_reactivated_by_relink(self):
        session, umid = make_session()
        ghost = timeline_event(2000)
        struct.pack_into("<I", ghost.items[0].items[0], 2, 1)
        session.root_items.append(block(1, 0x2428, [ghost]))
        args = ("Audio 1", "Audio 1_01", 1000)
        before = [item.to_bytes()[0] for item in session.root_items]
        self.assertFalse(session.get_relink_write_status(*args)["supported"])
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "Audio 1_01.wav"
            destination = Path(directory) / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, umid)
            with self.assertRaisesRegex(ValueError, "dangling audio event"):
                session.relink_clip(*args, "Audio 1_02", source, destination)
            self.assertFalse(destination.exists())
        self.assertEqual([item.to_bytes()[0] for item in session.root_items], before)

    def test_relink_never_purges_or_retargets_a_terminal_type_03_fade(self):
        session, umid = make_session()
        playlist = session._root_blocks(0x1054)[0].items[1]
        fade = timeline_event(49_000)
        fade.block_type = 3
        struct.pack_into("<I", fade.items[0].items[0], 2, 1)
        fade.items[1] = bytearray(b"\x01\x01\x01")
        before = fade.to_bytes()[0]
        playlist.items.append(fade)
        struct.pack_into("<I", playlist.items[0], 4 + len(b"Audio 1"), 2)
        out = bytes.fromhex("000000000022000080258025020100000000000000000000000000")
        session.root_items.append(block(1, 0x2630, [
            struct.pack("<I", 2), block(2, 0x262F, [bytes(22)]), block(2, 0x262F, [out])
        ]))
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "Audio 1_01.wav"
            destination = Path(directory) / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, umid)
            session.relink_clip("Audio 1", source.stem, 1000, destination.stem,
                                source, destination)
        self.assertIn(fade, playlist.items)
        self.assertEqual(fade.to_bytes()[0], before)
        rows = session.get_timeline_clips()
        self.assertEqual([(r["clip_name"], r["is_fade"], r["end_samples"]) for r in rows],
                         [("Audio 1_02", False, 49_000), ("Audio 1_02", True, 49_000)])
        self.assertEqual(len(session.get_timeline_clips(False)), 1)

    def test_relink_removes_a_dangling_event_before_its_id_can_be_reused(self):
        session, source_umid = make_session(source_time_reference=800)
        playlist = session._root_blocks(0x1054)[0].items[1]
        ghost = timeline_event(2_000)
        struct.pack_into("<I", ghost.items[0].items[0], 2, 1)
        ghost.items[1] = bytearray(b"\x01\x01\x01")
        playlist.items.append(ghost)
        header = bytearray(playlist.items[0])
        struct.pack_into("<I", header, 4 + len(b"Audio 1"), 2)
        playlist.items[0] = header

        with tempfile.TemporaryDirectory() as directory:
            audio_dir = Path(directory)
            source = audio_dir / "Audio 1_01.wav"
            destination = audio_dir / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, source_umid, time_reference=800)
            session.relink_clip(
                "Audio 1",
                "Audio 1_01",
                1_000,
                "Audio 1_02",
                source,
                destination,
            )

        timeline = session.get_timeline_clips(include_fades=False)
        self.assertEqual([item["clip_name"] for item in timeline], ["Audio 1_02"])
        self.assertNotIn(ghost, playlist.items)
        self.assertEqual(
            struct.unpack_from("<I", playlist.items[0], 4 + len(b"Audio 1"))[0],
            1,
        )

    def test_relink_supports_environment_independent_multilevel_catalog(self):
        session, source_umid = make_session(
            catalog_labels=("VIDEO", "Exports", "test ottoalign")
        )
        with tempfile.TemporaryDirectory() as directory:
            audio_dir = Path(directory)
            source = audio_dir / "Audio 1_01.wav"
            destination = audio_dir / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, source_umid)

            session.relink_clip(
                "Audio 1",
                "Audio 1_01",
                1_000,
                "Audio 1_02",
                source,
                destination,
            )

            _, _, updated_names, names, insertion_offset = (
                session._validated_physical_audio_catalog()
            )
            counter_offsets = session._decode_1004_catalog_trailer(
                updated_names.items[0], insertion_offset, 2
            )
            self.assertEqual(names, ["Audio 1_01.wav", "Audio 1_02.wav"])
            self.assertEqual(
                [
                    struct.unpack_from("<I", updated_names.items[0], offset)[0]
                    for offset in counter_offsets
                ],
                [3, 4, 5],
            )
            self.assertTrue(destination.exists())

    def test_relink_writes_a_uint32_physical_media_index(self):
        session, source_umid = make_session(physical_count=256)
        with tempfile.TemporaryDirectory() as directory:
            audio_dir = Path(directory)
            source = audio_dir / "Audio 1_01.wav"
            destination = audio_dir / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, source_umid)

            result = session.relink_clip(
                "Audio 1",
                "Audio 1_01",
                1_000,
                "Audio 1_02",
                source,
                destination,
            )

            self.assertEqual(result["physical_index"], 256)
            clip_list = session._root_blocks(0x262A)[0]
            definitions = [
                item for item in clip_list.items
                if isinstance(item, PTBlock) and item.content_type == 0x2629
            ]
            media_link = next(
                item for item in definitions[-1].items
                if isinstance(item, (bytes, bytearray)) and len(item) == 104
            )
            self.assertEqual(struct.unpack_from("<I", media_link, 96)[0], 256)
            (_, _, identity), _ = session._validated_2629_fixed_records(definitions[-1])
            self.assertEqual(struct.unpack_from("<I", identity)[0], 256)
            self.assertEqual(
                session.get_timeline_clips(include_fades=False)[0][
                    "physical_filename"
                ],
                "Audio 1_02.wav",
            )

    def test_relink_reassembles_a_false_block_inside_fixed_identity(self):
        session, source_umid = make_session()
        definition = next(
            item for item in session._root_blocks(0x262A)[0].items
            if isinstance(item, PTBlock) and item.content_type == 0x2629
        )
        identity = bytearray(definition.items[1])
        false_header = PTBlock(0x00AB, 0, 0)
        definition.items[1:2] = [
            identity[:37],
            false_header,
            identity[44:],
        ]

        with tempfile.TemporaryDirectory() as directory:
            audio_dir = Path(directory)
            source = audio_dir / "Audio 1_01.wav"
            destination = audio_dir / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, source_umid)

            result = session.relink_clip(
                "Audio 1",
                "Audio 1_01",
                1_000,
                "Audio 1_02",
                source,
                destination,
            )

            self.assertEqual(result["physical_filename"], "Audio 1_02.wav")
            self.assertTrue(destination.exists())
            cloned = [
                item for item in session._root_blocks(0x262A)[0].items
                if isinstance(item, PTBlock) and item.content_type == 0x2629
            ][-1]
            self.assertEqual(
                [
                    len(item) for item in cloned.items
                    if isinstance(item, (bytes, bytearray))
                ],
                [48, 104],
            )

    def test_relink_can_install_compatible_rendered_pcm(self):
        session, source_umid = make_session()
        with tempfile.TemporaryDirectory() as directory:
            audio_dir = Path(directory)
            source = audio_dir / "Audio 1_01.wav"
            replacement = audio_dir / "render.wav"
            destination = audio_dir / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, source_umid)
            write_pcm_wave(replacement, b"\x10\x20\x30\x40")

            session.relink_clip(
                "Audio 1",
                "Audio 1_01",
                1_000,
                "Audio 1_02",
                source,
                destination,
                replacement_audio_path=replacement,
            )

            self.assertEqual(read_chunk(source, b"data"), b"\x01\x02\x03\x04")
            self.assertEqual(
                read_chunk(destination, b"data"),
                b"\x10\x20\x30\x40",
            )

    def test_incompatible_rendered_pcm_rolls_back_relink(self):
        session, source_umid = make_session()
        with tempfile.TemporaryDirectory() as directory:
            audio_dir = Path(directory)
            source = audio_dir / "Audio 1_01.wav"
            replacement = audio_dir / "render.wav"
            destination = audio_dir / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, source_umid)
            write_pcm_wave(replacement, b"\x10\x20", sample_rate=44_100)

            with self.assertRaisesRegex(ValueError, "PCM format"):
                session.relink_clip(
                    "Audio 1",
                    "Audio 1_01",
                    1_000,
                    "Audio 1_02",
                    source,
                    destination,
                    replacement_audio_path=replacement,
                )

            self.assertFalse(destination.exists())
            self.assertEqual(len(session.get_clips()), 1)

    def test_relink_preserves_verified_production_virtual_clip_geometry(self):
        for source_offset, premiere_marker, source_flags, virtual_length in (
            (0, None, None, 120_000),
            (120_000, None, None, 120_000),
            (120_000, 0x04, None, 120_000),
            (120_000, 0x84, None, 120_000),
            (0, None, 0x0000, 120_000),
            (12_000, None, 0x2000, 120_000),
            (120_000, None, 0x3000, 120_000),
            (97_001, 0x44, 0x3000, 18_018),
        ):
            with self.subTest(
                source_offset=source_offset,
                premiere_marker=premiere_marker,
                source_flags=source_flags,
                virtual_length=virtual_length,
            ):
                session, source_umid = make_session(
                    start_samples=1_000_000,
                    source_time_reference=800,
                    virtual_source_offset=source_offset,
                    premiere_virtual_marker=premiere_marker,
                    source_flags=source_flags,
                    virtual_length=virtual_length,
                )
                source_definition = [
                    item for item in session._root_blocks(0x262A)[0].items
                    if isinstance(item, PTBlock) and item.content_type == 0x2629
                ][0]
                source_name_block = next(
                    item for item in source_definition.items
                    if isinstance(item, PTBlock) and item.content_type == 0x2628
                )
                source_payload = bytes(source_name_block.items[0])
                source_name_length = struct.unpack_from("<I", source_payload, 0)[0]
                source_tail = source_payload[4 + source_name_length:]
                source_info = session._decode_audio_clip_payload(source_payload)
                source_width = {
                    0x0000: 0,
                    0x0001: 0,
                    0x2000: 2,
                    0x2001: 2,
                    0x3000: 3,
                    0x3001: 3,
                    0x4001: 4,
                }[source_info["flags"]]
                length_width = {
                    0x10: 1,
                    0x20: 2,
                    0x30: 3,
                    0x40: 4,
                }[source_tail[2]]
                embedded_offset = 5 + source_width + length_width
                source_embedded_reference = struct.unpack_from(
                    "<I", source_tail, embedded_offset
                )[0]

                with tempfile.TemporaryDirectory() as directory:
                    audio_dir = Path(directory)
                    source = audio_dir / "Audio 1_01.wav"
                    destination = audio_dir / "Audio 1_02.wav"
                    write_pro_tools_wave(
                        source,
                        source.stem,
                        source_umid,
                        time_reference=800,
                    )

                    self.assertTrue(
                        session.get_relink_write_status(
                            "Audio 1", "Audio 1_01", 1_000_000
                        )["supported"]
                    )

                    session.relink_clip(
                        "Audio 1",
                        "Audio 1_01",
                        1_000_000,
                        "Audio 1_02",
                        source,
                        destination,
                    )

                    definitions = [
                        item for item in session._root_blocks(0x262A)[0].items
                        if isinstance(item, PTBlock)
                        and item.content_type == 0x2629
                    ]
                    new_name_block = next(
                        item for item in definitions[-1].items
                        if isinstance(item, PTBlock)
                        and item.content_type == 0x2628
                    )
                    new_payload = bytes(new_name_block.items[0])
                    new_name_length = struct.unpack_from("<I", new_payload, 0)[0]
                    expected_tail = bytearray(source_tail)
                    struct.pack_into(
                        "<I",
                        expected_tail,
                        embedded_offset,
                        (1_000_000 - source_offset)
                        + (source_embedded_reference - 800),
                    )
                    self.assertEqual(
                        new_payload[4 + new_name_length:],
                        expected_tail,
                    )
                    self.assertEqual(
                        session._decode_audio_clip_payload(new_payload)[
                            "src_offset"
                        ],
                        source_offset,
                    )
                    destination_bext = read_chunk(destination, b"bext")
                    self.assertEqual(
                        struct.unpack_from("<Q", destination_bext, 338)[0],
                        1_000_000 - source_offset,
                    )
                    new_media_entry = [
                        item for item in session._root_blocks(0x1004)[0].items
                        if isinstance(item, PTBlock)
                        and item.content_type == 0x1003
                    ][-1]
                    detail = next(
                        item for item in new_media_entry.items
                        if isinstance(item, PTBlock)
                        and item.content_type == 0x2106
                    )
                    detail_header = next(
                        item for item in detail.items
                        if isinstance(item, (bytes, bytearray))
                        and len(item) == 142
                    )
                    self.assertEqual(
                        struct.unpack_from("<I", detail_header, 91)[0],
                        1_000_000 - source_offset,
                    )

    def test_relink_preflight_rejects_an_unverified_0x44_geometry(self):
        session, _ = make_session(
            start_samples=1_000_000,
            source_time_reference=800,
            virtual_source_offset=97_001,
            virtual_length=120_000,
            premiere_virtual_marker=0x44,
            source_flags=0x3000,
        )

        status = session.get_relink_write_status("Audio 1", "Audio 1_01", 1_000_000)

        self.assertFalse(status["supported"])
        self.assertEqual(status["code"], "unsupported_clip_layout")

    def test_invalid_wav_stem_length_rolls_back_session_and_file(self):
        session, source_umid = make_session()
        with tempfile.TemporaryDirectory() as directory:
            audio_dir = Path(directory)
            source = audio_dir / "Audio 1_01.wav"
            destination = audio_dir / "DIFFERENT.wav"
            write_pro_tools_wave(source, source.stem, source_umid)

            with self.assertRaisesRegex(ValueError, "same UTF-8 byte length"):
                session.relink_clip(
                    "Audio 1",
                    "Audio 1_01",
                    1_000,
                    "Audio 1_02",
                    source,
                    destination,
                )

            self.assertFalse(destination.exists())
            self.assertEqual(len(session.get_clips()), 1)

    def test_a_production_abbreviated_regn_stem_is_preserved(self):
        session, source_umid = make_session()
        with tempfile.TemporaryDirectory() as directory:
            audio_dir = Path(directory)
            source = audio_dir / "Audio 1_01.wav"
            destination = audio_dir / "Audio 1_02.wav"
            write_pro_tools_wave(
                source,
                "Audio_Production_Rdy.A1",
                source_umid,
                production_regn=True,
            )

            session.relink_clip(
                "Audio 1",
                "Audio 1_01",
                1_000,
                "Audio 1_02",
                source,
                destination,
            )

            destination_regn = read_chunk(destination, b"regn")
            embedded_length = destination_regn[60]
            self.assertEqual(
                destination_regn[61:61 + embedded_length],
                b"Audio_Production_Rdy.A1",
            )
            self.assertEqual(
                struct.unpack_from("<QQ", destination_regn, 44),
                (0, 1_000),
            )
            self.assertEqual(len(session.get_clips()), 2)

    def test_relink_requires_an_exact_track_and_timestamp_target(self):
        session, source_umid = make_session()
        with tempfile.TemporaryDirectory() as directory:
            audio_dir = Path(directory)
            source = audio_dir / "Audio 1_01.wav"
            destination = audio_dir / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, source_umid)

            with self.assertRaisesRegex(ValueError, "exactly one placement"):
                session.relink_clip(
                    "Audio 1",
                    "Audio 1_01",
                    999,
                    "Audio 1_02",
                    source,
                    destination,
                )

            self.assertFalse(destination.exists())
            self.assertEqual(len(session.get_clips()), 1)

    def test_relink_rejects_an_inconsistent_trailer_counter(self):
        session, source_umid = make_session()
        _, _, name_block, _, insertion_offset = (
            session._validated_physical_audio_catalog()
        )
        payload = bytearray(name_block.items[0])
        struct.pack_into("<I", payload, insertion_offset + 30, 99)
        name_block.items[0] = payload

        with tempfile.TemporaryDirectory() as directory:
            audio_dir = Path(directory)
            source = audio_dir / "Audio 1_01.wav"
            destination = audio_dir / "Audio 1_02.wav"
            write_pro_tools_wave(source, source.stem, source_umid)

            with self.assertRaisesRegex(ValueError, "relink counters"):
                session.relink_clip(
                    "Audio 1",
                    "Audio 1_01",
                    1_000,
                    "Audio 1_02",
                    source,
                    destination,
                )

            self.assertFalse(destination.exists())
            self.assertEqual(len(session.get_clips()), 1)


if __name__ == "__main__":
    unittest.main()
