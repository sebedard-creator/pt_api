# SPDX-License-Identifier: LGPL-2.1-or-later
# Copyright (c) 2026 Sébastien Bédard
# Initial format/decryption reference and inspiration: ptformat
# (https://github.com/zamaudio/ptformat), whose source credits:
# Copyright (C) 2015-2019 Damien Zammit
# Copyright (C) 2015-2019 Robin Gareus
#
# This is the pt_api Python implementation, not an upstream ptformat file.
# Modification notice: pt_api adds Python APIs, session editing and further
# format research; licensing/attribution notices updated on 2026-10-07.
# See changelog.md for the recorded development and modification history.
#
# This library is free software: you can redistribute it and/or modify it
# under the GNU Lesser General Public License as published by the Free
# Software Foundation, either version 2.1 or (at your option) any later version.
# It is distributed WITHOUT ANY WARRANTY; without even the implied warranty
# of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See LICENSE.
# You should have received the LGPL and its accompanying GPL text with this
# library; see LICENSE and COPYING. Attribution details are in NOTICE.md.

import copy
import logging
import math
import os
import struct
from collections.abc import Mapping
from fractions import Fraction


logger = logging.getLogger(__name__)

__version__ = "1.7.1"


_TEMPLATE_AUDIO_IEEE_FLOAT_SUBFORMAT = bytes.fromhex(
    "03000000 0000 1000 8000 00aa00389b71"
)
_WINDOWS_FILETIME_EPOCH = 116_444_736_000_000_000


# Verified native profile for an empty Audio Region Group created in a blank
# 48 kHz / 23.976 Pro Tools session.  The 0x2425 record is opaque session
# history metadata.  Pro Tools keeps the historical value when later groups
# are added, so the writer preserves this established native payload and owns
# only its ordinal at +5.
_EMPTY_CLIP_GROUP_METADATA_TEMPLATE = bytes.fromhex(
    "0100000000000000000400000010000000534841524520544f204e4554574f524b"
    "1400000070745f6170695f64656275675f31325f616f757410000000454d505459"
    "2047524f555020544553540c00000061667465725f31732e707478462218950000"
    "00000000"
)
_EMPTY_CLIP_GROUP_PLAYLIST_ORIGIN = 0xE8D4A510
_EMPTY_CLIP_GROUP_MACRO_TEMPLATE = bytes.fromhex(
    "00000000000000e0e220670000000003feff01000000ffffffffffffffff0000000000"
)


# Native Pro Tools import-template layouts verified as complete writer profiles.
# These dictionaries intentionally name only fields that the builder changes;
# every other byte is retained from the selected template prototype.
_AUDIO_IMPORT_TEMPLATE_PROFILES = (
    {
        "name": "native_float_15_142",
        "clip_prefix": b"\x00\x00\x30\x04\x00",
        "clip_length_offset": 5,
        "clip_length_width": 3,
        "clip_time_reference_offsets": (8,),
        "media_info_length": 15,
        "media_length_offset": 6,
        "media_length_width": 3,
        "media_zero_offset": 9,
        "media_zero_length": 5,
        "media_float_code_offset": 14,
        "detail_header_length": 142,
        "detail_tail_length": 58,
        "detail_filetime_offset": 29,
        "detail_time_reference_offset": 91,
        "detail_previous_filetime_offset": 96,
        "detail_uuid_offset": 126,
    },
    {
        "name": "native_float_31_151_u32",
        "clip_prefix": b"\x00\x00\x40\x44\x00",
        "clip_length_offset": 5,
        "clip_length_width": 4,
        "clip_time_reference_offsets": (9, 13),
        "media_info_length": 31,
        "media_length_offset": 6,
        "media_length_width": 4,
        "media_zero_offset": 10,
        "media_zero_length": 4,
        "media_float_code_offset": 14,
        "detail_header_length": 151,
        "detail_tail_length": 58,
        "detail_filetime_offset": 29,
        "detail_time_reference_offset": 100,
        "detail_previous_filetime_offset": 105,
        "detail_uuid_offset": 135,
    },
)


# Separate append-import profile: never selected by the float32 builder.
_PCM24_AUDIO_IMPORT_PROFILE = {
    "name": "native_pcm24_31_151_u24",
    "clip_prefix": b"\x00\x00\x30\x44\x00",
    "clip_length_offset": 5, "clip_length_width": 3,
    "clip_time_reference_offsets": (8, 12),
    "media_info_length": 31, "media_length_offset": 6,
    "media_length_width": 3, "detail_header_length": 151,
    "detail_tail_length": 58, "detail_filetime_offset": 29,
    "detail_time_reference_offset": 100,
    "detail_previous_filetime_offset": 105, "detail_uuid_offset": 135,
}


def _inspect_pcm24_import_wave(file_path):
    """Inspect the verified native mono PCM24 WAV identity, without writing it."""
    with open(file_path, "rb") as stream:
        chunks = _scan_riff_wave_chunks(stream)
        fmt = _unique_wave_chunk(stream, chunks, b"fmt ", 40, "PCM24 import")
        if (
            len(fmt) != 40
            or struct.unpack_from("<HHIIHH", fmt) != (1, 1, 48000, 144000, 3, 24)
            or any(fmt[16:])
        ):
            raise ValueError("Import requires native mono PCM24/48 kHz fmt40.")
        data_chunks = chunks.get(b"data", [])
        if len(data_chunks) != 1 or not data_chunks[0][1] or data_chunks[0][1] % 3:
            raise ValueError("Import requires one non-empty sample-aligned PCM24 data chunk.")
        length = data_chunks[0][1] // 3
        if length > 0xFFFFFF:
            raise OverflowError("PCM24 import duration must fit UInt24 samples.")
        bext = _unique_wave_chunk(stream, chunks, b"bext", 412, "PCM24 import")
        _unique_wave_chunk(stream, chunks, b"minf", 16, "PCM24 import")
        regn = _unique_wave_chunk(stream, chunks, b"regn", 92, "PCM24 import")
        umid_chunk = _unique_wave_chunk(stream, chunks, b"umid", 24, "PCM24 import")
        reference = struct.unpack_from("<Q", bext, 338)[0]
        umid = bytes(bext[348:380])
        if (reference > 0xFFFFFFFF or not any(umid[16:])
            or umid[:16] != bytes.fromhex("060a2b340101010501010f1013000000")):
            raise ValueError("Import requires a non-zero BWF UMID and UInt32 time reference.")
        file_identifier = b"\x2a" + umid[16:24]
        stem = os.path.splitext(os.path.basename(file_path))[0]
        name_length = regn[60]
        try:
            regn_stem = regn[61:61 + name_length].decode("utf-8", "strict")
        except UnicodeDecodeError as exc:
            raise ValueError("Imported WAV regn stem must be valid UTF-8.") from exc
        if (
            not name_length or 61 + name_length > len(regn) or regn_stem != stem
            or struct.unpack_from("<Q", regn, 28)[0] != length
            or struct.unpack_from("<QQ", regn, 44) != (reference, reference)
            or regn[11:20] != file_identifier or umid_chunk[7:16] != file_identifier
        ):
            raise ValueError("Imported WAV regn/umid identity or BWF references disagree.")
        return {
            "length_samples": length, "bwf_time_reference": reference,
            "umid": umid, "file_identifier": file_identifier,
        }


def _coerce_string_path(value, parameter_name):
    """Normalize a path-like value while rejecting ambiguous bytes paths."""
    try:
        path = os.fspath(value)
    except TypeError as exc:
        raise TypeError(
            f"{parameter_name} must be a string or path-like object."
        ) from exc
    if not isinstance(path, str):
        raise TypeError(f"{parameter_name} must resolve to a string path.")
    if not path:
        raise ValueError(f"{parameter_name} cannot be empty.")
    return path


def _scan_riff_wave_chunks(stream):
    """Return validated RIFF/WAVE chunk payload offsets keyed by chunk ID."""
    stream.seek(0, os.SEEK_END)
    file_size = stream.tell()
    stream.seek(0)
    header = stream.read(12)
    if len(header) != 12 or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
        raise ValueError("Source audio must be a little-endian RIFF/WAVE file.")
    declared_size = struct.unpack_from("<I", header, 4)[0] + 8
    if declared_size != file_size:
        raise ValueError("RIFF/WAVE size does not match the physical file size.")

    chunks = {}
    position = 12
    while position < file_size:
        if position + 8 > file_size:
            raise ValueError("Truncated RIFF/WAVE chunk header.")
        stream.seek(position)
        chunk_header = stream.read(8)
        chunk_id = chunk_header[:4]
        chunk_size = struct.unpack_from("<I", chunk_header, 4)[0]
        payload_offset = position + 8
        payload_end = payload_offset + chunk_size
        padded_end = payload_end + (chunk_size & 1)
        if payload_end > file_size or padded_end > file_size:
            raise ValueError("Truncated RIFF/WAVE chunk payload.")
        chunks.setdefault(chunk_id, []).append((payload_offset, chunk_size))
        position = padded_end
    if position != file_size:
        raise ValueError("Invalid RIFF/WAVE chunk alignment.")
    return chunks


def _unique_wave_chunk(stream, chunks, chunk_id, minimum_size, label):
    """Read one required RIFF chunk after validating its cardinality and size."""
    matches = chunks.get(chunk_id, [])
    if len(matches) != 1 or matches[0][1] < minimum_size:
        raise ValueError(f"{label} WAV requires one valid {chunk_id.decode('ascii')} chunk.")
    offset, size = matches[0]
    stream.seek(offset)
    payload = stream.read(size)
    if len(payload) != size:
        raise ValueError(f"Truncated {label.lower()} WAV {chunk_id.decode('ascii')} chunk.")
    return payload


def _inspect_template_audio_wave(file_path, maximum_length_samples=0xFFFFFF):
    """Validate one WAV supported by the template-based audio writer."""
    if (
        isinstance(maximum_length_samples, bool)
        or not isinstance(maximum_length_samples, int)
        or maximum_length_samples < 1
        or maximum_length_samples > 0xFFFFFFFF
    ):
        raise ValueError("Invalid template-audio profile duration limit.")
    file_path = os.path.abspath(_coerce_string_path(file_path, "audio_path"))
    if not os.path.isfile(file_path):
        raise FileNotFoundError(f"Audio WAV does not exist: {file_path}")

    filename = os.path.basename(file_path)
    if not filename.lower().endswith(".wav"):
        raise ValueError("Template-based audio import supports WAV files only.")
    stem = os.path.splitext(filename)[0]
    if not stem or "\x00" in stem:
        raise ValueError("Audio WAV stem must be non-empty and contain no NUL.")

    with open(file_path, "rb") as stream:
        chunks = _scan_riff_wave_chunks(stream)
        fmt_payload = _unique_wave_chunk(
            stream, chunks, b"fmt ", 40, "Audio source"
        )
        (
            audio_format,
            channels,
            sample_rate,
            byte_rate,
            block_align,
            bits_per_sample,
        ) = struct.unpack_from("<HHIIHH", fmt_payload, 0)
        if (
            audio_format != 0xFFFE
            or struct.unpack_from("<H", fmt_payload, 16)[0] < 22
            or struct.unpack_from("<H", fmt_payload, 18)[0] != 32
            or fmt_payload[24:40] != _TEMPLATE_AUDIO_IEEE_FLOAT_SUBFORMAT
        ):
            raise ValueError(
                "Audio WAV must use 32-bit IEEE float WAVE_EXTENSIBLE audio."
            )
        if (
            channels != 1
            or sample_rate != 48_000
            or byte_rate != 192_000
            or block_align != 4
            or bits_per_sample != 32
        ):
            raise ValueError("Audio WAV must be mono, 48 kHz and 32-bit float.")

        data_matches = chunks.get(b"data", [])
        if len(data_matches) != 1:
            raise ValueError("Audio source WAV requires one data chunk.")
        _, data_size = data_matches[0]
        if data_size == 0 or data_size % block_align:
            raise ValueError("Audio WAV data size must contain complete mono samples.")
        length_samples = data_size // block_align
        if length_samples > maximum_length_samples:
            raise ValueError(
                "Audio WAV exceeds the selected template profile clip-length "
                "limit."
            )

        fact_payload = _unique_wave_chunk(
            stream, chunks, b"fact", 4, "Audio source"
        )
        if struct.unpack_from("<I", fact_payload, 0)[0] != length_samples:
            raise ValueError("Audio WAV fact sample count does not match its data chunk.")

        bext_payload = _unique_wave_chunk(
            stream, chunks, b"bext", 412, "Audio source"
        )
        bwf_time_reference = struct.unpack_from("<Q", bext_payload, 338)[0]
        if bwf_time_reference > 0xFFFFFFFF:
            raise ValueError(
                "Audio BWF time reference exceeds the verified UInt32 PTX layout."
            )
        umid = bytes(bext_payload[348:412])
        if len(umid) != 64 or not any(umid[:32]):
            raise ValueError("Audio BWF requires a non-empty 32-byte basic UMID.")

    try:
        filename.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("Audio WAV filename must be valid UTF-8.") from exc

    return {
        "source_path": file_path,
        "source_filename": filename,
        "length_samples": length_samples,
        "bwf_time_reference": bwf_time_reference,
        "umid": umid,
    }


def _prepare_template_audio_clips(clip_specs, maximum_length_samples=0xFFFFFF):
    """Validate an ordered iterable of generic template-audio descriptors."""
    if isinstance(clip_specs, (str, bytes, os.PathLike, Mapping)):
        raise TypeError("clip_specs must be an iterable of descriptor mappings.")
    try:
        specs = list(clip_specs)
    except TypeError as exc:
        raise TypeError("clip_specs must be an iterable of descriptor mappings.") from exc
    if not specs:
        raise ValueError("At least one audio clip descriptor is required.")

    prepared = []
    track_names = []
    for order, spec in enumerate(specs, start=1):
        if not isinstance(spec, Mapping):
            raise TypeError("Each clip descriptor must be a mapping.")
        if "audio_path" not in spec or "track_name" not in spec:
            raise ValueError(
                "Each clip descriptor requires audio_path and track_name."
            )
        metadata = _inspect_template_audio_wave(
            spec["audio_path"], maximum_length_samples
        )

        track_name = spec["track_name"]
        if not isinstance(track_name, str):
            raise TypeError("Descriptor track_name must be a string.")
        if not track_name or "\x00" in track_name:
            raise ValueError("Descriptor track_name must be non-empty and contain no NUL.")

        physical_filename = spec.get(
            "physical_filename", metadata["source_filename"]
        )
        if not isinstance(physical_filename, str):
            raise TypeError("Descriptor physical_filename must be a string.")
        if (
            not physical_filename
            or "\x00" in physical_filename
            or os.path.basename(physical_filename) != physical_filename
            or not physical_filename.lower().endswith(".wav")
        ):
            raise ValueError(
                "Descriptor physical_filename must be one .wav basename without NUL."
            )

        default_clip_name = f"{os.path.splitext(physical_filename)[0]}.A1"
        clip_name = spec.get("clip_name", default_clip_name)
        if not isinstance(clip_name, str):
            raise TypeError("Descriptor clip_name must be a string.")
        if not clip_name or "\x00" in clip_name:
            raise ValueError("Descriptor clip_name must be non-empty and contain no NUL.")

        placement_start = spec.get(
            "placement_start_samples", metadata["bwf_time_reference"]
        )
        if isinstance(placement_start, bool) or not isinstance(placement_start, int):
            raise TypeError("placement_start_samples must be an integer.")
        if placement_start < 0 or placement_start > 0xFFFFFFFFFFFFFFFF:
            raise ValueError("placement_start_samples must fit UInt64.")
        placement_end = placement_start + metadata["length_samples"]
        if placement_end > 0xFFFFFFFFFFFFFFFF:
            raise ValueError("Audio placement end exceeds UInt64.")

        try:
            track_name.encode("utf-8")
            physical_filename.encode("utf-8")
            clip_name.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("Descriptor text fields must be valid UTF-8.") from exc

        metadata.update({
            "order": order,
            "track": track_name,
            "physical_filename": physical_filename,
            "clip_name": clip_name,
            "start_samples": placement_start,
            "end_samples": placement_end,
        })
        prepared.append(metadata)
        if track_name not in track_names:
            track_names.append(track_name)

    filename_keys = [item["physical_filename"].casefold() for item in prepared]
    if len(set(filename_keys)) != len(filename_keys):
        raise ValueError("Output WAV basenames must be unique case-insensitively.")
    clip_keys = [item["clip_name"].casefold() for item in prepared]
    if len(set(clip_keys)) != len(clip_keys):
        raise ValueError("Generated clip names must be unique case-insensitively.")
    return prepared, track_names


def _chronological_audio_import_placements(prepared):
    """Order playlist events, retaining IDs and every overlapping-pair priority."""
    import heapq

    tracks = {}
    for clip_id, metadata in enumerate(prepared):
        tracks.setdefault(metadata["track"], []).append((clip_id, metadata))
    ordered = []
    for placements in tracks.values():
        placements = sorted(placements, key=lambda item: item[1]["start_samples"])
        endings, priorities, active = [], [], set()
        for clip_id, metadata in placements:
            start = metadata["start_samples"]
            # End-exclusive ranges: touching clips do not overlap.
            while endings and endings[0][0] <= start:
                _, expired_id = heapq.heappop(endings)
                active.remove(expired_id)
            while priorities and -priorities[0] not in active:
                heapq.heappop(priorities)
            if priorities and -priorities[0] > clip_id:
                raise NotImplementedError(
                    "Chronological audio import would reverse caller priority "
                    "for overlapping clips on one track."
                )
            active.add(clip_id)
            heapq.heappush(endings, (metadata["end_samples"], clip_id))
            heapq.heappush(priorities, -clip_id)
        ordered.extend(placements)
    return ordered


def _wave_pcm_format_signature(stream, chunks, label):
    """Return the PCM fields that must match before replacing a data chunk."""
    matches = chunks.get(b"fmt ", [])
    if len(matches) != 1 or matches[0][1] < 16:
        raise ValueError(f"{label} WAV requires one valid fmt chunk.")
    offset, size = matches[0]
    stream.seek(offset)
    payload = stream.read(size)
    if len(payload) != size:
        raise ValueError(f"Truncated {label.lower()} WAV fmt chunk.")
    audio_format, channels, sample_rate, byte_rate, block_align, bits = (
        struct.unpack_from("<HHIIHH", payload, 0)
    )
    if audio_format == 0xFFFE:
        if (
            size < 40
            or struct.unpack_from("<H", payload, 16)[0] < 22
            or struct.unpack_from("<I", payload, 24)[0] != 1
        ):
            raise ValueError(f"{label} WAV must use PCM audio.")
    elif audio_format != 1:
        raise ValueError(f"{label} WAV must use PCM audio.")
    return channels, sample_rate, byte_rate, block_align, bits


def _replace_wave_data_chunk(destination_stream, destination_chunks, replacement_path):
    """Copy compatible rendered PCM into a cloned Pro Tools WAV in place."""
    destination_data = destination_chunks.get(b"data", [])
    if len(destination_data) != 1:
        raise ValueError("Destination Pro Tools WAV requires one data chunk.")
    destination_signature = _wave_pcm_format_signature(
        destination_stream, destination_chunks, "Destination"
    )

    with open(replacement_path, "rb") as replacement_stream:
        replacement_chunks = _scan_riff_wave_chunks(replacement_stream)
        replacement_data = replacement_chunks.get(b"data", [])
        if len(replacement_data) != 1:
            raise ValueError("Replacement WAV requires one data chunk.")
        replacement_signature = _wave_pcm_format_signature(
            replacement_stream, replacement_chunks, "Replacement"
        )
        if replacement_signature != destination_signature:
            raise ValueError(
                "Replacement WAV PCM format does not match the source WAV."
            )
        destination_offset, destination_size = destination_data[0]
        replacement_offset, replacement_size = replacement_data[0]
        if replacement_size != destination_size:
            raise ValueError(
                "Replacement WAV data size does not match the source WAV."
            )

        replacement_stream.seek(replacement_offset)
        destination_stream.seek(destination_offset)
        remaining = replacement_size
        while remaining:
            chunk = replacement_stream.read(min(1024 * 1024, remaining))
            if not chunk:
                raise ValueError("Truncated replacement WAV data chunk.")
            destination_stream.write(chunk)
            remaining -= len(chunk)


def _clone_pro_tools_wave(
    source_path,
    temporary_path,
    new_stem,
    expected_source_time_reference,
    new_time_reference,
    replacement_audio_path=None,
):
    """Clone one verified Pro Tools WAV while assigning a new media identity."""
    import datetime
    import secrets
    import shutil
    import string

    shutil.copyfile(source_path, temporary_path)
    with open(temporary_path, "r+b") as stream:
        chunks = _scan_riff_wave_chunks(stream)
        required = {b"bext": 412, b"minf": 16, b"regn": 92, b"umid": 24}
        selected = {}
        for chunk_id, minimum_size in required.items():
            matches = chunks.get(chunk_id, [])
            if len(matches) != 1 or matches[0][1] < minimum_size:
                label = chunk_id.decode("ascii")
                raise ValueError(f"A unique verified {label} WAV chunk is required.")
            selected[chunk_id] = matches[0]

        bext_offset, _ = selected[b"bext"]
        stream.seek(bext_offset + 288)
        source_originator_reference = bytearray(stream.read(32))
        if len(source_originator_reference) != 32:
            raise ValueError("Invalid Pro Tools BWF originator-reference payload.")
        stream.seek(bext_offset + 338)
        source_time_reference_raw = stream.read(8)
        if len(source_time_reference_raw) != 8:
            raise ValueError("Invalid Pro Tools BWF time-reference payload.")
        source_time_reference = struct.unpack("<Q", source_time_reference_raw)[0]
        if source_time_reference != expected_source_time_reference:
            raise ValueError(
                "Source WAV time reference does not match the PTX clip definition."
            )
        stream.seek(bext_offset + 348)
        source_umid = stream.read(64)
        if len(source_umid) != 64 or not any(source_umid[:32]):
            raise ValueError("Invalid Pro Tools BWF UMID payload.")
        new_umid = bytearray(source_umid)
        new_umid[17:20] = secrets.token_bytes(3)
        new_umid[24:26] = secrets.token_bytes(2)
        file_identifier = b"\x2a" + bytes(new_umid[16:24])

        regn_offset, regn_size = selected[b"regn"]
        stream.seek(regn_offset + 60)
        source_name_length_raw = stream.read(1)
        if len(source_name_length_raw) != 1:
            raise ValueError("Invalid Pro Tools regn filename length.")
        source_name_length = source_name_length_raw[0]
        if 61 + source_name_length > regn_size:
            raise ValueError("Truncated Pro Tools regn filename.")
        stream.seek(regn_offset + 61)
        source_stem = stream.read(source_name_length)
        try:
            decoded_source_stem = source_stem.decode("utf-8", "strict")
        except UnicodeDecodeError as exc:
            raise ValueError("Source WAV regn stem must be valid UTF-8.") from exc
        expected_source_stem = os.path.splitext(os.path.basename(source_path))[0]
        try:
            new_stem_bytes = new_stem.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("New WAV stem must be valid UTF-8.") from exc
        replace_regn_stem = decoded_source_stem == expected_source_stem
        if replace_regn_stem:
            if len(new_stem_bytes) != source_name_length:
                raise ValueError(
                    "New WAV stem must have the same UTF-8 byte length as the source."
                )
            if decoded_source_stem == new_stem:
                raise ValueError("New WAV stem must differ from the source stem.")

        stream.seek(regn_offset + 44)
        regn_time_references = stream.read(16)
        if len(regn_time_references) != 16:
            raise ValueError(
                "Source WAV regn time references do not match its BWF time reference."
            )
        first_regn_reference, second_regn_reference = struct.unpack(
            "<QQ", regn_time_references
        )
        if (
            first_regn_reference == source_time_reference
            and second_regn_reference == source_time_reference
        ):
            regn_reference_mode = "duplicated"
        elif (
            first_regn_reference == 0
            and second_regn_reference == source_time_reference
        ):
            regn_reference_mode = "production"
        else:
            raise ValueError(
                "Source WAV regn time references do not match its BWF time reference."
            )

        new_media_token = None
        if 61 + source_name_length <= 76:
            stream.seek(regn_offset + 76)
            first_source_pointer = stream.read(8)
            stream.seek(regn_offset + 84)
            second_source_pointer = stream.read(8)
            if (
                len(first_source_pointer) != 8
                or len(second_source_pointer) != 8
                or first_source_pointer != second_source_pointer
            ):
                raise ValueError("Invalid Pro Tools regn media token pair.")
            first_source_token = first_source_pointer[:4]
            new_media_token = secrets.token_bytes(4)
            while new_media_token == first_source_token:
                new_media_token = secrets.token_bytes(4)

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        filetime_epoch = datetime.datetime(1601, 1, 1, tzinfo=datetime.timezone.utc)
        filetime = int((now_utc - filetime_epoch).total_seconds() * 10_000_000)
        rounded_filetime = filetime - (filetime % 10_000_000)
        prior_filetime = max(0, rounded_filetime - 10_000_000)
        local_now = datetime.datetime.now()
        alphabet = string.ascii_letters + string.digits
        source_originator_reference[6:10] = "".join(
            secrets.choice(alphabet) for _ in range(4)
        ).encode("ascii")

        stream.seek(bext_offset + 288)
        stream.write(source_originator_reference)
        stream.seek(bext_offset + 320)
        stream.write(local_now.strftime("%Y-%m-%d%H:%M:%S").encode("ascii"))
        stream.seek(bext_offset + 338)
        stream.write(struct.pack("<Q", new_time_reference))
        stream.seek(bext_offset + 348)
        stream.write(new_umid)

        minf_offset, _ = selected[b"minf"]
        stream.seek(minf_offset)
        stream.write(struct.pack("<Q", filetime))

        stream.seek(regn_offset + 11)
        stream.write(file_identifier)
        stream.seek(regn_offset + 44)
        if regn_reference_mode == "duplicated":
            stream.write(struct.pack("<QQ", new_time_reference, new_time_reference))
        else:
            stream.write(struct.pack("<QQ", 0, new_time_reference))
        if replace_regn_stem:
            stream.seek(regn_offset + 61)
            stream.write(new_stem_bytes)
        if new_media_token is not None:
            stream.seek(regn_offset + 76)
            stream.write(new_media_token)
            stream.seek(regn_offset + 84)
            stream.write(new_media_token)

        umid_offset, _ = selected[b"umid"]
        stream.seek(umid_offset + 7)
        stream.write(file_identifier)

        if replacement_audio_path is not None:
            _replace_wave_data_chunk(stream, chunks, replacement_audio_path)

    return {
        "file_identifier": file_identifier,
        "umid": bytes(new_umid),
        "rounded_filetime": rounded_filetime,
        "prior_filetime": prior_filetime,
        "filetime": filetime,
    }


def _publish_new_wave(temporary_path, destination):
    """Publish a complete sibling WAV without replacing a concurrent output."""
    if os.name == "nt":
        # Unlike os.replace(), Windows rename fails on an occupied name.
        os.rename(temporary_path, destination)
        return
    # POSIX rename may overwrite another process's output. Link creation
    # instead fails atomically if the name (even a dangling symlink) exists.
    os.link(temporary_path, destination)
    try:
        os.unlink(temporary_path)
    except OSError:
        # Publication has already succeeded. Do not roll back the in-memory
        # relink and abandon its new WAV solely because cleanup failed.
        logger.warning("Published WAV; could not remove temporary link %s",
                       temporary_path, exc_info=True)


def _validate_ptx_header(data):
    """Validate the unencrypted 20-byte PTX envelope before body processing."""
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("Session data must be bytes or bytearray.")
    if len(data) < 0x14:
        raise ValueError("Session data must contain at least the 20-byte header.")
    if data[0] != 0x03 or any(
        byte not in (ord("0"), ord("1")) for byte in data[1:17]
    ):
        raise ValueError("Invalid PTX header signature or version field.")
    if data[0x11] not in (0x00, 0x01):
        raise ValueError("Invalid PTX endianness flag.")
    if data[0x12] not in (0x01, 0x05):
        raise ValueError(
            f"Unknown encryption type (xor_type: 0x{data[0x12]:02x})"
        )


def gen_xor_delta(xor_value: int, mul: int, negative: bool) -> int:
    for i in range(256):
        if ((i * mul) & 0xff) == xor_value:
            if negative:
                return (256 - i) & 0xff
            else:
                return i
    raise ValueError(f"No valid XOR delta found for xor_value=0x{xor_value:02x}, mul={mul}")


def _transform_session_xor(data) -> bytearray:
    """Return an XOR-transformed copy while preserving its 20-byte header."""
    _validate_ptx_header(data)

    transformed = bytearray(data)
    xor_type = transformed[0x12]
    xor_value = transformed[0x13]
    if xor_type == 0x01:
        xor_delta = gen_xor_delta(xor_value, 53, False)
    elif xor_type == 0x05:
        xor_delta = gen_xor_delta(xor_value, 11, True)

    xxor = bytearray((i * xor_delta) & 0xFF for i in range(256))
    for index in range(0x14, len(transformed)):
        xor_index = index & 0xFF if xor_type == 0x01 else (index >> 12) & 0xFF
        transformed[index] ^= xxor[xor_index]
    return transformed


def unxor_session(file_path: str) -> bytearray:
    file_path = _coerce_string_path(file_path, "file_path")

    with open(file_path, "rb") as f:
        data = f.read()
    if len(data) < 0x14:
        raise ValueError("File is too small to be a valid Pro Tools session.")
    return _transform_session_xor(data)


def xor_session(data: bytearray, out_path: str):
    """Atomically write an XOR-transformed copy of decrypted session data."""
    encrypted = _transform_session_xor(data)
    out_path = _coerce_string_path(out_path, "out_path")

    import tempfile

    destination = os.path.abspath(out_path)
    destination_dir = os.path.dirname(destination)
    if not os.path.isdir(destination_dir):
        raise FileNotFoundError(f"Output directory does not exist: {destination_dir}")

    descriptor = None
    temp_path = None
    try:
        descriptor, temp_path = tempfile.mkstemp(
            prefix=f".{os.path.basename(destination)}.",
            suffix=".tmp",
            dir=destination_dir,
        )
        with os.fdopen(descriptor, "wb") as output:
            descriptor = None
            written = output.write(encrypted)
            if written != len(encrypted):
                raise OSError(
                    f"Short write while encrypting session: {written}/{len(encrypted)} bytes."
                )
        os.replace(temp_path, destination)
        temp_path = None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temp_path is not None:
            try:
                os.remove(temp_path)
            except FileNotFoundError:
                pass

class TimecodeEngine:
    # Exact enum at UInt32 payload +40 of root 0x204d, not its family at +0.
    # Table contributed by KatzZero; native mappings audited locally.
    _EXACT_RATES = {
        0x01: (24, 1, False),
        0x02: (25, 1, False),
        0x03: (30000, 1001, False),
        0x05: (30000, 1001, True),
        0x07: (30, 1, False),
        0x08: (30, 1, True),
        0x09: (24000, 1001, False),
        0x0A: (50, 1, False),
        0x0B: (60000, 1001, False),
        0x0C: (60000, 1001, True),
        0x0D: (60, 1, False),
        0x0E: (60, 1, True),
        0x0F: (48000, 1001, False),
        0x10: (48, 1, False),
        0x11: (100, 1, False),
        0x12: (120000, 1001, False),
        0x13: (120000, 1001, True),
        0x14: (120, 1, False),
        0x15: (120, 1, True),
    }

    def __init__(self, sample_rate, frame_rate_enum):
        if (
            isinstance(sample_rate, bool)
            or not isinstance(sample_rate, (int, float))
        ):
            raise ValueError("Sample rate must be a finite positive number.")
        try:
            sample_rate_is_finite = math.isfinite(sample_rate)
        except OverflowError:
            sample_rate_is_finite = False
        if not sample_rate_is_finite or sample_rate <= 0:
            raise ValueError("Sample rate must be a finite positive number.")
        if sample_rate > 0xFFFFFFFF:
            raise ValueError("Sample rate exceeds the PTX UInt32 range.")
        if isinstance(frame_rate_enum, bool) or not isinstance(frame_rate_enum, int):
            raise TypeError("Frame-rate enum must be an integer.")
        self.sample_rate = sample_rate
        self.frame_rate_enum = frame_rate_enum

    def get_frame_rate(self):
        rate = self._EXACT_RATES.get(self.frame_rate_enum)
        if rate is None:
            raise ValueError(f"Unsupported frame rate enum: {hex(self.frame_rate_enum)}. The API cannot accurately calculate timecodes for this frame rate yet.")
        return rate[0] / rate[1], rate[2]

    def _nominal_fps(self):
        actual_fps, _ = self.get_frame_rate()
        return math.ceil(actual_fps)

    def _drop_frame_count(self):
        _, is_drop_frame = self.get_frame_rate()
        return 2 * (self._nominal_fps() // 30) if is_drop_frame else 0

    def _validate_components(self, hh, mm, ss, ff, *, position):
        components = (hh, mm, ss, ff)
        if any(
            isinstance(value, bool) or not isinstance(value, int)
            for value in components
        ):
            raise TypeError("Timecode components must be integers.")
        nominal_fps = self._nominal_fps()
        if (
            hh < 0 or mm < 0 or mm > 59
            or ss < 0 or ss > 59 or ff < 0 or ff >= nominal_fps
        ):
            raise ValueError("Invalid timecode components.")

        _, is_drop_frame = self.get_frame_rate()
        if (
            position
            and is_drop_frame
            and mm % 10 != 0
            and ss == 0
            and ff < self._drop_frame_count()
        ):
            raise ValueError("Timecode falls on a dropped frame number.")
        return nominal_fps

    @staticmethod
    def _round_ratio(numerator, denominator):
        # Exact half-up rounding; floats can lose one sample at long positions.
        result = (2 * numerator + denominator) // (2 * denominator)
        if not math.isfinite(result):
            raise OverflowError("Timecode conversion result is not finite.")
        return result

    def _conversion_ratio(self):
        """Return an exact frames-per-sample ratio, including float sample rates."""
        self.get_frame_rate()  # Validate the full enum before selecting a ratio.
        rate_numerator, rate_denominator, _ = self._EXACT_RATES[self.frame_rate_enum]
        if isinstance(self.sample_rate, int):
            sample_numerator, sample_denominator = self.sample_rate, 1
        else:
            sample_numerator, sample_denominator = self.sample_rate.as_integer_ratio()
        return rate_numerator * sample_denominator, rate_denominator * sample_numerator

    def _format_frames(self, frames):
        """Format an integer frame count directly, with no sample rounding."""
        nominal = self._nominal_fps()
        drop = self._drop_frame_count()
        if drop:
            # Ten-minute groups have nine shortened minutes.
            tens, remainder = divmod(frames, 600 * nominal - 9 * drop)
            short_minutes = max(0, remainder - drop) // (60 * nominal - drop)
            frames += drop * (9 * tens + short_minutes)
        seconds, ff = divmod(frames, nominal)
        minutes, ss = divmod(seconds, 60)
        hh, mm = divmod(minutes, 60)
        return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"

    def _position_frames(self, hh, mm, ss, ff):
        nominal = self._validate_components(hh, mm, ss, ff, position=True)
        minutes = 60 * hh + mm
        return ((60 * minutes + ss) * nominal + ff
                - self._drop_frame_count() * (minutes - minutes // 10))

    def samples_to_timecode(self, samples):
        if isinstance(samples, bool) or not isinstance(samples, int):
            raise TypeError("Sample position must be an integer.")
        if samples < 0:
            raise ValueError("Sample position cannot be negative.")
        try:
            rate_numerator, rate_denominator = self._conversion_ratio()
            frames = self._round_ratio(samples * rate_numerator, rate_denominator)
            return self._format_frames(frames)
        except OverflowError as exc:
            raise ValueError("Sample position exceeds the timecode conversion range.") from exc

    def timecode_to_samples(self, hh, mm, ss, ff):
        frames = self._position_frames(hh, mm, ss, ff)
        try:
            rate_numerator, rate_denominator = self._conversion_ratio()
            return self._round_ratio(frames * rate_denominator, rate_numerator)
        except OverflowError as exc:
            raise ValueError("Timecode position exceeds the sample conversion range.") from exc

    def duration_to_samples(self, hh, mm, ss, ff):
        """Convert a duration without applying drop-frame label exclusions."""
        nominal_fps = self._validate_components(hh, mm, ss, ff, position=False)
        try:
            total_frames = (hh * 3600 + mm * 60 + ss) * nominal_fps + ff
            rate_numerator, rate_denominator = self._conversion_ratio()
            return self._round_ratio(total_frames * rate_denominator, rate_numerator)
        except OverflowError as exc:
            raise ValueError("Timecode duration exceeds the sample conversion range.") from exc

ZMARK = 0x5a
MAX_PTX_BLOCK_DEPTH = 128
# These supported payload formats are byte records, not nested TLV streams.
# Treating an incidental 0x5A plus plausible size as a child would make later
# pointer relocation depend on arbitrary timestamps, gain values, or names.
FLAT_PTX_CONTENT_TYPES = frozenset({
    0x0002,  # Root pointer table.
    0x1028,  # Session sample rate.
    0x104F,  # Timeline event payload.
    0x2000,  # MIDI chunks (MdChun/MdNLB), not nested PTX blocks.
    0x204D,  # Session frame rate.
    0x2028,  # Framed musical tempo records, not nested PTBlock headers.
    0x2029,  # Meter records and their bar mirrors.
    0x260A,  # Volume automation envelope.
    0x262F,  # Fade geometry.
    0x2637,  # Clip Gain point dictionary.
})
# The leading UInt32 of these native lists is a count, never a child
# header. With a large list, e.g. 90 (5A 00 00 00), the bytes of the next
# real child can otherwise make a plausible false block.
RAW_PREFIX_PTX_CONTENT_TYPES = dict.fromkeys((
    0x1004, 0x1006, 0x1015, 0x1018, 0x1054, 0x1055, 0x1058, 0x2424, 0x2426,
    0x2603, 0x2624, 0x262a, 0x262c, 0x262e, 0x2630, 0x2634,
), 4)

# 0x262f: raw size -> (selector, pre-cut width, total width). The 32-byte
# Post profile shares the size but has no pre-cut field (selector 0x20).
_VARIABLE_CROSSFADES = {
    32: (0x11, 1, 1),
    33: (0x21, 1, 2),
    35: (0x32, 2, 3),
    36: (0x33, 3, 3),
}

# Tempo layout research shared by KatzZero (GitHub issues #4/#6 and PR #7).
# Framing, conversion origin, meter mirrors and write fields corroborated on
# controlled native sessions. Musical ticks are NOT generally samples * 40.
_MUSICAL_ZERO_TICKS = 1_000_000_000_000
_TICKS_PER_QUARTER = 960_000
_MUSICAL_WRITE_RATES = (44_100, 48_000)
_TICK_ANCHOR_FLAG = 1 << 62
_TEMPO_RECORD_TEMPLATE = bytes.fromhex(
    "436f6e737401002e000000544d530100140000000001000000000000000000"
    "10a5d4e800000000010000000000005e4000a60e00000000000000000000"
)
_METER_RECORD_TAIL = bytes.fromhex("01000300000000000200000003000000")

# The high nibble is the source-offset width, not a general layout permit.
# Native UInt8 offsets (0x1001) are readable but not a verified relink profile.
_RELINK_SOURCE_FLAGS = frozenset((0x0000, 0x0001, 0x2000, 0x2001, 0x3000, 0x3001, 0x4001))
_AUDIO_SOURCE_FLAGS = _RELINK_SOURCE_FLAGS | {0x1001}
_STATIC_GAIN_HEADER = bytes.fromhex("0146010016000000000001000000040000000000000000000000")

def u_endian_read2(buf, offset, is_bigendian):
    fmt = ">H" if is_bigendian else "<H"
    return struct.unpack_from(fmt, buf, offset)[0]

def u_endian_read4(buf, offset, is_bigendian):
    fmt = ">I" if is_bigendian else "<I"
    return struct.unpack_from(fmt, buf, offset)[0]


def _merge_unique_offset_mapping(target, source):
    duplicates = set(target).intersection(source)
    if duplicates:
        duplicate = min(duplicates)
        raise ValueError(f"Duplicate original block offset: 0x{duplicate:08x}.")
    target.update(source)


class PTBlock:
    def __init__(self, block_type, content_type, original_size=0):
        self.block_type = block_type
        self.content_type = content_type
        self.original_size = original_size
        self.items = [] # list of bytearray or PTBlock
        self.original_offset = 0

    def to_bytes(self, is_bigendian=False, base_offset=0):
        if not isinstance(is_bigendian, bool):
            raise TypeError("is_bigendian must be a boolean.")
        if isinstance(base_offset, bool) or not isinstance(base_offset, int):
            raise TypeError("base_offset must be an integer.")
        if base_offset < 0 or base_offset > 0xFFFFFFFF:
            raise ValueError("base_offset must fit an unsigned 32-bit offset.")
        return self._to_bytes(is_bigendian, base_offset, set())

    def _to_bytes(self, is_bigendian, base_offset, ancestors):
        if len(ancestors) > MAX_PTX_BLOCK_DEPTH:
            raise ValueError(
                f"PTBlock nesting exceeds {MAX_PTX_BLOCK_DEPTH} levels."
            )
        identity = id(self)
        if identity in ancestors:
            raise ValueError("Cycle detected in PTBlock tree.")
        ancestors.add(identity)
        try:
            return self._to_bytes_impl(is_bigendian, base_offset, ancestors)
        finally:
            ancestors.remove(identity)

    def _to_bytes_impl(self, is_bigendian, base_offset, ancestors):
        if isinstance(self.block_type, bool) or not isinstance(self.block_type, int):
            raise TypeError("block_type must be an integer.")
        if self.block_type < 0 or self.block_type > 0xFF:
            raise ValueError("block_type must fit the supported 8-bit PTX range.")
        if isinstance(self.content_type, bool) or not isinstance(self.content_type, int):
            raise TypeError("content_type must be an integer.")
        if self.content_type < 0 or self.content_type > 0xFFFF:
            raise ValueError("content_type must fit an unsigned 16-bit value.")
        if isinstance(self.original_size, bool) or not isinstance(self.original_size, int):
            raise TypeError("original_size must be an integer.")
        if self.original_size < 0 or self.original_size > 0xFFFFFFFF:
            raise ValueError("original_size must fit an unsigned 32-bit value.")
        if isinstance(self.original_offset, bool) or not isinstance(self.original_offset, int):
            raise TypeError("original_offset must be an integer.")
        if self.original_offset < -1 or self.original_offset > 0xFFFFFFFF:
            raise ValueError("original_offset must be -1 or an unsigned 32-bit value.")
        if base_offset < 0 or base_offset > 0xFFFFFFFF:
            raise OverflowError("Serialized block offset exceeds UInt32.")

        payload = bytearray()
        mapping = {}

        # Calculate start of payload
        current_offset = base_offset + 9

        for item in self.items:
            if isinstance(item, PTBlock):
                child_bytes, child_mapping = item._to_bytes(
                    is_bigendian, current_offset, ancestors
                )
                payload.extend(child_bytes)
                _merge_unique_offset_mapping(mapping, child_mapping)
                current_offset += len(child_bytes)
            else:
                if not isinstance(item, (bytes, bytearray)):
                    raise TypeError("PTBlock items must be bytes, bytearray, or PTBlock.")
                payload.extend(item)
                current_offset += len(item)

        fmt_type = ">H" if is_bigendian else "<H"
        fmt_size = ">I" if is_bigendian else "<I"
        fmt_ctype = ">H" if is_bigendian else "<H"

        if self.original_size == 0 and len(payload) == 0:
            size = 0
            header = bytearray([0x5a])
            header.extend(struct.pack(fmt_type, self.block_type))
            header.extend(struct.pack(fmt_size, size))
        else:
            size = len(payload) + 2
            if size > 0xFFFFFFFF:
                raise OverflowError("PTBlock payload exceeds the UInt32 size field.")
            header = bytearray([0x5a])
            header.extend(struct.pack(fmt_type, self.block_type))
            header.extend(struct.pack(fmt_size, size))
            header.extend(struct.pack(fmt_ctype, self.content_type))

        serialized_length = len(header) + len(payload)
        if base_offset + serialized_length > 0x100000000:
            raise OverflowError("Serialized PTBlock extends beyond the UInt32 file range.")

        if self.original_offset > 0:
            if self.original_offset in mapping:
                raise ValueError(
                    f"Duplicate original block offset: 0x{self.original_offset:08x}."
                )
            mapping[self.original_offset] = base_offset

        return header + payload, mapping


    def get_all_blocks(self, content_type=None):
        return self._get_all_blocks(content_type, set())

    def _get_all_blocks(self, content_type, ancestors):
        if len(ancestors) > MAX_PTX_BLOCK_DEPTH:
            raise ValueError(
                f"PTBlock nesting exceeds {MAX_PTX_BLOCK_DEPTH} levels."
            )
        identity = id(self)
        if identity in ancestors:
            raise ValueError("Cycle detected in PTBlock tree.")
        ancestors.add(identity)
        res = []
        try:
            if content_type is None or self.content_type == content_type:
                res.append(self)
            for item in self.items:
                if isinstance(item, PTBlock):
                    res.extend(item._get_all_blocks(content_type, ancestors))
            return res
        finally:
            ancestors.remove(identity)

class _PointerTable:
    """Native 0x0002 groups. Positions below are relative to its raw payload."""

    @classmethod
    def parse(cls, data):
        # Early/synthetic tables with only isolated records lack the native
        # group header. Never retry a recognized but invalid table as a scan.
        if len(data) < 8:
            return None
        first_path = data[8:14] == b"\x03\x00\xff\xff\xff\xff"
        if data[4:8] != b"\x01\x00\x00\x00" and not first_path:
            return None
        return cls(data)

    def __init__(self, data):
        # A group's key is a path of (content, parent, flag, ordinal).
        # The lists after it are independent of the number of path items.
        self.groups = []
        self.records = []
        self.parents = []
        self.targets = []
        self.single = []
        self.damaged_header = False
        self.collisions = []
        size = len(data)
        count, = struct.unpack_from("<I", data)
        if not count or count > (size - 4) // 19:
            raise ValueError("Invalid native 0x0002 group count.")
        pos = 4
        for group in range(count):
            if pos + 4 > size:
                raise ValueError("Truncated native 0x0002 path count.")
            start = pos
            depth, = struct.unpack_from("<I", data, pos)
            if group == 0 and depth != 1:
                # An older writer scanned every 4-byte window for offsets.
                # A real block at 0x30000 could cause bytes 6..7 of the
                # initial path depth to be overwritten on relocation. Read
                # this narrow historical case only with a fully valid tail.
                if (data[4:6] == b"\x01\x00"
                        and data[8:19] == b"\x03\x00" + b"\xff"*4 + bytes(5)):
                    self.damaged_header = True
                    self.collisions.append(6)
                    depth = 1
                else:
                    raise ValueError("Invalid native 0x0002 initial path.")
            pos += 4
            if not depth or depth > (size - pos - 4) // 11:
                raise ValueError("Invalid native 0x0002 path depth.")
            for level in range(depth):
                parent, flag = struct.unpack_from("<IB", data, pos + 2)
                if (level == 0) != (parent == 0xffffffff) or flag not in (0, 1):
                    raise ValueError("Invalid native 0x0002 parent or selector.")
                if level:
                    self.parents.append(pos + 2)
                pos += 11
            entries, = struct.unpack_from("<I", data, pos)
            count_pos = pos
            pos += 4
            if entries > (size - pos) // 15:
                raise ValueError("Invalid native 0x0002 pointer-run count.")
            first = len(self.records)
            for entry in range(entries):
                if pos + 5 > size:
                    raise ValueError("Truncated native 0x0002 pointer header.")
                marker, width, length = struct.unpack_from("<BHH", data, pos)
                end = pos + 5 + width
                if marker != 1 or length == 0 or width != 4 * length or end + 6 > size:
                    raise ValueError("Invalid native 0x0002 pointer vector.")
                if data[end:end + 6] != bytes(6):
                    # The same old relocation can straddle the last two
                    # padding bytes and the NEXT group's depth. Accept for
                    # inspection only if every shifted word is corroborated
                    # by an actual block in the session envelope.
                    if not (self.damaged_header and group + 1 < count
                            and entry + 1 == entries and data[end:end + 4] == bytes(4)
                            and data[end + 4:end + 6] == data[6:8]):
                        raise ValueError("Invalid native 0x0002 pointer padding.")
                    self.collisions.append(end + 4)
                self.records.append((pos, length))
                self.targets.extend(range(pos + 5, end, 4))
                if length == 1:
                    # Compatibility view for the old scalar-only helpers.
                    self.single.append((pos - 3, pos + 5))
                pos = end + 6
            self.groups.append((start, count_pos, first, entries))
        if pos != size:
            raise ValueError("Trailing bytes in native 0x0002 pointer table.")

    def check_editable(self):
        if self.damaged_header:
            raise ValueError("Damaged initial 0x0002 path: cannot safely edit this table.")

    def append(self, payload, anchor, new_offset):
        """Append a scalar record to the exact group containing the anchor."""
        self.check_editable()
        matches = [p for p in self.targets if struct.unpack_from("<I", payload, p)[0] == anchor]
        if len(matches) != 1:
            raise ValueError("Cannot locate the prototype's unique 0x0002 pointer record.")
        for _, count_pos, first, count in self.groups:
            records = self.records[first:first + count]
            if (matches[0] - 5, 1) not in records:
                continue
            if any(length != 1 for _, length in records):
                break
            pos = records[-1][0] + 15
            record = struct.pack("<BHHI6x", 1, 4, 1, new_offset)
            payload[pos:pos] = record
            struct.pack_into("<I", payload, count_pos, count + 1)
            return
        raise ValueError("Unsupported 0x0002 pointer vector for insertion.")

    def relocate(self, payload, mapping):
        """Relocate only actual fields; a count is never a block address."""
        changed = 0
        for positions in (self.parents, self.targets):
            for pos in positions:
                value, = struct.unpack_from("<I", payload, pos)
                dest = mapping.get(value)
                if dest is not None and dest != value:
                    self.check_editable()
                    struct.pack_into("<I", payload, pos, dest)
                    changed += 1
        return changed

    def _deletion_plan(self, data, removed_types, roots):
        """Validate track mirrors using path boundaries, not byte signatures."""
        if not any(t in (0x251a, 0x261c) for t in removed_types.values()):
            return set(), set(), {}
        if len(roots[0x2519]) != 1 or len(roots[0x2624]) != 1:
            raise ValueError("Unsupported 0x0002 track-deletion root layout.")
        display = roots[0x2519][0].original_offset
        mixer = roots[0x2624][0].original_offset
        primary = {}
        mirror = {}
        vector = None
        counters = []
        compact_display = roots[0x2519][0].block_type == 7
        for start, count_at, first, count in self.groups:
            kind, _, flag, ordinal = struct.unpack_from("<HIBI", data, start + 4)
            if kind not in (0x2519, 0x2624):
                continue
            path = [struct.unpack_from("<HIBI", data, pos)
                    for pos in range(start + 15, count_at, 11)]
            records = self.records[first:first + count]
            if not path:
                if (flag != 1 or ordinal or kind in primary
                        or any(width != 1 for _, width in records)):
                    raise ValueError("Unsupported 0x0002 track index.")
                primary[kind] = [struct.unpack_from("<I", data, p + 5)[0] for p, _ in records]
                continue
            if kind == 0x2519 and path[0][0] in (0x251b, 0x2716):
                if flag != 1 or path[0][1] != display:
                    raise ValueError("Unsupported 0x0002 track-count mirror.")
                if compact_display:
                    settings = [b for b in roots[0x2519][0].items
                                if isinstance(b, PTBlock) and b.content_type == 0x2716]
                    if (path != [(0x2716, display, 0, 0)] or len(settings) != 1
                            or count != 1 or records[0][1] != 1
                            or struct.unpack_from("<I", data, records[0][0] + 5)[0]
                            != settings[0].original_offset):
                        raise ValueError("Unsupported compact 0x0002 track-count mirror.")
                counters.append((start + 11, ordinal, path[0][0]))
                continue
            if count != 1:
                raise ValueError("Unsupported 0x0002 track vector count.")
            pos, length = records[0]
            if not flag and not ordinal and kind == 0x2519:
                if vector is not None or path != [(0x251a, display, 0, 0)]:
                    raise ValueError("Unsupported 0x251a pointer-list layout.")
                vector = pos
                continue
            if flag != 1 or not ordinal or length != 1 or (kind, ordinal) in mirror:
                raise ValueError("Unsupported 0x0002 track-deletion ordinal.")
            if kind == 0x2519:
                if path != [(0x251a, display, 0, 0)]:
                    raise ValueError("Unsupported 0x251a display path.")
            elif (len(path) != 3 or path[0] != (0x261c, mixer, 0, 0)
                  or path[1] != (0x261b, path[1][1], 0, 0)
                  or path[2] != (0x2627, path[2][1], 0, 0)):
                raise ValueError("Unsupported 0x261c mixer path.")
            target, = struct.unpack_from("<I", data, pos + 5)
            mirror[kind, ordinal] = start, path, target
        if vector is None or set(primary) != {0x2519, 0x2624}:
            raise ValueError("Missing native 0x0002 track mirrors.")
        width, total = struct.unpack_from("<HH", data, vector + 1)
        if (not total or width != total * 4 or len(mirror) != total * 2
                or len(primary[0x2519]) != total + 1 or len(primary[0x2624]) != total + 1
                or primary[0x2519][0] != display or primary[0x2624][0] != mixer):
            raise ValueError("Inconsistent 0x0002 track-deletion group counts.")
        # The older /7 catalog has a single 0x2716 and no 0x251b family.
        expected = [0x2716] if compact_display else [0x251b] * 6 + [0x2716]
        if (sorted(kind for _, _, kind in counters) != expected
                or any(n != total for _, n, _ in counters)):
            raise ValueError("Unsupported 0x0002 track-count mirrors.")
        # A pointer can address a real, surviving block on the wrong track.
        # Validate each retained pair against the new display/mixer order
        # while the original offsets are still available on the blocks.
        def direct(parent, code):
            return [x for x in parent.items if isinstance(x, PTBlock) and x.content_type == code]

        displays = direct(roots[0x2519][0], 0x251a)
        slots = direct(roots[0x2624][0], 0x261c)
        if len(displays) != 2 * len(slots):
            raise ValueError("Inconsistent retained display and mixer counts.")
        retained = []
        for i, slot_block in enumerate(slots):
            owners = direct(slot_block, 0x261b)
            chains = direct(owners[0], 0x2627) if len(owners) == 1 else []
            if len(chains) != 1:
                raise ValueError("Unsupported retained mixer insert path.")
            retained.append((displays[i].original_offset, displays[i + len(slots)].original_offset,
                             slot_block.original_offset, owners[0].original_offset,
                             chains[0].original_offset))
        omit = set()
        vector_removals = set()
        patches = {}
        indexed = set()
        compact = 0
        for ordinal in range(1, total + 1):
            if (0x2519, ordinal) not in mirror or (0x2624, ordinal) not in mirror:
                raise ValueError("Non-native 0x0002 track-deletion group ordinals.")
            item = vector + 5 + (ordinal - 1) * 4
            first_display, = struct.unpack_from("<I", data, item)
            ds, _, second_display = mirror[0x2519, ordinal]
            ms, path, insert = mirror[0x2624, ordinal]
            slot = primary[0x2624][ordinal]
            if primary[0x2519][ordinal] != second_display or path[1][1] != slot:
                raise ValueError("Inconsistent 0x0002 track-deletion targets.")
            references = ((first_display, 0x251a), (second_display, 0x251a),
                          (slot, 0x261c), (path[2][1], 0x261b), (insert, 0x2627))
            targets = tuple(target for target, _ in references)
            if len(set(targets)) != 5 or indexed.intersection(targets):
                raise ValueError("Duplicate 0x0002 track-deletion targets.")
            indexed.update(targets)
            if any(target in removed_types for target, _ in references):
                if not all(removed_types.get(target) == kind for target, kind in references):
                    raise ValueError("Inconsistent 0x0002 deleted-track mirrors.")
                omit.update((ds, ms))
                vector_removals.add(item)
            else:
                if compact >= len(retained) or targets != retained[compact]:
                    raise ValueError("Inconsistent retained 0x0002 track targets.")
                compact += 1
                patches[ds + 11] = patches[ms + 11] = compact
        if not compact or compact == total or compact != len(retained):
            raise ValueError("Invalid native 0x0002 track-deletion count.")
        for pos, _, _ in counters:
            patches[pos] = compact
        return omit, vector_removals, patches

    def rebuild(self, data, mapping, removed, removed_types, roots):
        """Filter original references, then emit the surviving groups."""
        self.check_editable()
        omit, vector_removals, patches = self._deletion_plan(data, removed_types, roots)
        out = bytearray(struct.pack("<I", len(self.groups) - len(omit)))
        for start, count_at, first, count in self.groups:
            if start in omit:
                continue
            key = data[start:count_at]
            for pos in range(start + 4, count_at, 11):
                parent, = struct.unpack_from("<I", data, pos + 2)
                if parent in removed:
                    raise ValueError("Deleted parent is still referenced by a native 0x0002 path.")
                if parent in mapping:
                    struct.pack_into("<I", key, pos + 2 - start, mapping[parent])
                if pos + 7 in patches:
                    struct.pack_into("<I", key, pos + 7 - start, patches[pos + 7])
            out.extend(key)
            counter = len(out)
            out.extend(bytes(4))
            kept = 0
            for pos, length in self.records[first:first + count]:
                values = []
                for field in range(pos + 5, pos + 5 + length * 4, 4):
                    target, = struct.unpack_from("<I", data, field)
                    if target in removed:
                        if length > 1 and field not in vector_removals:
                            raise ValueError("Unsupported deletion inside a 0x0002 pointer vector.")
                        continue
                    values.append(mapping.get(target, target))
                if values:
                    kept += 1
                    out.extend(struct.pack("<BHH", 1, len(values)*4, len(values)))
                    out.extend(struct.pack("<%dI" % len(values), *values))
                    out.extend(bytes(6))
            struct.pack_into("<I", out, counter, kept)
        return out

class _Mixer:
    """Validated direct paths into the current mixer. No cached file offsets."""

    # Reported as a "keep default" code. Its exact meaning is unconfirmed;
    # avoid turning these bytes into a plausible numeric setting or vice versa.
    _UNRESOLVED_PARAMETER = int.from_bytes(b"\x65\x5c\xdf\xd2", "little", signed=True)

    def __init__(self, session):
        self.session = session
        if getattr(session, "is_bigendian", False):
            raise ValueError("Mixer inspection requires a little-endian session.")

    @staticmethod
    def _child(parent, kind):
        matches = [x for x in parent.items if isinstance(x, PTBlock) and x.content_type == kind]
        if len(matches) != 1:
            raise ValueError(f"Expected one direct mixer block 0x{kind:04x}.")
        return matches[0]

    @staticmethod
    def _flat(block):
        if len(block.items) != 1 or not isinstance(block.items[0], (bytes, bytearray)):
            raise ValueError(f"Invalid flat mixer payload 0x{block.content_type:04x}.")
        return block.items[0]

    @staticmethod
    def _label(raw, pos=0):
        if pos + 4 > len(raw):
            raise ValueError("Missing mixer name length.")
        size, = struct.unpack_from("<I", raw, pos)
        pos += 4
        if pos + size > len(raw):
            raise ValueError("Truncated mixer name.")
        return raw[pos:pos + size].decode("utf-8").rstrip("\x00"), raw[pos + size:]

    def _catalog(self, kind, offset=0):
        roots = self.session._root_blocks(kind)
        if not roots:
            return []
        entries = roots[0].items
        if (len(roots) != 1 or not entries or not isinstance(entries[0], (bytes, bytearray))
                or len(entries[0]) != offset + 4
                or struct.unpack_from("<I", entries[0], offset)[0] != len(entries) - 1
                or any(not isinstance(x, PTBlock) for x in entries[1:])):
            raise ValueError(f"Invalid mixer catalog 0x{kind:04x}.")
        return entries[1:]

    def _tracks(self, track_name):
        if track_name is not None:
            if not isinstance(track_name, str):
                raise TypeError("Mixer track name must be a string.")
            if not track_name or "\0" in track_name:
                raise ValueError("Invalid mixer track name.")
        slots = self._catalog(0x2624)
        names = {}
        for meta in self._catalog(0x2107, 9) if slots else ():
            if meta.content_type != 0x210b or meta.block_type != 1:
                raise ValueError("Invalid mixer track metadata.")
            name, tail = self._label(self._flat(meta), 4)
            key = bytes(tail[8:16])
            if (len(tail) != 32 or tail[4:8] != b"\x2a\0\0\0" or not name
                    or "\0" in name or key in names or key == bytes(8)):
                raise ValueError("Invalid or duplicate mixer track identity.")
            names[key] = name
        seen = set()
        result = []
        for ordinal, slot in enumerate(slots):
            if slot.content_type not in (0x261c, 0x261d, 0x261e, 0x2621):
                if slot.get_all_blocks(0x2627) or slot.get_all_blocks(0x260d):
                    raise ValueError("Unsupported mixer track profile.")
                continue
            owner = slot if slot.content_type == 0x2621 else self._child(slot, 0x261b)
            identity = self._child(self._child(owner, 0x102d), 0x2619)
            if not identity.items or not isinstance(identity.items[-1], (bytes, bytearray)):
                raise ValueError("Missing mixer track identity.")
            tail = identity.items[-1]
            key = bytes(tail[8:16])
            # The legacy name at the start of 2619 can be stale after a
            # rename. Match its identity to the current 210b catalog instead.
            if (len(tail) != 18 or tail[4:8] != b"\x2a\0\0\0" or key in seen
                    or key not in names):
                raise ValueError("Unresolved or ambiguous mixer track identity.")
            seen.add(key)
            if track_name is None or names[key] == track_name:
                result.append((ordinal, names[key], owner))
        if track_name is not None and len(result) != 1:
            raise ValueError("Unknown or ambiguous mixer track name.")
        return result

    def _plugin(self, entry, catalog):
        insert = self._child(entry, 0x2615)
        if (entry.items[0] is not insert or insert.block_type != 1 or len(insert.items) != 3
                or not isinstance(insert.items[0], PTBlock)
                or (insert.items[0].content_type, insert.items[0].block_type) != (0x2626, 1)
                or insert.items[0].items or not isinstance(insert.items[1], (bytes, bytearray))
                or len(insert.items[1]) != 2):
            raise ValueError("Invalid mixer insert catalog link.")
        index, = struct.unpack("<H", insert.items[1])
        if (index >= len(catalog) or catalog[index].content_type != 0x1017
                or catalog[index].block_type != 9):
            raise ValueError("Unknown plug-in catalog reference.")
        raw = self._flat(catalog[index])
        name, descriptor = self._label(raw, 1)
        vendor_id, suffix = self._label(descriptor, 19)
        if not name or "\0" in name or raw[0] not in (3, 8) or len(suffix) != 12:
            raise ValueError("Unsupported plug-in catalog descriptor.")
        codes = b"".join(descriptor[i:i+4][::-1] for i in (0, 4, 8))
        plugin = self._child(insert, 0x2613)
        state_block = self._child(plugin, 0x1038)
        if (insert.items[2] is not plugin or plugin.block_type != 10 or len(plugin.items) < 2
                or not isinstance(plugin.items[0], (bytes, bytearray)) or len(plugin.items[0]) != 2
                or plugin.items[1] is not state_block):
            raise ValueError("Invalid mixer plug-in state path.")
        state = self._flat(state_block)
        if state_block.block_type != 2 or len(state) < 8:
            raise ValueError("Truncated plug-in state.")
        count, = struct.unpack_from("<I", state)
        split = entry.content_type == 0x2618
        if ((split and count != 10) or (not split and count not in (0, 1))
                or (not count and state != bytes(8))):
            raise ValueError("Inconsistent plug-in state and catalog identity.")
        pos = 4
        for _ in range(count):
            if pos + 24 > len(state):
                raise ValueError("Truncated plug-in state chunk.")
            length, = struct.unpack_from("<I", state, pos)
            if (length < 20 or pos + 4 + length > len(state) - 4
                    or state[pos + 12:pos + 20] != codes[:8]
                    or state[pos + 12:pos + 24] != state[16:28]):
                raise ValueError("Inconsistent plug-in state and catalog identity.")
            pos += length + 4
        # The final four bytes are opaque except for the named controls
        # layout, whose terminator is checked in controls().
        if pos + 4 != len(state):
            raise ValueError("Invalid plug-in state size.")
        return ({"plugin_name": name, "plugin_id": vendor_id, "catalog_index": index,
                 "catalog_code": codes.hex(), "state_count": count,
                 "state_code": bytes(state[16:28]).hex() if count else None},
                state_block)

    def inserts(self, track_name=None, only_slot=None):
        catalog = None
        for ordinal, name, owner in self._tracks(track_name):
            chain = self._child(owner, 0x2627)
            if (chain.block_type != 1 or len(chain.items) != 12 or chain.items[0] != b"\x0b\0"):
                raise ValueError("Invalid mixer insert slot count.")
            for slot, entry in enumerate(chain.items[1:]):
                if only_slot is not None and slot != only_slot:
                    continue
                if (not isinstance(entry, PTBlock)
                        or entry.block_type != (3 if entry.content_type == 0x2618 else 1)):
                    raise ValueError("Invalid insert slot.")
                if entry.content_type == 0x2625:
                    if len(entry.items) != 1 or self._child(entry, 0x2626).items:
                        raise ValueError("Invalid empty insert slot.")
                    continue
                multi_channels = None
                if entry.content_type == 0x2617:
                    if len(entry.items) != 2 or entry.items[-1] not in (b"\2", b"\6", b"\x08", b"\x0a"):
                        raise ValueError("Unsupported multi-mono insert.")
                    multi_channels = entry.items[-1][0]
                    entry = self._child(entry, 0x2616)
                if entry.content_type == 0x2618:
                    # Independently stored per-channel states. Two groups
                    # of eight and two; each table has its own selector.
                    multi_channels = 10
                    if len(entry.items) != 22 or entry.items[-1] != b"\0":
                        raise ValueError("Unsupported split multi-mono insert.")
                    for i in range(multi_channels):
                        prefix = b"\x08" if i == 0 else b"\x02" if i == 8 else b""
                        selector, table = entry.items[2*i + 1:2*i + 3]
                        if (selector not in (prefix + b"\0", prefix + b"\1")
                                or not isinstance(table, PTBlock) or table.content_type != 0x2614
                                or table.block_type != 1 or table.items != [bytes(4)]):
                            raise ValueError("Unsupported split multi-mono parameter tables.")
                    container = None
                elif entry.content_type == 0x2616:
                    container = self._child(entry, 0x2614)
                    if (entry.block_type != 1 or len(entry.items) != 3
                            or entry.items[1] not in (b"\0", b"\1") or entry.items[2] is not container):
                        raise ValueError("Invalid plug-in parameter selector.")
                else:
                    raise ValueError("Unsupported insert slot.")
                if catalog is None:
                    catalog = self._catalog(0x1018)
                info, state = self._plugin(entry, catalog)
                yield ({"track": name, "track_index": ordinal, "slot": slot,
                        "multi_mono": multi_channels is not None,
                        "multi_mono_channels": multi_channels, **info}, container, state)

    @staticmethod
    def _curve(raw, width):
        """Shared framing for 260a (Int16) and 260b (Int32), no interpolation."""
        if (len(raw) < 28 + width or raw[:4] != b"\x01\x46\x01\0"
                or struct.unpack_from("<I", raw, 4)[0] != len(raw) - 10
                or raw[-2:] != bytes(2)):
            raise ValueError("Invalid mixer automation envelope.")
        clock, count, size, segments, origin = struct.unpack_from("<HIHHQ", raw, 8)
        if (size != width or count != segments + 1
                or len(raw) != 28 + width + segments * (4 + width)
                or (clock, origin) not in ((0, 0), (1, _MUSICAL_ZERO_TICKS))):
            raise ValueError("Unsupported mixer automation clock, width or count.")
        nodes = []
        for i in range(count):
            j = 26 + i * (4 + width)
            time = struct.unpack_from("<I", raw, j - 4)[0] if i else 0
            if nodes and time <= nodes[-1][0]:
                raise ValueError("Mixer automation timestamps must strictly increase.")
            nodes.append((time, int.from_bytes(raw[j:j + width], "little", signed=True)))
        return "ticks" if clock else "samples", nodes

    def _parameter(self, param):
        if (not isinstance(param, PTBlock) or param.content_type != 0x260f
                or param.block_type != 2 or len(param.items) != 3 or param.items[0] != b"\x01"
                or not isinstance(param.items[2], (bytes, bytearray))):
            raise ValueError("Invalid plug-in parameter structure.")
        name, fields = self._label(param.items[2])
        parameter_id, end = self._label(fields, 12)
        index, bypass, continuous, enabled, steps, reserved = struct.unpack_from("<IBBBIB", fields)
        if (end or not name or bypass > 1 or continuous > 1 or enabled > 1 or reserved
                or (continuous and steps) or (not continuous and not 2 <= steps <= 1 << 31)):
            raise ValueError("Unsupported plug-in parameter descriptor.")
        lane = self._child(param, 0x260b)
        if lane.block_type != 1:
            raise ValueError("Invalid plug-in parameter lane.")
        unit, data = self._curve(self._flat(lane), 4)
        nodes = []
        for time, value in data:
            # Preserve raw signed codes. The scale is normalized, not dB/Hz.
            if value == self._UNRESOLVED_PARAMETER:
                decoded = None
            elif continuous:
                if not -(1 << 30) <= value < (1 << 30):
                    raise ValueError("Unverified continuous plug-in automation value.")
                decoded = 0.5 + value / (1 << 31)
            elif not 0 <= value < steps:
                raise ValueError("Invalid discrete plug-in automation value.")
            else:
                decoded = value
            nodes.append({"position": time, "raw": value, "value": decoded})
        return ({"parameter_name": name, "parameter_id": parameter_id,
                 "parameter_index": index, "timebase": unit, "enabled": bool(enabled),
                 "bypass": bool(bypass),
                 "kind": "normalized" if continuous else "discrete", "steps": steps,
                 "nodes": nodes}, lane)

    def controls(self, track_name, slot):
        """One named, single-chunk AAX controls table; no opaque-state scanning."""
        if track_name is None:
            raise TypeError("A mixer track is required.")
        self._index(slot, "insert slot", 10)
        found = [(row, block) for row, _, block in self.inserts(track_name, slot)]
        if len(found) != 1:
            raise ValueError("Expected one occupied plug-in slot.")
        row, block = found[0]
        raw = self._flat(block)
        # The outer record length is LE (_plugin). The inner chunk length
        # is BE and excludes the trailing four zeros. Multiple chunks can
        # have the same initial tag but a different total length.
        if (row["state_count"] != 1 or block.block_type != 2 or len(raw) < 80
                or raw[28:64] != b"elckComplete Controls State".ljust(36, b"\x00")
                or raw[12:16] != b"\xff" * 4 or raw[64:68] != b"\x01" * 4
                or struct.unpack_from(">I", raw, 8)[0] != len(raw) - 12):
            raise NotImplementedError("Expected one self-describing plug-in controls chunk.")
        end = len(raw) - 4
        if raw[end:] != bytes(4):
            raise ValueError("Invalid plug-in controls terminator.")
        values = {}
        pos = 68
        while pos < end:
            stop = raw.find(b"\x00", pos, end)
            if stop < pos + 3 or raw[pos:pos + 2] not in (b"d_", b"l_"):
                raise ValueError("Invalid plug-in control identifier.")
            identifier = raw[pos:stop].decode("ascii")
            if not identifier.isprintable() or identifier in values:
                raise ValueError("Invalid or duplicate plug-in control identifier.")
            pos = (stop + 4) & ~3
            width = 8 if identifier.startswith("d_") else 4
            if pos + width > end or any(raw[stop:pos]):
                raise ValueError("Invalid plug-in control padding or width.")
            value, = struct.unpack_from(">d" if width == 8 else ">i", raw, pos)
            if not math.isfinite(value):
                raise ValueError("Non-finite plug-in control value.")
            values[identifier] = value
            pos += width
        return row, block, values

    def copy_controls(self, source_track, source_slot, target_track, target_slot):
        source, src, controls = self.controls(source_track, source_slot)
        target, dst, current = self.controls(target_track, target_slot)
        if source["multi_mono"] or target["multi_mono"]:
            raise NotImplementedError("Copying multi-mono plug-in state is not verified.")
        if (not source["plugin_id"] or source["catalog_index"] != target["catalog_index"]
                or src.items[0][:68] != dst.items[0][:68] or list(controls) != list(current)):
            raise ValueError("Incompatible plug-in identities, channels or control tables.")
        # After matching framing and every padded key in order, differences
        # in this chunk are confined to the typed values. Keep the target
        # block, including its file offset and all external links.
        if src.items[0] != dst.items[0]:
            dst.items[0] = bytearray(src.items[0])
        return len(controls)

    def automation(self, track_name, slot):
        if slot is not None:
            self._index(slot, "insert slot", 10)
        for row, container, _ in self.inserts(track_name, slot):
            if container is None:
                continue
            if (container.block_type != 1 or not container.items
                    or not isinstance(container.items[0], (bytes, bytearray))
                    or len(container.items[0]) != 4):
                raise ValueError("Invalid plug-in parameter table.")
            # A count alone can describe the available parameters without
            # including any recorded lanes. Never synthesize default curves.
            params = container.items[1:]
            if params and struct.unpack("<I", container.items[0])[0] != len(params):
                raise ValueError("Inconsistent plug-in parameter count.")
            seen = set()
            for item in params:
                info, lane = self._parameter(item)
                if info["parameter_index"] in seen:
                    raise ValueError("Duplicate plug-in parameter index.")
                seen.add(info["parameter_index"])
                yield {**row, **info}, lane

    @staticmethod
    def _index(value, label, maximum=0xffffffff):
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{label} must be an integer.")
        if not 0 <= value <= maximum:
            raise ValueError(f"Invalid {label}.")

    def set_automation_value(self, track_name, slot, parameter_index, position, value):
        if track_name is None or slot is None:
            raise TypeError("A mixer track and an insert slot are required.")
        self._index(parameter_index, "parameter index")
        self._index(position, "parameter position")
        matches = [(row, lane) for row, lane in self.automation(track_name, slot)
                   if row["parameter_index"] == parameter_index]
        if len(matches) != 1:
            raise ValueError("Expected one stored plug-in automation parameter.")
        row, lane = matches[0]
        if (row["multi_mono"] or row["state_count"] != 1 or not row["enabled"]
                or row["bypass"] or len(row["nodes"]) < 2):
            raise NotImplementedError("Editing requires a non-multi-mono plug-in with a drawn curve.")
        index = next((i for i, node in enumerate(row["nodes"]) if node["position"] == position), None)
        if index is None:
            raise ValueError("No existing plug-in automation node at this position.")
        if row["kind"] == "normalized":
            if isinstance(value, bool) or not isinstance(value, (float, int)):
                raise TypeError("A normalized plug-in value must be numeric.")
            if not 0 <= value <= 1:
                raise ValueError("Normalized plug-in values must be in [0, 1].")
            code = min((1 << 30) - 1, round((value - 0.5) * (1 << 31)))
        else:
            self._index(value, "discrete plug-in value", row["steps"] - 1)
            code = value
        if code == self._UNRESOLVED_PARAMETER or row["nodes"][index]["value"] is None:
            raise NotImplementedError("Cannot overwrite or generate an unresolved plug-in code.")
        if row["nodes"][index]["raw"] != code:
            raw = bytearray(lane.items[0])
            struct.pack_into("<i", raw, 26 + index * 8, code)
            lane.items[0] = raw
        return code

    @staticmethod
    def _send_groups(owner):
        groups = [b for b in owner.items if isinstance(b, PTBlock) and b.content_type == 0x260d]
        if (owner.block_type == 11 and len(owner.items) >= 5 and groups
                and groups[0].block_type == 5 and owner.items[3] is groups[0]):
            # Earlier mixers store a sparse list: UInt16 count followed by
            # one UInt16 slot before each actual send. Never renumber gaps.
            metadata = owner.items[4]
            if not isinstance(metadata, (bytes, bytearray)) or len(metadata) < 2:
                raise ValueError("Missing sparse mixer send count.")
            count, = struct.unpack_from("<H", metadata)
            if count != len(groups) - 1 or count > 10:
                raise ValueError("Invalid sparse mixer send count.")
            if not count:
                return []
            selected = [None]*10
            for i, group in enumerate(groups[1:]):
                pos = 4 + 2*i
                if pos + 1 >= len(owner.items):
                    raise ValueError("Truncated sparse mixer send table.")
                tag = owner.items[pos]
                if (not isinstance(tag, (bytes, bytearray)) or len(tag) != (4 if i == 0 else 2)
                        or owner.items[pos + 1] is not group or group.block_type != 5):
                    raise ValueError("Invalid sparse mixer send ordinal.")
                slot, = struct.unpack_from("<H", tag, len(tag) - 2)
                if slot >= 10 or selected[slot] is not None:
                    raise ValueError("Invalid or duplicate sparse mixer send ordinal.")
                selected[slot] = group
            return selected
        if len(groups) == 1:
            # A legacy output alone is never send A. Do not reinterpret a
            # truncated modern group run as a complete output-only profile.
            if len(owner.items) > 4 and owner.items[4] == struct.pack("<I", 10):
                raise ValueError("Truncated mixer send table.")
            return []
        if (len(groups) != 11 or len(owner.items) < 24 or owner.items[3] is not groups[0]
                or owner.items[4] != struct.pack("<I", 10)
                or any(g.block_type != 6 for g in groups)):
            raise ValueError("Invalid main output and send table.")
        for i, group in enumerate(groups[1:]):
            if (owner.items[5 + 2*i] is not group or
                    (i and owner.items[4 + 2*i] != struct.pack("<H", i))):
                raise ValueError("Inconsistent mixer send ordinal.")
        return groups[1:]

    def _send(self, group):
        if group is None:
            return None
        items = group.items
        if len(items) == 6:
            if (group.block_type != 6 or items[1] != bytes(5) or items[4] != bytes(9)
                    or not isinstance(items[0], PTBlock)
                    or (items[0].content_type, items[0].block_type) != (0x1029, 14)
                    or len(self._flat(items[0])) != 279
                    or not isinstance(items[5], PTBlock)
                    or (items[5].content_type, items[5].block_type) != (0x485a, 2)
                    or len(self._flat(items[5])) != 5
                    or any(not isinstance(b, PTBlock) or (b.content_type, b.block_type) != (0x260c, 2)
                           or self._flat(b) != bytes(14) for b in items[2:4])):
                raise ValueError("Invalid empty mixer send.")
            return None
        expected = {0: (0x1029, 14), 2: (0x260e, 9), 4: (0x260a, 1), 6: (0x260a, 1),
                    8: (0x260c, 2), 9: (0x260c, 2), 11: (0x485a, 2)}
        if group.block_type == 5:
            expected = {0: (0x1029, 13), 2: (0x260e, 8), 4: (0x260a, 1), 6: (0x260a, 1),
                        8: (0x260c, 2), 9: (0x260c, 2), 11: (0x260a, 1)}
            if len(items) != 13 or items[7] != b"\0" or items[10] != b"\1" or items[12] != bytes(8):
                raise ValueError("Invalid sparse mixer send layout.")
        elif len(items) == 15:
            # The surround state adds LFE and one extra lane after the
            # panners. Neither is the level or mute of this send.
            expected = {0: (0x1029, 14), 2: (0x260e, 9), 4: (0x260a, 1), 6: (0x260a, 1),
                        8: (0x260a, 1), 9: (0x260c, 2), 10: (0x260c, 2),
                        12: (0x260a, 1), 14: (0x485a, 2)}
            if items[7] != b"\1" or items[11] != b"\1" or items[13] != bytes(8):
                raise ValueError("Invalid surround mixer send flags.")
        elif len(items) != 12 or items[7] != b"\0" or items[10] != bytes(9):
            raise ValueError("Unsupported mixer send layout.")
        if (items[1] != b"\x01\0" or items[3] != b"\1" or items[5] != b"\1"
                or any(not isinstance(items[i], PTBlock)
                       or (items[i].content_type, items[i].block_type) != pair
                       for i, pair in expected.items())):
            raise ValueError("Unsupported mixer send layout.")
        state, route = self._flat(items[0]), self._flat(items[2])
        name, suffix = self._label(route, 36)
        if not name or "\0" in name or len(suffix) != (18 if group.block_type == 5 else 19):
            raise ValueError("Invalid mixer send destination.")
        if len(state) != 279 or state[0] not in (0, 1):
            raise ValueError("Invalid mixer send snapshot.")
        level, mute = struct.unpack_from("<ii", state, 1)
        clock, levels = self._curve(self._flat(items[4]), 2)
        mute_clock, mutes = self._curve(self._flat(items[6]), 2)
        if (clock != mute_clock or any(value not in (0, 1) for _, value in mutes)
                or mute not in (0, 1)):
            raise ValueError("Inconsistent mixer send lanes.")
        return {"destination": name, "pre_fader": state[0] == 0, "level_db": level / 10,
                "muted": bool(mute), "timebase": clock,
                "level_nodes": [{"position": pos, "db": db / 10} for pos, db in levels],
                "mute_nodes": [{"position": pos, "muted": bool(m)} for pos, m in mutes]}

    def sends(self, track_name=None, only_slot=None):
        for ordinal, name, owner in self._tracks(track_name):
            for i, group in enumerate(self._send_groups(owner)):
                if only_slot is not None and i != only_slot:
                    continue
                info = self._send(group)
                if info is not None:
                    yield {"track": name, "track_index": ordinal, "slot": i, **info}, group

    def _bus_catalog(self):
        """Resolve each bus by its native identity, not its session index."""
        buses = {}
        mono = {}
        for i, item in enumerate(self._catalog(0x2603)):
            if (item.content_type != 0x2602 or item.block_type not in (10, 12, 14) or len(item.items) != 3
                    or not isinstance(item.items[0], (bytes, bytearray))
                    or not isinstance(item.items[-1], (bytes, bytearray))
                    or not isinstance(item.items[1], PTBlock) or item.items[1].content_type != 0x2601):
                raise ValueError("Unsupported mixer bus descriptor.")
            raw, _, suffix = item.items
            name, fields = self._label(raw, 2)
            if (raw[0] != 2 or not name or "\0" in name or len(fields) < 40
                    or len(suffix) < 7 or suffix[:2] not in (b"\xff\0", b"\2\0")):
                raise ValueError("Invalid mixer bus name or layout.")
            count, = struct.unpack_from("<I", fields)
            extra, = struct.unpack_from("<I", suffix, 3)
            if (not 0 < count <= 128 or extra > 128 - count or len(fields) != 40 + 2*count
                    or len(suffix) < 7 + 2*extra or fields[-28:-24] != b"\x2a\0\0\0"):
                raise ValueError("Invalid mixer bus channel list.")
            channels = (struct.unpack_from("<%dH" % count, fields, 4)
                        + struct.unpack_from("<%dH" % extra, suffix, 7))
            key = bytes(raw[-24:-16])
            if key in buses or key == bytes(8) or len(set(channels)) != len(channels):
                raise ValueError("Ambiguous mixer bus or channel identity.")
            buses[key] = (i, name, bytes(raw[-16:]), bytes([raw[1], suffix[2]]),
                          channels, suffix, item.block_type)
            if len(channels) == 1:
                mono.setdefault(channels[0], []).append((name, suffix))
        return buses, mono

    def _object_channel(self, mono, channel, obj, renderer, legacy):
        entries = mono.get(channel, ())
        if len(entries) != 1:
            raise ValueError("Ambiguous Atmos object subpath.")
        name, raw = entries[0]
        if raw[2:9] != b"\0\0\0\0\0\1\0":
            raise ValueError("Unsupported Atmos object channel.")
        label, tail = self._label(raw, 9)
        repeated, tail2 = self._label(tail, 14)
        category, end = self._label(tail2)
        if (not label or label != repeated or (not legacy and label != name)
                or len(end) < (10 if legacy else 12)
                or tail[:4] != struct.pack("<I", obj)
                or end[:4] != struct.pack("<I", renderer)
                or end[4:10] != b"\x0c\0\0\0\0\0"
                or (not legacy and end[10:12] != b"\1\1")):
            raise ValueError("Atmos object route and bus metadata disagree.")
        return category

    def _bed_channel(self, name, raw, renderer, count):
        # The bus records the renderer's starting channel twice.
        offset = 19 + 2 * struct.unpack_from("<I", raw, 3)[0]
        label, tail = self._label(raw, offset)
        category, fields = self._label(tail)
        repeated, tail = self._label(fields, 12)
        group, end = self._label(tail)
        if (name != label or name != repeated or category != group or len(end) < 12
                or fields[:4] != struct.pack("<I", renderer) or fields[:4] != end[3:7]
                or fields[4:6] != b"\x11\x11" or end[7] != raw[2]
                or end[8:12] != struct.pack("<I", count)):
            raise ValueError("Atmos bed route and bus metadata disagree.")
        return category

    def _route(self, block, catalog):
        if block.content_type != 0x260e or block.block_type not in (7, 8, 9):
            raise ValueError("Unsupported mixer route.")
        raw = self._flat(block)
        name, tail = self._label(raw, 36)
        buses, mono = catalog
        key = bytes(raw[12:20])
        legacy = block.block_type == 8
        if key not in buses or len(tail) != 10 + block.block_type or raw[8:12] != b"\x2a\0\0\0":
            raise ValueError("Unresolved mixer route.")
        index, expected, parent, fmt, channels, suffix, version = buses[key]
        if version != {7: 10, 8: 12, 9: 14}[block.block_type]:
            raise ValueError("Inconsistent mixer bus and route versions.")
        extensions = {(8, 0x14): (6, 0x24), (8, 0x0e): (4, 0x20), (9, 0x0e): (2, 0x1e)}
        if fmt == b"\x0a\x11" and tail[0] == 10 and (block.block_type, tail[1]) in extensions:
            # The final list extends the initial eight + two channels.
            extra, code = extensions[block.block_type, tail[1]]
            if (len(channels) != 10 or len(suffix) != (28 if legacy else 32) + 2*extra
                    or suffix[23] != tail[17] or tail[17] != code
                    or (not legacy and suffix[-4:] != b"\0\0\xfe\xff")
                    or struct.unpack_from("<I", suffix, 24)[0] != extra):
                raise ValueError("Invalid extended mixer bus channels.")
            channels += struct.unpack_from("<%dH" % extra, suffix, 28)
            if len(set(channels)) != len(channels):
                raise ValueError("Duplicate extended mixer bus channel.")
            fmt = bytes(tail[:2])
        if name != expected or raw[20:36] != parent or tail[:2] != fmt or tail[10] != 0:
            raise ValueError("Mixer route and bus disagree.")
        info = {"destination": name, "bus_index": index, "bus_id": key.hex(),
                "route_index": struct.unpack_from("<H", raw)[0],
                "format_code": fmt.hex(), "channels": list(channels),
                "role": "bus", "object_index": None, "renderer_channel": None,
                "category": None}
        obj, = struct.unpack_from("<Q", tail, 2)
        renderer, = struct.unpack_from("<I", tail, 11)
        if obj == 0xffffffffffffffff and renderer == 0xffffffff:
            return info
        if renderer == 0xffffffff or renderer + len(channels) > 128:
            raise ValueError("Invalid Atmos renderer channel range.")
        if (obj == 0xffffffffffffffff and fmt == b"\x0e\x11" and len(channels) == 10
                and tail[15:] == b"\0\x11\x11\0"):
            info["role"] = "bed"
            info["category"] = self._bed_channel(name, suffix, renderer, len(channels))
        elif (legacy and obj == 0xffffffffffffffff and fmt == b"\0\0"
              and len(channels) == 1 and tail[15:] == b"\0\x11\0"):
            # A subpath carries its parent's renderer base, NOT the index
            # of the individual speaker. Check the parent bus explicitly.
            bed = buses.get(parent[8:])
            if (not bed or bed[6] != 12 or bed[3] != b"\x0e\x11" or len(bed[4]) != 10
                    or channels[0] not in bed[4] or bed[5][21:23] != b"\1\0"):
                raise ValueError("Unresolved Atmos bed subpath.")
            label, fields = self._label(bed[5], 23)
            if not label or len(fields) != 14 or fields[4:10] != struct.pack("<IH", renderer, 0x1111):
                raise ValueError("Invalid Atmos bed subpath renderer.")
            info.update(role="bed_subpath", parent_bus=bed[1])
        elif (obj + len(channels) <= 128 and (fmt, len(channels)) in
              ((b"\0\0", 1), (b"\1\1", 2)) and tail[15:18] == bytes((0, 12, fmt[1]))
              and (legacy or not tail[18])):
            categories = {self._object_channel(mono, channel, obj + i, renderer + i, legacy)
                          for i, channel in enumerate(channels)}
            if len(categories) != 1:
                raise ValueError("Inconsistent Atmos object channel categories.")
            info.update(role="object", object_index=obj, category=categories.pop())
        else:
            raise ValueError("Unrecognized mixer renderer assignment.")
        info["renderer_channel"] = renderer
        return info

    def _mixer_paths(self, track_name, send_slot):
        """Select one main or populated send path per matching mixer track."""
        if send_slot is not None:
            self._index(send_slot, "send slot", 9)
        catalog = None
        for ordinal, name, owner in self._tracks(track_name):
            sends = self._send_groups(owner)
            if send_slot is None:
                group = owner.items[3] if sends else self._child(owner, 0x260d)
            else:
                if not sends:
                    continue
                group = sends[send_slot]
                if self._send(group) is None:
                    continue
            items = group.items
            legacy = group.block_type == 5
            if (group.block_type not in (5, 6) or len(items) < 6
                    or not isinstance(items[0], PTBlock) or items[0].content_type != 0x1029
                    or items[0].block_type != (13 if legacy else 14)
                    or len(self._flat(items[0])) != 279
                    or not isinstance(items[1], (bytes, bytearray))):
                raise ValueError("Unsupported modern mixer output profile.")
            if (legacy and send_slot is None and len(items) == 11 and items[1] == b"\0\0\1"
                    and not any(isinstance(b, PTBlock) and b.content_type == 0x260e for b in items)
                    and all(isinstance(x, PTBlock) and x.content_type == 0x260c
                            and x.items == [bytes(14)] for x in items[6:8])):
                continue
            if items[1] not in (b"\1\0", b"\2\0"):
                raise ValueError("Unknown mixer route count.")
            count = items[1][0]
            records = [b for b in items if isinstance(b, PTBlock) and b.content_type == 0x260e]
            if (len(records) != count or records != items[2:2 + count]
                    or any(b.block_type not in ((7, 8, 9) if legacy else (9,)) for b in records)):
                raise ValueError("Invalid mixer route count or order.")
            if catalog is None:
                catalog = self._bus_catalog()
            routes = [self._route(b, catalog) for b in records]
            if len({r["bus_id"] for r in routes}) != count:
                raise ValueError("Duplicate mixer route.")
            yield {"track": name, "track_index": ordinal, "send_slot": send_slot,
                   "routes": routes}, group

    @staticmethod
    def _pan_pair(group, send_slot):
        """Match the direct panner pair, including its surrounding selectors."""
        items = group.items
        # (number of routes, direct lanes before the pair, after the pair).
        profiles = {
            (False, 10): (1, 1, 0), (False, 12): (1, 1, 1),
            (False, 13): (1, 3, 0), (False, 15): (1, 3, 1),
            (False, 18): (2, 3, 2), (True, 12): (1, 2, 0),
            (True, 15): (1, 3, 1),
        }
        key = (send_slot is not None, len(items))
        legacy = group.block_type == 5
        if legacy:
            profiles = {(False, 13): (1, 2, 1), (True, 13): (1, 2, 1),
                        (False, 14): (1, 3, 1), (False, 16): (1, 3, 2)}
        if key not in profiles:
            raise ValueError("Unsupported mixer panner layout.")
        routes, before, after = profiles[key]
        if items[1] != struct.pack("<H", routes):
            raise ValueError("Unexpected mixer panner path count.")
        index = 2 + routes
        for i in range(before + after):
            if i == before:
                index += 2 + int(before < 3)
            if (items[index] != b"\1" or not isinstance(items[index + 1], PTBlock)
                    or items[index + 1].content_type != 0x260a or items[index + 1].block_type != 1):
                raise ValueError("Unexpected mixer panner lane.")
            index += 2
        first = 2 + routes + 2*before
        if before < 3:
            if items[first] != bytes(3 - before):
                raise ValueError("Unexpected mixer panner selectors.")
            first += 1
        pair = items[first:first + 2]
        if (any(not isinstance(v, PTBlock) or (v.content_type, v.block_type) != (0x260c, 2)
                for v in pair) or items[-1 if legacy else -2] != bytes(9 - after)
                or (not legacy and (not isinstance(items[-1], PTBlock)
                    or (items[-1].content_type, items[-1].block_type) != (0x485a, 2)))):
            raise ValueError("Malformed mixer panner pair.")
        return pair

    def panners(self, track_name=None, send_slot=None):
        for path, group in self._mixer_paths(track_name, send_slot):
            state = self._flat(group.items[0])
            for bank, panel in enumerate(self._pan_pair(group, send_slot)):
                if panel.items == [bytes(14)]:
                    continue
                compact = (group.block_type == 5 and len(panel.items) == 3
                           and panel.items[2] == bytes(13))
                if len(panel.items) != 28 and not compact:
                    raise ValueError("Unsupported mixer panner bank.")
                lanes = []
                for i in range(1 if compact else 14):
                    flag, lane = panel.items[2*i:2*i+2]
                    if (flag != b"\1" or not isinstance(lane, PTBlock)
                            or (lane.content_type, lane.block_type) != (0x260a, 1)):
                        raise ValueError("Invalid mixer panner selector or lane.")
                    clock, values = self._curve(self._flat(lane), 2)
                    mirrors = [struct.unpack_from("<i", state, pos)[0]
                               for pos in self._pan_mirrors(bank, i)]
                    lanes.append({"lane": i, "timebase": clock, "snapshots": mirrors,
                                  "nodes": [{"position": t, "value": v} for t, v in values]})
                yield {**path, "routes": copy.deepcopy(path["routes"]) if bank else path["routes"],
                       "bank": bank, "link_flags": bytes(state[69:72]).hex(),
                       "lanes": lanes}, panel, group.items[0]

    @staticmethod
    def _pan_mirrors(bank, lane):
        if lane < 7:
            return 13 + bank*28 + lane*4, 99 + bank*28 + lane*4
        if lane == 7:
            return (79 + bank*4,)
        if lane == 8:
            return 155 + bank*48, 159 + bank*48
        return ()

    def set_spatial_pan(self, track_name, x, y, elevation):
        if track_name is None:
            raise TypeError("A mixer track is required.")
        if x is None and y is None and elevation is None:
            raise ValueError("Supply x, y or elevation.")
        for label, value, low in (("x", x, -100), ("y", y, -100), ("elevation", elevation, 0)):
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, int):
                    raise TypeError(f"{label} must be an integer.")
                if not low <= value <= 100:
                    raise ValueError(f"{label} must be within {low}..100.")
        banks = list(self.panners(track_name))
        if not banks or [item[0]["bank"] for item in banks] != list(range(len(banks))):
            raise ValueError("No unambiguous primary spatial panner.")
        row, _, snapshot = banks[0]
        current = self._flat(snapshot)
        routes = sorted((path["role"], path["format_code"], len(path["channels"]))
                        for path in row["routes"])
        stereo = len(banks) == 2
        modern = snapshot.block_type == 14
        if modern:
            if (not stereo or routes not in ([("bus", "0e11", 10)],
                                            [("bus", "0e11", 10), ("object", "0101", 2)])
                    or elevation is not None or (y is not None and y < 0)):
                raise NotImplementedError("Only linked X/Y on verified modern spatial paths.")
        elif (len(routes) != 1 or routes[0] not in
              (("object", "0000", 1), ("bus", "0a14", 16), ("bus", "0a0e", 14))
              or (stereo and routes[0] != ("bus", "0a14", 16))):
            raise NotImplementedError("Unsupported spatial panner route profile.")
        if current[69:72] != (b"\1\1\1" if stereo else bytes(3)):
            raise ValueError("Unverified spatial channel link flags.")
        if stereo and x is not None and (not modern or x > 0):
            raise NotImplementedError("Only mirrored modern stereo X (-100..0) is verified.")
        new_state = bytearray(current)
        changes = []
        baseline = None
        for info, panel, owner in banks:
            lanes = info["lanes"]
            if (owner is not snapshot or len(lanes) != 14
                    or any(len(l["nodes"]) != 1 or l["timebase"] != "samples" for l in lanes)):
                raise ValueError("Spatial writing requires complete static sample-based banks.")
            values = [lane["nodes"][0]["value"] for lane in lanes]
            if (values[0] != values[1] or not -100 <= values[0] <= 100
                    or not -100 <= values[2] <= 100 or not 0 <= values[8] <= 100
                    or any(v != values[i] for i, lane in enumerate(lanes)
                           for v in lane["snapshots"])):
                raise ValueError("Inconsistent spatial panner mirrors.")
            if baseline is not None and (baseline[0] != -values[0] or baseline[0] > 0
                    or (baseline[2], baseline[8]) != (values[2], values[8])):
                raise ValueError("Unequal linked spatial values.")
            baseline = values
            horizontal = -x if info["bank"] and x is not None else x
            for i, target in ((0, horizontal), (1, horizontal), (2, y), (8, elevation)):
                if target is None or values[i] == target:
                    continue
                lane = panel.items[2*i + 1]
                payload = bytearray(self._flat(lane))
                struct.pack_into("<h", payload, 26, target)
                for pos in self._pan_mirrors(info["bank"], i):
                    struct.pack_into("<i", new_state, pos, target)
                changes.append((lane, payload))
        if changes:
            snapshot.items[0] = new_state
            for lane, payload in changes:
                lane.items[0] = payload
        return int(bool(changes))

    def audio_volume_lane(self, track_name):
        """Resolve the main Audio fader by identity, never by playlist order."""
        ordinal, _, owner = self._tracks(track_name)[0]
        slot = self.session._root_blocks(0x2624)[0].items[ordinal + 1]
        if slot.content_type != 0x261c:
            raise ValueError("Volume node requires an Audio mixer track.")
        if self._send_groups(owner):
            # The main output and the ten sends have the same content type.
            # Item 3 was checked by _send_groups, including the send ordinals.
            state = owner.items[3]
            if (slot.block_type != 6 or owner.block_type != 15
                    or len(state.items) not in (13, 15)
                    or state.items[7] != b"\x01" or not isinstance(state.items[8], PTBlock)
                    or state.items[8].content_type != 0x260a):
                raise ValueError("Unverified main Volume state beside mixer sends.")
        else:
            state = self._child(owner, 0x260d)
            if (len(slot.get_all_blocks(0x260d)) != 1 or len(state.items) < 8
                    or state.items[7] != b"\x00"):
                raise ValueError("Unverified principal Volume state.")
        items = state.items
        if (any(not isinstance(items[i], PTBlock) or items[i].content_type != kind
                for i, kind in ((0, 0x1029), (2, 0x260e), (4, 0x260a), (6, 0x260a)))
                or items[1] != b"\x01\x00" or items[3] != b"\x01" or items[5] != b"\x01"):
            raise ValueError("Unverified principal Volume lane in 0x260d.")
        return items[4]

    def set_send(self, track_name, slot, level_db, pre_fader):
        if track_name is None:
            raise TypeError("A mixer track is required.")
        self._index(slot, "send slot", 9)
        if level_db is None and pre_fader is None:
            raise ValueError("Supply level_db or pre_fader for the send.")
        if pre_fader is not None and not isinstance(pre_fader, bool):
            raise TypeError("pre_fader must be a boolean.")
        if level_db is not None:
            if not isinstance(level_db, (int, float)) or isinstance(level_db, bool):
                raise TypeError("Send level must be numeric.")
            if not -144 <= level_db <= 12:
                raise ValueError("Send level must be in [-144, 12] dB.")
        matches = list(self.sends(track_name, slot))
        if len(matches) != 1:
            raise ValueError("Expected one occupied mixer send slot.")
        info, group = matches[0]
        snapshot, lane = group.items[0], group.items[4]
        state = bytearray(snapshot.items[0])
        if pre_fader is not None:
            state[0] = int(not pre_fader)
        if level_db is not None:
            if len(info["level_nodes"]) != 1:
                raise NotImplementedError("A static send level cannot replace an automated lane.")
            current, = struct.unpack_from("<i", state, 1)
            if state[1:5] != state[87:91] or current != struct.unpack_from("<h", lane.items[0], 26)[0]:
                raise ValueError("Send level mirrors disagree.")
            value = round(level_db * 10)
            curve = bytearray(lane.items[0])
            struct.pack_into("<i", state, 1, value)
            struct.pack_into("<i", state, 87, value)
            struct.pack_into("<h", curve, 26, value)
            lane.items[0] = curve
        snapshot.items[0] = state


class ProToolsSession:
    def __init__(self, file_path):
        file_path = os.path.abspath(
            _coerce_string_path(file_path, "file_path")
        )
        self.file_path = file_path
        logger.info("Loading %s...", file_path)
        self.data = unxor_session(file_path)

        if self.data[0x11] == 0x01:
            raise ValueError(
                "Big-endian PTX sessions are not supported by the payload API."
            )
        self.is_bigendian = False

        # Parse root blocks
        self.root_items = []

        pos = 0x14
        current_bytes = bytearray()

        while pos < len(self.data):
            if self.data[pos] == ZMARK:
                block, jump = self._parse_block(pos, len(self.data))
                if block:
                    if current_bytes:
                        self.root_items.append(current_bytes)
                        current_bytes = bytearray()
                    self.root_items.append(block)
                    pos += jump
                    continue
            current_bytes.append(self.data[pos])
            pos += 1

        if current_bytes:
            self.root_items.append(current_bytes)

        self._validate_session_envelope()
        self._parse_session_metadata()

        # Tracks original_offset values of blocks that were physically
        # removed from the tree (e.g. by delete_clip_group()). These no
        # longer appear in global_mapping at save() time, so their stale
        # 0x0002 records must be purged explicitly instead of left dangling.
        self._removed_offsets = []
        # ``delete_tracks()`` also has to compact grouped 0x0002 path and
        # vector mirrors. Keep the original content type for the blocks
        # it removes so that save() can identify those mirrors strictly,
        # rather than guessing from a relocated offset value.
        self._removed_block_types = {}

    @staticmethod
    def _is_initial_pointer_block(item):
        """Identify the special first 0x0001 block represented generically."""
        return (
            isinstance(item, PTBlock)
            and item.block_type == 0x0001
            and item.original_size == 4
            and item.original_offset == 0x14
        )

    def _content_root_items(self):
        """Return roots excluding the special 0x0001 pointer pseudo-content."""
        if self.root_items and self._is_initial_pointer_block(self.root_items[0]):
            return self.root_items[1:]
        return self.root_items

    def _root_blocks(self, content_type):
        return [
            root for root in self._content_root_items()
            if isinstance(root, PTBlock) and root.content_type == content_type
        ]

    def _validate_session_envelope(self):
        """Validate the PTX header and the two root pointer structures."""
        _validate_ptx_header(self.data)

        if not self.root_items or not isinstance(self.root_items[0], PTBlock):
            raise ValueError("Missing initial 0x0001 pointer block.")
        pointer_block = self.root_items[0]
        if (
            pointer_block.original_offset != 0x14
            or pointer_block.block_type != 0x0001
            or pointer_block.original_size != 4
        ):
            raise ValueError("Invalid initial 0x0001 pointer block.")

        pointer_tables = self._root_blocks(0x0002)
        if len(pointer_tables) != 1:
            raise ValueError("A unique root 0x0002 pointer table is required.")
        pointer_table = pointer_tables[0]
        if self.root_items[-1] is not pointer_table:
            raise ValueError("The 0x0002 pointer table must be the final root block.")
        if pointer_table.original_offset + 7 + pointer_table.original_size != len(self.data):
            raise ValueError("The 0x0002 pointer table does not end at end-of-file.")

        pointer_format = ">I" if self.is_bigendian else "<I"
        declared_pointer = struct.unpack_from(pointer_format, self.data, 0x1B)[0]
        if declared_pointer != pointer_table.original_offset:
            raise ValueError(
                "The 0x0001 block does not point to the root 0x0002 table."
            )

        parsed_offsets = set()

        def collect_offsets(node):
            if not isinstance(node, PTBlock):
                return
            parsed_offsets.add(node.original_offset)
            for child in node.items:
                collect_offsets(child)

        for root in self.root_items:
            collect_offsets(root)

        pointer_payload = bytearray()
        for item in pointer_table.items:
            if not isinstance(item, (bytes, bytearray)):
                raise ValueError("Invalid nested block inside root 0x0002 table.")
            pointer_payload.extend(item)
        native = _PointerTable.parse(pointer_payload)
        self._damaged_pointer_table = native is not None and native.damaged_header
        if native is not None:
            if any(struct.unpack_from("<I", pointer_payload, pos)[0] not in parsed_offsets
                   for pos in native.collisions):
                raise ValueError("Invalid native 0x0002 initial path.")
            positions = native.targets
        else:
            positions = [pos for _, pos in self._validate_0002_record_layout(pointer_payload)]
        for pointer_position in positions:
            target = struct.unpack_from(
                pointer_format, pointer_payload, pointer_position
            )[0]
            if target not in parsed_offsets:
                raise ValueError(
                    f"0x0002 record references unknown block offset {target}."
                )

    def _collect_offsets_recursive(self, node, out):
        """Recursively collect original_offset (>0) of node and all its
        PTBlock descendants. Used before removing a block from the tree so
        we know which 0x0002 records must be purged at save() time."""
        if isinstance(node, PTBlock):
            if node.original_offset and node.original_offset > 0:
                out.append(node.original_offset)
            for child in node.items:
                self._collect_offsets_recursive(child, out)

    @staticmethod
    def _collect_offset_types_recursive(node, out):
        """Record original PTBlock offsets and content types before removal."""
        if isinstance(node, PTBlock):
            if node.original_offset and node.original_offset > 0:
                out[node.original_offset] = node.content_type
            for child in node.items:
                ProToolsSession._collect_offset_types_recursive(child, out)

    def get_tracks(self):
        """Read main-playlist names, including corroborated anonymous channels.

        Catalog-derived names are returned without changing playlist headers.
        A stereo pair keeps two playlist entries with the same track name.
        This read-only resolution does not extend track/timeline writers.
        """
        return [name for _, name, _ in self._validated_main_playlists(allow_anonymous=True)]

    def get_track_inserts(self, track_name=None):
        """Return occupied insert slots by mixer track. Slot indexes are zero-based.

        The catalog and instance codes can differ in the channel variant.
        Neither code is a preset name or a decoded proprietary plug-in state.
        """
        return [row for row, _, _ in _Mixer(self).inserts(track_name)]

    def get_plugin_state(self, track_name, slot):
        """Read a named, single-chunk controls table from an occupied insert.

        Return a fresh mapping of stored IDs (including d_/l_) to numbers,
        not automation values or display units. Opaque and multi-chunk states
        are deliberately not decoded; insert listing remains available.
        """
        return _Mixer(self).controls(track_name, slot)[2]

    def copy_plugin_state(self, source_track, source_slot, target_track, target_slot):
        """Copy stored controls between compatible inserts in this session.

        Both must have the same catalog entry, instance code and ordered
        controls. No multi-mono, automation, bypass, routing or slot changes.
        Return the number of controls in the table. Call save() separately.
        """
        return _Mixer(self).copy_controls(source_track, source_slot, target_track, target_slot)

    def get_plugin_automation(self, track_name=None, slot=None):
        """Return stored plug-in curves, not presets or rendered parameter values.

        Each node has a position in the lane's timebase, a signed raw code and
        a normalized [0, 1] or discrete value (None for the unresolved byte
        pattern 65 5c df d2). Insert slots start at zero.
        """
        return [row for row, _ in _Mixer(self).automation(track_name, slot)]

    def set_plugin_automation_value(self, track_name, slot, parameter_index, position, value):
        """Update an existing plug-in breakpoint and return its encoded Int32.

        Position uses the lane's native samples or ticks. Continuous values are
        normalized to [0, 1], discrete values use the parameter's integer range.
        No changes to node timing, plug-in state, bypass switches or routing.
        """
        return _Mixer(self).set_automation_value(track_name, slot, parameter_index,
                                                 position, value)

    def get_track_sends(self, track_name=None):
        """Read occupied sends (0..9), keeping snapshots and automation distinct."""
        return [row for row, _ in _Mixer(self).sends(track_name)]

    def set_track_send(self, track_name, slot, *, level_db=None, pre_fader=None):
        """Edit a populated send's static level and/or pre/post switch.

        Send A is slot 0. Level is rounded to a tenth of a dB and requires
        one constant node and matching state copies. An automated level is
        never collapsed. No send creation, destination or mute changes.
        """
        _Mixer(self).set_send(track_name, slot, level_db, pre_fader)

    def get_mixer_routes(self, track_name=None, *, send_slot=None):
        """Return main output paths, or one populated send slot (0..9).

        A path contains the mixer track identity and an ordered routes list.
        Each route includes the bus name, ID, channel IDs and raw format code.
        Recognized renderer assignments additionally expose their role, the
        stored object index and/or first renderer channel (zero-based).
        These are assignments, not a statement that an object is audible.
        """
        return [path for path, _ in _Mixer(self)._mixer_paths(track_name, send_slot)]

    def get_mixer_panners(self, track_name=None, *, send_slot=None):
        """Read populated panner banks and their native Int16 automation.

        The bank number is a storage index, not a guarantee of an active
        speaker. Lanes 0/1, 2 and 8 carry X positions, Y and elevation in
        the verified spatial profile. link_flags contains three raw bytes
        as hex. Values are raw, never clamped.
        """
        return [row for row, _, _ in _Mixer(self).panners(track_name, send_slot)]

    def set_spatial_pan(self, track_name, *, x=None, y=None, elevation=None):
        """Change existing static object or multichannel panner coordinates.

        X and Y are integers in [-100, 100], elevation in [0, 100]. Mono
        updates both equal X values. Linked stereo supports Y/elevation on
        legacy extended buses or mirrored X (-100..0) and Y (0..100) on
        modern 0e11 paths. No independent stereo X, route assignment,
        object creation or automation replacement. Return 1 if changed,
        0 if identical; save separately.
        """
        return _Mixer(self).set_spatial_pan(track_name, x, y, elevation)

    def get_track_outputs(self):
        """Read [(track_name, [output_name])] for verified mono Audio bus outputs.

        All tracks must have the corroborated mono Audio identities and one
        principal output, matching one autonomous mono or stereo bus in live 0x2603
        catalog. Unsupported/ambiguous profiles raise ValueError, never return
        a partial list. This method never mutates routing or searches cached data.
        """
        return [(name, [output]) for name, output, _ in self._validated_bus_track_outputs()]

    def _validated_bus_track_outputs(self):
        """Return verified (track_name, output_name, descriptor) from the live tree."""
        def fail(reason):
            raise ValueError("Unsupported mono bus track-output profile (%s)." % reason)

        def direct(parent, kind):
            return [b for b in parent.items if isinstance(b, PTBlock) and b.content_type == kind]

        def first_raw(block):
            if not block.items or not isinstance(block.items[0], (bytes, bytearray)):
                fail("missing raw payload")
            return bytes(block.items[0])

        def name_at(payload, offset):
            if len(payload) < offset + 4:
                fail("truncated name length")
            size = struct.unpack_from("<I", payload, offset)[0]
            end = offset + 4 + size
            if not size or end > len(payload):
                fail("invalid name length")
            try:
                name = payload[offset + 4:end].decode("utf-8")
            except UnicodeDecodeError:
                fail("invalid UTF-8 name")
            if "\x00" in name:
                fail("NUL in name")
            return name, payload[end:]

        playlists = self._validated_main_playlists(allow_anonymous=True)
        if not playlists:
            return []
        try:
            names = self._validated_anonymous_mono_track_names(len(playlists))
        except ValueError as exc:
            raise ValueError("Unsupported mono bus track-output profile "
                             "(unverified Audio track identities).") from exc
        if names != [name for _, name, _ in playlists]:
            fail("playlist and catalog names disagree")

        # This identity validator reads the current tree and verifies both UI
        # mirror families against every slot. It also gates folders/stereo.
        slots = direct(self._root_blocks(0x2624)[0], 0x261c)
        roots = self._root_blocks(0x2603)
        if len(roots) != 1:
            fail("missing or ambiguous live I/O catalog")
        catalog = roots[0]
        prefix = first_raw(catalog)
        entries = direct(catalog, 0x2602)
        if len(prefix) != 4 or struct.unpack_from("<I", prefix)[0] != len(entries):
            fail("live I/O path count")
        if len(catalog.get_all_blocks(0x2602)) != len(entries):
            fail("nested live I/O paths")
        by_name = {}
        bus_identity_names = {}
        for entry in entries:
            payload = first_raw(entry)
            name, tail = name_at(payload, 2)
            by_name.setdefault(name, []).append((payload, tail))
            # Fixed mono and stereo geometries only; other widths stay opaque.
            if (payload[:2] == b"\x02\x00" and len(tail) == 42
                    and tail[14:18] == b"\x2a\x00\x00\x00"):
                bus_identity_names.setdefault(tail[18:26], []).append(name)
            elif (payload[:2] == b"\x02\x01" and len(tail) == 44
                  and tail[16:20] == b"\x2a\x00\x00\x00"):
                bus_identity_names.setdefault(tail[20:28], []).append(name)

        result = []
        for name, slot in zip(names, slots):
            definitions = direct(slot, 0x261b)
            states = direct(definitions[0], 0x260d)
            if len(states) != 1:
                fail("principal output container")
            outputs = direct(states[0], 0x260e)
            if len(outputs) != 1 or len(slot.get_all_blocks(0x260e)) != 1:
                fail("single principal output required")
            route = outputs[0]
            payload = first_raw(route)
            if (len(route.items) != 1 or len(payload) < 40
                    or payload[1:8] != b"\x00\x01\x01\x00\x00\x00\x00"
                    or payload[8:12] != b"\x2a\x00\x00\x00"
                    or payload[20:36] != b"\x00" * 16):
                fail("principal output descriptor")
            output, trailer = name_at(payload, 36)
            if trailer not in (self._BUS_OUTPUT_TRAILERS[1], self._BUS_OUTPUT_TRAILERS[2]):
                fail("unverified output trailer")
            identity = payload[12:20]
            candidates = by_name.get(output, [])
            if len(candidates) != 1:
                fail("missing or ambiguous selected bus")
            entry, tail = candidates[0]
            width, catalog_identity = self._validated_bus_path_identity(entry, tail)
            if catalog_identity != identity or trailer != self._BUS_OUTPUT_TRAILERS[width]:
                fail("selected bus identity or width disagrees with descriptor")
            if len(bus_identity_names.get(identity, [])) != 1:
                fail("ambiguous selected bus identity")
            result.append((name, output, route))
        return result

    _BUS_OUTPUT_TRAILERS = {
        1: bytes.fromhex("0000ffffffffffffffff00ffffffff000c0000"),
        2: bytes.fromhex("0101ffffffffffffffff00ffffffff000c0100"),
    }
    _BUS_CENTER_PAN = bytes.fromhex(
        "014601001400000000000100000002000000000000000000000000000000")

    @staticmethod
    def _validated_bus_path_identity(payload, tail):
        """Return (width, identity) only for corroborated autonomous bus layouts."""
        if payload[:2] == b"\x02\x00":
            return 1, ProToolsSession._validated_mono_bus_path_identity(payload, tail)
        if (payload[:2] != b"\x02\x01" or len(tail) != 44
                or tail[:4] != b"\x02\x00\x00\x00"
                or tail[8:16] != b"\xff\xff\x01\x00\x00\x00\x00\x00"
                or tail[16:20] != b"\x2a\x00\x00\x00"
                or tail[20:28] == b"\x00" * 8 or tail[28:] != b"\x00" * 16):
            raise ValueError("Unsupported bus track-output profile "
                             "(selected path is not a verified autonomous stereo bus).")
        return 2, tail[20:28]

    @staticmethod
    def _validated_mono_bus_path_identity(payload, tail):
        """Validate the selected autonomous mono bus geometry, not other widths."""
        if (payload[:2] != b"\x02\x00" or len(tail) != 42
                or tail[:4] != b"\x01\x00\x00\x00"
                or tail[6:14] != b"\xff\xff\x01\x00\x00\x00\x00\x00"
                or tail[14:18] != b"\x2a\x00\x00\x00"
                or tail[18:26] == b"\x00" * 8 or tail[26:] != b"\x00" * 16):
            raise ValueError("Unsupported mono bus track-output profile "
                             "(selected path is not a verified autonomous mono bus).")
        return tail[18:26]

    def set_track_output(self, track_name, output_name):
        """Assign a named mono Audio track to a verified autonomous bus.

        Reuse a currently assigned destination's descriptor. Otherwise require
        at least two distinct assigned buses agreeing on code minus live path
        ordinal; validate the target geometry and UInt8 range without wrapping.
        Mono-to-stereo also requires the native empty-pan container and installs
        the corroborated centered static lane. Stereo-to-mono accepts only this
        exact centered lane, with no verified pointer references, and removes it.
        Stereo-to-stereo preserves this exact centered lane and changes only
        the descriptor. Native comparisons and manual Pro Tools round trips
        are verified (identical calls are no-ops).
        No general pan authoring is provided.
        All checks precede replacement of the routing and optional pan. Return 1 if changed,
        0 if already identical. Call save() separately. Both mono branches are
        verified against native references and manual Pro Tools round trips;
        mono-to-stereo is also validated by a manual Pro Tools round trip.
        Stereo-to-mono opening/saving/reopening is confirmed in Pro Tools.
        """
        for label, value in (("track_name", track_name), ("output_name", output_name)):
            if not isinstance(value, str):
                raise TypeError("%s must be a string." % label)
            if not value or "\x00" in value:
                raise ValueError("%s must be non-empty and contain no NUL." % label)
            try:
                value.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError("%s must be valid UTF-8." % label) from exc

        # Anonymous playlists are verified for reading, not for this native
        # named-track writer profile. Existing writer guards stay strict.
        self._validated_main_playlists()
        outputs = self._validated_bus_track_outputs()
        target = None
        used = {}
        codes = {}
        for name, output, route in outputs:
            if route.block_type != 0x09:
                raise ValueError("Unsupported mono bus output descriptor block type.")
            payload = bytes(route.items[0])
            if output in used and used[output] != payload:
                raise ValueError("Conflicting descriptors for an already-used mono bus.")
            code = payload[0]
            if code in codes and codes[code] != output:
                raise ValueError("Ambiguous code shared by different mono bus outputs.")
            used[output] = payload
            codes[code] = output
            if name == track_name:
                target = route
        if target is None:
            raise ValueError("Track not found in verified mono Audio outputs: %r." % track_name)
        current = bytes(target.items[0])
        if output_name in used:
            donor = used[output_name]
        else:
            # The preceding reader has validated this unique live root, raw
            # names, count and direct-only paths. Count ALL paths, including
            # opaque/unselected widths; filtering them changes the ordinals.
            catalog = self._root_blocks(0x2603)[0]
            entries = [b for b in catalog.items
                       if isinstance(b, PTBlock) and b.content_type == 0x2602]
            if catalog.block_type != 0x02 or any(b.block_type != 0x0e for b in entries):
                raise ValueError("Unsupported unused mono bus output catalog block types.")
            paths = {}
            bus_identities = {}
            for index, entry in enumerate(entries):
                payload = bytes(entry.items[0])
                size = struct.unpack_from("<I", payload, 2)[0]
                name = payload[6:6 + size].decode("utf-8")
                tail = payload[6 + size:]
                paths.setdefault(name, []).append((index, payload, tail))
                if (payload[:2] == b"\x02\x00" and len(tail) == 42
                        and tail[14:18] == b"\x2a\x00\x00\x00"):
                    bus_identities.setdefault(tail[18:26], []).append(name)
                elif (payload[:2] == b"\x02\x01" and len(tail) == 44
                      and tail[16:20] == b"\x2a\x00\x00\x00"):
                    bus_identities.setdefault(tail[20:28], []).append(name)
            selected = paths.get(output_name, [])
            if len(selected) != 1:
                raise ValueError("Target mono bus is missing or ambiguous in the live catalog: %r."
                                 % output_name)
            index, payload, tail = selected[0]
            width, identity = self._validated_bus_path_identity(payload, tail)
            if len(bus_identities.get(identity, [])) != 1:
                raise ValueError("Ambiguous identity for the unused mono bus target.")
            if len(used) < 2:
                raise ValueError("Unused mono bus code calibration requires at least "
                                 "two distinct assigned buses.")
            bases = {descriptor[0] - paths[name][0][0] for name, descriptor in used.items()}
            if len(bases) != 1 or min(bases) < 0:
                raise ValueError("Inconsistent or negative mono bus code calibration.")
            code = next(iter(bases)) + index
            if not 0 <= code <= 0xff:
                raise ValueError("Calibrated mono bus output code is outside UInt8 range.")
            encoded = output_name.encode("utf-8")
            donor = (bytes((code,)) + current[1:12] + identity + current[20:36]
                     + struct.pack("<I", len(encoded)) + encoded + self._BUS_OUTPUT_TRAILERS[width])
        # The bus width belongs to the destination, not the source track.
        replacement = bytearray(current[:36])
        replacement[0] = donor[0]
        replacement[12:20] = donor[12:20]
        replacement.extend(donor[36:-19])
        replacement.extend(donor[-19:])
        replacement = bytes(replacement)
        if replacement == current:
            return 0
        current_width = 1 if current[-19:] == self._BUS_OUTPUT_TRAILERS[1] else 2
        new_width = 1 if donor[-19:] == self._BUS_OUTPUT_TRAILERS[1] else 2
        pan = None
        pan_items = None
        removed_offsets = None
        removed_types = None
        if current_width != new_width or current_width == 2:
            # Route ownership/path were established by the shared validator.
            slots = [b for b in self._root_blocks(0x2624)[0].items
                     if isinstance(b, PTBlock) and b.content_type == 0x261c]
            slot = slots[[name for name, _, _ in outputs].index(track_name)]
            definition = next(b for b in slot.items
                              if isinstance(b, PTBlock) and b.content_type == 0x261b)
            state = next(b for b in definition.items
                         if isinstance(b, PTBlock) and b.content_type == 0x260d)
            containers = [b for b in state.items
                          if isinstance(b, PTBlock) and b.content_type == 0x260c]
            if (len(containers) != 2 or len(slot.get_all_blocks(0x260c)) != 2
                    or any(b.block_type != 0x02 for b in containers)):
                raise ValueError("Bus routing requires two verified direct pan containers.")
            pan = containers[0]
            def empty(container):
                return (len(container.items) == 1
                        and isinstance(container.items[0], (bytes, bytearray))
                        and bytes(container.items[0]) == bytes(14))
            if current_width == 1:
                # First empty container becomes a centered pan; second untouched.
                if not all(empty(b) for b in containers):
                    raise ValueError("Mono-to-stereo requires the verified empty pan containers.")
                lane = PTBlock(0x01, 0x260a)
                lane.items = [self._BUS_CENTER_PAN]
                # Native comparison adds no 0x0002 pointer to this new lane.
                pan_items = [b"\x01", lane, bytes(13)]
            else:
                # Do not silently discard a noncentered pan or automation.
                if (not empty(containers[1]) or len(pan.items) != 3
                        or not isinstance(pan.items[0], (bytes, bytearray))
                        or bytes(pan.items[0]) != b"\x01"
                        or not isinstance(pan.items[2], (bytes, bytearray))
                        or bytes(pan.items[2]) != bytes(13)
                        or not isinstance(pan.items[1], PTBlock)
                        or pan.items[1].content_type != 0x260a
                        or pan.items[1].block_type != 0x01
                        or len(pan.items[1].items) != 1
                        or not isinstance(pan.items[1].items[0], (bytes, bytearray))
                        or bytes(pan.items[1].items[0]) != self._BUS_CENTER_PAN):
                    raise ValueError("Stereo-to-%s requires the verified centered static pan lane."
                                     % ("mono" if new_width == 1 else "stereo"))
                if new_width == 2:
                    # Same width: preserve both native pan containers, lane,
                    # offsets and deletion metadata; only the route changes.
                    pan = None
                else:
                    lane = pan.items[1]
                    if lane.original_offset:
                        tables = self._root_blocks(0x0002)
                        if len(tables) != 1:
                            raise ValueError("Stereo-to-mono requires an unambiguous pan pointer table.")
                        table = bytes(self._raw_0002_payload(tables[0]))
                        native = _PointerTable.parse(table)
                        if native is not None:
                            native.check_editable()
                            positions = native.targets + native.parents
                        else:
                            positions = [p for _, p in self._validate_0002_record_layout(table)]
                        if not positions:
                            raise ValueError("Stereo-to-mono requires a nonempty standard pan pointer table.")
                        if any(struct.unpack_from("<I", table, pos)[0] == lane.original_offset
                               for pos in positions):
                            raise ValueError("Stereo-to-mono pan lane has unverified pointer references.")
                    # Prepare deletion bookkeeping without touching live metadata.
                    removed_offsets = list(getattr(self, '_removed_offsets', []))
                    removed_types = dict(getattr(self, '_removed_block_types', {}))
                    self._collect_offsets_recursive(lane, removed_offsets)
                    self._collect_offset_types_recursive(lane, removed_types)
                    pan_items = [bytes(14)]
        target.items[0] = replacement
        if pan is not None:
            pan.items = pan_items
        if removed_offsets is not None:
            self._removed_offsets = removed_offsets
            self._removed_block_types = removed_types
        return 1

    def rename_track(self, old_name, new_name):
        """Rename one visible main-timeline track in a verified native layout.

        Pro Tools mirrors an audio-track name in several independent records.
        This method deliberately supports only the native mono-track profile
        whose mirrors are all present and internally consistent; an unfamiliar
        profile is rejected before any mutation is made.
        """
        if not isinstance(old_name, str):
            raise TypeError("old_name must be a string.")
        if not old_name:
            raise ValueError("old_name must be non-empty.")
        if "\x00" in old_name:
            raise ValueError("old_name cannot contain a NUL character.")
        if not isinstance(new_name, str):
            raise TypeError("new_name must be a string.")
        if not new_name:
            raise ValueError("new_name must be non-empty.")
        if "\x00" in new_name:
            raise ValueError("new_name cannot contain a NUL character.")
        try:
            old_name_bytes = old_name.encode("utf-8")
            new_name_bytes = new_name.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("Track names must be valid UTF-8.") from exc
        if len(new_name_bytes) > 0xFFFFFFFF:
            raise ValueError("new_name is too long for the PTX format.")
        if old_name == new_name:
            return 0

        if not hasattr(self, "_removed_offsets"):
            self._removed_offsets = []
        original_root_items = copy.deepcopy(self.root_items)
        original_removed_offsets = list(self._removed_offsets)
        try:
            return self._rename_track_impl(old_name, new_name, old_name_bytes, new_name_bytes)
        except Exception:
            self.root_items = original_root_items
            self._removed_offsets = original_removed_offsets
            raise

    def _rename_track_impl(self, old_name, new_name, old_name_bytes, new_name_bytes):
        """Implementation for :meth:`rename_track` after argument validation."""
        playlists = self._validated_main_playlists()
        matches = [(playlist, name) for playlist, name, _ in playlists if name == old_name]
        if not matches:
            raise ValueError(f"Track '{old_name}' not found.")
        if len(matches) != 1:
            raise ValueError(f"Track name '{old_name}' is ambiguous in the session.")
        if any(name == new_name for _, name, _ in playlists):
            raise ValueError(f"Track name '{new_name}' already exists in the session.")

        def replace_length_prefixed_name(payload, length_offset, label):
            if not isinstance(payload, (bytes, bytearray)) or length_offset < 0:
                raise ValueError(f"Invalid {label} payload.")
            if length_offset + 4 > len(payload):
                raise ValueError(f"Invalid {label} name length.")
            current_length = struct.unpack_from("<I", payload, length_offset)[0]
            name_offset = length_offset + 4
            name_end = name_offset + current_length
            if name_end > len(payload):
                raise ValueError(f"Truncated {label} name.")
            try:
                current_name = bytes(payload[name_offset:name_end]).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"Invalid UTF-8 {label} name.") from exc
            if current_name != old_name:
                return None
            replacement = bytearray(payload[:length_offset])
            replacement.extend(struct.pack("<I", len(new_name_bytes)))
            replacement.extend(new_name_bytes)
            replacement.extend(payload[name_end:])
            return replacement

        # Visible main playlist: this is the source of truth used by
        # get_tracks() and the timeline APIs.
        target_playlist, _ = matches[0]
        playlist_header = replace_length_prefixed_name(
            target_playlist.items[0], 0, "0x1052 playlist"
        )
        if playlist_header is None:
            raise ValueError("The selected 0x1052 playlist no longer matches its track name.")

        # Native mono-track profile mirrors the UI name in these records.
        roots_1015 = self._root_blocks(0x1015)
        roots_2107 = self._root_blocks(0x2107)
        roots_2519 = self._root_blocks(0x2519)
        if len(roots_1015) != 1 or len(roots_2107) != 1 or len(roots_2519) != 1:
            raise ValueError("Unsupported track-name mirror layout.")

        def matching_blocks(container, content_type, length_offset, label):
            found = []
            for block in container.get_all_blocks(content_type):
                raw_items = [item for item in block.items if isinstance(item, (bytes, bytearray))]
                if len(raw_items) != 1:
                    continue
                replacement = replace_length_prefixed_name(raw_items[0], length_offset, label)
                if replacement is not None:
                    found.append((block, replacement))
            return found

        fields_1014 = matching_blocks(roots_1015[0], 0x1014, 0, "0x1014 track")
        fields_210b = matching_blocks(roots_2107[0], 0x210B, 4, "0x210b track")
        if len(fields_1014) != 1 or len(fields_210b) != 1:
            raise ValueError("Unsupported or ambiguous track-name mirror layout.")

        # The native profile has one aggregate 0x2519 entry and two 0x251a
        # display entries.  Their payloads contain exactly one complete
        # UInt32-length-prefixed copy of the visible name.
        token = struct.pack("<I", len(old_name_bytes)) + old_name_bytes

        def replace_unique_token(payload, label):
            if not isinstance(payload, (bytes, bytearray)):
                raise ValueError(f"Invalid {label} payload.")
            first = bytes(payload).find(token)
            if first < 0:
                return None
            if bytes(payload).find(token, first + 1) >= 0:
                raise ValueError(f"Ambiguous {label} track-name mirror.")
            replacement = bytearray(payload[:first])
            replacement.extend(struct.pack("<I", len(new_name_bytes)))
            replacement.extend(new_name_bytes)
            replacement.extend(payload[first + len(token):])
            return replacement

        root_2519 = roots_2519[0]
        aggregate_matches = []
        for index, item in enumerate(root_2519.items):
            if isinstance(item, (bytes, bytearray)):
                replacement = replace_unique_token(item, "0x2519")
                if replacement is not None:
                    aggregate_matches.append((index, replacement))
        display_matches = []
        for block in root_2519.get_all_blocks(0x251A):
            raw_items = [item for item in block.items if isinstance(item, (bytes, bytearray))]
            if len(raw_items) != 2:
                raise ValueError("Invalid 0x251a track-name mirror.")
            replacement = replace_unique_token(raw_items[0], "0x251a")
            if replacement is not None:
                display_matches.append((block, replacement))

        if len(aggregate_matches) != 1 or len(display_matches) != 2:
            raise ValueError("Unsupported or ambiguous 0x2519 track-name mirrors.")

        # A newly created ten-track pool can retain pre-save UI state in its
        # per-track 0x2624 configuration tree.  Native Pro Tools normalizes
        # that state on its first ordinary save.  It is not safe to recreate
        # that undocumented normalization heuristically: renaming first
        # makes Pro Tools discard the complete track map.  Reject this exact
        # layout before mutating any name mirror; a template saved once in
        # Pro Tools uses the verified stable profile.
        self._reject_unstable_track_config_for_rename(len(playlists))

        # All profile checks succeeded. Commit the six observed native
        # mirrors together; legacy 0x2619 identity labels intentionally stay
        # untouched because Pro Tools itself does not rewrite them on rename.
        target_playlist.items[0] = playlist_header
        for block, replacement in fields_1014 + fields_210b:
            block.items[0] = replacement
        for index, replacement in aggregate_matches:
            root_2519.items[index] = replacement
        for block, replacement in display_matches:
            block.items[0] = replacement

        logger.info("Renamed track %r to %r", old_name, new_name)
        return 1

    def _reject_unstable_track_config_for_rename(self, playlist_count):
        """Reject the observed unsaved multi-track UI profile before rename.

        This profile is structurally valid to read, but Pro Tools performs a
        private normalization on its first ordinary save.  A name edit before
        that save produced a PTX whose track map Pro Tools discarded.  The
        format of that normalization is intentionally not inferred here.
        """
        roots_2624 = self._root_blocks(0x2624)
        if len(roots_2624) != 1:
            return
        root_2624 = roots_2624[0]
        slots = [
            item for item in root_2624.items
            if isinstance(item, PTBlock) and item.content_type == 0x261C
        ]
        if len(slots) != playlist_count or not slots:
            return

        expected_legacy_types = (
            0x2038, None, 0x2104, None, 0x2038, None,
            0x2434, None, 0x2038, None, 0x2580, None,
        )
        expected_legacy_raw_lengths = (22, 27, 13, 4, 5, 8)
        is_unstable = True
        for slot in slots:
            config_roots = [
                block for block in slot.get_all_blocks(0x200B)
                if any(
                    isinstance(item, PTBlock) and item.content_type == 0x200A
                    for item in block.items
                )
            ]
            if len(config_roots) != 1:
                return
            config = config_roots[0]
            config_blocks = [
                item for item in config.items
                if isinstance(item, PTBlock) and item.content_type == 0x200A
            ]
            if len(config_blocks) != 1:
                return
            profile = [
                item for item in config_blocks[0].items
                if isinstance(item, PTBlock) and item.content_type == 0x2015
            ]
            if len(profile) != 1:
                return
            profile = profile[0]

            def matches_shape(expected_types, raw_lengths):
                if len(profile.items) != len(expected_types):
                    return False
                raw_index = 0
                for item, expected_type in zip(profile.items, expected_types):
                    if expected_type is None:
                        if (
                            not isinstance(item, (bytes, bytearray))
                            or len(item) != raw_lengths[raw_index]
                        ):
                            return False
                        raw_index += 1
                    elif (
                        not isinstance(item, PTBlock)
                        or item.content_type != expected_type
                    ):
                        return False
                return True

            if matches_shape(expected_legacy_types, expected_legacy_raw_lengths):
                obsolete_separator = profile.items[4]
                if (
                    not isinstance(obsolete_separator, PTBlock)
                    or len(obsolete_separator.items) != 2
                    or not isinstance(obsolete_separator.items[0], PTBlock)
                    or obsolete_separator.items[0].content_type != 0x2037
                    or bytes(obsolete_separator.items[1]) != b"\x00"
                ):
                    return
                state_payload = bytes(profile.items[1])
                if state_payload[:2] not in (b"\x01\x01", b"\x00\x01"):
                    return
            else:
                return
        if is_unstable:
            raise ValueError(
                "This track-pool template must be opened and saved once in "
                "Pro Tools before tracks can be renamed."
            )


    def set_visible_tracks(self, track_names):
        """Show exactly the selected pre-authored Audio-track slots.

        The method is intentionally template-driven: it neither creates nor
        deletes tracks.  It updates the verified native visibility mirrors in
        place, so no PTX block offsets or media catalog records are changed.
        The supplied order becomes the Pro Tools track-display order.
        """
        if isinstance(track_names, (str, bytes)):
            raise TypeError("track_names must be an iterable of track-name strings.")
        try:
            shown_names = list(track_names)
        except TypeError as exc:
            raise TypeError("track_names must be an iterable of track-name strings.") from exc
        if not shown_names:
            raise ValueError("At least one track must remain visible.")
        if any(not isinstance(name, str) or not name or "\x00" in name for name in shown_names):
            raise ValueError("Track names must be non-empty strings without NUL.")
        if len(set(shown_names)) != len(shown_names):
            raise ValueError("track_names must not contain duplicates.")

        original_root_items = copy.deepcopy(self.root_items)
        original_removed_offsets = list(getattr(self, "_removed_offsets", []))
        try:
            playlists = self._validated_main_playlists()
            all_names = [name for _, name, _ in playlists]
            unknown = sorted(set(shown_names).difference(all_names))
            if unknown:
                raise ValueError(f"Track '{unknown[0]}' not found.")

            roots_2519 = self._root_blocks(0x2519)
            roots_2587 = self._root_blocks(0x2587)
            if len(roots_2519) != 1 or len(roots_2587) != 1:
                raise ValueError("Unsupported native track-visibility layout.")
            root_2519 = roots_2519[0]
            root_2587 = roots_2587[0]
            display_blocks = [
                item for item in root_2519.items
                if isinstance(item, PTBlock) and item.content_type == 0x251A
            ]
            if len(display_blocks) != 2 * len(all_names):
                raise ValueError("Unsupported native 0x251a visibility mirrors.")

            aggregate_items = [
                item for item in root_2519.items
                if isinstance(item, (bytes, bytearray))
                and all(
                    (struct.pack("<I", len(name.encode("utf-8"))) + name.encode("utf-8")) in item
                    for name in all_names
                )
            ]
            if len(aggregate_items) != 1:
                raise ValueError("Unsupported native 0x2519 aggregate layout.")
            aggregate = bytearray(aggregate_items[0])

            def status_position(payload, name, label):
                name_bytes = name.encode("utf-8")
                token = struct.pack("<I", len(name_bytes)) + name_bytes
                first = bytes(payload).find(token)
                if first < 0 or bytes(payload).find(token, first + 1) >= 0:
                    raise ValueError(f"Unsupported {label} track-name layout.")
                marker = bytes(payload).find(b"\x2a\x00\x00\x00", first + len(token))
                if marker < 0 or marker + 13 > len(payload):
                    raise ValueError(f"Unsupported {label} visibility layout.")
                return marker + 12

            shown_ordinals = {name: index for index, name in enumerate(shown_names, start=1)}
            for name in all_names:
                aggregate[status_position(aggregate, name, "0x2519 aggregate")] = shown_ordinals.get(name, 0)
            root_2519.items[root_2519.items.index(aggregate_items[0])] = aggregate

            for block in display_blocks:
                if not block.items or not isinstance(block.items[0], (bytes, bytearray)):
                    raise ValueError("Invalid 0x251a visibility payload.")
                payload = bytearray(block.items[0])
                matches = []
                for name in all_names:
                    try:
                        matches.append((name, status_position(payload, name, "0x251a")))
                    except ValueError:
                        continue
                if len(matches) != 1:
                    raise ValueError("Ambiguous 0x251a track-visibility mirror.")
                name, position = matches[0]
                payload[position] = shown_ordinals.get(name, 0)
                block.items[0] = payload

                flag_indices = [
                    index for index, item in enumerate(block.items)
                    if isinstance(item, (bytes, bytearray))
                    and len(item) == 11
                    # The final UInt16 is a native per-track opaque value:
                    # it is FE FF in some sessions but differs for other
                    # tracks in the same Pro Tools pool.  Visibility owns
                    # only byte 4; identify the invariant structure and
                    # preserve the suffix byte-for-byte.
                    and bytes(item)[:4] == b"\x00\x00\x00\x00"
                    and bytes(item)[5:9] == b"\x01\x00\x00\x00"
                ]
                if len(flag_indices) != 1:
                    raise ValueError("Unsupported 0x251a visibility flag layout.")
                flag = bytearray(block.items[flag_indices[0]])
                flag[4] = 1 if name in shown_ordinals else 0
                block.items[flag_indices[0]] = flag

            state_blocks = root_2587.get_all_blocks(0x2589)
            if len(state_blocks) != len(all_names):
                raise ValueError("Unsupported native 0x2589 visibility state count.")
            states_by_track = {}
            for block in state_blocks:
                raw_indices = [
                    index for index, item in enumerate(block.items)
                    if isinstance(item, (bytes, bytearray))
                ]
                if not raw_indices or not isinstance(block.items[raw_indices[0]], (bytes, bytearray)):
                    raise ValueError("Invalid 0x2589 visibility state.")
                state = bytearray(block.items[raw_indices[0]])
                if len(state) != 6 or state[4:] != b"\x3d\x00":
                    raise ValueError("Unsupported 0x2589 visibility state layout.")
                track_index = struct.unpack_from("<H", state, 0)[0]
                if track_index >= len(all_names) or track_index in states_by_track:
                    raise ValueError("Ambiguous 0x2589 track-visibility state.")
                tail_indices = [
                    index for index in raw_indices
                    if len(block.items[index]) == 5
                ]
                if len(tail_indices) != 1:
                    raise ValueError("Unsupported 0x2589 visibility flag layout.")
                states_by_track[track_index] = (block, raw_indices[0], tail_indices[0])
            if set(states_by_track) != set(range(len(all_names))):
                raise ValueError("Incomplete 0x2589 track-visibility state map.")

            for track_index, name in enumerate(all_names):
                block, state_index, tail_index = states_by_track[track_index]
                state = bytearray(block.items[state_index])
                visible = name in shown_ordinals
                struct.pack_into("<H", state, 2, 1 if visible else 0)
                block.items[state_index] = state
                block.items[tail_index] = bytearray(
                    b"\x00\x00\x00\x00\x00" if visible else b"\x01\x00\x01\x00\x00"
                )

            logger.info("Set %d/%d template tracks visible: %s", len(shown_names), len(all_names), shown_names)
            return list(shown_names)
        except Exception:
            self.root_items = original_root_items
            self._removed_offsets = original_removed_offsets
            raise

    def delete_tracks(self, track_names):
        """Delete verified empty native Audio-track slots from a template.

        The operation is deliberately template-oriented: every Audio playlist
        in the session must be empty and the session must use the observed
        native mirrors for ``0x1054``, ``0x1015``, ``0x2107``, ``0x2519``,
        ``0x2587`` and ``0x2624``.  It does not attempt to infer how Pro Tools
        deletes tracks containing timeline events, groups, fades, automation,
        routing, or other unverified state.
        """
        if isinstance(track_names, (str, bytes)):
            raise TypeError("track_names must be an iterable of track-name strings.")
        try:
            names_to_delete = list(track_names)
        except TypeError as exc:
            raise TypeError("track_names must be an iterable of track-name strings.") from exc
        if not names_to_delete:
            raise ValueError("At least one track name must be supplied.")
        if any(
            not isinstance(name, str) or not name or "\x00" in name
            for name in names_to_delete
        ):
            raise ValueError("Track names must be non-empty strings without NUL.")
        if len(set(names_to_delete)) != len(names_to_delete):
            raise ValueError("track_names must not contain duplicates.")

        if not hasattr(self, "_removed_offsets"):
            self._removed_offsets = []
        if not hasattr(self, "_removed_block_types"):
            self._removed_block_types = {}
        original_root_items = copy.deepcopy(self.root_items)
        original_removed_offsets = list(self._removed_offsets)
        original_removed_block_types = dict(self._removed_block_types)
        try:
            return self._delete_tracks_impl(names_to_delete)
        except Exception:
            self.root_items = original_root_items
            self._removed_offsets = original_removed_offsets
            self._removed_block_types = original_removed_block_types
            raise

    def _delete_tracks_impl(self, names_to_delete):
        """Implement :meth:`delete_tracks` after common input validation."""
        playlists = self._validated_main_playlists()
        all_names = [name for _, name, _ in playlists]
        unknown = sorted(set(names_to_delete).difference(all_names))
        if unknown:
            raise ValueError(f"Track '{unknown[0]}' not found.")
        if any(all_names.count(name) != 1 for name in names_to_delete):
            raise ValueError("Track deletion requires unambiguous track names.")
        if len(names_to_delete) >= len(all_names):
            raise ValueError("At least one Audio track must remain in the session.")
        if any(events for _, _, events in playlists):
            raise NotImplementedError(
                "delete_tracks supports only templates whose Audio tracks are empty."
            )

        removed_indices = {
            index for index, name in enumerate(all_names)
            if name in names_to_delete
        }
        kept = [
            (index, playlist, name)
            for index, (playlist, name, _) in enumerate(playlists)
            if index not in removed_indices
        ]
        kept_names = [name for _, _, name in kept]
        old_count = len(all_names)
        new_count = len(kept)

        def exact_root(content_type, label):
            roots = self._root_blocks(content_type)
            if len(roots) != 1:
                raise ValueError(f"Unsupported {label} layout.")
            return roots[0]

        def direct_blocks(container, content_type):
            return [
                item for item in container.items
                if isinstance(item, PTBlock) and item.content_type == content_type
            ]

        def replace_count(container, item_index, offset, expected, value, label):
            if item_index >= len(container.items) or not isinstance(
                container.items[item_index], (bytes, bytearray)
            ):
                raise ValueError(f"Invalid {label} counter payload.")
            payload = bytearray(container.items[item_index])
            if offset < 0 or offset + 4 > len(payload):
                raise ValueError(f"Invalid {label} counter payload.")
            if struct.unpack_from("<I", payload, offset)[0] != expected:
                raise ValueError(f"Inconsistent {label} counter.")
            struct.pack_into("<I", payload, offset, value)
            container.items[item_index] = payload

        def prefixed_name(payload, offset, label):
            if not isinstance(payload, (bytes, bytearray)) or offset < 0:
                raise ValueError(f"Invalid {label} payload.")
            if offset + 4 > len(payload):
                raise ValueError(f"Invalid {label} name length.")
            length = struct.unpack_from("<I", payload, offset)[0]
            end = offset + 4 + length
            if end > len(payload) or length == 0:
                raise ValueError(f"Invalid {label} name length.")
            try:
                name = bytes(payload[offset + 4:end]).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"Invalid UTF-8 {label} name.") from exc
            if "\x00" in name:
                raise ValueError(f"Invalid {label} name.")
            return name, end

        def collect_removed(block):
            self._collect_offset_types_recursive(block, self._removed_block_types)
            self._collect_offsets_recursive(block, self._removed_offsets)

        # The main timeline owns the visible Audio playlists.  Its count and
        # every selected empty playlist are removed together.
        track_map = exact_root(0x1054, "0x1054 track map")
        timeline_blocks = direct_blocks(track_map, 0x1052)
        if timeline_blocks != [playlist for playlist, _, _ in playlists]:
            raise ValueError("Unsupported 0x1054 playlist ordering.")
        root_1015 = exact_root(0x1015, "0x1015 track descriptor")
        root_2519 = exact_root(0x2519, "0x2519 track display")
        short_profile = root_2519.block_type == 7 or root_1015.block_type == 1
        if short_profile:
            # No inference from one short record: require a coherent family
            # of named mono playlists, both display mirrors and slot GUIDs.
            if (track_map.block_type != 1 or root_1015.block_type != 1
                    or root_2519.block_type != 7 or direct_blocks(root_2519, 0x251b)
                    or len(direct_blocks(root_2519, 0x2716)) != 1
                    or any(b.block_type != 6 for b in direct_blocks(root_1015, 0x1014))
                    or self.get_midi_tracks()
                    or self._validated_audio_track_identities(old_count, reading_playlists=True)
                    != [(name, 1) for name in all_names]):
                raise ValueError("Unsupported compact track-deletion profile.")
        replace_count(track_map, 0, 0, old_count, new_count, "0x1054")
        removed_playlist_ids = {id(playlists[index][0]) for index in removed_indices}
        track_map.items = [
            item for item in track_map.items
            if not (
                isinstance(item, PTBlock)
                and item.content_type == 0x1052
                and id(item) in removed_playlist_ids
            )
        ]
        for index in removed_indices:
            collect_removed(playlists[index][0])

        # The /6 mono descriptor stores only the initial UInt16 channel.
        ordinal_fields = ((5, "<H"),) if short_profile else ((5, "<I"), (30, "<I"))
        descriptors = direct_blocks(root_1015, 0x1014)
        descriptor_names = []
        for index, descriptor in enumerate(descriptors):
            if len(descriptor.items) != 1:
                raise ValueError("Invalid 0x1014 track descriptor.")
            payload = bytearray(descriptor.items[0])
            name, name_end = prefixed_name(payload, 0, "0x1014 track")
            if len(payload) != name_end + (30 if short_profile else 39):
                raise ValueError("Unsupported 0x1014 track descriptor layout.")
            for position, fmt in ordinal_fields:
                if struct.unpack_from(fmt, payload, name_end + position)[0] != index:
                    raise ValueError("Inconsistent 0x1014 track ordinal.")
            descriptor_names.append(name)
        if descriptor_names != all_names:
            raise ValueError("Unsupported 0x1014 track descriptor ordering.")
        replace_count(root_1015, 0, 0, old_count, new_count, "0x1015")
        descriptor_by_name = dict(zip(all_names, descriptors))
        for new_index, (_, _, name) in enumerate(kept):
            descriptor = descriptor_by_name[name]
            payload = bytearray(descriptor.items[0])
            _, name_end = prefixed_name(payload, 0, "0x1014 track")
            for position, fmt in ordinal_fields:
                struct.pack_into(fmt, payload, name_end + position, new_index)
            descriptor.items[0] = payload
        removed_descriptor_ids = {id(descriptor_by_name[all_names[index]]) for index in removed_indices}
        root_1015.items = [
            item for item in root_1015.items
            if not (
                isinstance(item, PTBlock)
                and item.content_type == 0x1014
                and id(item) in removed_descriptor_ids
            )
        ]
        for index in removed_indices:
            collect_removed(descriptor_by_name[all_names[index]])

        # The second native name mirror has stable per-track identity bytes;
        # only its count and selected direct records are removed.
        root_2107 = exact_root(0x2107, "0x2107 track metadata")
        if (
            not root_2107.items
            or not isinstance(root_2107.items[0], (bytes, bytearray))
            or len(root_2107.items[0]) != 13
            or bytes(root_2107.items[0])[:9] != b"\x00" * 8 + b"\x01"
        ):
            raise ValueError("Unsupported 0x2107 track metadata header.")
        metadata = direct_blocks(root_2107, 0x210B)
        metadata_names = []
        for field in metadata:
            if len(field.items) != 1:
                raise ValueError("Invalid 0x210b track metadata.")
            metadata_names.append(prefixed_name(field.items[0], 4, "0x210b track")[0])
        if metadata_names != all_names:
            raise ValueError("Unsupported 0x210b track metadata ordering.")
        replace_count(root_2107, 0, 9, old_count, new_count, "0x2107")
        metadata_by_name = dict(zip(all_names, metadata))
        removed_metadata_ids = {id(metadata_by_name[all_names[index]]) for index in removed_indices}
        root_2107.items = [
            item for item in root_2107.items
            if not (
                isinstance(item, PTBlock)
                and item.content_type == 0x210B
                and id(item) in removed_metadata_ids
            )
        ]
        for index in removed_indices:
            collect_removed(metadata_by_name[all_names[index]])

        # ``0x2519`` holds the aggregate display order and two complete
        # per-track display mirrors.  The tested deletion profile has every
        # slot shown, so native statuses are compact 1..N values.
        if not root_2519.items or not isinstance(root_2519.items[0], (bytes, bytearray)):
            raise ValueError("Invalid 0x2519 aggregate payload.")
        aggregate = bytes(root_2519.items[0])
        count_at = 16 if short_profile else 14
        header_size = count_at + 6
        if (len(aggregate) < header_size + 2
                or (short_profile and aggregate[10:16] != b"\1\0\0\0\3\0")
                or struct.unpack_from("<I", aggregate, count_at)[0] != old_count):
            raise ValueError("Unsupported 0x2519 aggregate layout.")
        aggregate_starts = []
        for name in all_names:
            token = struct.pack("<I", len(name.encode("utf-8"))) + name.encode("utf-8")
            start = aggregate.find(token)
            if start < header_size or aggregate.find(token, start + 1) >= 0:
                raise ValueError("Unsupported 0x2519 aggregate name layout.")
            aggregate_starts.append(start)
        if aggregate_starts != sorted(aggregate_starts) or aggregate_starts[0] != header_size:
            raise ValueError("Unsupported 0x2519 aggregate ordering.")
        aggregate_tail = aggregate[-2:]
        aggregate_records = {}
        for index, (name, start) in enumerate(zip(all_names, aggregate_starts)):
            end = aggregate_starts[index + 1] if index + 1 < old_count else len(aggregate) - 2
            record = bytearray(aggregate[start:end])
            token = struct.pack("<I", len(name.encode("utf-8"))) + name.encode("utf-8")
            marker = record.find(b"\x2a\x00\x00\x00", len(token))
            if marker < 0 or marker + 13 > len(record) or record[marker + 12] != index + 1:
                raise ValueError("Unsupported 0x2519 aggregate visibility layout.")
            if short_profile:
                # Aggregate entries are the prefix of the matching display
                # record, ending with its ordinal and a four-byte separator.
                ref = root_2519.items[index + 1].items[0]
                expected = bytes(ref[2:2 + len(token) + 19])
                if index + 1 < old_count:
                    expected += bytes(4)
                if record != expected or marker != len(token) + 6:
                    raise ValueError("Inconsistent compact 0x2519 aggregate identity.")
            aggregate_records[name] = (record, marker + 12)
        aggregate_header = bytearray(aggregate[:header_size])
        struct.pack_into("<I", aggregate_header, count_at, new_count)
        rebuilt_aggregate = bytearray(aggregate_header)
        for new_index, (_, _, name) in enumerate(kept, start=1):
            record, status_offset = aggregate_records[name]
            record[status_offset] = new_index
            # When the final original track is removed, the four zero bytes
            # between the last retained record and the first removed name are
            # removed with that trailing record by native Pro Tools. Keeping
            # them produces a malformed 0x2519 aggregate despite otherwise
            # valid per-track display entries.
            if name == kept_names[-1] and old_count - 1 in removed_indices:
                if bytes(record[-4:]) != b"\x00" * 4:
                    raise ValueError("Unsupported trailing 0x2519 aggregate layout.")
                record = record[:-4]
            rebuilt_aggregate.extend(record)
        rebuilt_aggregate.extend(aggregate_tail)

        display_indices = [
            index for index, item in enumerate(root_2519.items)
            if isinstance(item, PTBlock) and item.content_type == 0x251A
        ]
        if (
            len(display_indices) != 2 * old_count
            or display_indices != list(range(1, old_count + 1))
            + list(range(old_count + 2, 2 * old_count + 2))
            or old_count + 1 >= len(root_2519.items)
            or not isinstance(root_2519.items[old_count + 1], (bytes, bytearray))
            or bytes(root_2519.items[old_count + 1]) != struct.pack("<I", old_count)
        ):
            raise ValueError("Unsupported 0x2519 display-mirror layout.")
        first_display = [root_2519.items[index] for index in display_indices[:old_count]]
        second_display = [root_2519.items[index] for index in display_indices[old_count:]]

        def validate_display_group(entries):
            result = {}
            for index, entry in enumerate(entries):
                if (
                    len(entry.items) < 1
                    or not isinstance(entry.items[0], (bytes, bytearray))
                ):
                    raise ValueError("Invalid 0x251a track-display payload.")
                payload = bytearray(entry.items[0])
                name, name_end = prefixed_name(payload, 2, "0x251a track")
                if name not in all_names or name in result:
                    raise ValueError("Ambiguous 0x251a track-display name.")
                marker = payload.find(b"\x2a\x00\x00\x00", name_end)
                if marker < 0 or marker + 13 > len(payload):
                    raise ValueError("Unsupported 0x251a track-display layout.")
                expected = all_names.index(name) + 1
                if payload[marker + 12] != expected:
                    raise ValueError("Unsupported 0x251a track-display visibility.")
                result[name] = (entry, payload, marker + 12)
            if set(result) != set(all_names):
                raise ValueError("Incomplete 0x251a track-display mirror.")
            return result

        first_by_name = validate_display_group(first_display)
        second_by_name = validate_display_group(second_display)
        for new_index, (_, _, name) in enumerate(kept, start=1):
            for entry, payload, status_offset in (first_by_name[name], second_by_name[name]):
                payload[status_offset] = new_index
                entry.items[0] = payload
        for index in removed_indices:
            name = all_names[index]
            collect_removed(first_by_name[name][0])
            collect_removed(second_by_name[name][0])
        root_2519.items = [
            rebuilt_aggregate,
            *[first_by_name[name][0] for name in kept_names],
            bytearray(struct.pack("<I", new_count)),
            *[second_by_name[name][0] for name in kept_names],
            *root_2519.items[2 * old_count + 2:],
        ]

        # The native state map is keyed by its UInt16 ID, not by the textual
        # Audio name.  A deletion compacts its allowed ID domain to 0..N-1;
        # the established block order is deliberately preserved.
        root_2587 = exact_root(0x2587, "0x2587 track state")
        state_containers = root_2587.get_all_blocks(0x258A)
        if len(state_containers) != 1:
            raise ValueError("Unsupported 0x258a track-state layout.")
        state_container = state_containers[0]
        if (
            len(state_container.items) < 2
            or not isinstance(state_container.items[1], (bytes, bytearray))
            or bytes(state_container.items[1]) != struct.pack("<I", old_count)
        ):
            raise ValueError("Invalid 0x258a track-state counter.")
        states = direct_blocks(state_container, 0x2589)
        if len(states) != old_count:
            raise ValueError("Unsupported 0x2589 track-state count.")
        states_by_id = {}
        for state in states:
            if not state.items or not isinstance(state.items[0], (bytes, bytearray)):
                raise ValueError("Invalid 0x2589 track-state payload.")
            payload = bytes(state.items[0])
            if (len(payload) != 6 or (payload[2:] != b"\x01\x00\x3d\x00"
                    and not (short_profile and payload[2:] == b"\x01\x00\x61\x00"))):
                raise ValueError("Unsupported 0x2589 track-state layout.")
            if short_profile and state.to_bytes()[0][11:] != states[0].to_bytes()[0][11:]:
                raise ValueError("Non-interchangeable compact 0x2589 track states.")
            state_id = struct.unpack_from("<H", payload, 0)[0]
            if state_id in states_by_id:
                raise ValueError("Duplicate 0x2589 track-state ID.")
            states_by_id[state_id] = state
        if set(states_by_id) != set(range(old_count)):
            raise ValueError("Incomplete 0x2589 track-state IDs.")
        for state_id in range(new_count, old_count):
            collect_removed(states_by_id[state_id])
        state_container.items[1] = bytearray(struct.pack("<I", new_count))
        state_container.items = [
            item for item in state_container.items
            if not (
                isinstance(item, PTBlock)
                and item.content_type == 0x2589
                and id(item) in {
                    id(states_by_id[state_id])
                    for state_id in range(new_count, old_count)
                }
            )
        ]
        # Pro Tools may serialize 0x2589 in different opaque orders after a
        # deletion. The records are otherwise identical and keyed by UInt16
        # ID, so writing the compact ascending order keeps the result
        # independent of the deleted names and their original positions.
        state_positions = [
            index for index, item in enumerate(state_container.items)
            if isinstance(item, PTBlock) and item.content_type == 0x2589
        ]
        if len(state_positions) != new_count:
            raise ValueError("Invalid compacted 0x2589 track-state layout.")
        for position, state_id in zip(state_positions, range(new_count)):
            state_container.items[position] = states_by_id[state_id]

        # The per-slot configuration root keeps its original opaque Audio-N
        # identity.  Native deletion removes the slot at the playlist index;
        # it does not rename the identities of remaining slots.
        root_2624 = exact_root(0x2624, "0x2624 track configuration")
        slots = direct_blocks(root_2624, 0x261C)
        if len(slots) != old_count:
            raise ValueError("Unsupported 0x261c track-slot count.")
        replace_count(root_2624, 0, 0, old_count, new_count, "0x2624")

        # ``Audio N`` is a stable legacy label, not the active playlist
        # ordinal.  Native deletion retains that label but rewrites the two
        # per-slot ordinal mirrors to the compact 0..N-1 domain.  Leaving the
        # old values in place skips the next visible playlist and makes the
        # final slot appear as its raw ``Audio N`` name in Pro Tools.
        new_indices = {old: new for new, (old, _, _) in enumerate(kept)}
        for old_index, slot in enumerate(slots):
            if old_index not in new_indices and not short_profile:
                continue
            if short_profile and (
                len(slot.items) != 4
                or not isinstance(slot.items[0], PTBlock) or slot.items[0].content_type != 0x261b
                or not isinstance(slot.items[2], PTBlock) or slot.items[2].content_type != 0x200b
            ):
                raise ValueError("Unsupported compact 0x261c track-slot layout.")
            raw_items = [
                (item_index, bytearray(item))
                for item_index, item in enumerate(slot.items)
                if isinstance(item, (bytes, bytearray))
            ]
            compact_records = [
                (item_index, payload)
                for item_index, payload in raw_items
                if len(payload) == 12
            ]
            extended_records = [
                (item_index, payload)
                for item_index, payload in raw_items
                if len(payload) == (22 if short_profile else 24)
            ]
            if len(compact_records) != 1 or len(extended_records) != 1:
                raise ValueError("Unsupported 0x261c track-slot ordinal layout.")
            compact_index, compact = compact_records[0]
            extended_index, extended = extended_records[0]
            if short_profile and (compact_index, extended_index) != (1, 3):
                raise ValueError("Unsupported compact 0x261c ordinal positions.")
            if (
                struct.unpack_from("<I", compact, 0)[0] != old_index
                or bytes(compact[4:6]) != b"\x01\x00"
                or struct.unpack_from("<H", compact, 6)[0] != old_index
                or bytes(compact[8:]) != b"\x00\x00\xff\xff"
                or extended[:4] != bytes(4) or extended[5:17] != bytes(12)
                or (extended[4] != 2 and not (short_profile and extended[4] == 0))
                or struct.unpack_from("<I", extended, 17)[0] != old_index
                or extended[21:] != (b"\x01" if short_profile else b"\x01\x00\x00")
            ):
                raise ValueError("Unsupported 0x261c track-slot ordinal layout.")
            if old_index not in new_indices:
                continue
            new_index = new_indices[old_index]
            struct.pack_into("<I", compact, 0, new_index)
            struct.pack_into("<H", compact, 6, new_index)
            struct.pack_into("<I", extended, 17, new_index)
            slot.items[compact_index] = compact
            slot.items[extended_index] = extended
        for index in removed_indices:
            collect_removed(slots[index])
        removed_slot_ids = {id(slots[index]) for index in removed_indices}
        root_2624.items = [
            item for item in root_2624.items
            if not (
                isinstance(item, PTBlock)
                and item.content_type == 0x261C
                and id(item) in removed_slot_ids
            )
        ]

        # Two ``0x202a`` records under the native ``0x202b`` root mirror the
        # Audio-track index domain as a compact UInt16 list.  Keeping a stale
        # ``0..N-1`` list after the other mirrors have become ``0..N-2`` makes
        # Pro Tools associate one remaining slot with its legacy ``Audio N``
        # identity.  Native deletion compacts both lists; it does not preserve
        # holes for the removed playlist positions.
        root_202b = exact_root(0x202B, "0x202b track-index mirror")
        index_mirrors = direct_blocks(root_202b, 0x202A)
        if len(index_mirrors) != 2:
            raise ValueError("Unsupported 0x202a track-index mirror layout.")
        old_index_list = struct.pack(
            "<" + "H" * old_count, *range(old_count)
        )
        new_index_list = struct.pack(
            "<" + "H" * new_count, *range(new_count)
        )
        for mirror in index_mirrors:
            if len(mirror.items) < 1 or not isinstance(
                mirror.items[0], (bytes, bytearray)
            ):
                raise ValueError("Invalid 0x202a track-index mirror payload.")
            payload = bytearray(mirror.items[0])
            list_offset = len(payload) - 12 - len(old_index_list)
            if (
                list_offset < 4
                or payload[list_offset:-12] != old_index_list
                or struct.unpack_from("<I", payload, list_offset - 4)[0] != old_count
                or bytes(payload[-12:]) != b"\xfe\xff\x10\x80\x01\x00\x00\x00\x00\x00\xff\xff"
            ):
                raise ValueError("Unsupported 0x202a track-index mirror layout.")
            mirror.items[0] = bytearray(
                payload[:list_offset - 4]
                + struct.pack("<I", new_count)
                + new_index_list
                + payload[list_offset + len(old_index_list):]
            )

        logger.info("Deleted %d empty template track(s): %s", len(names_to_delete), names_to_delete)
        return list(names_to_delete)

    def _validated_anonymous_mono_track_names(self, count):
        """Resolve only the native all-anonymous mono profile, without mutation.

        Playlist ordinals are corroborated by indexed 0x1014 descriptors,
        ordered 0x210b names/identities, two 0x251a mirror families and 0x261c
        identities. A count-only or best-effort fallback is never accepted.
        """
        return [name for name, _ in self._validated_audio_track_identities(count)]

    def _validated_audio_track_identities(self, count, allow_stereo=False, *, reading_playlists=False):
        """Corroborate native Audio identities/widths for named Volume profiles.

        The default retains the existing mono/anonymous resolver's contract.
        Stereo descriptor indexes address channel playlists, not track slots.
        Unknown descriptor fields remain opaque; no cached names or offsets.
        """
        def fail(reason):
            raise ValueError("Track name cannot be empty: unverified anonymous "
                             "mono track catalog (%s)." % reason)

        def root(kind):
            found = self._root_blocks(kind)
            if len(found) != 1:
                fail("missing or ambiguous 0x%04x" % kind)
            return found[0]

        def children(parent, kind):
            return [i for i in parent.items if isinstance(i, PTBlock) and i.content_type == kind]

        def raw(item):
            if not isinstance(item, (bytes, bytearray)):
                fail("non-raw field")
            return bytes(item)

        def name_and_tail(payload, offset):
            if len(payload) < offset + 4:
                fail("truncated name length")
            n = struct.unpack_from("<I", payload, offset)[0]
            end = offset + 4 + n
            if not n or end > len(payload):
                fail("invalid name length")
            try:
                name = payload[offset + 4:end].decode("utf-8")
            except UnicodeDecodeError:
                fail("invalid UTF-8 name")
            if "\x00" in name:
                fail("NUL in name")
            return name, payload[end:]

        descriptor_root = root(0x1015)
        descriptors = children(descriptor_root, 0x1014)
        prefix = raw(descriptor_root.items[0]) if descriptor_root.items else b""
        if len(prefix) != 4 or struct.unpack_from("<I", prefix)[0] != count or len(descriptors) != count:
            fail("descriptor count")
        # Earlier descriptors have one set of channel indices, not two.
        # Only read this family when resolving playlist names; do not extend
        # the contracts for writing headers, Volume, or output routing.
        legacy = (reading_playlists and descriptor_root.block_type == 1 and bool(descriptors)
                  and all(d.block_type == 6 for d in descriptors))
        if legacy and getattr(self, "is_bigendian", False):
            fail("legacy descriptor endianness")
        names, widths = [], []
        playlist_index = 0
        for descriptor in descriptors:
            if len(descriptor.items) != 1:
                fail("descriptor structure")
            name, tail = name_and_tail(raw(descriptor.items[0]), 0)
            mono = (len(tail) == 39 and tail[:5] == b"\x00\x01\x00\x00\x00"
                    and struct.unpack_from("<I", tail, 5)[0] == playlist_index
                    and struct.unpack_from("<I", tail, 30)[0] == playlist_index
                    and tail[11:15] == b"\x2a\x00\x00\x00")
            stereo = (allow_stereo and len(tail) == 45
                      and tail[:5] == b"\x01\x02\x00\x00\x00"
                      and struct.unpack_from("<HH", tail, 5) == (playlist_index, playlist_index + 1)
                      and tail[9:13] == bytes(4)
                      and tail[13:17] == b"\x2a\x00\x00\x00"
                      and struct.unpack_from("<II", tail, 32) == (playlist_index, playlist_index + 1))
            if legacy:
                mono = (len(tail) == 30 and tail[:5] == b"\0\1\0\0\0"
                        and struct.unpack_from("<I", tail, 5)[0] == playlist_index
                        and tail[9:15] == b"\0\0\x2a\0\0\0" and tail[23:] == bytes(7))
                stereo = (len(tail) == 32 and tail[:5] == b"\1\2\0\0\0"
                          and struct.unpack_from("<HH", tail, 5) == (playlist_index, playlist_index + 1)
                          and tail[9:17] == bytes(4) + b"\x2a\0\0\0"
                          and tail[25:] == b"\1\0\1" + bytes(4))
            if not (mono or stereo):
                fail("unsupported mono descriptor or ordinal")
            names.append(name)
            widths.append(2 if stereo else 1)
            playlist_index += widths[-1]
        audio_count = count
        if legacy:
            # MIDI slots follow the Audio slots in this profile. Validate
            # their identity as well, but never make them Audio channels.
            midi = self.get_midi_tracks()
            names.extend(midi)
            widths.extend([1] * len(midi))
            count += len(midi)
        if len(set(names)) != count:
            fail("duplicate descriptor name")

        metadata_root = root(0x2107)
        metadata = children(metadata_root, 0x210b)
        prefix = raw(metadata_root.items[0]) if metadata_root.items else b""
        if (len(prefix) != 13 or prefix[8] != 1
                or struct.unpack_from("<I", prefix, 9)[0] != count or len(metadata) != count):
            fail("metadata count")
        identities = []
        for name, entry in zip(names, metadata):
            if len(entry.items) != 1:
                fail("metadata structure")
            actual, tail = name_and_tail(raw(entry.items[0]), 4)
            if actual != name or len(tail) != 32 or tail[4:8] != b"\x2a\x00\x00\x00":
                fail("metadata name or identity")
            identities.append(tail[8:16])
        if len(set(identities)) != count or any(identity == b"\x00" * 8 for identity in identities):
            fail("duplicate or empty identity")

        catalog = root(0x2519)
        mirrors = children(catalog, 0x251a)
        if legacy and (catalog.block_type != 7 or any(b.block_type != 7 for b in mirrors)):
            fail("legacy catalog version")
        if (len(mirrors) != 2 * count or len(catalog.items) < 2 * count + 2
                or catalog.items[1:count + 1] != mirrors[:count]
                or catalog.items[count + 2:2 * count + 2] != mirrors[count:]):
            fail("catalog mirror families")
        middle = raw(catalog.items[count + 1])
        if len(middle) != 4 or struct.unpack_from("<I", middle)[0] != count:
            fail("catalog mirror count")
        for family in (mirrors[:count], mirrors[count:]):
            for index, (name, identity, width, mirror) in enumerate(zip(names, identities, widths, family)):
                if not mirror.items:
                    fail("empty catalog mirror")
                payload = raw(mirror.items[0])
                actual, tail = name_and_tail(payload, 2)
                tag = b"\1\0" if index >= audio_count else b"\0\0"
                if (payload[:2] != tag or actual != name or len(tail) != 42
                        or tail[:6] != bytes([width - 1]) + bytes(5)
                        or tail[6:10] != b"\x2a\x00\x00\x00"
                        or tail[10:18] != identity
                        or struct.unpack_from("<I", tail, 18)[0] != index + 1
                        or tail[28:32] != b"\x2a\x00\x00\x00"
                        or tail[32:40] != identity
                        or ((allow_stereo or legacy) and tail[40:42] != bytes([width - 1, 0]))):
                    fail("unsupported mono mirror, name, identity or order")

        slots_root = root(0x2624)
        slots = children(slots_root, 0x261c)
        if legacy:
            if len(slots) != audio_count or any(s.block_type != 3 for s in slots):
                fail("legacy Audio slot layout")
            other = children(slots_root, 0x2620)
            if (any(s.block_type != 4 for s in other)
                    or slots_root.items[1:] != slots + other):
                fail("legacy Audio/MIDI slot order")
            slots += other
        prefix = raw(slots_root.items[0]) if slots_root.items else b""
        if len(prefix) != 4 or struct.unpack_from("<I", prefix)[0] != count or len(slots) != count:
            fail("track slot count")
        for index, (identity, slot) in enumerate(zip(identities, slots)):
            if index < audio_count and (legacy or (allow_stereo and 2 in widths)):
                ordinals = [raw(item) for item in slot.items
                            if isinstance(item, (bytes, bytearray)) and len(item) == 12
                            and bytes(item[4:6]) == b"\x01\x00"
                            and bytes(item[8:]) == b"\x00\x00\xff\xff"]
                if (len(ordinals) != 1 or struct.unpack_from("<I", ordinals[0])[0] != index
                        or struct.unpack_from("<H", ordinals[0], 6)[0] != index):
                    fail("mixed Audio track slot ordinal")
            # Native path: 0x261c -> 0x261b -> 0x102d -> 0x2619.
            # Reject alternative/duplicate identity records, not just a
            # matching record somewhere in the slot's descendants.
            config = slot
            path = (0x261b, 0x102d, 0x2619) if index < audio_count else (0x102d, 0x2619)
            for kind in path:
                found = children(config, kind)
                if len(found) != 1:
                    fail("track slot identity structure")
                config = found[0]
            if len(slot.get_all_blocks(0x2619)) != 1 or not config.items:
                fail("track slot identity structure")
            suffix = raw(config.items[-1])
            if len(suffix) != 18 or suffix[4:8] != b"\x2a\x00\x00\x00" or suffix[8:16] != identity:
                fail("track slot identity or order")
        return list(zip(names[:audio_count], widths[:audio_count]))

    def _validated_main_playlist_records(self):
        """Validate main headers/counts without resolving missing names."""
        track_maps = self._root_blocks(0x1054)
        if not track_maps:
            return []
        if len(track_maps) != 1:
            raise ValueError("Ambiguous session: multiple root 0x1054 track maps.")
        track_map = track_maps[0]
        if (
            not track_map.items
            or not isinstance(track_map.items[0], (bytes, bytearray))
            or len(track_map.items[0]) < 4
        ):
            raise ValueError("Invalid 0x1054 track counter payload.")

        playlists = [
            child for child in track_map.items
            if isinstance(child, PTBlock) and child.content_type == 0x1052
        ]
        declared_tracks = struct.unpack_from("<I", track_map.items[0], 0)[0]
        if declared_tracks != len(playlists):
            raise ValueError(
                f"Inconsistent 0x1054 track count: declared={declared_tracks}, "
                f"actual={len(playlists)}."
            )

        result = []
        for playlist in playlists:
            if (
                not playlist.items
                or not isinstance(playlist.items[0], (bytes, bytearray))
                or len(playlist.items[0]) < 8
            ):
                raise ValueError("Invalid 0x1052 playlist header.")
            header = playlist.items[0]
            name_length = struct.unpack_from("<I", header, 0)[0]
            count_offset = 4 + name_length
            if count_offset + 4 > len(header):
                raise ValueError("Invalid 0x1052 event counter offset.")
            try:
                name = header[4:count_offset].decode("utf-8").strip("\x00")
            except UnicodeDecodeError as exc:
                raise ValueError("Invalid UTF-8 track name.") from exc
            events = [
                child for child in playlist.items
                if isinstance(child, PTBlock) and child.content_type == 0x1050
            ]
            declared_events = struct.unpack_from("<I", header, count_offset)[0]
            if declared_events != len(events):
                raise ValueError(
                    f"Inconsistent 0x1052 event count for track '{name}': "
                    f"declared={declared_events}, actual={len(events)}."
                )
            result.append((playlist, name, events))

        return result

    def _validated_audio_playlist_names(self, records, allow_stereo=False, *, reading=False):
        """Corroborate every channel playlist against live Audio identities.

        Descriptor channel indexes, widths, metadata and both catalogue
        families must agree with the track slots. Existing names must match
        exactly; missing names never imply an ordinal-only mapping.
        """
        roots = self._root_blocks(0x1015)
        if len(roots) != 1:
            raise ValueError("Track name cannot be empty: unverified anonymous mono track catalog (missing or ambiguous 0x1015).")
        count = sum(isinstance(item, PTBlock) and item.content_type == 0x1014
                    for item in roots[0].items)
        identities = self._validated_audio_track_identities(
            count, allow_stereo=allow_stereo or (reading and len(records) > count),
            reading_playlists=reading)
        expected = [name for name, width in identities for _ in range(width)]
        if len(expected) != len(records):
            raise ValueError("Audio channel identities do not match the main playlist count.")
        for (playlist, _, _), name in zip(records, expected):
            header = playlist.items[0]
            nlen = struct.unpack_from("<I", header, 0)[0]
            if nlen == 0:
                if len(header) != 8:
                    raise ValueError("Unsupported anonymous main playlist header.")
            elif bytes(header[4:4 + nlen]) != name.encode("utf-8"):
                raise ValueError("Main playlist name disagrees with verified Audio identities.")
        return expected

    def _validated_main_playlists(self, allow_anonymous=False):
        """Return direct main playlists as (block, name, events) tuples."""
        result = self._validated_main_playlist_records()
        if any(not name for _, name, _ in result):
            if not allow_anonymous:
                raise ValueError("Track name cannot be empty.")
            names = self._validated_audio_playlist_names(result, reading=True)
            result = [(playlist, name, events)
                      for (playlist, _, events), name in zip(result, names)]
        return result

    def fill_anonymous_playlist_names(self):
        """Materialize missing main-playlist names from verified Audio tracks.

        Returns the number of headers filled; does not save. Mono and stereo
        Audio identities use the existing corroborated schema. Already named
        playlists must agree exactly. Only eight-byte anonymous headers are
        written; their event counters and all other bytes/objects are retained.
        This is not a track rename, AAF converter or general PT Save As.
        """
        if self.is_bigendian:
            raise ValueError("Playlist naming requires the verified little-endian profile.")
        records = self._validated_main_playlist_records()
        if not records:
            return 0
        names = self._validated_audio_playlist_names(records, allow_stereo=True)
        plans = []
        for (playlist, _, _), name in zip(records, names):
            header = playlist.items[0]
            if struct.unpack_from("<I", header, 0)[0] != 0:
                continue
            encoded = name.encode("utf-8")
            if len(encoded) > 0xFFFFFFFF:
                raise ValueError("Playlist name is too long for the PTX format.")
            plans.append((playlist, bytearray(struct.pack("<I", len(encoded))
                                             + encoded + header[4:])))
        for playlist, prepared in plans:
            playlist.items[0] = prepared
        return len(plans)

    def _playlist_root(self, content_type, label="MIDI"):
        roots = self._root_blocks(content_type)
        if not roots:
            return None
        if (len(roots) != 1 or roots[0].block_type != 1 or not roots[0].items
                or not isinstance(roots[0].items[0], (bytes, bytearray))
                or len(roots[0].items[0]) < 4 or getattr(self, "is_bigendian", False)):
            raise ValueError(f"Invalid or unsupported {label} root 0x{content_type:04x}.")
        return roots[0]

    def _playlist_list(self, parent, child, label="MIDI"):
        root = self._playlist_root(parent, label)
        if root is None:
            return []
        count, = struct.unpack_from("<I", root.items[0])
        items = root.items[1:]
        if (len(root.items[0]) != 4 or len(items) != count
                or any(not isinstance(b, PTBlock) or b.content_type != child for b in items)):
            raise ValueError(f"Inconsistent {label} list 0x{parent:04x}.")
        return items

    @staticmethod
    def _playlist_label(data, label="MIDI"):
        if not isinstance(data, (bytes, bytearray)) or len(data) < 4:
            raise ValueError(f"Truncated {label} name length.")
        end = 4 + struct.unpack_from("<I", data)[0]
        if end > len(data):
            raise ValueError(f"Truncated {label} name.")
        return data[4:end].decode("utf-8").rstrip("\x00"), data[end:]

    @staticmethod
    def _video_region(region):
        """Decode three frame fields independently of the Audio Sync Point layout."""
        if (region.block_type != 1 or len(region.items) != 2
                or not isinstance(region.items[0], PTBlock)
                or region.items[0].content_type != 0x2628 or region.items[0].block_type != 4
                or len(region.items[0].items) != 1
                or not isinstance(region.items[1], (bytes, bytearray))
                or len(region.items[1]) != 5):
            raise ValueError("Invalid video clip definition.")
        name, data = ProToolsSession._playlist_label(region.items[0].items[0], "video")
        if (not name or "\0" in name or len(data) < 5 or data[0] not in (0, 1)
                or data[1] & 15 != 2 or data[2] & 15 or data[4] not in (0, 8)):
            raise ValueError("Unsupported video clip attributes.")
        widths = (data[1] >> 4, data[2] >> 4, data[3] >> 4, data[3] & 15)
        if not widths[1] or max(widths) > 8:
            raise ValueError("Invalid video frame field widths.")
        pos = 5
        values = []
        for width in widths:
            values.append(int.from_bytes(data[pos:pos+width], "little"))
            pos += width
        offset, length, source, _ = values
        suffix = bytes.fromhex("feff00000000ffff04000400") + bytes(21) + b"\xff" * 4 + bytes(2)
        if not length or data[pos:] != b"\xff" * data[4] + suffix:
            raise ValueError("Invalid video frame range or suffix.")
        return name, offset, length, source if widths[2] else None

    def get_video_clips(self):
        """Read visible video placements in frame order, without loading a movie.

        source_index is the video region ordinal, not a media file index.
        position_frames is session-relative; timecode includes Session Start.
        physical_filename is None if no unique matching media stem exists.
        """
        import re

        events = []
        for track in self._playlist_list(0x1055, 0x1053, "video"):
            if track.block_type != 1 or not track.items:
                raise ValueError("Invalid video playlist.")
            name, count = self._playlist_label(track.items[0], "video")
            if len(count) != 4 or struct.unpack("<I", count)[0] != len(track.items) - 1:
                raise ValueError("Inconsistent video event count.")
            for event in track.items[1:]:
                if (not isinstance(event, PTBlock) or event.content_type != 0x1051
                        or event.block_type != 1 or len(event.items) != 1
                        or not isinstance(event.items[0], PTBlock)
                        or event.items[0].content_type != 0x104f
                        or event.items[0].block_type != 10 or len(event.items[0].items) != 1):
                    raise ValueError("Invalid video event structure.")
                data = event.items[0].items[0]
                if (not isinstance(data, (bytes, bytearray)) or len(data) != 35
                        or data[14:16] != b"\x10\x03"):
                    raise ValueError("Unsupported video event timebase.")
                events.append((name, struct.unpack_from("<I", data, 2)[0],
                               int.from_bytes(data[7:14], "little")))
        if not events:
            return []
        _, origin, engine = self._session_start_fields()
        definitions = self._playlist_list(0x262e, 0x262d, "video")
        # Multiple cuts may share one film. Do not substitute the ordinal
        # of the physical catalog, or pick a file when stems are ambiguous.
        by_stem = {}
        for filename, _ in self._catalog_media_paths(0x1006):
            by_stem.setdefault(os.path.splitext(filename)[0], []).append(filename)
        clips = []
        decoded = {}
        for track, index, position in events:
            if index >= len(definitions):
                raise ValueError("Video event references an unknown video clip.")
            if index not in decoded:
                name, offset, length, source = self._video_region(definitions[index])
                stem = name
                while stem not in by_stem:
                    part = re.search(r"-[0-9]+\Z", stem)
                    if not part:
                        break
                    stem = stem[:part.start()]
                candidates = by_stem.get(stem, [])
                filename = candidates[0] if len(candidates) == 1 else None
                decoded[index] = {
                    "name": filename or name, "clip_name": name, "physical_filename": filename,
                    "source_index": index, "source_offset_frames": offset,
                    "length_frames": length, "source_start_frames": source,
                }
            clips.append({**decoded[index], "track": track, "position_frames": position,
                          "timecode": engine._format_frames(origin + position)})
        return sorted(clips, key=lambda row: row["position_frames"])

    def _midi_playlists(self):
        for track in self._playlist_list(0x1058, 0x1057):
            if track.block_type not in (3, 4) or not track.items:
                raise ValueError("Unsupported MIDI playlist 0x1057.")
            name, header = self._playlist_label(track.items[0])
            events = [b for b in track.items[1:]
                      if isinstance(b, PTBlock) and b.content_type == 0x1056]
            if len(header) != 4 or struct.unpack("<I", header)[0] != len(events):
                raise ValueError("Inconsistent MIDI playlist event count.")
            yield name, events

    def get_midi_tracks(self):
        """Return main MIDI playlist names, including empty and Instrument lanes."""
        return [name for name, _ in self._midi_playlists()]

    @staticmethod
    def _midi_placement(event):
        if (event.block_type != 1 or len(event.items) != 1
                or not isinstance(event.items[0], PTBlock)
                or event.items[0].content_type != 0x104f or event.items[0].block_type != 10
                or len(event.items[0].items) != 1):
            raise ValueError("Invalid MIDI placement 0x1056.")
        raw = event.items[0].items[0]
        if (not isinstance(raw, (bytes, bytearray)) or len(raw) != 35
                or raw[15:22] != b"\x03\xfe\xff\x00\x00\x01\x00"):
            raise ValueError("Unsupported MIDI 0x104f event layout.")
        clip_id, anchor = struct.unpack_from("<IxQ", raw, 2)
        if anchor >> 62 > 1:
            raise ValueError("Unknown MIDI placement timebase.")
        if anchor & _TICK_ANCHOR_FLAG:
            return clip_id, "ticks", anchor - _TICK_ANCHOR_FLAG - _MUSICAL_ZERO_TICKS
        return clip_id, "samples", anchor

    def _midi_definition(self, definition):
        # 1056/104f points to a region ordinal, NOT directly to a sequence.
        if (definition.block_type != 1 or len(definition.items) != 2
                or not isinstance(definition.items[0], PTBlock)
                or definition.items[0].content_type != 0x2628
                or len(definition.items[0].items) != 1
                or not isinstance(definition.items[1], (bytes, bytearray))
                or len(definition.items[1]) != 4):
            raise ValueError("Invalid MIDI region 0x2633.")
        region, link = definition.items
        sequence_id, = struct.unpack("<I", link)
        name, raw = self._playlist_label(region.items[0])
        if (region.block_type == 5 and raw[:5] == b"\x00\x01\x30\x00\x00"
                and self._has_compact_region_suffix(raw, 8)):
            return name, sequence_id, "ticks", 0, int.from_bytes(raw[5:8], "little"), 0
        if (region.block_type != 2 or len(raw) < 10 or raw[:2] not in (b"\x00\x50", b"\x00\x51")
                or raw[2] not in (0x20, 0x30, 0x40)
                or raw[3] not in (0, 0x33, 0x44, 0x55, 0x88) or raw[4] != 8):
            raise ValueError("Unsupported MIDI region attributes.")
        end = 10 + (raw[2] >> 4)
        suffix = end + 2 * (raw[3] >> 4)
        if raw[suffix:] != (b"\xff" * 8 + bytes.fromhex("feff00000000ffff04000400")
                            + bytes(21) + b"\xff" * 4):
            raise ValueError("Invalid MIDI region suffix.")
        offset = int.from_bytes(raw[5:10], "little") - _MUSICAL_ZERO_TICKS
        span = int.from_bytes(raw[10:end], "little")
        unit = "ticks" if raw[1] == 0x51 else "samples"
        return name, sequence_id, unit, offset, span, _MUSICAL_ZERO_TICKS

    def _midi_note_lists(self):
        """Index only framed MdNLB lists inside the root 0x2000 MdChun stream."""
        root = self._playlist_root(0x2000)
        if root is None or len(root.items) != 1:
            raise ValueError("Missing or invalid MIDI sequence stream 0x2000.")
        raw = root.items[0]
        count, = struct.unpack_from("<I", raw)
        pos = 4
        sequences = []
        for _ in range(count):
            if pos + 12 > len(raw) or raw[pos:pos + 8] != b"MdChun\x01\x00":
                raise ValueError("Invalid MIDI MdChun header.")
            size, = struct.unpack_from("<I", raw, pos + 8)
            start = pos + 12
            pos = start + size
            if pos > len(raw) or size < 11 or raw[start:start + 7] != b"MdNLB\x03\x00":
                raise ValueError("Invalid MIDI MdNLB header or chunk bounds.")
            length, = struct.unpack_from("<I", raw, start + 7)
            start += 11
            end = start + length
            if end > pos or length < 22:
                raise ValueError("Invalid MIDI MdNLB size.")
            notes, = struct.unpack_from("<I", raw, start)
            start += 4
            # Auxiliary records can retain different, older note values.
            # Never substitute them for the active list or emit them twice.
            aux = start + 35 * notes
            trailer = aux + 8 + 11 * notes
            if trailer + 10 > end or struct.unpack_from("<II", raw, aux) != (notes, 11):
                raise ValueError("Inconsistent MIDI note count or auxiliary record size.")
            copies, version, stride = struct.unpack_from("<IHI", raw, trailer)
            if (copies != notes or (version, stride) not in ((1, 1), (3, 18))
                    or trailer + 10 + notes * stride != end):
                raise ValueError("Invalid MIDI note trailer.")
            sequences.append((start, notes, version))
        if pos != len(raw):
            raise ValueError("Inconsistent MIDI sequence stream size.")
        return root, sequences

    @staticmethod
    def _midi_notes(raw, sequence, unit, origin):
        start, count, _ = sequence
        notes = []
        flag = _TICK_ANCHOR_FLAG if unit == "ticks" else 0
        for i in range(count):
            pos, pitch, duration, velocity, release = struct.unpack_from(
                "<QBQBB", raw, start + 35 * i
            )
            if (pos >> 62 != flag >> 62 or duration >> 62 != flag >> 62
                    or max(pitch, velocity, release) > 127):
                raise ValueError("Invalid MIDI note data or inconsistent timebase.")
            notes.append({"position": pos - flag - origin, "duration": duration - flag,
                          "pitch": pitch, "velocity": velocity, "release_velocity": release})
        return notes

    def get_timeline_midi_clips(self):
        """Read one MIDI entry per main placement, in playlist and event order.

        The timebase ("samples" or "ticks", 960000 per quarter) applies to
        start, length, source_offset and all notes. Positions are relative
        to the sequence origin, not absolute playback times. The active
        source notes are not cropped to the clip, merged or quantized.
        """
        placements = [(track, *self._midi_placement(event))
                      for track, events in self._midi_playlists() for event in events]
        if not placements:
            return []
        definitions = self._playlist_list(0x2634, 0x2633)
        root, sequences = self._midi_note_lists()
        rows = []
        for track, clip_id, unit, start in placements:
            if clip_id >= len(definitions):
                raise ValueError("MIDI placement references an unknown clip ID.")
            name, seq, clock, offset, length, origin = self._midi_definition(definitions[clip_id])
            if unit != clock or seq >= len(sequences):
                raise ValueError("Inconsistent MIDI region timebase or sequence ID.")
            rows.append({
                "track": track, "clip_id": clip_id, "clip_name": name,
                "sequence_id": seq, "timebase": unit, "start": start,
                "length": length, "source_offset": offset,
                "notes": self._midi_notes(root.items[0], sequences[seq], unit, origin),
            })
        return rows

    def set_midi_note_pitch(self, clip_id, note_index, pitch):
        """Change a single active note on an unshared native MIDI sequence.

        Both indexes are zero-based as in get_timeline_midi_clips(). The
        auxiliary note history, original durations, timing and all opaque
        controller data are preserved. No insertion, reordering or retiming.
        """
        for label, value in (("clip_id", clip_id), ("note_index", note_index), ("pitch", pitch)):
            if not isinstance(value, int) or isinstance(value, bool):
                raise TypeError(f"{label} must be an integer.")
            if value < 0 or (label == "pitch" and value > 127):
                raise ValueError(f"Invalid MIDI {label}.")

        definitions = self._playlist_list(0x2634, 0x2633)
        if clip_id >= len(definitions):
            raise ValueError("Unknown MIDI clip ID.")
        _, seq, unit, _, _, origin = self._midi_definition(definitions[clip_id])
        root, sequences = self._midi_note_lists()
        if seq >= len(sequences):
            raise ValueError("Unknown MIDI sequence ID.")
        start, count, version = sequences[seq]
        if note_index >= count:
            raise ValueError("Unknown MIDI note index.")
        if version != 1 or origin != _MUSICAL_ZERO_TICKS:
            raise NotImplementedError("This MIDI sequence profile is supported for reading only.")
        # Include hidden playlists and unused region definitions when ruling
        # out shared data. Only a unique, visible instance may be modified.
        visible = [event for _, events in self._midi_playlists() for event in events
                   if self._midi_placement(event)[0] == clip_id]
        if len(visible) != 1 or self._midi_placement(visible[0])[1] != unit:
            raise ValueError("MIDI editing requires one matching main placement.")
        for block in self._content_root_items():
            if not isinstance(block, PTBlock):
                continue
            for event in block.get_all_blocks(0x1056):
                if event is not visible[0] and self._midi_placement(event)[0] == clip_id:
                    raise ValueError("Cannot edit a MIDI clip with shared placements.")
            for definition in block.get_all_blocks(0x2633):
                if (definition is not definitions[clip_id]
                        and self._midi_definition(definition)[1] == seq):
                    raise ValueError("Cannot edit a shared MIDI sequence.")
        raw = root.items[0]
        notes = self._midi_notes(raw, sequences[seq], unit, origin)
        target = notes[note_index]
        if target["pitch"] == pitch:
            return
        for other in notes:
            if (other["pitch"] == pitch
                    and other["position"] < target["position"] + target["duration"]
                    and target["position"] < other["position"] + other["duration"]):
                raise ValueError("MIDI pitch change would overlap another note of the same pitch.")
        edited = bytearray(raw)
        edited[start + 35 * note_index + 8] = pitch
        root.items[0] = edited

    def get_markers(self, marker_track_name=None, *, include_comments=False):
        """Return validated location starts, optionally for one marker track.

        ``marker_track_name`` is the visible Pro Tools marker-ruler name.  The
        filter is read-only and uses the verified native marker-track catalogue;
        it is intentionally not confused with an Audio playlist name.

        Example: ``[{'index': 1, 'name': 'Intro',
        'timecode': '00:00:10:00'}]``.

        ``include_comments=True`` adds ``comment`` on verified
        point-marker profiles, validating both native UTF-8 copies. Unknown
        comment layouts are refused, not silently reported as empty.
        """
        if not isinstance(include_comments, bool):
            raise TypeError("include_comments must be a Boolean.")
        if marker_track_name is not None:
            if not isinstance(marker_track_name, str):
                raise TypeError("Marker track name must be a string.")
            if not marker_track_name or "\x00" in marker_track_name:
                raise ValueError("Marker track name must be a non-empty string without NUL.")
            marker_tracks = self._validated_marker_track_names()
            try:
                requested_track_id = next(
                    track_id for track_id, name in marker_tracks.items()
                    if name == marker_track_name
                )
            except StopIteration:
                raise ValueError(f"Marker track '{marker_track_name}' not found.")
        else:
            requested_track_id = None

        engine = TimecodeEngine(self.sample_rate, self.frame_rate_enum)
        markers = []
        tick_markers = []
        seen_indices = set()

        for container in self._root_blocks(0x2030):
            layout = self._marker_container_layout(container, reading=True)
            if layout is None:
                continue

            _, marker_blocks = layout
            for child in marker_blocks:
                if (
                    not child.items
                    or not isinstance(child.items[0], (bytes, bytearray))
                    or len(child.items[0]) < 26
                ):
                    raise ValueError("Invalid 0x2077 marker payload.")

                payload = child.items[0]
                m_idx = struct.unpack_from("<H", payload, 0)[0]
                nlen = struct.unpack_from("<I", payload, 6)[0]
                timestamp_offset = 10 + nlen
                if timestamp_offset + 16 > len(payload):
                    raise ValueError("Invalid 0x2077 marker name length.")
                try:
                    name = payload[10:timestamp_offset].decode('utf-8').strip('\x00')
                except UnicodeDecodeError as exc:
                    raise ValueError("Invalid UTF-8 marker name.") from exc
                tc_samples = struct.unpack_from("<q", payload, timestamp_offset)[0]

                if m_idx in seen_indices:
                    raise ValueError(f"Duplicate marker index: {m_idx}.")
                seen_indices.add(m_idx)

                if requested_track_id is not None:
                    if (
                        not child.items
                        or not isinstance(child.items[-1], (bytes, bytearray))
                        or len(child.items[-1]) != 8
                    ):
                        raise ValueError("Invalid marker-track assignment payload.")
                    assignment = bytes(child.items[-1])
                    reserved, track_id = struct.unpack("<II", assignment)
                    if reserved != 0 or track_id not in marker_tracks:
                        raise ValueError("Invalid marker-track assignment payload.")
                    if track_id != requested_track_id:
                        continue
                result = {'index': m_idx, 'name': name, 'timecode': None}
                if tc_samples >> 62 == 1:
                    tick_markers.append((result, tc_samples - _TICK_ANCHOR_FLAG
                                         - _MUSICAL_ZERO_TICKS))
                else:
                    result['timecode'] = engine.samples_to_timecode(tc_samples)
                if include_comments:
                    result['comment'] = self._decode_point_comment(child)
                markers.append(result)
        if tick_markers:
            samples = self._samples_at_ticks(tick for _, tick in tick_markers)
            for result, tick in tick_markers:
                result['timecode'] = engine.samples_to_timecode(samples[tick])
        return markers

    @staticmethod
    def _decode_point_comment(marker):
        """Validate both copies of a point comment and the intervening properties."""
        def fail(reason):
            raise ValueError("Unsupported marker comment profile (%s)." % reason)

        if (not isinstance(marker, PTBlock) or marker.content_type != 0x2077
                or marker.block_type != 0x12 or len(marker.items) < 7):
            fail("legacy one-property shape or known point profile required")
        primary, secondary, assignment = marker.items[0], marker.items[-5], marker.items[-1]
        if (not isinstance(primary, (bytes, bytearray)) or len(primary) < 136
                or struct.unpack_from("<I", primary, 2)[0] not in (0x0903, 0x080f, 0x0901, 0x0101, 0x0103)
                or not isinstance(secondary, (bytes, bytearray))
                or not isinstance(assignment, (bytes, bytearray))
                or len(assignment) != 8 or struct.unpack_from("<I", assignment)[0] not in (0, 1)):
            fail("point payloads")
        nlen = struct.unpack_from("<I", primary, 6)[0]
        timestamp_offset = 10 + nlen
        middle = timestamp_offset + 16
        if middle + 54 > len(primary):
            fail("primary bounds")
        count = struct.unpack_from("<I", primary, middle + 50)[0]
        if (not count or count != len(marker.items) - 6
                or struct.unpack_from("<I", primary, len(primary) - 4)[0] != count):
            fail("one-property shape or matching native property counts required")
        for position, block_type, content_type, size in (
                *((i, 3, 0x2506, 8) for i in range(1, count + 1)),
                (-4, 1, 0x4826, 7), (-3, 1, 0x4826, 7), (-2, 1, 0x4827, 28)):
            child = marker.items[position]
            if (not isinstance(child, PTBlock) or child.block_type != block_type
                    or child.content_type != content_type or len(child.items) != 1
                    or not isinstance(child.items[0], (bytes, bytearray))
                    or len(child.items[0]) != size):
                fail("child geometry")
        first, second = struct.unpack_from("<qq", primary, timestamp_offset)
        if first < 0 or first != second:
            fail("point timestamps")
        # One byte per property, then a length-prefixed settings vector.
        # Neither the property count nor this vector is a constant.
        vector = middle + 54 + count
        if vector + 4 > len(primary):
            fail("property vector")
        slot = vector + 4 + struct.unpack_from("<I", primary, vector)[0]
        if slot + 4 > len(primary):
            fail("primary bounds")
        length = struct.unpack_from("<I", primary, slot)[0]
        if len(primary) != slot + 50 + length:
            fail("primary length")
        if (len(secondary) < 51 or struct.unpack_from("<I", secondary)[0] not in (0, 1, 2, 4)
                or struct.unpack_from("<I", secondary, 4)[0] != length
                or len(secondary) != 51 + length):
            fail("secondary length")
        end = 8 + length
        if (secondary[end:end + 15] != bytes(13) + b"\xff\xff"
                or secondary[end + 31:] != b"\xff" * 12):
            fail("UUID envelope")
        text = bytes(primary[slot + 4:slot + 4 + length])
        if text != bytes(secondary[8:end]):
            fail("comment copies disagree")
        try:
            comment = text.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Invalid UTF-8 marker comment.") from exc
        if "\x00" in comment:
            fail("NUL in comment")
        return comment

    def _marker_color_block(self, index):
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError("Marker index must be an integer.")
        if not 1 <= index <= 0xffff:
            raise ValueError("Marker index must be between 1 and 65535.")
        found = []
        for root in self._root_blocks(0x2030):
            layout = self._marker_container_layout(root, reading=True)
            if layout is None:
                continue
            for marker in layout[1]:
                if (not marker.items or not isinstance(marker.items[0], (bytes, bytearray))
                        or len(marker.items[0]) < 2):
                    raise ValueError("Invalid marker index field.")
                if struct.unpack_from("<H", marker.items[0])[0] == index:
                    found.append(marker)
        if len(found) != 1:
            raise ValueError("Expected a unique marker with index %d." % index)
        marker = found[0]
        colors = [item for item in marker.items
                  if isinstance(item, PTBlock) and item.content_type == 0x4826]
        if (marker.block_type != 0x12 or len(colors) != 2 or marker.items[-4:-2] != colors
                or not isinstance(marker.items[-2], PTBlock)
                or marker.items[-2].content_type != 0x4827
                or any(c.block_type != 1 or len(c.items) != 1
                       or not isinstance(c.items[0], (bytes, bytearray))
                       or len(c.items[0]) != 7 for c in colors)
                or colors[0].items[0][0] != 1):
            raise ValueError("Unsupported marker color layout.")
        return colors[0]

    def get_marker_color(self, index):
        """Return the high bytes of the three UInt16 color components as RGB."""
        return tuple(self._marker_color_block(index).items[0][2::2])

    def set_marker_color(self, index, color):
        """Replace just the primary color using RGB or a native seven-byte record."""
        if isinstance(color, (bytes, bytearray)):
            value = bytes(color)
            if len(value) != 7 or value[0] != 1:
                raise ValueError("Native marker color must be 7 bytes starting with 0x01.")
        else:
            if (not isinstance(color, (list, tuple)) or len(color) != 3
                    or any(isinstance(c, bool) or not isinstance(c, int)
                           or not 0 <= c <= 255 for c in color)):
                raise ValueError("Marker RGB must contain three integers in 0..255.")
            value = struct.pack("<BHHH", 1, *(c << 8 for c in color))
        block = self._marker_color_block(index)
        if value != block.items[0]:
            block.items[0] = bytearray(value)
        return value

    def _validated_marker_track_names(self):
        """Return the native marker-ruler ordinal-to-name catalogue.

        The observed multi-ruler layout stores direct ``0x251c`` entries under
        one ``0x251b`` in the unique ``0x2519`` root.  A marker's final
        eight-byte payload then ends in the same UInt32 ordinal.  This helper
        validates only that exact relationship; it is read-only.
        """
        roots_2519 = self._root_blocks(0x2519)
        if len(roots_2519) != 1:
            raise ValueError("No verified marker-track catalogue found.")

        catalogues = [
            item for item in roots_2519[0].items
            if isinstance(item, PTBlock) and item.content_type == 0x251B
        ]
        if len(catalogues) != 1:
            raise ValueError("No verified marker-track catalogue found.")

        tracks = {}
        names = set()
        for entry in catalogues[0].items:
            if not isinstance(entry, PTBlock) or entry.content_type != 0x251C:
                continue
            if (
                len(entry.items) != 1
                or not isinstance(entry.items[0], (bytes, bytearray))
            ):
                raise ValueError("Invalid marker-track catalogue entry.")
            payload = bytes(entry.items[0])
            if len(payload) < 11:
                continue
            track_id = struct.unpack_from("<H", payload, 0)[0]
            name_length = struct.unpack_from("<I", payload, 2)[0]
            name_end = 6 + name_length
            if (
                name_length == 0
                or name_end + 5 != len(payload)
                or payload[name_end] != 1
                or struct.unpack_from("<I", payload, name_end + 1)[0] != track_id
            ):
                # ``0x251b`` also contains native non-ruler entries.  They do
                # not carry the verified name/ordinal form and are ignored.
                continue
            try:
                name = payload[6:name_end].decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("Invalid UTF-8 marker-track name.") from exc
            if "\x00" in name:
                raise ValueError("Invalid marker-track name.")
            if track_id in tracks or name in names:
                raise ValueError("Duplicate marker-track catalogue entry.")
            tracks[track_id] = name
            names.add(name)

        if not tracks:
            raise ValueError("No verified marker-track catalogue found.")
        return tracks

    def _marker_container_layout(self, container, *, reading=False):
        """Validate a root 0x2030 marker ruler and return its direct markers.

        Root 0x2030 blocks are generic containers, so a non-marker-shaped block
        returns None. A marker-shaped block with an inconsistent count or layout
        is rejected instead of being mutated into a still-invalid session.
        """
        if not isinstance(container, PTBlock) or container.content_type != 0x2030:
            return None

        items = container.items
        # Older type-4 rulers have four trailer bytes, and no track ID.
        # They are never candidates for legacy type-5 creation/deletion.
        short = reading and container.block_type == 4
        trailer_size = 4 if short else 8
        if (
            len(items) == 1
            and isinstance(items[0], (bytes, bytearray))
            and len(items[0]) == 4 + trailer_size
        ):
            count = struct.unpack_from("<I", items[0], 0)[0]
            if count != 0:
                raise ValueError("Invalid empty 0x2030 marker counter.")
            return 0, []

        has_marker = any(
            isinstance(item, PTBlock) and item.content_type == 0x2077
            for item in items
        )
        if not has_marker:
            return None

        if (
            len(items) < 3
            or not isinstance(items[0], (bytes, bytearray))
            or len(items[0]) != 4
            or not isinstance(items[-1], (bytes, bytearray))
            or len(items[-1]) != trailer_size
            or (short and any(not isinstance(m, PTBlock) or m.block_type != 14
                              for m in items[1:-1]))
            or any(
                not isinstance(item, PTBlock) or item.content_type != 0x2077
                for item in items[1:-1]
            )
        ):
            raise ValueError("Invalid 0x2030 marker container layout.")

        marker_blocks = items[1:-1]
        count = struct.unpack_from("<I", items[0], 0)[0]
        if count != len(marker_blocks):
            raise ValueError(
                f"Invalid 0x2030 marker count: declared {count}, "
                f"found {len(marker_blocks)}."
            )
        return count, marker_blocks

    def _musical_map_blocks(self, container_id, map_id, container_type, map_type, *, editing):
        """Find the direct and nested maps; never choose between conflicting copies."""
        containers = self._root_blocks(container_id)
        roots = self._root_blocks(map_id)
        if not containers and not roots:
            return ()
        label = f"0x{map_id:04x}"
        if len(containers) > 1 or len(roots) > 1:
            raise ValueError(f"Duplicate {label} musical map or container.")
        nested = [item for parent in containers for item in parent.items
                  if isinstance(item, PTBlock) and item.content_type == map_id]
        if len(nested) != len(containers):
            raise ValueError(f"Expected one direct {label} map in its container.")
        blocks = tuple(nested + roots)
        for block in blocks:
            if len(block.items) != 1 or not isinstance(block.items[0], (bytes, bytearray)):
                raise ValueError(f"Expected a flat {label} musical map.")
        if len(blocks) == 2 and blocks[0].items[0] != blocks[1].items[0]:
            raise ValueError(f"Conflicting nested and root {label} musical maps.")
        if editing and (len(blocks) != 2 or containers[0].block_type != container_type
                        or any(b.block_type != map_type or not isinstance(b.items, list)
                               for b in blocks)):
            raise ValueError(f"Editing requires a verified nested and root {label} pair.")
        return blocks

    def _validated_tempo_payload(self, *, editing=False):
        """Resolve and validate the complete native Const/TMS record stream."""
        blocks = self._musical_map_blocks(0x2718, 0x2028, 2, 3, editing=editing)
        if not blocks:
            return (), None, []
        raw = bytes(blocks[0].items[0])
        if len(raw) < 93:
            raise ValueError("Truncated 0x2028 tempo map.")
        size, count = struct.unpack_from("<II", raw, 7)
        if (raw[:7] != b"Tempo\x02\x00" or raw[15:19] != bytes(4)
                or count == 0 or size != 61 * count + 4
                or len(raw) != 32 + 61 * count or raw[-13:-8] != bytes(5)
                or struct.unpack_from("<d", raw, len(raw) - 8)[0] != self.sample_rate):
            raise ValueError("Unsupported 0x2028 header, counters or trailer.")
        changes = []
        for i in range(count):
            record = raw[19 + 61 * i:80 + 61 * i]
            ticks = int.from_bytes(record[30:35], "little") - _MUSICAL_ZERO_TICKS
            bpm = struct.unpack_from("<d", record, 40)[0]
            beat_ticks = struct.unpack_from("<I", record, 48)[0]
            expected = bytearray(_TEMPO_RECORD_TEMPLATE)
            expected[21] = expected[39] = 1 if i == 0 else 0
            expected[30:35] = record[30:35]
            expected[40:48] = record[40:48]
            if beat_ticks in (240_000, 360_000):
                expected[48:52] = record[48:52]
            if bytes(expected) != record:
                raise ValueError("Unsupported native tempo record framing or flags.")
            if not math.isfinite(bpm) or bpm <= 0:
                raise ValueError("Tempo BPM must be finite and positive.")
            if (ticks < 0 or (i == 0 and ticks != 0)
                    or (changes and ticks <= changes[-1]["position_ticks"])):
                raise ValueError("Tempo positions must start at 0 and strictly increase.")
            change = {"position_ticks": ticks, "beats": ticks / _TICKS_PER_QUARTER,
                      "bpm": bpm}
            if beat_ticks != _TICKS_PER_QUARTER:
                change["beat_length_ticks"] = beat_ticks
            changes.append(change)
        return blocks, raw, changes

    def get_tempo_map(self):
        """Read tempo changes: position_ticks, quarter-note beats and BPM.

        BPM counts the stored beat unit. A non-quarter unit is returned as
        beat_length_ticks; positions in beats always count quarter notes.
        Positions are relative to the musical epoch (beat 0), not an assumed
        session-start timecode. Read the stored map regardless of Manual Tempo
        mode; this method does not infer which transport mode is active.
        """
        return self._validated_tempo_payload()[2]

    def set_tempo_map(self, changes):
        """Replace a verified native map with {position_ticks, bpm} mappings.

        The optional derived 'beats' key from get_tempo_map() is ignored.
        On maps containing non-quarter pulses, pass back every position and
        beat_length_ticks exactly as read. Only the BPMs can then change.
        Update both the nested map and its identical root-level mirror.
        Preserve transport mode, manual tempo and all other session data.
        Does not create a missing map, infer ramps, or move audio placements.
        48 kHz output was opened and saved in Pro Tools. The 44.1 kHz
        profile is checked against native change records at byte level.
        """
        blocks, raw, original = self._validated_tempo_payload(editing=True)
        if not blocks:
            raise ValueError("The session has no tempo map to replace.")
        if self.is_bigendian or self.sample_rate not in _MUSICAL_WRITE_RATES:
            raise NotImplementedError("Tempo editing requires a 44.1 or 48 kHz little-endian profile.")
        # Native saves maintain a second map at the root. Updating only the
        # nested copy passes API readback but Pro Tools discards that change.
        block, mirror = blocks
        fixed_units = any("beat_length_ticks" in row for row in original)
        records = []
        previous = -1
        for item in changes:
            if (not isinstance(item, Mapping)
                    or not {"position_ticks", "bpm"} <= set(item)
                    or set(item) - {"position_ticks", "bpm", "beats", "beat_length_ticks"}):
                raise ValueError("Tempo changes require position_ticks and bpm.")
            ticks = item["position_ticks"]
            if isinstance(ticks, bool) or not isinstance(ticks, int):
                raise TypeError("Tempo positions must be integer musical ticks.")
            if not 0 <= ticks <= 0xffffffffff - _MUSICAL_ZERO_TICKS:
                raise ValueError("Tempo position exceeds the native UInt40 clock.")
            if ticks <= previous or (not records and ticks != 0):
                raise ValueError("Tempo positions must start at 0 and strictly increase.")
            if isinstance(item["bpm"], bool):
                raise TypeError("Tempo BPM must be a finite number.")
            bpm = float(item["bpm"])
            if not math.isfinite(bpm) or bpm <= 0:
                raise ValueError("Tempo BPM must be finite and positive.")
            unit = item.get("beat_length_ticks", _TICKS_PER_QUARTER)
            if isinstance(unit, bool) or not isinstance(unit, int):
                raise TypeError("beat_length_ticks must be an integer.")
            if fixed_units:
                # Keep the actual record, including its unit and clock. A
                # missing non-quarter unit must not silently change the beat.
                i = len(records)
                if (i >= len(original) or ticks != original[i]["position_ticks"]
                        or unit != original[i].get("beat_length_ticks", _TICKS_PER_QUARTER)):
                    raise ValueError("Non-quarter tempo framing requires unchanged positions and units.")
                record = bytearray(raw[19 + 61*i:80 + 61*i])
            else:
                if unit != _TICKS_PER_QUARTER:
                    raise ValueError("Cannot change the tempo beat unit.")
                record = bytearray(_TEMPO_RECORD_TEMPLATE)
                record[21] = record[39] = 0 if records else 1
                record[30:35] = (_MUSICAL_ZERO_TICKS + ticks).to_bytes(5, "little")
            struct.pack_into("<d", record, 40, bpm)
            records.append(record)
            previous = ticks
            if 32 + 61 * len(records) > 0xffffffff - 2:
                raise OverflowError("Tempo map exceeds the PTX block size.")
        if not records:
            raise ValueError("Tempo map cannot be empty.")
        if fixed_units and len(records) != len(original):
            raise ValueError("Non-quarter tempo framing requires the original event count.")
        header = bytearray(raw[:19])
        struct.pack_into("<II", header, 7, 61 * len(records) + 4, len(records))
        updated = header + b"".join(records) + raw[-13:]
        if bytes(updated) != raw:
            mirrored = bytearray(updated)
            block.items[0] = updated
            mirror.items[0] = mirrored
        return len(records)

    @staticmethod
    def _musical_number(value, label):
        if isinstance(value, bool) or not isinstance(value, (int, float, Fraction)):
            raise TypeError(label + " must be a finite number.")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(label + " must be finite.")
        value = Fraction(value)
        if value < 0:
            raise ValueError(label + " must be non-negative.")
        return value

    def _quarter_beats(self, value, label):
        """Undo only the exact float rendering of a native integer tick.

        A tick expressed as beats by get_tempo_map() is often not exactly
        representable as a binary float. At a half-sample boundary that small
        error can move the event one sample earlier. Sub-tick inputs and
        explicit Fractions retain their full precision.
        """
        beats = self._musical_number(value, label)
        if isinstance(value, float):
            ticks = beats * _TICKS_PER_QUARTER
            if ticks <= 0xffffffffff - _MUSICAL_ZERO_TICKS:
                nearest = TimecodeEngine._round_ratio(ticks.numerator, ticks.denominator)
                if nearest / _TICKS_PER_QUARTER == value:
                    return Fraction(nearest, _TICKS_PER_QUARTER)
        return beats

    def _tempo_segments(self):
        """Validate the full map, but accumulate only the requested prefix.

        A long ramp can have thousands of distinct Float64 denominators.
        Keeping every exact partial sum consumes quadratic space.
        """
        changes = self.get_tempo_map()
        if not changes:
            raise ValueError("The session has no tempo map.")
        minute = 60 * self.sample_rate
        for i, row in enumerate(changes):
            end = changes[i + 1]["position_ticks"] if i + 1 < len(changes) else None
            bpm_n, bpm_d = row["bpm"].as_integer_ratio()
            unit = row.get("beat_length_ticks", _TICKS_PER_QUARTER)
            yield row["position_ticks"], end, Fraction(minute * bpm_d, unit * bpm_n)

    def beats_to_samples(self, beats):
        """Quarter-note beats from musical origin -> integer relative samples.

        Integrate stored tempo steps exactly, then round once (half up).
        This is not an absolute timeline offset or a bar-number conversion.
        """
        ticks = self._quarter_beats(beats, "beats") * _TICKS_PER_QUARTER
        return self._samples_at_ticks((ticks,))[ticks]

    def _samples_at_ticks(self, positions):
        """Convert all requested positions with one pass over the tempo map."""
        positions = sorted(set(positions))
        if not positions:
            return {}
        segments = self._tempo_segments()
        start, end, rate = next(segments)
        prefix = Fraction(0)
        result = {}
        for ticks in positions:
            if ticks < 0:
                raise ValueError("Musical anchor precedes the tick origin.")
            while end is not None and ticks > end:
                prefix += (end - start) * rate
                start, end, rate = next(segments)
            samples = prefix + (ticks - start) * rate
            if samples > 0xffffffffffffffff:
                raise OverflowError("Musical sample position exceeds UInt64.")
            result[ticks] = TimecodeEngine._round_ratio(samples.numerator, samples.denominator)
        return result

    def _samples_to_quarter_beats(self, samples):
        remaining = self._musical_number(samples, "samples")
        if remaining > 0xffffffffffffffff:
            raise OverflowError("Musical sample position exceeds UInt64.")
        for start, end, rate in self._tempo_segments():
            if end is not None:
                span = (end - start) * rate
                if remaining > span:
                    remaining -= span
                    continue
            return (start + remaining / rate) / _TICKS_PER_QUARTER

    def samples_to_beats(self, samples):
        """Relative samples from musical origin -> fractional quarter-note beats."""
        return float(self._samples_to_quarter_beats(samples))

    def _validated_meter_payload(self, *, editing=False):
        blocks = self._musical_map_blocks(0x2719, 0x2029, 1, 1, editing=editing)
        if not blocks:
            return (), None, []
        raw = bytes(blocks[0].items[0])
        if len(raw) < 23:
            raise ValueError("Truncated meter map.")
        size, count = struct.unpack_from("<II", raw, 7)
        tail = _MUSICAL_ZERO_TICKS.to_bytes(5, "little") + bytes(3)
        if (raw[:7] != b"Meter\x02\x00" or size != 12 + 52 * count
                or len(raw) != 23 + 52 * count or raw[-8:] != tail):
            raise ValueError("Unsupported meter header, counters or origin.")
        if not count:
            return blocks, raw, [{"position_ticks": 0, "bar": 1,
                                  "numerator": 4, "denominator": 4}]
        rows = []
        for i in range(count):
            start = 15 + 36 * i
            record = raw[start:start + 36]
            # Long native maps can carry into the sixth byte. The shift at
            # +8 and the independently numbered mirrors are unchanged.
            ticks = int.from_bytes(record[:8], "little") - _MUSICAL_ZERO_TICKS
            bar, numerator, denominator = struct.unpack_from("<III", record, 8)
            mirror = raw[15 + 36 * count + 16 * i:31 + 36 * count + 16 * i]
            if (record[20:] != _METER_RECORD_TAIL
                    or mirror != struct.pack("<IIQ", bar, 1, 0)
                    or numerator == 0 or denominator not in (2, 4, 8, 16) or bar < 1
                    or ticks + _MUSICAL_ZERO_TICKS >= _TICK_ANCHOR_FLAG):
                raise ValueError("Unsupported meter record or bar mirror.")
            if editing and (denominator != 4 or ticks + _MUSICAL_ZERO_TICKS > 0xffffffffff):
                raise NotImplementedError("Meter editing requires whole bars in the UInt40 x/4 profile.")
            if not rows:
                valid = ticks == 0 and bar == 1
            else:
                last = rows[-1]
                span = last["numerator"] * (4 * _TICKS_PER_QUARTER // last["denominator"])
                expected = last["position_ticks"] + (bar - last["bar"]) * span
                # A partial bar may end at the next explicit signature, but
                # a missing entire bar or a gap is not a shortening.
                valid = bar > last["bar"] and expected - span < ticks <= expected
                if valid and editing and ticks != expected:
                    raise NotImplementedError("Meter maps with shortened bars are read-only.")
            if not valid:
                raise ValueError("Meter bar numbers and musical timestamps disagree.")
            rows.append({"position_ticks": ticks, "bar": bar,
                         "numerator": numerator, "denominator": denominator})
        return blocks, raw, rows

    def get_meter_map(self):
        """Read meter changes including implicit 4/4 and short final bars."""
        return self._validated_meter_payload()[2]

    def set_meter_map(self, changes):
        """Replace a verified whole-bar x/4 map; other denominators not verified.

        Rows require bar/numerator/denominator; derived position_ticks may be
        supplied only if it matches the computed musical position. Preserve
        metronome-mode fields from the established native x/4 profile.
        Both native copies must be present and agree before editing.
        """
        blocks, raw, _ = self._validated_meter_payload(editing=True)
        if not blocks:
            raise ValueError("The session has no meter map to replace.")
        if self.is_bigendian or self.sample_rate not in _MUSICAL_WRITE_RATES:
            raise NotImplementedError("Meter editing requires a 44.1 or 48 kHz little-endian profile.")
        records, mirrors, previous = [], [], None
        ticks = 0
        for row in changes:
            if (not isinstance(row, Mapping)
                    or not {"bar", "numerator", "denominator"} <= set(row)
                    or set(row) - {"bar", "numerator", "denominator", "position_ticks"}):
                raise ValueError("Meter changes require bar/numerator/denominator.")
            bar, numerator, denominator = (row[k] for k in ("bar", "numerator", "denominator"))
            if any(isinstance(v, bool) or not isinstance(v, int)
                   for v in (bar, numerator, denominator)):
                raise TypeError("Meter bar, numerator and denominator must be integers.")
            if not 1 <= bar <= 0xffffffff or not 1 <= numerator <= 0xffffffff:
                raise ValueError("Meter bar and numerator must be positive UInt32.")
            if denominator != 4:
                raise NotImplementedError("Only whole-bar x/4 meter editing is verified.")
            if previous is None:
                if bar != 1:
                    raise ValueError("Meter map must begin at bar 1.")
            else:
                if bar <= previous[0]:
                    raise ValueError("Meter bars must strictly increase.")
                ticks += (bar - previous[0]) * previous[1] * _TICKS_PER_QUARTER
            if ticks > 0xffffffffff - _MUSICAL_ZERO_TICKS:
                raise OverflowError("Meter position exceeds the UInt40 musical clock.")
            if "position_ticks" in row and (isinstance(row["position_ticks"], bool)
                    or not isinstance(row["position_ticks"], int) or row["position_ticks"] != ticks):
                raise ValueError("Meter position_ticks disagrees with its bar number.")
            records.append((_MUSICAL_ZERO_TICKS + ticks).to_bytes(5, "little") + bytes(3)
                           + struct.pack("<III", bar, numerator, denominator) + _METER_RECORD_TAIL)
            mirrors.append(struct.pack("<IIQ", bar, 1, 0))
            previous = (bar, numerator)
            if 23 + 52 * len(records) > 0xffffffff - 2:
                raise OverflowError("Meter map exceeds PTX block size.")
        if not records:
            raise ValueError("Meter map cannot be empty.")
        # An empty native map is implicit 4/4. Round-tripping the public
        # representation must not materialize a new meter event in that case.
        if len(raw) == 23 and len(records) == 1 and previous == (1, 4):
            return 1
        updated = (raw[:7] + struct.pack("<II", 12 + 52 * len(records), len(records))
                   + b"".join(records) + b"".join(mirrors) + raw[-8:])
        if updated != raw:
            blocks[0].items[0], blocks[1].items[0] = bytearray(updated), bytearray(updated)
        return len(records)

    def bar_beat_to_samples(self, bar, beat=1):
        """One-based bar/beat (fractional beat allowed) -> relative samples."""
        if isinstance(bar, bool) or not isinstance(bar, int) or bar < 1:
            raise ValueError("bar must be a positive integer.")
        beat = self._quarter_beats(beat, "beat")
        meter = self.get_meter_map()
        if not meter:
            raise ValueError("The session has no verified meter map.")
        row = meter[0]
        following = None
        for candidate in meter:
            if candidate["bar"] > bar:
                following = candidate
                break
            row = candidate
        if not 1 <= beat < row["numerator"] + 1:
            raise ValueError("beat is outside the current meter.")
        quarters = Fraction(row["position_ticks"], _TICKS_PER_QUARTER)
        quarters += ((bar - row["bar"]) * row["numerator"] + beat - 1) * Fraction(
            4, row["denominator"])
        if following and quarters * _TICKS_PER_QUARTER >= following["position_ticks"]:
            raise ValueError("beat is outside the shortened bar.")
        return self.beats_to_samples(quarters)

    def samples_to_bar_beat(self, samples):
        """Relative samples -> one-based bar and fractional beat, not a UI string.

        Whole-beat boundaries use the same integer-sample rounding as the
        forward conversion; other positions retain a fractional beat, without
        imposing Pro Tools' coarser displayed tick resolution.
        """
        quarters = self._samples_to_quarter_beats(samples)
        numeric_samples = self._musical_number(samples, "samples")
        meter = self.get_meter_map()
        if not meter:
            raise ValueError("The session has no verified meter map.")
        row = meter[0]
        for candidate in meter:
            boundary = Fraction(candidate["position_ticks"], _TICKS_PER_QUARTER)
            if boundary > quarters:
                if numeric_samples.denominator == 1 and self.beats_to_samples(boundary) == numeric_samples:
                    row, quarters = candidate, boundary
                break
            row = candidate
        start = Fraction(row["position_ticks"], _TICKS_PER_QUARTER)
        unit = Fraction(4, row["denominator"])
        delta = (quarters - start) / unit
        if numeric_samples.denominator == 1:
            nearest = TimecodeEngine._round_ratio(delta.numerator, delta.denominator)
            try:
                nearest_samples = self.beats_to_samples(start + nearest * unit)
            except OverflowError:
                nearest_samples = None
            if nearest_samples == numeric_samples:
                delta = Fraction(nearest)
        bars, remainder = divmod(delta, row["numerator"])
        return {"bar": row["bar"] + int(bars), "beat": float(remainder + 1)}

    def _decode_audio_clip_payload(self, payload, *, block_type=None):
        """Decode the name, length and source offset of one 0x2628 payload."""
        if not isinstance(payload, (bytes, bytearray)) or len(payload) < 6:
            raise ValueError("Invalid 0x2628 clip payload.")
        name_length = struct.unpack_from("<I", payload, 0)[0]
        attribute_offset = 4 + name_length
        if attribute_offset + 2 > len(payload):
            raise ValueError("Invalid 0x2628 clip name length.")
        try:
            name = payload[4:attribute_offset].decode("utf-8").strip("\x00")
        except UnicodeDecodeError as exc:
            raise ValueError("Invalid UTF-8 clip name.") from exc

        flags = struct.unpack_from("<H", payload, attribute_offset)[0]
        if attribute_offset + 5 > len(payload):
            raise ValueError("Truncated 0x2628 clip layout header.")
        width_selector = payload[attribute_offset + 2]
        width_by_selector = {
            0x10: 1,
            0x20: 2,
            0x30: 3,
            0x40: 4,
        }
        # Native Sync Point profile: UInt24 source, UInt16 sync displacement,
        # UInt16 length. The timeline timestamp is the sync anchor, not start.
        # The other verified sync family uses type 5, no source field,
        # a UInt16/UInt24 displacement, a UInt24 length and a fixed suffix.
        # Do not mask selector bits on arbitrary clips or in the writers.
        sync_width = 0
        if width_selector == 0x22:
            if (flags != 0x3000
                    or bytes(payload[attribute_offset + 3:attribute_offset + 5])
                    != b"\x44\x08"):
                raise ValueError("Unsupported 0x2628 Sync Point layout.")
            width_by_selector[0x22] = 2
            sync_width = 2
        elif block_type == 5 and width_selector in (0x32, 0x33):
            if flags or payload[attribute_offset + 3:attribute_offset + 5] != b"\0\0":
                raise ValueError("Unsupported 0x2628 Sync Point layout.")
            sync_width = width_selector & 15
            width_by_selector[width_selector] = 3
        if width_selector not in width_by_selector:
            raise ValueError(
                f"Unsupported 0x2628 width selector: 0x{width_selector:02x}."
            )
        if flags not in _AUDIO_SOURCE_FLAGS:
            raise ValueError(f"Unsupported 0x2628 clip flags: 0x{flags:04x}.")

        source_width = flags >> 12
        length_width = width_by_selector[width_selector]
        fields_offset = attribute_offset + 5
        fields_end = fields_offset + source_width + sync_width + length_width
        if fields_end > len(payload):
            raise ValueError("Truncated source-offset/length clip payload.")
        if sync_width and width_selector != 0x22:
            if not self._has_compact_region_suffix(payload, fields_end):
                raise ValueError("Unsupported 0x2628 Sync Point suffix.")
        source_offset = int.from_bytes(
            payload[fields_offset:fields_offset + source_width], "little"
        ) if source_width else 0
        sync_offset = int.from_bytes(
            payload[fields_offset + source_width:fields_offset + source_width + sync_width],
            "little",
        ) if sync_width else 0
        length_offset = fields_offset + source_width + sync_width
        length = int.from_bytes(
            payload[length_offset:length_offset + length_width], "little"
        )

        info = {
            "name": name,
            "flags": flags,
            "length": length,
            "src_offset": source_offset,
        }
        if sync_width:
            info["sync_offset"] = sync_offset
        return info

    @staticmethod
    def _has_compact_region_suffix(payload, offset):
        """Type 5 compact region attributes end in a 39-byte record and opaque ID."""
        return (len(payload) == offset + 55
                and payload[offset:offset + 39] == (
                    bytes.fromhex("feff00000000ffff04000400") + bytes(21)
                    + b"\xff" * 4 + b"\0\0"))

    def _timeline_anchor_samples(self, payloads):
        """Map only tick-encoded anchors; sample anchors require no tempo map."""
        ticks = set()
        for payload in payloads:
            raw = struct.unpack_from("<Q", payload, 7)[0]
            if raw >> 62 == 1:
                ticks.add(raw - _TICK_ANCHOR_FLAG - _MUSICAL_ZERO_TICKS)
        return self._samples_at_ticks(ticks)

    @staticmethod
    def _event_anchor(payload, anchors=None):
        raw = struct.unpack_from("<Q", payload, 7)[0]
        if raw >> 62 != 1:
            return raw
        if anchors is None:
            raise NotImplementedError("Editing tick-based timeline positions is not verified.")
        return anchors[raw - _TICK_ANCHOR_FLAG - _MUSICAL_ZERO_TICKS]

    @classmethod
    def _audio_placement_start(cls, payload, clip_info, anchors=None):
        """Resolve the audible start without changing the raw sync anchor."""
        anchor = cls._event_anchor(payload, anchors)
        start = anchor - clip_info.get("sync_offset", 0)
        if start < 0:
            raise ValueError("Audio Sync Point placement starts before sample zero.")
        return start

    def _decode_clip_group_payload(self, payload, *, block_type=None):
        """Decode a full group or a verified sample-based split (read only)."""
        if not isinstance(payload, (bytes, bytearray)) or len(payload) < 6:
            raise ValueError("Invalid Clip Group 0x2628 payload.")
        name_length = struct.unpack_from("<I", payload, 0)[0]
        attribute_offset = 4 + name_length
        # A Clip Group uses the same selector vocabulary as an audio clip for
        # its complete-span field: UInt8/UInt16/UInt24/UInt32.  The first
        # production corpus happened to use UInt24, but native one-second
        # groups use the compact UInt16 variant.
        if attribute_offset + 3 > len(payload):
            raise ValueError("Truncated Clip Group 0x2628 payload.")
        try:
            name = payload[4:attribute_offset].decode("utf-8").strip("\x00")
        except UnicodeDecodeError as exc:
            raise ValueError("Invalid UTF-8 Clip Group name.") from exc

        flags = struct.unpack_from("<H", payload, attribute_offset)[0]
        source_offset = 0
        if flags == 0x5001:
            raw = payload[attribute_offset:]
            if (block_type != 4 or len(raw) != 45 or raw[2:5] != b"\x30\x44\x08"
                    or raw[13:17] != raw[17:21]
                    or raw[21:41] != b"\xff" * 8 + bytes.fromhex("feff00000000ffff04000400")
                    or not int.from_bytes(raw[41:45], "little")):
                raise ValueError("Unsupported split Clip Group layout.")
            source_offset = int.from_bytes(raw[5:10], "little") - _MUSICAL_ZERO_TICKS
            if source_offset < 0:
                raise ValueError("Invalid split Clip Group source offset.")
        elif flags != 0x5000:
            raise ValueError(f"Unsupported Clip Group flags: 0x{flags:04x}.")

        width_by_selector = {0x10: 1, 0x20: 2, 0x30: 3, 0x40: 4}
        width_selector = payload[attribute_offset + 2]
        length_width = width_by_selector.get(width_selector)
        if length_width is None:
            raise ValueError(
                f"Unsupported Clip Group 0x2628 width selector: "
                f"0x{width_selector:02x}."
            )

        # The verified simple-group layout stores its complete span at +10,
        # with the width selected above. The following absolute timestamps
        # begin immediately after that variable-width field.
        length_offset = attribute_offset + 10
        if length_offset + length_width > len(payload):
            raise ValueError("Truncated Clip Group length payload.")
        length = int.from_bytes(
            payload[length_offset:length_offset + length_width], "little"
        )
        return {"name": name, "flags": flags, "length": length, "src_offset": source_offset}

    @staticmethod
    def _reject_split_group_edit(payload, name_length):
        if payload[4 + name_length:6 + name_length] == b"\x01\x50":
            raise NotImplementedError("Split Clip Groups are supported for reading only.")

    @staticmethod
    def _media_graph(block):
        """Decode a counted filesystem graph. Node numbers need not be in path order."""
        if (block.block_type != 1 or len(block.items) != 1
                or not isinstance(block.items[0], (bytes, bytearray)) or len(block.items[0]) < 4):
            raise ValueError("Invalid 0x103a media path graph.")
        data = block.items[0]
        count, = struct.unpack_from("<I", data)
        nodes = []
        pos = 4
        for _ in range(count):
            if pos + 13 > len(data):
                raise ValueError("Truncated 0x103a media path node.")
            kind, parent, size = struct.unpack_from("<BII", data, pos)
            end = pos + 9 + size
            if (kind not in (0, 1, 2) or not size or end + 4 > len(data)
                    or (parent == 0xffffffff) != (kind == 0)):
                raise ValueError("Unsupported 0x103a media path node.")
            name = data[pos+9:end].decode("utf-8")
            if "\0" in name:
                raise ValueError("Invalid media path component.")
            nodes.append((kind, parent, name))
            pos = end + 4  # opaque volume identity, folder properties or media type
        if pos != len(data):
            raise ValueError("Inconsistent 0x103a media path count.")
        # Validate even disconnected branches. Never open the paths or follow
        # an alias on the workstation running this script.
        complete = set()
        for idx in range(count):
            branch = set()
            while idx not in complete:
                if idx in branch:
                    raise ValueError("Cycle in 0x103a media path graph.")
                branch.add(idx)
                kind, parent, _ = nodes[idx]
                if kind == 0:
                    break
                if parent >= count or nodes[parent][0] == 2:
                    raise ValueError("Invalid 0x103a media path parent.")
                idx = parent
            complete.update(branch)
        return nodes

    def _catalog_media_paths(self, kind):
        """Return one (filename, volume-to-leaf components) per media entry."""
        roots = self._root_blocks(kind)
        if not roots:
            return []
        if len(roots) != 1:
            raise ValueError("Ambiguous media path catalog.")
        catalog = roots[0]
        if (not catalog.items or not isinstance(catalog.items[0], (bytes, bytearray))
                or len(catalog.items[0]) != 4):
            raise ValueError("Invalid media path catalog count.")
        count, = struct.unpack("<I", catalog.items[0])
        entries = [item for item in catalog.items
                   if isinstance(item, PTBlock) and item.content_type == kind - 1]
        if len(entries) != count:
            raise ValueError("Inconsistent media path catalog count.")
        if not entries:
            return []
        # Some native catalogs have a second graph *after* the entries.
        # Only the unique preceding graph owns these media indices.
        prefix = catalog.items[:catalog.items.index(entries[0])]
        graphs = [item for item in prefix
                  if isinstance(item, PTBlock) and item.content_type == 0x103a]
        if len(graphs) != 1:
            raise ValueError("Missing or ambiguous primary media path graph.")
        nodes = self._media_graph(graphs[0])
        if sum(tag == 2 for tag, _, _ in nodes) != count:
            raise ValueError("Inconsistent 0x103a media file count.")
        result = []
        seen = set()
        for entry in entries:
            if (not entry.items or not isinstance(entry.items[0], (bytes, bytearray))
                    or len(entry.items[0]) != 4):
                raise ValueError("Invalid media path index.")
            idx, = struct.unpack("<I", entry.items[0])
            if idx in seen or idx >= len(nodes) or nodes[idx][0] != 2:
                raise ValueError("Ambiguous or unknown media path index.")
            seen.add(idx)
            parts = []
            while idx != 0xffffffff:
                _, idx, name = nodes[idx]
                parts.append(name)
            result.append((parts[0], list(reversed(parts))))
        return result

    def get_referenced_volumes(self):
        """List stored disk references without requiring mounted media.

        Return sorted names, preferring a corroborated /Volumes/name alias.
        This is an inventory of references, not a report of missing disks.
        """
        volumes = set()
        for kind in (0x1004, 0x1006):
            for catalog in self._root_blocks(kind):
                for graph in catalog.items:
                    if isinstance(graph, PTBlock) and graph.content_type == 0x103a:
                        volumes.update(name for tag, _, name in self._media_graph(graph)
                                       if tag == 0)
        aliases = set()
        for root in self._root_blocks(0x0f3d):
            if (root.block_type != 1 or not root.items
                    or not isinstance(root.items[0], (bytes, bytearray))
                    or len(root.items[0]) != 4
                    or struct.unpack("<I", root.items[0])[0] != len(root.items) - 1):
                raise ValueError("Invalid volume reference count.")
            for entry in root.items[1:]:
                if (not isinstance(entry, PTBlock) or entry.content_type != 0x0f3c
                        or entry.block_type != 1 or len(entry.items) != 1
                        or not isinstance(entry.items[0], (bytes, bytearray))
                        or len(entry.items[0]) < 12):
                    raise ValueError("Invalid volume reference.")
                raw = entry.items[0]
                size, = struct.unpack_from("<I", raw)
                pos = 12 + size
                if (not size or pos > len(raw)
                        or struct.unpack_from("<I", raw, pos-4)[0] != len(raw) - pos):
                    raise ValueError("Invalid volume reference length.")
                name = raw[4:4+size].decode("utf-8")
                path = raw[pos:].decode("utf-8")
                if "\0" in name or "\0" in path:
                    raise ValueError("Invalid volume name or path.")
                if path.startswith("/Volumes/"):
                    if path.rstrip("/") != "/Volumes/" + name:
                        raise ValueError("Volume name and mount path disagree.")
                    aliases.add(name)
                volumes.add(name)
        return sorted((volumes - aliases) | {"/Volumes/" + name for name in aliases})

    def _physical_audio_filenames(self):
        """Return deterministic disk and 0x1004 filename candidates."""
        import os
        import re

        disk_files = []
        file_path = getattr(self, "file_path", "")
        if file_path:
            audio_dir = os.path.join(os.path.dirname(file_path), "Audio Files")
            try:
                disk_files = sorted(
                    (
                        name for name in os.listdir(audio_dir)
                        if name.lower().endswith((".wav", ".aif", ".aiff"))
                    ),
                    key=str.casefold,
                )
            except OSError:
                disk_files = []

        metadata_files = []
        metadata_keys = set()
        for root in self._root_blocks(0x1004):
            for entry in root.items:
                if (
                    not isinstance(entry, PTBlock)
                    or entry.content_type != 0x103a
                    or not entry.items
                    or not isinstance(entry.items[0], (bytes, bytearray))
                ):
                    continue
                decoded = entry.items[0].decode("mac_roman")
                for match in re.finditer(
                    r"([^\x00\\/:]*?\.(?:wav|aif|aiff))", decoded, re.IGNORECASE
                ):
                    filename = "".join(
                        character for character in match.group(1) if ord(character) >= 32
                    ).strip()
                    key = filename.casefold()
                    if filename and key not in metadata_keys:
                        metadata_keys.add(key)
                        metadata_files.append(filename)

        return disk_files, metadata_files

    @staticmethod
    def _decode_1004_filename_payload(payload):
        """Decode the verified ordered WAV records from one 0x103a payload."""
        if not isinstance(payload, (bytes, bytearray)) or len(payload) < 17:
            raise ValueError("Invalid 0x103a physical-filename payload.")
        if payload[4] != 0x01:
            raise ValueError("Unsupported 0x103a physical-filename header.")
        folder_length = struct.unpack_from("<I", payload, 9)[0]
        folder_start = 13
        folder_end = folder_start + folder_length
        records_start = folder_end + 4
        if records_start > len(payload):
            raise ValueError("Truncated 0x103a Audio Files header.")
        try:
            folder_name = payload[folder_start:folder_end].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Invalid UTF-8 0x103a folder name.") from exc
        if folder_name != "Audio Files":
            raise ValueError("Unsupported 0x103a physical-filename folder.")

        names = []
        position = records_start
        record_prefix = b"\x02\x00\x00\x00\x00"
        record_suffix = None
        while position + 13 <= len(payload) and payload[position:position + 5] == record_prefix:
            name_length = struct.unpack_from("<I", payload, position + 5)[0]
            name_start = position + 9
            name_end = name_start + name_length
            suffix_end = name_end + 4
            suffix = bytes(payload[name_end:suffix_end])
            if suffix_end > len(payload) or suffix not in (b"EVAW", b"\x00" * 4):
                raise ValueError("Invalid 0x103a WAV filename record.")
            if record_suffix is None:
                record_suffix = suffix
            elif suffix != record_suffix:
                raise ValueError("Mixed 0x103a WAV filename record suffixes.")
            try:
                name = payload[name_start:name_end].decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("Invalid UTF-8 physical WAV filename.") from exc
            if not name or "\x00" in name:
                raise ValueError("Invalid physical WAV filename.")
            names.append(name)
            position = suffix_end
        return names, position

    @staticmethod
    def _decode_1004_catalog_trailer(payload, position, physical_count):
        """Validate the structural 0x103a tail and return its counter offsets."""
        if not isinstance(payload, (bytes, bytearray)):
            raise ValueError("Invalid 0x103a catalog trailer payload.")
        if (
            isinstance(position, bool)
            or not isinstance(position, int)
            or position < 0
            or position + 5 > len(payload)
            or payload[position:position + 5] != b"\x00\xff\xff\xff\xff"
        ):
            raise ValueError("Unsupported 0x103a catalog trailer layout.")
        if (
            isinstance(physical_count, bool)
            or not isinstance(physical_count, int)
            or physical_count < 0
            or physical_count > 0xFFFFFFFF
        ):
            raise ValueError("Invalid 0x103a physical-media count.")

        counter_offsets = []
        cursor = position + 5
        expected_counter = physical_count + 1
        while True:
            if cursor + 4 > len(payload):
                raise ValueError("Truncated 0x103a catalog trailer node.")
            label_length = struct.unpack_from("<I", payload, cursor)[0]
            label_start = cursor + 4
            label_end = label_start + label_length
            if label_end + 4 > len(payload):
                raise ValueError("Truncated 0x103a catalog trailer label.")
            try:
                label = payload[label_start:label_end].decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("Invalid UTF-8 0x103a catalog trailer label.") from exc
            if not label or "\x00" in label:
                raise ValueError("Invalid 0x103a catalog trailer label.")

            if (
                label_end + 4 == len(payload)
                and payload[label_end:label_end + 4] == b"\x00\x00\x00\x00"
            ):
                if not counter_offsets:
                    raise ValueError(
                        "A 0x103a catalog trailer requires at least one parent node."
                    )
                return counter_offsets

            counter_offset = label_end + 5
            if (
                counter_offset + 4 > len(payload)
                or payload[label_end + 4] != 0x01
            ):
                raise ValueError("Unsupported 0x103a catalog trailer node.")
            counter = struct.unpack_from("<I", payload, counter_offset)[0]
            if expected_counter > 0xFFFFFFFF or counter != expected_counter:
                raise ValueError("Inconsistent 0x103a relink counters.")
            counter_offsets.append(counter_offset)
            expected_counter += 1
            cursor = counter_offset + 4

    def _validated_physical_audio_catalog(self):
        """Return the unique verified 0x1004 media catalog used for relinking."""
        roots = self._root_blocks(0x1004)
        if len(roots) != 1:
            raise ValueError("A unique root 0x1004 media catalog is required.")
        root = roots[0]
        if (
            not root.items
            or not isinstance(root.items[0], (bytes, bytearray))
            or len(root.items[0]) < 4
        ):
            raise ValueError("Invalid 0x1004 media-entry counter.")
        entries = [
            item for item in root.items
            if isinstance(item, PTBlock) and item.content_type == 0x1003
        ]
        declared = struct.unpack_from("<I", root.items[0], 0)[0]
        if declared != len(entries):
            raise ValueError(
                f"Inconsistent 0x1004 media count: declared={declared}, "
                f"actual={len(entries)}."
            )
        for index, entry in enumerate(entries):
            if (
                not entry.items
                or not isinstance(entry.items[0], (bytes, bytearray))
                or len(entry.items[0]) != 4
                or struct.unpack_from("<I", entry.items[0], 0)[0] != index + 1
            ):
                raise ValueError("Invalid 0x1003 media-entry ordinal.")

        candidates = []
        for item in root.items:
            if (
                isinstance(item, PTBlock)
                and item.content_type == 0x103a
                and item.items
                and isinstance(item.items[0], (bytes, bytearray))
            ):
                try:
                    names, insertion_offset = self._decode_1004_filename_payload(
                        item.items[0]
                    )
                except ValueError:
                    continue
                if len(names) == len(entries):
                    candidates.append((item, names, insertion_offset))
        if len(candidates) != 1:
            raise ValueError("A unique ordered 0x103a WAV filename catalog is required.")
        name_block, names, insertion_offset = candidates[0]
        ordered_names = names
        if len({name.casefold() for name in ordered_names}) != len(ordered_names):
            raise ValueError("Duplicate physical WAV filename in 0x103a catalog.")
        return root, entries, name_block, ordered_names, insertion_offset

    @staticmethod
    def _match_physical_filename(clip_name, disk_files, metadata_files):
        """Resolve a virtual clip name without inventing a filename."""
        import os
        import re

        base_name = re.sub(r"-\d+(?:\.[A-Za-z0-9]+)?$", "", clip_name)
        base_name = re.sub(r"\.A[1-9]$", "", base_name, flags=re.IGNORECASE)
        base_key = base_name.casefold()

        for candidates in (disk_files, metadata_files):
            exact = [
                filename for filename in candidates
                if os.path.splitext(filename)[0].casefold() == base_key
            ]
            if len(exact) == 1:
                return exact[0]

            compatible = [
                filename for filename in candidates
                if os.path.splitext(filename)[0].casefold().startswith(base_key)
                or base_key.startswith(os.path.splitext(filename)[0].casefold())
            ]
            if len(compatible) == 1:
                return compatible[0]

        return None

    def get_clips(self):
        """Returns a list of dictionaries describing available clips and clip groups.
        Example: [{'name': 'Audio.wav', 'type': 'parent', 'length': '00:01:00:00', 'src_offset': '00:00:00:00'}]
        """
        engine = TimecodeEngine(self.sample_rate, self.frame_rate_enum)
        clips = []

        clip_roots = self._root_blocks(0x262a)
        if len(clip_roots) > 1:
            raise ValueError("Ambiguous session: multiple root 0x262a clip lists.")
        if clip_roots:
            clip_root = clip_roots[0]
            if (
                not clip_root.items
                or not isinstance(clip_root.items[0], (bytes, bytearray))
                or len(clip_root.items[0]) < 4
            ):
                raise ValueError("Invalid 0x262a clip counter payload.")
            definitions = [
                item for item in clip_root.items
                if isinstance(item, PTBlock) and item.content_type == 0x2629
            ]
            declared = struct.unpack_from("<I", clip_root.items[0], 0)[0]
            if declared != len(definitions):
                raise ValueError(
                    f"Inconsistent 0x262a clip count: declared={declared}, "
                    f"actual={len(definitions)}."
                )
            for definition in definitions:
                info = self._decode_audio_definition(definition)
                clips.append({
                    "name": info["name"],
                    "type": "parent" if not info["flags"] & 0x0001 else "virtual",
                    "length": engine.samples_to_timecode(info["length"]),
                    "src_offset": engine.samples_to_timecode(info["src_offset"]),
                })

        group_roots = self._root_blocks(0x262c)
        if len(group_roots) > 1:
            raise ValueError("Ambiguous session: multiple root 0x262c group lists.")
        if group_roots:
            group_root = group_roots[0]
            if (
                not group_root.items
                or not isinstance(group_root.items[0], (bytes, bytearray))
                or len(group_root.items[0]) < 4
            ):
                raise ValueError("Invalid 0x262c group counter payload.")
            definitions = [
                item for item in group_root.items
                if isinstance(item, PTBlock) and item.content_type == 0x262b
            ]
            declared = struct.unpack_from("<I", group_root.items[0], 0)[0]
            if declared != len(definitions):
                raise ValueError(
                    f"Inconsistent 0x262c group count: declared={declared}, "
                    f"actual={len(definitions)}."
                )
            for definition in definitions:
                payload_blocks = [
                    item for item in definition.items
                    if isinstance(item, PTBlock) and item.content_type == 0x2628
                ]
                if (
                    len(payload_blocks) != 1
                    or not payload_blocks[0].items
                    or not isinstance(payload_blocks[0].items[0], (bytes, bytearray))
                ):
                    raise ValueError("Invalid 0x262b Clip Group definition.")
                info = self._decode_clip_group_payload(
                    payload_blocks[0].items[0], block_type=payload_blocks[0].block_type
                )
                clips.append({
                    "name": info["name"],
                    "type": "group",
                    "length": engine.samples_to_timecode(info["length"]),
                    "src_offset": engine.samples_to_timecode(info["src_offset"]),
                })
        return clips

    def get_timeline_clip_groups(self):
        """Return every visible main-timeline Clip Group macro placement.

        Clip Group IDs belong to the independent 0x262c namespace.  This
        reader intentionally does not mix them into ``get_timeline_clips()``,
        whose contract is limited to ordinary audio clips and fades.
        """
        group_roots = self._root_blocks(0x262c)
        if not group_roots:
            return []
        if len(group_roots) != 1:
            raise ValueError("Ambiguous session: multiple root 0x262c group lists.")
        group_root = group_roots[0]
        if (
            not group_root.items
            or not isinstance(group_root.items[0], (bytes, bytearray))
            or len(group_root.items[0]) < 4
        ):
            raise ValueError("Invalid 0x262c group counter payload.")
        definitions = [
            item for item in group_root.items
            if isinstance(item, PTBlock) and item.content_type == 0x262b
        ]
        declared = struct.unpack_from("<I", group_root.items[0], 0)[0]
        if declared != len(definitions):
            raise ValueError(
                f"Inconsistent 0x262c group count: declared={declared}, "
                f"actual={len(definitions)}."
            )

        groups_by_id = {}
        for group_id, definition in enumerate(definitions):
            payload_blocks = [
                item for item in definition.items
                if isinstance(item, PTBlock) and item.content_type == 0x2628
            ]
            if (
                len(payload_blocks) != 1
                or not payload_blocks[0].items
                or not isinstance(payload_blocks[0].items[0], (bytes, bytearray))
            ):
                raise ValueError("Invalid 0x262b Clip Group definition.")
            groups_by_id[group_id] = self._decode_clip_group_payload(
                payload_blocks[0].items[0], block_type=payload_blocks[0].block_type
            )

        engine = TimecodeEngine(self.sample_rate, self.frame_rate_enum)
        placements = []
        playlists = self._validated_main_playlists(allow_anonymous=True)
        names = {id(pl): name for pl, name, _ in playlists}
        macros = [(pl, payload)
                  for pl, event, _, payload in self._timeline_events_from_playlists(playlists)
                  if self._audio_timeline_event_kind(event, payload, reading=True) == "clip_group"]
        anchors = self._timeline_anchor_samples(payload for _, payload in macros)
        for playlist, payload in macros:
            group_id = struct.unpack_from("<I", payload, 2)[0]
            if group_id not in groups_by_id:
                raise ValueError("Timeline Clip Group macro references an unknown group ID.")
            group = groups_by_id[group_id]
            start_samples = self._event_anchor(payload, anchors)
            length_samples = group["length"]
            end_samples = start_samples + length_samples
            if end_samples > 0xFFFFFFFFFFFFFFFF:
                raise OverflowError("Clip Group placement end exceeds UInt64.")
            placements.append({
                "group_id": group_id,
                "group_name": group["name"],
                "track": names[id(playlist)],
                "start_samples": start_samples,
                "length_samples": length_samples,
                "end_samples": end_samples,
                "start_timecode": engine.samples_to_timecode(start_samples),
                "length_timecode": engine.samples_to_timecode(length_samples),
                "end_timecode": engine.samples_to_timecode(end_samples),
            })

        placements.sort(key=lambda item: (item["start_samples"], item["track"]))
        return placements

    def _decode_audio_definition(self, definition):
        blocks = [item for item in definition.items
                  if isinstance(item, PTBlock) and item.content_type == 0x2628]
        if (len(blocks) != 1 or not blocks[0].items
                or not isinstance(blocks[0].items[0], (bytes, bytearray))):
            raise ValueError("Invalid 0x2629 clip definition.")
        return self._decode_audio_clip_payload(
            blocks[0].items[0], block_type=blocks[0].block_type
        )

    def _audio_placements(self, events, clip_dict, *, anchors=None):
        """Resolve audible edges consistently for timeline reading and fades."""
        for playlist, event, block, payload in events:
            if self._audio_timeline_event_kind(event, payload, reading=anchors is not None) != "audio":
                continue
            clip_id = struct.unpack_from("<I", payload, 2)[0]
            if clip_id not in clip_dict:
                # Imported sessions may retain unused out-of-range events.
                # They have no audible placement; preserve the original bytes.
                continue
            info = clip_dict[clip_id]
            start = self._audio_placement_start(payload, info, anchors)
            yield {"playlist": playlist, "event": event, "block": block,
                   "clip_id": clip_id, "clip_info": info,
                   "start": start, "end": start + info["length"]}

    def _unique_fade_edge(self, playlist, events, clip_id, edge, anchor):
        """Require the same unique audio association as get_timeline_clips()."""
        definitions = [d for d in self._root_blocks(0x262a)[0].items
                       if isinstance(d, PTBlock) and d.content_type == 0x2629]
        local = [entry for entry in events if entry[0] is playlist]
        ids = {struct.unpack_from("<I", p, 2)[0] for _, ev, _, p in local
               if self._audio_timeline_event_kind(ev, p) == "audio"}
        clips = {i: self._decode_audio_definition(definitions[i])
                 for i in ids if i < len(definitions)}
        matches = [p for p in self._audio_placements(local, clips) if p[edge] == anchor]
        if len(matches) != 1 or matches[0]["clip_id"] != clip_id:
            raise ValueError(f"Fade anchor must match a unique audio clip {edge}.")
        return matches[0]

    def get_timeline_clips(self, include_fades=True, *, include_paths=False):
        """Read audio placements and optionally fades and stored media paths.

        include_paths adds physical_path (volume/folders/filename or None).
        It never promotes a guessed filename to a known physical path.
        """
        if not isinstance(include_paths, bool):
            raise TypeError("include_paths must be a boolean.")
        if not isinstance(include_fades, bool):
            raise TypeError("include_fades must be a boolean.")
        clip_lists = self._root_blocks(0x262a)
        if not clip_lists:
            return []
        if len(clip_lists) != 1:
            raise ValueError("Ambiguous session: multiple root 0x262a clip lists.")
        clip_list = clip_lists[0]
        if (
            not clip_list.items
            or not isinstance(clip_list.items[0], (bytes, bytearray))
            or len(clip_list.items[0]) < 4
        ):
            raise ValueError("Invalid 0x262a clip counter payload.")

        definitions = [
            item for item in clip_list.items
            if isinstance(item, PTBlock) and item.content_type == 0x2629
        ]
        declared_clips = struct.unpack_from("<I", clip_list.items[0], 0)[0]
        if declared_clips != len(definitions):
            raise ValueError(
                f"Inconsistent 0x262a clip count: declared={declared_clips}, "
                f"actual={len(definitions)}."
            )

        clip_dict = {i: self._decode_audio_definition(d) for i, d in enumerate(definitions)}

        playlists = self._validated_main_playlists(allow_anonymous=True)
        # A score with an explicit zero-channel map has a valid, empty
        # timeline. Keep a missing map distinct from this native case.
        if not playlists and not self._root_blocks(0x1054):
            raise ValueError("No main track map (0x1054) found.")
        events = self._timeline_events_from_playlists(playlists)
        if include_fades:
            _, _, fade_bindings = self._validated_fade_geometry_bindings(
                events, allow_unused=True
            )
            geometry_by_event = {
                id(entry[1]): geometry
                for entry, _, geometry in fade_bindings
            }
        else:
            geometry_by_event = {}
        if not events:
            return []
        disk_files, metadata_files = self._physical_audio_filenames()
        try:
            _, _, _, ordered_physical_names, _ = (
                self._validated_physical_audio_catalog()
            )
        except ValueError:
            ordered_physical_names = []
        try:
            paths = self._catalog_media_paths(0x1004) if include_paths or not ordered_physical_names else []
        except ValueError:
            if include_paths:
                raise
            paths = []
        physical_by_clip = {}
        stored_paths = {}
        for clip_id, info in clip_dict.items():
            exact_name = None
            try:
                _, (_, _, media_record) = self._validated_2629_fixed_records(
                    definitions[clip_id]
                )
            except ValueError:
                media_record = None
            if media_record is not None:
                media_index = struct.unpack_from("<I", media_record, 96)[0]
                if media_index < len(ordered_physical_names):
                    exact_name = ordered_physical_names[media_index]
                if media_index < len(paths):
                    filename, parts = paths[media_index]
                    if exact_name is not None and exact_name != filename:
                        raise ValueError("Physical filename and media path disagree.")
                    exact_name = filename
                    stored_paths[clip_id] = "/".join(parts)
            physical_by_clip[clip_id] = exact_name or self._match_physical_filename(
                info["name"], disk_files, metadata_files
            )

        track_names = {id(playlist): name for playlist, name, _ in playlists}
        anchors = self._timeline_anchor_samples(
            payload for _, event, _, payload in events
            if id(event) in geometry_by_event or
            (struct.unpack_from("<I", payload, 2)[0] in clip_dict and
             self._audio_timeline_event_kind(event, payload, reading=True) == "audio")
        )
        audio_placements = list(self._audio_placements(events, clip_dict, anchors=anchors))
        audio_by_event = {
            id(placement["event"]): placement for placement in audio_placements
        }
        timeline = []
        for playlist, event, _, payload in events:
            # Both dictionaries are keyed by event identity, never by the
            # potentially colliding audio, group or fade ordinal.
            is_fade = id(event) in geometry_by_event
            if not is_fade and id(event) not in audio_by_event:
                continue
            if not is_fade:
                placement = audio_by_event[id(event)]
                clip_id = placement["clip_id"]
                clip_info = placement["clip_info"]
                start_samples = placement["start"]
                length_samples = clip_info["length"]
                muted = payload[0] == 0x01
            else:
                anchor_timestamp = self._event_anchor(payload, anchors)
                geometry = geometry_by_event[id(event)]
                if (
                    not geometry.items
                    or not isinstance(geometry.items[0], (bytes, bytearray))
                ):
                    raise ValueError("Invalid 0x262f fade geometry payload.")
                geometry_payload = geometry.items[0]
                geometry_length = len(geometry_payload)
                if geometry_length in (22, 23):
                    length_samples = self._decode_fade_in_length(geometry_payload)
                    start_samples = anchor_timestamp
                    candidates = [
                        placement for placement in audio_placements
                        if placement["playlist"] is playlist
                        and placement["start"] == anchor_timestamp
                    ]
                elif geometry_length in (26, 27, 29):
                    length_samples = self._decode_fade_out_length(geometry_payload)
                    if length_samples > anchor_timestamp:
                        raise ValueError("Fade Out starts before sample zero.")
                    start_samples = anchor_timestamp - length_samples
                    candidates = [
                        placement for placement in audio_placements
                        if placement["playlist"] is playlist
                        and placement["end"] == anchor_timestamp
                    ]
                elif geometry_length == 34 or geometry_length in _VARIABLE_CROSSFADES:
                    if geometry_length == 32 and geometry_payload[5] != 0x11:
                        pre_roll = 0
                        length_samples = self._decode_compact_post_crossfade_length(
                            geometry_payload
                        )
                    elif geometry_length == 34:
                        # A truncated 35-byte or padded 32-byte variable
                        # geometry must not silently become a classic fade.
                        if geometry_payload[5] in (0x11, 0x32):
                            raise ValueError("Unsupported 0x262f variable Crossfade layout.")
                        pre_roll = struct.unpack_from("<H", geometry_payload, 8)[0]
                        length_samples = struct.unpack_from("<H", geometry_payload, 10)[0]
                    else:
                        pre_roll, length_samples = self._decode_variable_crossfade(geometry_payload)
                    if pre_roll > anchor_timestamp:
                        raise ValueError("Crossfade starts before sample zero.")
                    start_samples = anchor_timestamp - pre_roll
                    # A native crossfade precedes the right-hand audio event at
                    # the same anchor. Fall back to the left-hand event only
                    # for sessions whose right side is unavailable.
                    candidates = [
                        placement for placement in audio_placements
                        if placement["playlist"] is playlist
                        and placement["start"] == anchor_timestamp
                    ]
                    if not candidates:
                        candidates = [
                            placement for placement in audio_placements
                            if placement["playlist"] is playlist
                            and placement["end"] == anchor_timestamp
                        ]
                else:
                    raise ValueError(
                        f"Unsupported 0x262f fade geometry length: "
                        f"{geometry_length}."
                    )
                if len(candidates) != 1:
                    raise ValueError(
                        "Fade event cannot be associated with one audio placement."
                    )
                clip_id = candidates[0]["clip_id"]
                clip_info = candidates[0]["clip_info"]
                muted = False

            timeline.append({
                "track": track_names[id(playlist)],
                "clip_name": clip_info["name"],
                "start_samples": start_samples,
                "length_samples": length_samples,
                "end_samples": start_samples + length_samples,
                "src_offset_samples": clip_info["src_offset"],
                "physical_filename": physical_by_clip[clip_id],
                "muted": muted,
                "is_fade": is_fade,
            })
            if include_paths:
                timeline[-1]["physical_path"] = stored_paths.get(clip_id)

        timeline.sort(key=lambda item: (item["start_samples"], item["track"]))
        return timeline

    def delete_clip_group(self, group_name):
        """Atomically dissolve one supported simple clip group."""
        original_root_items = copy.deepcopy(self.root_items)
        original_removed_offsets = list(getattr(self, "_removed_offsets", []))
        try:
            return self._delete_clip_group_impl(group_name)
        except Exception:
            self.root_items = original_root_items
            self._removed_offsets = original_removed_offsets
            raise

    def _delete_clip_group_impl(self, group_name):
        """Dissolve a simple clip group and restore its audio events.

        The main playlist contains a macro event while the component events
        live in a hidden 0x2428 playlist. Dissolving the group moves those
        events back to the macro's track, rebases their timestamps, and removes
        the now-unused group metadata.

        The verified layout is deliberately narrow: one simple group containing
        audio events on one track. More complex layouts are rejected before
        mutation instead of being guessed at.
        """

        if not isinstance(group_name, str) or not group_name:
            raise ValueError("group_name must be a non-empty string.")

        def root_blocks(content_type):
            return self._root_blocks(content_type)

        def child_blocks(container, content_type):
            return [
                item for item in container.items
                if isinstance(item, PTBlock) and item.content_type == content_type
            ]

        def raw_count(container, label):
            if not container.items or not isinstance(container.items[0], (bytes, bytearray)):
                raise ValueError(f"Invalid {label} counter payload.")
            payload = container.items[0]
            if len(payload) < 4:
                raise ValueError(f"Invalid {label} counter payload.")
            return struct.unpack_from("<I", payload, 0)[0]

        def validate_count(container, child_type, label):
            declared = raw_count(container, label)
            children = child_blocks(container, child_type)
            if declared != len(children):
                raise ValueError(
                    f"Inconsistent {label} count: declared={declared}, actual={len(children)}."
                )
            return declared, children

        def event_info(event, label):
            b104f = next(
                (item for item in event.items
                 if isinstance(item, PTBlock) and item.content_type == 0x104f),
                None
            )
            if (
                b104f is None or not b104f.items
                or not isinstance(b104f.items[0], (bytes, bytearray))
                or len(b104f.items[0]) < 16
            ):
                raise ValueError(f"Invalid {label} 0x104f payload.")
            payload = b104f.items[0]
            raw_tail = b"".join(
                bytes(item) for item in event.items
                if isinstance(item, (bytes, bytearray))
            )
            return {
                'block': b104f,
                'payload': payload,
                'clip_id': struct.unpack_from("<I", payload, 2)[0],
                'timestamp': self._event_anchor(payload),
                'event_type': payload[15],
                'tail': raw_tail,
            }

        # Resolve and validate every part of the group before modifying it.
        roots_262c = root_blocks(0x262c)
        if not roots_262c:
            return 0
        if len(roots_262c) != 1:
            raise ValueError("Ambiguous session: multiple root 0x262c blocks.")
        b262c = roots_262c[0]
        group_count, group_blocks = validate_count(b262c, 0x262b, "0x262c group")
        if group_count == 0:
            raise ValueError(f"Clip group '{group_name}' not found.")
        if group_count > 1:
            raise NotImplementedError(
                "delete_clip_group currently supports sessions containing exactly one clip group."
            )

        group_block = None
        group_id = None
        for index, candidate in enumerate(group_blocks):
            b2628 = next(
                (item for item in candidate.items
                 if isinstance(item, PTBlock) and item.content_type == 0x2628),
                None
            )
            if (
                b2628 is None or not b2628.items
                or not isinstance(b2628.items[0], (bytes, bytearray))
                or len(b2628.items[0]) < 4
            ):
                raise ValueError("Invalid 0x262b group name payload.")
            payload = b2628.items[0]
            name_length = struct.unpack_from("<I", payload, 0)[0]
            if 4 + name_length > len(payload):
                raise ValueError("Invalid 0x262b group name length.")
            self._reject_split_group_edit(payload, name_length)
            name = payload[4:4 + name_length].decode('utf-8', 'strict').rstrip('\x00')
            if name == group_name:
                group_block = candidate
                group_id = index
                break

        if group_block is None:
            raise ValueError(f"Clip group '{group_name}' not found.")

        roots_2428 = root_blocks(0x2428)
        if len(roots_2428) != 1:
            raise ValueError("Unsupported clip-group layout: expected one hidden 0x2428 timeline.")
        b2428 = roots_2428[0]
        hidden_roots = child_blocks(b2428, 0x1054)
        if len(hidden_roots) != 1:
            raise ValueError("Unsupported clip-group layout: expected one hidden 0x1054 block.")
        hidden_1054 = hidden_roots[0]
        hidden_track_count, hidden_tracks = validate_count(
            hidden_1054, 0x1052, "hidden 0x1054 track"
        )
        if hidden_track_count != 1:
            raise NotImplementedError(
                "delete_clip_group currently supports a group containing exactly one track."
            )
        hidden_track = hidden_tracks[0]
        hidden_events = child_blocks(hidden_track, 0x1050)
        if not hidden_events:
            raise ValueError("The hidden clip-group playlist contains no events.")
        if not hidden_track.items or not isinstance(hidden_track.items[0], (bytes, bytearray)):
            raise ValueError("Invalid hidden 0x1052 track header.")
        hidden_header = hidden_track.items[0]
        if len(hidden_header) < 4:
            raise ValueError("Invalid hidden 0x1052 track header.")
        hidden_name_length = struct.unpack_from("<I", hidden_header, 0)[0]
        hidden_count_offset = 4 + hidden_name_length
        if hidden_count_offset + 4 > len(hidden_header):
            raise ValueError("Invalid hidden 0x1052 event counter offset.")
        hidden_declared = struct.unpack_from("<I", hidden_header, hidden_count_offset)[0]
        if hidden_declared != len(hidden_events):
            raise ValueError(
                "Inconsistent hidden 0x1052 event count: "
                f"declared={hidden_declared}, actual={len(hidden_events)}."
            )
        hidden_infos = [event_info(event, "hidden group event") for event in hidden_events]
        if any(info['event_type'] != 0x03 or info['tail'] != b"\x00\x01\x01" for info in hidden_infos):
            raise NotImplementedError(
                "Nested groups, fades, and non-audio events inside a clip group are not supported yet."
            )

        roots_1054 = root_blocks(0x1054)
        if len(roots_1054) != 1:
            raise ValueError("Ambiguous session: expected one main 0x1054 timeline.")
        main_1054 = roots_1054[0]
        macro_matches = []
        for track in child_blocks(main_1054, 0x1052):
            for event in child_blocks(track, 0x1050):
                info = event_info(event, "main timeline event")
                # Group and normal clip IDs occupy independent namespaces.
                if info['clip_id'] == group_id and info['tail'] == b"\x00\x00\x01":
                    macro_matches.append((track, event, info))
        if len(macro_matches) != 1:
            raise NotImplementedError(
                "delete_clip_group currently supports exactly one placed instance of the group."
            )
        main_track, macro_event, macro_info = macro_matches[0]

        main_events = child_blocks(main_track, 0x1050)
        if not main_track.items or not isinstance(main_track.items[0], (bytes, bytearray)):
            raise ValueError("Invalid main 0x1052 track header.")
        main_header = main_track.items[0]
        if len(main_header) < 4:
            raise ValueError("Invalid main 0x1052 track header.")
        track_name_length = struct.unpack_from("<I", main_header, 0)[0]
        main_count_offset = 4 + track_name_length
        if main_count_offset + 4 > len(main_header):
            raise ValueError("Invalid main 0x1052 event counter offset.")
        main_declared = struct.unpack_from("<I", main_header, main_count_offset)[0]
        if main_declared != len(main_events):
            raise ValueError(
                f"Inconsistent main 0x1052 event count: declared={main_declared}, "
                f"actual={len(main_events)}."
            )

        # 0x2424 stores the group-name index. 0x2426 stores a parallel
        # metadata record whose ordinal matches the group ID.
        roots_2424 = root_blocks(0x2424)
        roots_2426 = root_blocks(0x2426)
        if len(roots_2424) != 1 or len(roots_2426) != 1:
            raise ValueError("Unsupported clip-group metadata layout (0x2424/0x2426).")
        b2424 = roots_2424[0]
        name_count, name_blocks = validate_count(b2424, 0x2423, "0x2424 group-name")
        b2426 = roots_2426[0]
        metadata_count, metadata_blocks = validate_count(b2426, 0x2425, "0x2426 group-metadata")
        if name_count != group_count or metadata_count != group_count:
            raise ValueError("Clip-group metadata lists do not match the 0x262c group count.")

        matching_name_blocks = []
        for name_block in name_blocks:
            if not name_block.items or not isinstance(name_block.items[0], (bytes, bytearray)):
                raise ValueError("Invalid 0x2423 group-name payload.")
            payload = name_block.items[0]
            if len(payload) < 8:
                raise ValueError("Invalid 0x2423 group-name payload.")
            name_length = struct.unpack_from("<I", payload, 4)[0]
            if 8 + name_length > len(payload):
                raise ValueError("Invalid 0x2423 group-name length.")
            name = payload[8:8 + name_length].decode('utf-8', 'strict').rstrip('\x00')
            if name == group_name:
                matching_name_blocks.append(name_block)
        if len(matching_name_blocks) != 1:
            raise ValueError("The 0x2423 group-name index does not match the requested group.")
        group_name_block = matching_name_blocks[0]
        group_metadata_block = metadata_blocks[group_id]

        # Move the actual hidden event blocks so live pointer records can be
        # mapped to their new offsets by save().
        hidden_origin = min(info['timestamp'] for info in hidden_infos)
        restored_payloads = []
        for info in hidden_infos:
            payload = bytearray(info['payload'])
            restored_timestamp = macro_info['timestamp'] + info['timestamp'] - hidden_origin
            if restored_timestamp > 0xffffffffffffffff:
                raise OverflowError("Restored clip-group timestamp exceeds UInt64.")
            struct.pack_into("<Q", payload, 7, restored_timestamp)
            restored_payloads.append((info, payload))

        for info, payload in restored_payloads:
            info['block'].items[0] = payload

        for event in hidden_events:
            hidden_track.items.remove(event)

        macro_index = main_track.items.index(macro_event)
        self._collect_offsets_recursive(macro_event, self._removed_offsets)
        main_track.items[macro_index:macro_index + 1] = hidden_events

        # Keep event slots chronological without moving the playlist trailer.
        event_slots = [
            index for index, item in enumerate(main_track.items)
            if isinstance(item, PTBlock) and item.content_type == 0x1050
        ]
        sorted_events = sorted(
            (main_track.items[index] for index in event_slots),
            key=lambda event: event_info(event, "restored main event")['timestamp']
        )
        for index, event in zip(event_slots, sorted_events):
            main_track.items[index] = event

        main_header = bytearray(main_header)
        struct.pack_into(
            "<I", main_header, main_count_offset,
            main_declared - 1 + len(hidden_events)
        )
        main_track.items[0] = main_header

        # Retain the empty hidden timeline containers, matching Pro Tools.
        self._collect_offsets_recursive(hidden_track, self._removed_offsets)
        hidden_1054.items.remove(hidden_track)
        hidden_count_payload = bytearray(hidden_1054.items[0])
        struct.pack_into("<I", hidden_count_payload, 0, 0)
        hidden_1054.items[0] = hidden_count_payload

        # Remove the definition and its two parallel metadata records.
        for container, block in (
            (b262c, group_block),
            (b2424, group_name_block),
            (b2426, group_metadata_block),
        ):
            self._collect_offsets_recursive(block, self._removed_offsets)
            container.items.remove(block)
            count_payload = bytearray(container.items[0])
            old_count = struct.unpack_from("<I", count_payload, 0)[0]
            struct.pack_into("<I", count_payload, 0, old_count - 1)
            container.items[0] = count_payload

        return 1


    def _point_marker_boundaries(self, start, end):
        """Keep name, timestamps, property counts, comments and UUID out of TLV scans."""
        data = self.data
        if end - start < 26:
            return 0, None
        prefix = 26 + u_endian_read4(data, start + 6, self.is_bigendian)
        middle = start + prefix
        if middle > end:
            return 0, None
        if middle + 54 > end:
            return prefix, None
        count = u_endian_read4(data, middle + 50, self.is_bigendian)
        vector = middle + 54 + count
        if not count or vector + 4 > end:
            return prefix, None
        slot = vector + 4 + u_endian_read4(data, vector, self.is_bigendian)
        if slot + 4 > end:
            return prefix, None
        length = u_endian_read4(data, slot, self.is_bigendian)
        first = slot + 50 + length
        secondary = first + 17 * count
        second = secondary + 51 + length
        if (second + 9 > end or u_endian_read4(data, first - 4, self.is_bigendian) != count
                or any(data[pos:pos + 9] != bytes.fromhex("5a03000a0000000625")
                       for pos in range(first, secondary, 17))
                or data[second:second+9] != bytes.fromhex("5a0100090000002648")):
            return prefix, None
        return first - start, (secondary, second)

    def _parse_block(self, pos, max_limit, depth=0, parent_type=None):
        if depth > MAX_PTX_BLOCK_DEPTH:
            raise ValueError(
                f"PTX block nesting exceeds {MAX_PTX_BLOCK_DEPTH} levels."
            )
        if (
            isinstance(pos, bool) or not isinstance(pos, int)
            or isinstance(max_limit, bool) or not isinstance(max_limit, int)
            or pos < 0 or max_limit < 0 or max_limit > len(self.data)
            or pos + 7 > max_limit
            or self.data[pos] != ZMARK
        ):
            return None, 0

        block_type = u_endian_read2(self.data, pos + 1, self.is_bigendian)
        block_size = u_endian_read4(self.data, pos + 3, self.is_bigendian)

        if pos + 7 + block_size > max_limit:
            return None, 0

        # A non-empty generic block must at least contain its two-byte
        # content_type. Size 1 can only be a false 0x5A hit in raw payload.
        if block_size == 1:
            return None, 0

        if (block_type & 0xff00) != 0:
            return None, 0

        content_type = 0
        if block_size >= 2:
            content_type = u_endian_read2(self.data, pos + 7, self.is_bigendian)
            payload_start = pos + 9
        else:
            payload_start = pos + 7

        block = PTBlock(block_type, content_type, block_size)
        block.original_offset = pos

        payload_end = pos + 7 + block_size

        i = payload_start
        current_bytes = bytearray()

        # Supported fixed-record payloads cannot contain child blocks. Other
        # content types remain context-sensitive because PTX uses many wrapper
        # types whose nesting is not fully reverse-engineered yet.
        allow_children = content_type not in FLAT_PTX_CONTENT_TYPES

        prefix = RAW_PREFIX_PTX_CONTENT_TYPES.get(content_type, 0)
        # The opaque plug-in state and curve records can contain convincing
        # PTBlock headers. Scope these rules to their known owners.
        if (parent_type, content_type, block_type) in (
                (0x1018, 0x1017, 9), (0x2613, 0x1038, 2), (0x260f, 0x260b, 1),
                (0x1004, 0x103a, 1), (0x1006, 0x103a, 1), (0x0f3d, 0x0f3c, 1),
                (0x260d, 0x260e, 7), (0x260d, 0x260e, 8), (0x260d, 0x260e, 9),
                (0x260d, 0x260a, 1), (0x260c, 0x260a, 1),
                (0x260d, 0x1029, 13), (0x260d, 0x1029, 14), (0x2107, 0x210b, 1)):
            allow_children = False
        if content_type == 0x2107 and block_type == 5:
            prefix = 13
        if (parent_type == 0x2603 and content_type == 0x2602 and block_type in (10, 12, 14)
                and payload_start + 6 <= payload_end and self.data[payload_start] == 2):
            name_end = payload_start + 6 + u_endian_read4(self.data, payload_start + 2, self.is_bigendian)
            if name_end + 4 <= payload_end:
                width = u_endian_read4(self.data, name_end, self.is_bigendian)
                child_at = name_end + 40 + 2*width
                if (child_at + 9 <= payload_end and self.data[child_at] == ZMARK
                        and self.data[child_at + 7:child_at + 9] == b"\x01\x26"):
                    prefix = child_at - payload_start
        if content_type == 0x2614 and block_type == 1 and parent_type in (0x2616, 0x2618):
            prefix = 4
        if (content_type == 0x2619 and block_type == 9 and parent_type == 0x102d
                and payload_start + 4 <= payload_end):
            # The legacy name is followed by 80 bytes of attributes which
            # include two copies of the track identity, then a real 4301.
            name_size = u_endian_read4(self.data, payload_start, self.is_bigendian)
            first_child = payload_start + 4 + name_size + 80
            if (first_child + 9 <= payload_end and self.data[first_child] == ZMARK
                    and self.data[first_child + 7:first_child + 9] == b"\x01\x43"):
                prefix = first_child - payload_start
        marker_raw = None
        if content_type == 0x2030 and block_type == 5 and payload_start + 13 <= payload_end:
            if self.data[payload_start + 4] == ZMARK and self.data[payload_start + 11:payload_start + 13] == b"\x77\x20":
                prefix = 4
        if parent_type == 0x2030 and content_type == 0x2077 and block_type == 0x12:
            prefix, marker_raw = self._point_marker_boundaries(payload_start, payload_end)
        if (payload_start + 4 <= payload_end
                and ((content_type == 0x1052 and block_type == 3)
                     or (content_type == 0x1053 and block_type == 1)
                     or (content_type == 0x1057 and block_type in (3, 4)))):
            # The playlist name and event count precede its first real child.
            name_size = u_endian_read4(self.data, payload_start, self.is_bigendian)
            if payload_start + name_size + 8 <= payload_end:
                prefix = name_size + 8
        if content_type == 0x2628 and parent_type == 0x2633 and block_type in (2, 5):
            allow_children = False
        if content_type == 0x2628 and parent_type == 0x2629 and block_type == 2:
            # Earlier Audio attributes also contain a raw name and identity.
            allow_children = False
        if content_type == 0x2628 and block_type in (4, 5):
            if parent_type in (0x2629, 0x262d):
                # Audio attributes are a byte record, unlike a group definition
                # (same content type!) with a real nested 0x2523.
                allow_children = False
            elif parent_type == 0x262b and payload_start + 4 <= payload_end:
                n = u_endian_read4(self.data, payload_start, self.is_bigendian)
                a = payload_start + 4 + n
                if a + 10 <= payload_end and self.data[a:a + 2] in (b"\x00\x50", b"\x01\x50"):
                    selector = self.data[a + 2]
                    if selector in (0x10, 0x20, 0x30, 0x40):
                        prefix = 4 + n + 10 + (selector >> 4) + 8
        if ((parent_type, content_type, block_type) in
                ((0x2424, 0x2423, 4), (0x2426, 0x2425, 2))):
            allow_children = False
        if not allow_children:
            if i < payload_end:
                block.items.append(bytearray(self.data[i:payload_end]))
            return block, 7 + block_size
        prefix_end = min(payload_end, payload_start + prefix)
        current_bytes.extend(self.data[i:prefix_end])
        i = prefix_end

        while i < payload_end:
            if self.data[i] == ZMARK:
                child, jump = self._parse_block(i, payload_end, depth + 1, content_type)
                if child:
                    if current_bytes:
                        block.items.append(current_bytes)
                        current_bytes = bytearray()
                    block.items.append(child)
                    i += jump
                    if marker_raw is not None and i == marker_raw[0]:
                        current_bytes.extend(self.data[i:marker_raw[1]])
                        i = marker_raw[1]
                    # Fixed raw suffixes can start with a time or ID whose
                    # low byte is 0x5a. Keep the actual child and no phantom.
                    if ((content_type == 0x2523 and block_type == 9 and child.content_type == 0x2526
                         and child.block_type == 2 and payload_end - i == 65)
                            or (content_type == 0x2619 and block_type == 9
                                and child.content_type == 0x4301 and child.block_type == 1
                                and payload_end - i == 18)
                            or (content_type == 0x262b and block_type == 1
                                and child.content_type == 0x2628 and payload_end - i == 9)):
                        current_bytes.extend(self.data[i:payload_end])
                        break
                    continue
            current_bytes.append(self.data[i])
            i += 1

        if current_bytes:
            block.items.append(current_bytes)

        return block, 7 + block_size

    def add_marker(self, name, tc_samples, index=None, comment=None, *, profile=None):
        """Create a point with mirrored comment fields, never a range.

        An empty ruler defaults to the legacy one-property point. Select
        profile="modern" explicitly for two properties. Subsequent points
        follow an existing, corroborated modern ruler. No implicit upgrade.
        """
        import uuid

        if profile not in (None, "legacy", "modern"):
            raise ValueError("Marker profile must be 'legacy' or 'modern'.")

        if not self._validated_main_playlists():
            raise ValueError("Cannot add a marker to a session without an audio track.")

        if not isinstance(name, str):
            raise TypeError("Marker name must be a string.")
        if '\x00' in name:
            raise ValueError("Marker name cannot contain a null byte.")
        if comment is None:
            comment = ""
        if not isinstance(comment, str):
            raise TypeError("Marker comment must be a string.")
        if '\x00' in comment:
            raise ValueError("Marker comment cannot contain a null byte.")
        try:
            comment_bytes = comment.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("Marker comment must be valid UTF-8.") from exc
        if len(comment_bytes) > 0xFFFFFFFF:
            raise ValueError("Marker comment is too long for the PTX format.")
        if isinstance(tc_samples, bool) or not isinstance(tc_samples, int):
            raise TypeError("Marker timestamp must be an integer sample position.")
        if tc_samples < 0 or tc_samples >= _TICK_ANCHOR_FLAG:
            raise ValueError("Marker timestamp is outside the unflagged sample range.")

        marker_containers = []
        for item in self._root_blocks(0x2030):
            layout = self._marker_container_layout(item)
            if layout is not None:
                marker_containers.append((item, layout))
        if not marker_containers:
            raise ValueError("No valid root 0x2030 marker ruler found.")
        if len(marker_containers) != 1:
            raise ValueError("Multiple root 0x2030 marker rulers found.")

        container, (marker_count, points) = marker_containers[0]
        has_double = any(
            sum(isinstance(item, PTBlock) and item.content_type == 0x2506
                for item in point.items) == 2 for point in points
        )
        if profile == "modern" or has_double or any(len(point.items) == 8 for point in points):
            if container.block_type != 5 or profile == "legacy":
                raise ValueError("Incompatible marker ruler or marker profile.")
            for point in points:
                if len(point.items) != 8:
                    raise ValueError("Cannot mix property profiles in a marker ruler.")
                self._validated_deletable_point_marker(point)
            profile = "modern"
        existing = self.get_markers()
        existing_indices = {marker['index'] for marker in existing}
        if index is None:
            index = max(existing_indices, default=0) + 1
        elif isinstance(index, bool) or not isinstance(index, int):
            raise TypeError("Marker index must be an integer.")
        if index < 1 or index > 0xFFFF:
            raise ValueError("Marker index must be between 1 and 65535.")
        if index in existing_indices:
            raise ValueError(f"Marker index {index} already exists.")

        try:
            new_name_bytes = name.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("Marker name must be valid UTF-8.") from exc
        if len(new_name_bytes) > 0xFFFFFFFF:
            raise ValueError("Marker name is too long for the PTX format.")

        def leaf(kind, content, payload):
            block = PTBlock(kind, content)
            block.items = [bytearray(payload)]
            return block

        # The property vector length occurs twice; its extra byte shifts
        # the first UTF-8 length, not the second one. These are point
        # profiles only. No conversion of an existing memory location.
        field = struct.pack("<I", len(comment_bytes)) + comment_bytes
        count = 2 if profile == "modern" else 1
        middle = (struct.pack("<d", -1) + b"\xff" * 6 + (b"\xff" * 7 + b"\xbf") * 2
                  + struct.pack("<dd", 2, 2) + b"\xff" * 4)
        middle += struct.pack("<I", count) + bytes(count) + b"\x01" + bytes(4) + field
        middle += (bytes(8) + b"\xff" * 4 + bytes(12) + b"\xff" * 4 + bytes(12)
                   + struct.pack("<HI", 0x11 if count == 2 else 0x15, count))
        header = (struct.pack("<HII", index, 0x0903, len(new_name_bytes)) + new_name_bytes
                  + struct.pack("<QQ", tc_samples, tc_samples) + middle)
        tail = bytes(4) + field + bytes(13) + b"\xff\xff" + uuid.uuid4().bytes + b"\xff" * 12
        color = (0, 219, 50) if count == 2 else (63, 154, 255)
        marker_02077 = PTBlock(0x12, 0x2077)
        marker_02077.items = [
            bytearray(header),
            *(leaf(3, 0x2506, b"\xff" * 4 + bytes(4)) for _ in range(count)),
            bytearray(tail),
            leaf(1, 0x4826, struct.pack("<BHHH", 1, *(v << 8 for v in color))),
            leaf(1, 0x4826, bytes(7)), leaf(1, 0x4827, bytes(28)), bytearray(8),
        ]
        self._decode_point_comment(marker_02077)
        self._wipe_offsets_recursive(marker_02077)
        population_flag = self._prepare_legacy_marker_population_flag(True)

        if marker_count == 0:
            empty_payload = container.items[0]
            container.items = [
                bytearray(struct.pack("<I", 1)),
                marker_02077,
                bytearray(empty_payload[4:12]),
            ]
        else:
            count_payload = bytearray(container.items[0])
            struct.pack_into("<I", count_payload, 0, marker_count + 1)
            container.items[0] = count_payload
            container.items.insert(-1, marker_02077)

        if population_flag is not None:
            entry, prepared_payload = population_flag
            entry.items[0] = prepared_payload
        return index

    def _prepare_legacy_marker_population_flag(self, present):
        """Stage ruler-zero's native population byte, without mutating the tree.

        The corroborated legacy 0x251b has a UInt32 count and direct 0x251c
        records. Ruler zero has exactly 11 bytes: UInt16 ID, zero UInt32
        name length, Boolean population byte, repeated UInt32 ID. Only +6
        changes. Missing optional catalogues preserve the historical API;
        present but ambiguous/unknown catalogues are never guessed.
        Both supported point profiles use the same population flag.
        """
        roots = self._root_blocks(0x2519)
        if not roots:
            return None
        if len(roots) != 1:
            raise ValueError("Ambiguous marker population catalogue (0x2519).")
        catalogues = [b for b in roots[0].items
                      if isinstance(b, PTBlock) and b.content_type == 0x251b]
        if not catalogues:
            return None
        if len(catalogues) != 1:
            raise ValueError("Ambiguous marker population catalogue (0x251b).")
        catalogue = catalogues[0]
        entries = [b for b in catalogue.items
                   if isinstance(b, PTBlock) and b.content_type == 0x251c]
        if (catalogue.block_type != 1 or not catalogue.items
                or not isinstance(catalogue.items[0], (bytes, bytearray))
                or len(catalogue.items[0]) != 4
                or len(catalogue.items) != len(entries) + 1
                or struct.unpack_from("<I", catalogue.items[0])[0] != len(entries)):
            raise ValueError("Unsupported legacy marker population catalogue.")
        targets = []
        for entry in entries:
            if (entry.block_type != 2 or len(entry.items) != 1
                    or not isinstance(entry.items[0], (bytes, bytearray))
                    or len(entry.items[0]) < 2):
                raise ValueError("Invalid legacy marker population entry.")
            p = bytes(entry.items[0])
            if struct.unpack_from("<H", p)[0] == 0:
                if (len(p) != 11 or p[:6] != bytes(6)
                        or p[6] not in (0, 1) or p[7:] != bytes(4)):
                    raise ValueError("Unsupported legacy marker ruler-zero population entry.")
                prepared = bytearray(p)
                prepared[6] = int(present)
                targets.append((entry, bytes(prepared)))
        if len(targets) != 1:
            raise ValueError("A unique legacy marker ruler-zero population entry is required.")
        return targets[0]

    @classmethod
    def _validated_deletable_point_marker(cls, marker):
        """Only remove fully validated one-/two-property points on ruler zero."""
        cls._decode_point_comment(marker)
        if (len(marker.items) not in (7, 8) or bytes(marker.items[-1]) != bytes(8)
                or marker.items[0][2:6] != b"\x03\x09\x00\x00"
                or marker.items[-5][:4] != bytes(4)):
            raise ValueError("Unsupported point-marker deletion profile or ruler.")
        if len(marker.items) == 8 and any(
                prop.items[0] != b"\xff" * 4 + bytes(4) for prop in marker.items[1:3]):
            raise ValueError("Unsupported two-property marker settings.")
        p = marker.items[0]
        index = struct.unpack_from("<H", p)[0]
        length = struct.unpack_from("<I", p, 6)[0]
        vector = 26 + length + 54 + len(marker.items) - 6
        if (struct.unpack_from("<I", p, vector)[0] != 1
                or struct.unpack_from("<Q", p, 10 + length)[0] >= _TICK_ANCHOR_FLAG):
            raise ValueError("Unsupported point-marker settings or timebase.")
        name = p[10:10+length].decode("utf-8")
        if not index or "\x00" in name:
            raise ValueError("Invalid point-marker identity.")
        return index, name

    def delete_marker(self, index=None, name=None):
        """Remove matching points from one verified ruler-zero container.

        Supply an index (integer 1..65535, not bool), an exact UTF-8 name,
        or both (AND). A name can match several distinct-index markers.
        Return the count removed; no match returns 0 without any mutation.
        Validate every point marker and prepare the new container and removal
        metadata before mutation. Preserve surviving objects/UUIDs, numbering
        and the opaque eight-byte trailer, even when the count becomes zero.
        Register every removed subtree offset/type for save's existing TOC
        purge. No implicit save, track/clip edit or marker profile conversion.
        Legacy native comparison and API opening/save/reopening verified.
        """
        if index is None and name is None:
            raise ValueError("Provide a marker index and/or name.")
        if index is not None:
            if isinstance(index, bool) or not isinstance(index, int):
                raise TypeError("Marker index must be an integer, not bool.")
            if not 1 <= index <= 0xffff:
                raise ValueError("Marker index must be between 1 and 65535.")
        if name is not None:
            if not isinstance(name, str):
                raise TypeError("Marker name must be a string.")
            if "\x00" in name:
                raise ValueError("Marker name cannot contain a null byte.")
            try:
                name.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError("Marker name must be valid UTF-8.") from exc
        if self.is_bigendian:
            raise ValueError("Marker deletion requires the verified little-endian profile.")
        rulers = []
        for container in self._root_blocks(0x2030):
            layout = self._marker_container_layout(container)
            if layout is not None:
                if container.block_type != 5:
                    raise ValueError("Unsupported point-marker ruler block type.")
                rulers.append((container, layout))
            elif container.get_all_blocks(0x2077):
                raise ValueError("Unsupported nested point-marker ruler.")
        if len(rulers) != 1:
            raise ValueError("Marker deletion requires one verified root marker ruler.")
        container, (_, markers) = rulers[0]
        seen, kept, removed = set(), [], []
        for marker in markers:
            marker_index, marker_name = self._validated_deletable_point_marker(marker)
            if marker_index in seen:
                raise ValueError("Duplicate marker index: %d." % marker_index)
            seen.add(marker_index)
            if ((index is None or marker_index == index)
                    and (name is None or marker_name == name)):
                removed.append(marker)
            else:
                kept.append(marker)
        if not removed:
            return 0
        trailer = bytes(container.items[-1])
        if kept:
            replacement = [bytearray(struct.pack("<I", len(kept))), *kept, trailer]
        else:
            replacement = [bytearray(struct.pack("<I", 0) + trailer)]
        offsets = list(getattr(self, "_removed_offsets", []))
        types = dict(getattr(self, "_removed_block_types", {}))
        new_offsets = []
        new_types = {}
        for marker in removed:
            self._collect_offsets_recursive(marker, new_offsets)
            self._collect_offset_types_recursive(marker, new_types)
        if new_offsets:
            tables = self._root_blocks(0x0002)
            if len(tables) != 1:
                raise ValueError("Marker deletion requires a unique 0x0002 pointer table.")
            self._validate_0002_record_layout(bytes(self._raw_0002_payload(tables[0])))
        for offset, content_type in new_types.items():
            if offset in types and types[offset] != content_type:
                raise ValueError("Conflicting removed marker block types.")
            types[offset] = content_type
        offsets.extend(new_offsets)
        population_flag = self._prepare_legacy_marker_population_flag(bool(kept))
        container.items = replacement
        self._removed_offsets = offsets
        self._removed_block_types = types
        if population_flag is not None:
            entry, prepared_payload = population_flag
            entry.items[0] = prepared_payload
        return len(removed)

    def _parse_session_metadata(self):
        sample_rate_blocks = self._root_blocks(0x1028)
        frame_rate_blocks = self._root_blocks(0x204d)
        if len(sample_rate_blocks) != 1:
            raise ValueError("A unique root 0x1028 sample-rate block is required.")
        if len(frame_rate_blocks) != 1:
            raise ValueError("A unique root 0x204d frame-rate block is required.")

        sample_block = sample_rate_blocks[0]
        if (
            not sample_block.items
            or not isinstance(sample_block.items[0], (bytes, bytearray))
            or len(sample_block.items[0]) < 6
        ):
            raise ValueError("Invalid root 0x1028 sample-rate payload.")
        fmt = ">I" if self.is_bigendian else "<I"
        sample_rate = struct.unpack_from(fmt, sample_block.items[0], 2)[0]
        if sample_rate <= 0:
            raise ValueError("Session sample rate must be positive.")

        frame_block = frame_rate_blocks[0]
        if (
            not frame_block.items
            or not isinstance(frame_block.items[0], (bytes, bytearray))
            or len(frame_block.items[0]) < 44
        ):
            raise ValueError("Invalid root 0x204d frame-rate payload.")

        self.sample_rate = sample_rate
        self.frame_rate_enum = struct.unpack_from(fmt, frame_block.items[0], 40)[0]

    def _session_start_fields(self):
        """Validate the two frame counts, not the unrelated text labels."""
        roots = self._root_blocks(0x204d)
        if (len(roots) != 1 or roots[0].block_type != 5 or len(roots[0].items) != 1
                or not isinstance(roots[0].items[0], (bytes, bytearray))):
            raise ValueError("Expected one native 0x204d Session Start record.")
        block = roots[0]
        raw = block.items[0]
        # The first TC string ends immediately before the exact rate at +40.
        # The second can be one byte longer for three-digit frame numbers.
        import re

        if (len(raw) not in (67, 68) or struct.unpack_from("<I", raw, 25)[0] != 11
                or raw[4:9] != bytes(5) or raw[13:17] != bytes(4)
                or not re.fullmatch(rb"[0-9]{2}:[0-9]{2}:[0-9]{2}[:;][0-9]{2}", raw[29:40])
                or not re.fullmatch(rb"[0-9]{2}:[0-9]{2}:[0-9]{2}[:;][0-9]{2,3}", raw[56:])
                or struct.unpack_from("<I", raw, 52)[0] != len(raw) - 56
                or struct.unpack_from("<I", raw, 40)[0] != self.frame_rate_enum):
            raise ValueError("Unsupported 0x204d Session Start layout.")
        first = struct.unpack_from("<I", raw, 9)[0]
        second = struct.unpack_from("<I", raw, 44)[0]
        if first != second:
            raise ValueError("Session Start frame counts disagree.")
        engine = TimecodeEngine(self.sample_rate, self.frame_rate_enum)
        engine.get_frame_rate()
        # A zero origin has the same value under both clocks. There is no
        # evidence that non-zero high-rate or DF copies use the same units.
        if first and (engine._nominal_fps() > 30 or engine._drop_frame_count()):
            raise NotImplementedError("Nonzero Session Start requires non-drop 24/25/30 nominal fps.")
        return block, first, engine

    def get_session_start(self):
        """Return the stored origin as frames, timecode and nominal fps.

        This is metadata, not an offset implicitly added to audio or markers.
        """
        _, frames, engine = self._session_start_fields()
        return {"frames": frames, "timecode": engine._format_frames(frames),
                "fps": engine._nominal_fps()}

    def set_session_start(self, timecode=None, frames=None):
        """Change only the mirrored Session Start on a native non-drop profile.

        Supply HH:MM:SS:FF or frames= (zero-based frame count). No sample,
        tempo, placement, timecode-rate or media timestamp is rewritten.
        Return the stored frame count. Save explicitly.
        """
        if (timecode is None) == (frames is None):
            raise ValueError("Supply either timecode or frames.")
        block, current, engine = self._session_start_fields()
        if timecode is not None:
            if not isinstance(timecode, str):
                raise TypeError("Session Start timecode must be a string.")
            fields = timecode.split(":")
            if (len(fields) != 4 or not timecode.isascii()
                    or not all(part.isdigit() for part in fields)):
                raise ValueError("Expected HH:MM:SS:FF for Session Start.")
            frames = engine._position_frames(*(int(part) for part in fields))
        if isinstance(frames, bool) or not isinstance(frames, int):
            raise TypeError("Session Start frames must be an integer.")
        if not 0 <= frames <= 0xffffffff:
            raise ValueError("Session Start must fit UInt32 frames.")
        if frames != current:
            if engine._nominal_fps() > 30 or engine._drop_frame_count():
                raise NotImplementedError("Session Start editing requires non-drop 24/25/30 nominal fps.")
            raw = bytearray(block.items[0])
            for offset in (9, 44):
                struct.pack_into("<I", raw, offset, frames)
            block.items[0] = raw
        return frames

    def _audio_name_entries(self):
        """Validate the complete Audio dictionary before any name-based edit."""
        clip_lists = self._root_blocks(0x262a)
        if not clip_lists:
            raise ValueError("No clips found in session.")
        if len(clip_lists) != 1:
            raise ValueError("Ambiguous session: multiple root 0x262a clip lists.")
        b262a = clip_lists[0]
        if (
            not b262a.items
            or not isinstance(b262a.items[0], (bytes, bytearray))
            or len(b262a.items[0]) < 4
        ):
            raise ValueError("Invalid 0x262a clip counter payload.")

        clip_definitions = [
            child for child in b262a.items
            if isinstance(child, PTBlock) and child.content_type == 0x2629
        ]
        declared_clips = struct.unpack_from("<I", b262a.items[0], 0)[0]
        if declared_clips != len(clip_definitions):
            raise ValueError(
                f"Inconsistent 0x262a clip count: declared={declared_clips}, "
                f"actual={len(clip_definitions)}."
            )

        entries = []
        for definition in clip_definitions:
            names = [
                child for child in definition.items
                if isinstance(child, PTBlock) and child.content_type == 0x2628
            ]
            if len(names) != 1 or not names[0].items or not isinstance(
                names[0].items[0], (bytes, bytearray)
            ):
                raise ValueError("Invalid 0x2629 clip definition.")
            payload = names[0].items[0]
            if len(payload) < 4:
                raise ValueError("Invalid 0x2628 clip name payload.")
            name_length = struct.unpack_from("<I", payload, 0)[0]
            if 4 + name_length > len(payload):
                raise ValueError("Invalid 0x2628 clip name length.")
            try:
                name = payload[4:4 + name_length].decode('utf-8').strip('\x00')
            except UnicodeDecodeError as exc:
                raise ValueError("Invalid UTF-8 clip name.") from exc
            entries.append((names[0], name))
        return entries

    def _resolve_unique_clip_id(self, clip_name, entries=None):
        if not isinstance(clip_name, str) or not clip_name:
            raise ValueError("clip_name must be a non-empty string.")
        if entries is None:
            entries = self._audio_name_entries()
        matching_ids = [i for i, (_, name) in enumerate(entries) if name == clip_name]
        if not matching_ids:
            raise ValueError(f"Clip '{clip_name}' not found in session.")
        if len(matching_ids) != 1:
            raise ValueError(f"Clip name '{clip_name}' is ambiguous in the session.")
        return matching_ids[0]

    def _audio_clip_info_by_id(self, clip_id):
        """Return the validated 0x2628 information for one ordinal clip ID."""
        clip_lists = self._root_blocks(0x262a)
        if len(clip_lists) != 1:
            raise ValueError("A unique root 0x262a clip list is required.")
        clip_list = clip_lists[0]
        if (
            not clip_list.items
            or not isinstance(clip_list.items[0], (bytes, bytearray))
            or len(clip_list.items[0]) < 4
        ):
            raise ValueError("Invalid 0x262a clip counter payload.")
        definitions = [
            item for item in clip_list.items
            if isinstance(item, PTBlock) and item.content_type == 0x2629
        ]
        declared = struct.unpack_from("<I", clip_list.items[0], 0)[0]
        if declared != len(definitions):
            raise ValueError(
                f"Inconsistent 0x262a clip count: declared={declared}, "
                f"actual={len(definitions)}."
            )
        if clip_id < 0 or clip_id >= len(definitions):
            raise ValueError(f"Unknown clip ID {clip_id}.")
        return self._decode_audio_definition(definitions[clip_id])

    def _editable_audio_clip_info_by_id(self, clip_id):
        """Keep newly decoded Sync Point geometry out of unverified writers."""
        info = self._audio_clip_info_by_id(clip_id)
        if "sync_offset" in info:
            raise NotImplementedError(
                "Editing the audio Sync Point layout is not verified; "
                "this profile is supported for reading only."
            )
        return info

    def _validated_main_timeline_events(self, allow_anonymous=False):
        """Return validated direct events from the visible 0x1054 playlists."""
        playlists = self._validated_main_playlists(allow_anonymous=allow_anonymous)
        if not playlists:
            raise ValueError("No main track map (0x1054) found.")
        return self._timeline_events_from_playlists(playlists)

    @staticmethod
    def _timeline_events_from_playlists(playlists):
        """Inspect each event of an already validated main playlist list."""
        timeline_events = []
        for playlist, _, events in playlists:
            for event in events:
                event_payloads = [
                    child for child in event.items
                    if isinstance(child, PTBlock) and child.content_type == 0x104f
                ]
                if len(event_payloads) != 1:
                    raise ValueError("Invalid 0x1050 event structure.")
                b104f = event_payloads[0]
                if (
                    not b104f.items
                    or not isinstance(b104f.items[0], (bytes, bytearray))
                    or len(b104f.items[0]) < 16
                ):
                    raise ValueError("Invalid 0x104f event payload.")
                payload = b104f.items[0]
                timeline_events.append((playlist, event, b104f, payload))

        return timeline_events

    def _check_new_audio_ids(self, first, count, *, ignore_visible=False):
        """Never turn a dangling reference into an unintended placement.

        A Clip Bin append can affect every playlist, including hidden ones.
        Only relink has a dedicated, transactional purge of visible orphans.
        Do not remove events from other operations or confuse group/fade IDs
        with the audio namespace.
        """
        if not count:
            return
        if first + count > 0xffffffff:
            raise OverflowError("Audio Clip List count exceeds UInt32.")
        visible = ({id(e) for _, e, _, _ in self._validated_main_timeline_events()}
                   if ignore_visible else set())
        for root in self._content_root_items():
            if not isinstance(root, PTBlock):
                continue
            for event in root.get_all_blocks(0x1050):
                for child in event.items:
                    if not isinstance(child, PTBlock) or child.content_type != 0x104f:
                        continue
                    if (not child.items or not isinstance(child.items[0], (bytes, bytearray))
                            or len(child.items[0]) < 16):
                        raise ValueError("Invalid 0x104f event while checking new audio IDs.")
                    payload = child.items[0]
                    index = struct.unpack_from("<I", payload, 2)[0]
                    if id(event) in visible:
                        # Only the writer purges these. Check here that the
                        # same candidates are actually safe to remove.
                        if index >= first:
                            self._can_purge_audio_event(event, payload)
                        continue
                    if (first <= index < first + count
                            and self._audio_timeline_event_kind(event, payload, reading=True) == "audio"):
                        raise ValueError(f"New clip ID {index} would activate a dangling audio event.")

    @classmethod
    def _can_purge_audio_event(cls, event, payload):
        if cls._audio_timeline_event_kind(event, payload, reading=True) != "audio":
            return False
        cls._require_relink_event(event, payload)
        return True

    def _purge_dangling_audio_timeline_events(self, clip_count):
        """Remove audio-shaped events that cannot reference the Clip List.

        Premiere sessions have been observed to retain trailing audio events
        whose IDs are outside the current 0x262a range. A read must preserve
        them, but a relink appends one definition and could otherwise make one
        of those stale IDs point to the new media. This normalizer is private
        to a surrounding mutation transaction and records every removed block
        for the final 0x0002 pointer-table purge.
        """
        if isinstance(clip_count, bool) or not isinstance(clip_count, int):
            raise TypeError("clip_count must be an integer.")
        if clip_count < 0:
            raise ValueError("clip_count cannot be negative.")

        dangling_by_playlist = {}
        for playlist, event, _, payload in self._validated_main_timeline_events():
            if (struct.unpack_from("<I", payload, 2)[0] >= clip_count
                    and self._can_purge_audio_event(event, payload)):
                dangling_by_playlist.setdefault(id(playlist), (playlist, []))[1].append(
                    event
                )

        for playlist, dangling_events in dangling_by_playlist.values():
            header = bytearray(playlist.items[0])
            name_length = struct.unpack_from("<I", header, 0)[0]
            count_offset = 4 + name_length
            declared_events = struct.unpack_from("<I", header, count_offset)[0]
            if declared_events < len(dangling_events):
                raise ValueError("Invalid playlist count while purging dangling events.")
            for event in dangling_events:
                self._collect_offsets_recursive(event, self._removed_offsets)
                playlist.items.remove(event)
            struct.pack_into(
                "<I", header, count_offset, declared_events - len(dangling_events)
            )
            playlist.items[0] = header

    @staticmethod
    def _native_event_tail(event, payload):
        """Return the direct tail only for a verified 1050/104f envelope."""
        if (len(payload) != 35 or len(event.items) != 2
                or not isinstance(event.items[0], PTBlock)
                or event.items[0].content_type != 0x104f
                or event.items[0].block_type != 10
                or not isinstance(event.items[1], (bytes, bytearray))
                or len(event.items[1]) != event.block_type or event.block_type not in (2, 3)):
            return None
        return event.items[1]

    @classmethod
    def _is_fade_event(cls, event, payload):
        """In a native envelope the tail wins over the ambiguous +15 byte.

        Terminal fade-outs can carry 03 and the same ID as an audio clip.
        Conversely an audio event can carry 01. Neither the ordinal, mute
        status, nor position in the playlist distinguishes these cases.
        """
        if payload[15] not in (1, 3):
            return False
        tail = cls._native_event_tail(event, payload)
        if tail in (b"\x01\x01\x01", b"\x01\x01"):
            return True
        if tail in (b"\x00\x01\x01", b"\x00\x01"):
            return False
        return payload[15] == 1

    @classmethod
    def _audio_timeline_event_kind(cls, event, payload, *, reading=False):
        """Classify audio and Clip Group macros, never fade ordinals."""
        if payload[15] not in (1, 3) or cls._is_fade_event(event, payload):
            return None
        secondary_payload = b"".join(
            bytes(item) for item in event.items
            if isinstance(item, (bytes, bytearray))
        )
        if (reading and secondary_payload == b"\x00\x01"
                and cls._native_event_tail(event, payload) is not None):
            return "audio"
        if (secondary_payload == b"\x00\x01\x01"
                and payload[15:20] == b"\x03\xfe\xff\x01\x00"
                and cls._native_event_tail(event, payload) is not None):
            # Some producers retain the group discriminator at +18 but
            # emit the ordinary audio tail. Never rebind that ordinal to
            # an unrelated audio definition, even if both IDs exist.
            if not reading:
                raise ValueError("Editing this alternate Clip Group event is not verified.")
            return "clip_group"
        if payload[15] == 1 and not reading:
            raise ValueError("Editing this alternate audio event is not verified.")
        if not reading and len(payload) > 35 and payload[19:21] == b"\x01\x5a":
            raise ValueError("Editing a looped audio event is not verified.")
        if secondary_payload in (b"\x00\x01\x01", b"\x01\x01\x01"):
            return "audio"
        if secondary_payload == b"\x00\x00\x01":
            return "clip_group"
        raise ValueError("Unsupported audio event secondary payload.")

    def _validated_fade_geometry_list(self):
        """Return the unique, internally consistent root 0x2630 list."""
        geometry_roots = self._root_blocks(0x2630)
        if len(geometry_roots) != 1:
            raise ValueError("A unique fade geometry list (0x2630) is required.")
        geometry_root = geometry_roots[0]
        if (
            not geometry_root.items
            or not isinstance(geometry_root.items[0], (bytes, bytearray))
            or len(geometry_root.items[0]) < 4
        ):
            raise ValueError("Invalid 0x2630 fade geometry counter.")

        geometries = [
            item for item in geometry_root.items
            if isinstance(item, PTBlock) and item.content_type == 0x262f
        ]
        declared = struct.unpack_from("<I", geometry_root.items[0], 0)[0]
        if declared != len(geometries):
            raise ValueError(
                f"Inconsistent 0x2630 geometry count: declared={declared}, "
                f"actual={len(geometries)}."
            )
        if any(
            not geometry.items
            or not isinstance(geometry.items[0], (bytes, bytearray))
            for geometry in geometries
        ):
            raise ValueError("Invalid 0x262f fade geometry payload.")
        return geometry_root, geometries

    def _validated_fade_geometry_bindings(self, timeline_events=None, *, allow_unused=False):
        """Bind each fade event to the 0x262f index stored in 0x104f +2.

        Fade and audio events reuse the same four-byte field at +2, but they
        use different namespaces: audio values index 0x262a clip definitions,
        while fade values index the global 0x2630 geometry list.
        The observational reader may preserve unused catalogue entries.
        Writers retain the strict one-to-one contract by default; allowing
        unused entries does not allow repeated or out-of-range references.
        """
        if not isinstance(allow_unused, bool):
            raise TypeError("allow_unused must be a boolean.")
        if timeline_events is None:
            timeline_events = self._validated_main_timeline_events()
        fade_entries = [
            entry for entry in timeline_events if self._is_fade_event(entry[1], entry[3])
        ]
        has_geometry_root = bool(self._root_blocks(0x2630))
        if not fade_entries and not has_geometry_root:
            return None, [], []

        geometry_root, geometries = self._validated_fade_geometry_list()
        if not allow_unused and len(fade_entries) != len(geometries):
            raise ValueError("Fade event and 0x262f geometry counts do not match.")

        bindings = []
        used_geometry_ids = set()
        for entry in fade_entries:
            geometry_id = struct.unpack_from("<I", entry[3], 2)[0]
            if geometry_id >= len(geometries):
                raise ValueError(
                    f"Fade event references unknown geometry ID {geometry_id}."
                )
            if geometry_id in used_geometry_ids:
                raise ValueError(f"Duplicate fade geometry ID {geometry_id}.")
            used_geometry_ids.add(geometry_id)
            bindings.append((entry, geometry_id, geometries[geometry_id]))

        return geometry_root, geometries, bindings

    @staticmethod
    def _decode_compact_post_crossfade_length(payload):
        """Read the native UInt16 post-splice Equal Power profile, not write it."""
        if (len(payload) != 32
                or bytes(payload[:8]) != b"\x00\x00\x00\x00\x00\x20\x00\x00"
                or bytes(payload[10:12]) != b"\x01\x01"
                or bytes(payload[12:]) != bytes(20)):
            raise ValueError("Unsupported 0x262f compact Post Crossfade layout.")
        length = struct.unpack_from("<H", payload, 8)[0]
        if length == 0:
            raise ValueError("Compact Post Crossfade duration must be positive.")
        return length

    @staticmethod
    def _decode_variable_crossfade(payload):
        """Read only corroborated combinations of pre-cut and total widths."""
        profile = _VARIABLE_CROSSFADES.get(len(payload))
        if profile is None:
            raise ValueError("Unsupported 0x262f variable Crossfade layout.")
        selector, a, b = profile
        if (payload[:8] != bytes(5) + bytes([selector, 0, 0])
                or payload[8+a+b:10+a+b] != b"\x01\x01"):
            raise ValueError("Unsupported 0x262f variable Crossfade layout.")
        if selector in (0x11, 0x32) and payload[10+a+b:] != bytes(20):
            raise ValueError("Unsupported 0x262f variable Crossfade tail.")
        pre = int.from_bytes(payload[8:8+a], "little")
        length = int.from_bytes(payload[8+a:8+a+b], "little")
        if not 0 < pre <= length:
            raise ValueError("Invalid variable Crossfade extent.")
        return pre, length

    @staticmethod
    def _decode_fade_in_length(payload):
        """Read the usual UInt16 and the corroborated UInt24 fade-in."""
        if len(payload) == 22:
            return struct.unpack_from("<H", payload, 8)[0]
        if (len(payload) != 23 or payload[:8] != b"\x00\x00\x00\x00\x00\x30\x00\x00"
                or payload[11] != 3 or payload[12] not in (1, 2)
                or payload[13:] != bytes(10)):
            raise ValueError("Unsupported 0x262f UInt24 Fade In layout.")
        length = int.from_bytes(payload[8:11], "little")
        if not length:
            raise ValueError("Fade In duration must be positive.")
        return length

    @staticmethod
    def _decode_fade_out_length(payload):
        """Read legacy UInt16 or verified native repeated-UInt24 fade-outs."""
        if len(payload) in (26, 27):
            return struct.unpack_from("<H", payload, 8)[0]
        if len(payload) != 29 or payload[5] != 0x33 or payload[14] != 0x02:
            raise ValueError("Unsupported 0x262f UInt24 Fade Out layout.")
        length = int.from_bytes(payload[8:11], "little")
        repeated_length = int.from_bytes(payload[11:14], "little")
        if length != repeated_length:
            raise ValueError("Inconsistent 0x262f Fade Out durations.")
        if length == 0:
            raise ValueError("Fade Out duration must be positive.")
        return length

    def _fade_bindings_for_audio_placement(
        self, start_samples, length_samples, playlist, timeline_events=None
    ):
        """Return native fades touching one exact visible audio placement."""
        _, _, bindings = self._validated_fade_geometry_bindings(timeline_events)
        end_samples = start_samples + length_samples
        related = []
        for entry, geometry_id, geometry in bindings:
            if entry[0] is not playlist:
                continue
            if (
                not geometry.items
                or not isinstance(geometry.items[0], (bytes, bytearray))
            ):
                raise ValueError("Invalid 0x262f fade geometry payload.")
            geometry_length = len(geometry.items[0])
            anchor = self._event_anchor(entry[3])
            if geometry_length in _VARIABLE_CROSSFADES and anchor in (start_samples, end_samples):
                raise NotImplementedError(
                    f"Editing audio attached to a compact {geometry_length}-byte crossfade "
                    "is not verified."
                )
            is_related = (
                (geometry_length in (22, 23) and anchor == start_samples)
                or (geometry_length in (26, 27, 29) and anchor == end_samples)
                or (geometry_length == 34 and anchor in (start_samples, end_samples))
            )
            if is_related:
                related.append((entry, geometry_id, geometry))
        return related

    def delete_clip(self, clip_name):
        """Remove one unambiguous main-timeline audio placement, not its bin entry.

        Return the number of removed timeline events (1 for plain audio, 2
        with the verified single native UInt24 fade-out). Keep clip/media/gain
        definitions, tracks, WAVs and all surviving events unchanged. Attached
        crossfades, other fade profiles and fade-dictionary compaction are
        deliberately unsupported until separate native comparisons exist.
        Validate and stage all replacements/TOC removal metadata before any
        assignment; save separately. Native oracles and API output opening/
        native saves and final reopening confirmed.
        """
        if not isinstance(clip_name, str):
            raise TypeError("clip_name must be a string.")
        if not clip_name or "\x00" in clip_name:
            raise ValueError("clip_name must be non-empty and contain no NUL.")
        try:
            clip_name.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("clip_name must be valid UTF-8.") from exc
        if self.is_bigendian:
            raise ValueError("Clip deletion requires the verified little-endian profile.")
        clip_id = self._resolve_unique_clip_id(clip_name)
        entries = self._validated_main_timeline_events()
        audio = [entry for entry in entries
                 if self._audio_timeline_event_kind(entry[1], entry[3]) == "audio"]
        targets = [entry for entry in audio
                   if struct.unpack_from("<I", entry[3], 2)[0] == clip_id]
        if not targets:
            raise ValueError("Clip '%s' has no visible audio placement." % clip_name)
        if len(targets) != 1:
            raise ValueError("Clip '%s' has multiple visible placements; deletion is ambiguous." % clip_name)
        playlist, target, _, payload = targets[0]
        if len(payload) != 35:
            raise ValueError("Unsupported clip-deletion event payload length.")
        if payload[33] != 0:
            raise NotImplementedError("Deleting a clip linked to a crossfade is not supported safely.")
        start = self._event_anchor(payload)
        length = self._editable_audio_clip_info_by_id(clip_id)["length"]
        end = start + length
        if length <= 0 or end > 0xffffffffffffffff:
            raise ValueError("Invalid clip-deletion placement bounds.")
        geometry_root, geometries, bindings = self._validated_fade_geometry_bindings(entries)
        related = self._fade_bindings_for_audio_placement(start, length, playlist, entries)
        # An unrecognized/interior geometry might belong to this placement.
        # Do not interpret its absence from the edge-only association as safety.
        related_ids = {id(entry[1]) for entry, _, _ in related}
        for entry, _, geom in bindings:
            if entry[0] is not playlist:
                continue
            anchor = self._event_anchor(entry[3])
            if (len(geom.items[0]) not in (22, 26, 27, 29, 34)
                    or (start <= anchor <= end and id(entry[1]) not in related_ids)):
                raise ValueError("Unverified fade association for clip deletion.")
        removed = [target]
        geometry_replacement = None
        if related:
            if len(related) != 1 or len(geometries) != 1:
                raise NotImplementedError("Clip deletion with multiple fade geometries requires a native compaction reference.")
            entry, _, geom = related[0]
            if (len(geom.items) != 1 or len(geom.items[0]) != 29
                    or geom.block_type != 2):
                raise NotImplementedError("Clip deletion supports only the verified single UInt24 fade-out.")
            duration = self._decode_fade_out_length(geom.items[0])
            if duration > length:
                raise ValueError("Attached fade-out exceeds the deleted clip.")
            owners = []
            for item in audio:
                if item[0] is not playlist:
                    continue
                owner_info = self._audio_clip_info_by_id(
                    struct.unpack_from("<I", item[3], 2)[0]
                )
                owner_start = self._audio_placement_start(item[3], owner_info)
                if owner_start + owner_info["length"] == end:
                    owners.append(item)
            if len(owners) != 1:
                raise ValueError("Attached fade-out ownership is ambiguous.")
            if (len(entry[3]) != 35 or entry[3][15] != 0x01 or entry[3][33] != 0
                    or b"".join(bytes(i) for i in entry[1].items
                                if isinstance(i, (bytes, bytearray))) != b"\x01\x01\x01"
                    or geometry_root.block_type != 1 or len(geometry_root.items) != 2
                    or len(geometry_root.items[0]) != 4):
                raise ValueError("Unsupported single fade-out deletion structure.")
            removed.extend((entry[1], geom))
            geometry_replacement = [bytearray(4)]
        removed_events = {id(item) for item in removed if item.content_type == 0x1050}
        header = bytearray(playlist.items[0])
        count_offset = 4 + struct.unpack_from("<I", header, 0)[0]
        old_count = struct.unpack_from("<I", header, count_offset)[0]
        struct.pack_into("<I", header, count_offset, old_count - len(removed_events))
        replacement = [header, *[item for item in playlist.items[1:]
                                if id(item) not in removed_events]]
        offsets = list(getattr(self, "_removed_offsets", []))
        types = dict(getattr(self, "_removed_block_types", {}))
        new_offsets, new_types = [], {}
        for item in removed:
            self._collect_offsets_recursive(item, new_offsets)
            self._collect_offset_types_recursive(item, new_types)
        if new_offsets:
            tables = self._root_blocks(0x0002)
            if len(tables) != 1:
                raise ValueError("Clip deletion requires a unique 0x0002 pointer table.")
            table_payload = bytes(self._raw_0002_payload(tables[0]))
            if len(table_payload) < 2:
                raise ValueError("Truncated clip-deletion 0x0002 pointer table.")
            self._validate_0002_record_layout(table_payload)
        for offset, content_type in new_types.items():
            if offset in types and types[offset] != content_type:
                raise ValueError("Conflicting removed clip-event block types.")
            types[offset] = content_type
        offsets.extend(new_offsets)
        playlist.items = replacement
        if geometry_replacement is not None:
            geometry_root.items = geometry_replacement
        self._removed_offsets, self._removed_block_types = offsets, types
        return len(removed_events)

    def mute_clip(self, clip_name, mute=True):
        """Mute or unmute every visible audio placement of a clip.

        Fade geometry IDs can numerically collide with audio clip IDs, so only
        classified audio events (0x1050 -> 0x104f, excluding fades) in the main
        0x1054 playlists are eligible. Hidden group playlists are untouched.
        """
        if not isinstance(mute, bool):
            raise TypeError("mute must be a boolean.")

        region_id = self._resolve_unique_clip_id(clip_name)
        targets = []
        for _, event, b104f, payload in self._validated_main_timeline_events():
            if self._audio_timeline_event_kind(event, payload) != "audio":
                continue
            placed_id = struct.unpack_from("<I", payload, 2)[0]
            if placed_id == region_id:
                targets.append(b104f)

        if not targets:
            raise ValueError(f"Clip '{clip_name}' has no visible audio placement.")

        for b104f in targets:
            payload = bytearray(b104f.items[0])
            payload[0] = 0x01 if mute else 0x00
            b104f.items[0] = payload

        return len(targets)

    def move_clip(self, clip_name, hh, mm, ss, ff):
        """Move one unambiguous visible audio placement to an absolute TC.

        The public signature cannot identify one occurrence when the same clip
        is placed multiple times. Such sessions, and clips with native fades,
        are rejected instead of collapsing related events onto one timestamp.
        """
        components = (hh, mm, ss, ff)
        if any(isinstance(value, bool) or not isinstance(value, int) for value in components):
            raise TypeError("Timecode components must be integers.")
        if hh < 0 or mm < 0 or mm > 59 or ss < 0 or ss > 59 or ff < 0:
            raise ValueError("Invalid target timecode components.")

        engine = TimecodeEngine(self.sample_rate, self.frame_rate_enum)
        _, is_drop_frame = engine.get_frame_rate()
        nominal_fps = engine._nominal_fps()
        if ff >= nominal_fps:
            raise ValueError(f"Frame component must be below {nominal_fps}.")
        if is_drop_frame and mm % 10 != 0 and ss == 0 and ff < engine._drop_frame_count():
            raise ValueError("Target timecode falls on a dropped frame number.")

        target_samples = engine.timecode_to_samples(hh, mm, ss, ff)
        clip_id = self._resolve_unique_clip_id(clip_name)
        return self._move_audio_placement(clip_name, {clip_id}, None, target_samples, None)

    def move_clip_samples(self, clip_name, from_samples, to_samples, *, track=None, clip_id=None):
        """Move one main Audio placement, using exact sample positions.

        Repeated names and placements are allowed only if the source is
        unique after applying the optional track name and Audio clip_id.
        Keep the source in its playlist. No fade, group or Sync Point edits.
        """
        if not isinstance(clip_name, str) or not clip_name or "\0" in clip_name:
            raise ValueError("clip_name must be a non-empty string without NUL.")
        for value in (from_samples, to_samples):
            if not isinstance(value, int) or isinstance(value, bool):
                raise TypeError("Clip positions must be integer samples.")
            if not 0 <= value < _TICK_ANCHOR_FLAG:
                raise ValueError("Clip positions must be unflagged sample offsets.")
        if track is not None and (not isinstance(track, str) or not track or "\0" in track):
            raise ValueError("track must be a non-empty playlist name.")
        if clip_id is not None and (isinstance(clip_id, bool) or not isinstance(clip_id, int)):
            raise TypeError("clip_id must be an Audio definition index.")
        ids = {i for i, (_, name) in enumerate(self._audio_name_entries())
               if name == clip_name and (clip_id is None or i == clip_id)}
        if not ids:
            raise ValueError("No Audio definition matches the requested clip name and ID.")
        return self._move_audio_placement(clip_name, ids, from_samples, to_samples, track)

    def _move_audio_placement(self, clip_name, ids, source, target_samples, track):
        if not 0 <= target_samples < _TICK_ANCHOR_FLAG:
            raise ValueError("Target is outside the unflagged sample range.")
        playlists = self._validated_main_playlists()
        if not playlists:
            raise ValueError("No main track map (0x1054) found.")
        names = {id(pl): name for pl, name, _ in playlists}
        timeline_events = self._timeline_events_from_playlists(playlists)
        placements = []
        infos = {}
        for entry in timeline_events:
            pl, event, _, payload = entry
            if track is not None and names[id(pl)] != track:
                continue
            if self._audio_timeline_event_kind(event, payload) != "audio":
                continue
            region_id = struct.unpack_from("<I", payload, 2)[0]
            if region_id not in ids:
                continue
            if region_id not in infos:
                infos[region_id] = self._audio_clip_info_by_id(region_id)
            info = infos[region_id]
            if source is None or self._audio_placement_start(payload, info) == source:
                placements.append((entry, info))
        if not placements:
            raise ValueError(f"Clip '{clip_name}' has no visible audio placement.")
        if len(placements) != 1:
            raise ValueError(
                f"Clip '{clip_name}' has multiple visible placements; "
                "the move target is ambiguous."
            )

        (target_playlist, target_event, target_b104f, target_original_payload), clip_info = placements[0]
        if "sync_offset" in clip_info:
            raise NotImplementedError("Editing the audio Sync Point layout is not verified; "
                                      "this profile is supported for reading only.")
        original_start = self._event_anchor(target_original_payload)
        # Sorting raw sample and musical timestamps together would corrupt
        # the placement order. Check the target playlist before any write.
        for pl, _, _, data in timeline_events:
            if pl is target_playlist:
                self._event_anchor(data)
        has_fade_events = any(self._is_fade_event(e, p) for _, e, _, p in timeline_events)
        if has_fade_events:
            clip_length = clip_info["length"]
            related_fades = self._fade_bindings_for_audio_placement(
                original_start, clip_length, target_playlist, timeline_events
            )
        else:
            related_fades = []
        if related_fades:
            raise NotImplementedError(
                "Moving a clip with attached fades is not supported safely yet."
            )
        if target_samples == original_start:
            return 1
        if has_fade_events and self._fade_bindings_for_audio_placement(
                target_samples, clip_info["length"], target_playlist, timeline_events):
            raise ValueError("The destination would make a fade association ambiguous.")

        target_payload = bytearray(target_b104f.items[0])
        struct.pack_into("<Q", target_payload, 7, target_samples)

        # Keep the direct 0x1050 slots chronological while preserving every
        # raw/non-event item at its exact position in the playlist.
        event_slots = [
            index for index, item in enumerate(target_playlist.items)
            if isinstance(item, PTBlock) and item.content_type == 0x1050
        ]

        def event_timestamp(event):
            if event is target_event:
                return target_samples
            b104f = next(
                child for child in event.items
                if isinstance(child, PTBlock) and child.content_type == 0x104f
            )
            return struct.unpack_from("<Q", b104f.items[0], 7)[0]

        sorted_events = sorted(
            (target_playlist.items[index] for index in event_slots),
            key=event_timestamp,
        )
        target_b104f.items[0] = target_payload
        for index, event in zip(event_slots, sorted_events):
            target_playlist.items[index] = event

        return 1

    def rename_clip(self, old_name, new_name):
        """Rename one uniquely identified audio clip definition."""
        if not isinstance(old_name, str):
            raise TypeError("Old clip name must be a string.")
        if not old_name:
            raise ValueError("Old clip name must be non-empty.")
        if "\x00" in old_name:
            raise ValueError("Old clip name cannot contain a NUL character.")
        if not isinstance(new_name, str):
            raise TypeError("New clip name must be a string.")
        if not new_name:
            raise ValueError("New clip name must be non-empty.")
        if "\x00" in new_name:
            raise ValueError("New clip name cannot contain a NUL character.")

        try:
            name_bytes = new_name.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("New clip name must be valid UTF-8.") from exc
        if len(name_bytes) > 0xFFFFFFFF:
            raise ValueError("New clip name is too long for the PTX format.")

        entries = self._audio_name_entries()
        target_id = self._resolve_unique_clip_id(old_name, entries)
        if any(i != target_id and name == new_name for i, (_, name) in enumerate(entries)):
            raise ValueError(f"Clip name '{new_name}' already exists in the session.")
        target = entries[target_id][0]
        target.items[0] = self._renamed_clip_payload(target, name_bytes)
        return 1

    @staticmethod
    def _renamed_clip_payload(target, name_bytes):
        payload = target.items[0]
        start = 4 + struct.unpack_from("<I", payload)[0]
        if len(name_bytes) + 4 + len(payload) - start > 0xffffffff - 2:
            raise OverflowError("Renamed clip exceeds the PTX block size.")
        return bytearray(struct.pack("<I", len(name_bytes)) + name_bytes + payload[start:])

    def make_clip_names_unique(self):
        """Number duplicate Audio definitions, preserving .A1 etc. channel suffixes.

        Keep the first name in catalog order, reserve existing names before
        assigning any suffix, and return (clip_id, old_name, new_name) tuples.
        No media, group, playlist or file name is changed.
        """
        import re

        if not self._root_blocks(0x262a):
            return []
        entries = self._audio_name_entries()
        reserved = {name.casefold() for _, name in entries}
        next_number = {}
        plans = []
        renamed = []
        for index, (target, name) in enumerate(entries):
            if not name:
                continue
            if name not in next_number:
                next_number[name] = 1
                continue
            if "\0" in name:
                raise ValueError("Embedded NUL in duplicate clip name.")
            match = re.search(r"\.[Aa][0-9]+\Z", name)
            base, suffix = (name[:match.start()], match.group()) if match else (name, "")
            number = next_number[name]
            while True:
                candidate = f"{base}-{number:02d}{suffix}"
                number += 1
                if candidate.casefold() not in reserved:
                    break
            reserved.add(candidate.casefold())
            next_number[name] = number
            plans.append((target, self._renamed_clip_payload(target, candidate.encode("utf-8"))))
            renamed.append((index, name, candidate))
        for target, payload in plans:
            target.items[0] = payload
        return renamed

    def _serialize_fixed_record_items(self, items, error_message):
        """Reassemble raw bytes that may contain a falsely parsed empty block."""
        payload = bytearray()
        for item in items:
            if isinstance(item, PTBlock):
                serialized, _ = item.to_bytes(self.is_bigendian, 0)
                payload.extend(serialized)
            elif isinstance(item, (bytes, bytearray)):
                payload.extend(item)
            else:
                raise ValueError(error_message)
        return payload

    def _validated_2629_fixed_records(self, definition):
        """Reassemble the two fixed records around the 0x4403 child."""
        if not isinstance(definition, PTBlock) or definition.content_type != 0x2629:
            raise ValueError("A 0x2629 clip definition is required.")
        name_positions = [
            index for index, item in enumerate(definition.items)
            if isinstance(item, PTBlock) and item.content_type == 0x2628
        ]
        metadata_positions = [
            index for index, item in enumerate(definition.items)
            if isinstance(item, PTBlock) and item.content_type == 0x4403
        ]
        if len(name_positions) != 1 or len(metadata_positions) != 1:
            raise ValueError("Invalid 0x2629 fixed-record structure.")
        name_position = name_positions[0]
        metadata_position = metadata_positions[0]
        if metadata_position <= name_position + 1:
            raise ValueError("Invalid 0x2629 fixed-record ordering.")

        identity_start = name_position + 1
        identity_end = metadata_position
        media_start = metadata_position + 1
        media_end = len(definition.items)
        identity = self._serialize_fixed_record_items(
            definition.items[identity_start:identity_end],
            "Invalid item in a 0x2629 fixed record.",
        )
        media = self._serialize_fixed_record_items(
            definition.items[media_start:media_end],
            "Invalid item in a 0x2629 fixed record.",
        )
        if len(identity) != 48 or len(media) != 104:
            raise ValueError(
                "A verified 48-byte identity and 104-byte media record are required."
            )
        return (
            (identity_start, identity_end, identity),
            (media_start, media_end, media),
        )

    def _validated_audio_import_template(self):
        """Return the native structures required by template-based audio import."""
        if self.sample_rate != 48_000 or self.frame_rate_enum != 0x09:
            raise ValueError(
                "Audio-import template must use 48 kHz and frame-rate enum "
                "0x09 (23.976)."
            )

        playlists = self._validated_main_playlists()
        playlist_names = [name for _, name, _ in playlists]
        if not playlist_names:
            raise ValueError("Audio-import template requires at least one track.")
        if len(set(playlist_names)) != len(playlist_names):
            raise ValueError("Audio-import template track names must be unique.")
        if any(events for _, _, events in playlists):
            raise ValueError(
                "Audio-import template playlists must contain no timeline events."
            )
        all_timeline_events = [
            event
            for root in self._content_root_items()
            if isinstance(root, PTBlock)
            for event in root.get_all_blocks(0x1050)
        ]
        if all_timeline_events:
            raise ValueError(
                "Audio-import template must contain no visible or hidden "
                "timeline events."
            )

        clip_lists = self._root_blocks(0x262A)
        if len(clip_lists) != 1:
            raise ValueError("Audio-import template requires one 0x262a clip list.")
        clip_list = clip_lists[0]
        definitions = [
            item for item in clip_list.items
            if isinstance(item, PTBlock) and item.content_type == 0x2629
        ]
        if (
            not clip_list.items
            or not isinstance(clip_list.items[0], (bytes, bytearray))
            or len(clip_list.items[0]) < 4
            or struct.unpack_from("<I", clip_list.items[0], 0)[0] != 1
            or len(definitions) != 1
        ):
            raise ValueError(
                "Audio-import template must contain exactly one imported "
                "prototype clip."
            )
        prototype_definition = definitions[0]
        name_blocks = [
            item for item in prototype_definition.items
            if isinstance(item, PTBlock) and item.content_type == 0x2628
        ]
        if (
            len(name_blocks) != 1
            or not name_blocks[0].items
            or not isinstance(name_blocks[0].items[0], (bytes, bytearray))
        ):
            raise ValueError("Invalid audio-import prototype 0x2628 definition.")
        prototype_payload = name_blocks[0].items[0]
        if len(prototype_payload) < 4:
            raise ValueError("Truncated audio-import prototype 0x2628 definition.")
        prototype_name_length = struct.unpack_from("<I", prototype_payload, 0)[0]
        attributes = 4 + prototype_name_length
        profile = next(
            (
                candidate for candidate in _AUDIO_IMPORT_TEMPLATE_PROFILES
                if prototype_payload[attributes:attributes + 5]
                == candidate["clip_prefix"]
            ),
            None,
        )
        if profile is None:
            raise ValueError(
                "Audio-import template uses an unsupported imported-parent "
                "0x2628 profile."
            )
        clip_length_end = (
            attributes + profile["clip_length_offset"]
            + profile["clip_length_width"]
        )
        time_reference_offsets = profile["clip_time_reference_offsets"]
        if (
            clip_length_end > len(prototype_payload)
            or any(
                attributes + offset + 4 > len(prototype_payload)
                for offset in time_reference_offsets
            )
        ):
            raise ValueError(
                "Truncated audio-import prototype imported-parent profile."
            )
        prototype_length = int.from_bytes(
            prototype_payload[
                attributes + profile["clip_length_offset"]:clip_length_end
            ],
            "little",
        )
        prototype_time_references = [
            struct.unpack_from("<I", prototype_payload, attributes + offset)[0]
            for offset in time_reference_offsets
        ]
        if not prototype_length or len(set(prototype_time_references)) != 1:
            raise ValueError(
                "Inconsistent audio-import prototype imported-parent timing."
            )
        _, (_, _, prototype_media_link) = self._validated_2629_fixed_records(
            prototype_definition
        )
        if struct.unpack_from("<I", prototype_media_link, 96)[0] != 0:
            raise ValueError(
                "Audio-import prototype clip must reference media index zero."
            )

        catalog, entries, name_block, names, _ = (
            self._validated_physical_audio_catalog()
        )
        if len(entries) != 1 or len(names) != 1:
            raise ValueError(
                "Audio-import template must contain exactly one imported "
                "prototype medium."
            )
        prototype_media = entries[0]
        media_info_blocks = [
            item for item in prototype_media.items
            if isinstance(item, PTBlock) and item.content_type == 0x1001
        ]
        detail_blocks = [
            item for item in prototype_media.items
            if isinstance(item, PTBlock) and item.content_type == 0x2106
        ]
        if len(media_info_blocks) != 1 or len(detail_blocks) != 1:
            raise ValueError("Invalid audio-import prototype 0x1003 medium.")
        media_info = self._serialize_fixed_record_items(
            media_info_blocks[0].items,
            "Invalid audio-import prototype 0x1001 format record.",
        )
        if (
            len(media_info) != profile["media_info_length"]
            or struct.unpack_from("<I", media_info, 0)[0] != 48_000
            or media_info[4] != 1
            or media_info[5] != 32
            or media_info[
                profile["media_zero_offset"]:
                profile["media_zero_offset"] + profile["media_zero_length"]
            ] != b"\x00" * profile["media_zero_length"]
            or media_info[profile["media_float_code_offset"]] != 0x03
        ):
            raise ValueError(
                "Audio-import template must use the selected mono 48 kHz "
                "float 0x1001 profile."
            )
        media_length_start = profile["media_length_offset"]
        media_length_end = media_length_start + profile["media_length_width"]
        if int.from_bytes(
            media_info[media_length_start:media_length_end], "little"
        ) != prototype_length:
            raise ValueError(
                "Audio-import prototype 0x1001 and 0x2628 lengths differ."
            )
        detail = detail_blocks[0]
        detail_headers = [
            item for item in detail.items
            if (
                isinstance(item, (bytes, bytearray))
                and len(item) == profile["detail_header_length"]
            )
        ]
        detail_tails = [
            item for item in detail.items
            if (
                isinstance(item, (bytes, bytearray))
                and len(item) == profile["detail_tail_length"]
            )
        ]
        if len(detail_headers) != 1 or len(detail_tails) != 1:
            raise ValueError(
                "Audio-import prototype does not match the selected 0x2106 "
                "profile."
            )
        header_time_reference = struct.unpack_from(
            "<I", detail_headers[0], profile["detail_time_reference_offset"]
        )[0]
        if header_time_reference != prototype_time_references[0]:
            raise ValueError(
                "Audio-import prototype 0x2106 and 0x2628 time references "
                "differ."
            )

        return {
            "profile": profile,
            "playlists": {name: playlist for playlist, name, _ in playlists},
            "clip_list": clip_list,
            "prototype_definition": prototype_definition,
            "catalog": catalog,
            "name_block": name_block,
            "prototype_media": prototype_media,
        }

    def validate_audio_import_template(self):
        """Describe a supported builder template without changing the session."""
        template = self._validated_audio_import_template()
        return {
            "profile": template["profile"]["name"],
            "tracks": list(template["playlists"]),
        }

    def _configure_imported_audio_media_entry(
        self, media_entry, metadata, media_index, filetime, profile
    ):
        """Patch one cloned native media record for a validated source WAV."""
        import uuid

        if (
            not media_entry.items
            or not isinstance(media_entry.items[0], (bytes, bytearray))
            or len(media_entry.items[0]) != 4
        ):
            raise ValueError("Invalid audio-import prototype media ordinal.")
        ordinal = bytearray(media_entry.items[0])
        struct.pack_into("<I", ordinal, 0, media_index + 1)
        media_entry.items[0] = ordinal

        media_info_blocks = [
            item for item in media_entry.items
            if isinstance(item, PTBlock) and item.content_type == 0x1001
        ]
        detail_blocks = [
            item for item in media_entry.items
            if isinstance(item, PTBlock) and item.content_type == 0x2106
        ]
        if len(media_info_blocks) != 1 or len(detail_blocks) != 1:
            raise ValueError("Invalid audio-import media clone structure.")

        media_info_block = media_info_blocks[0]
        media_info = self._serialize_fixed_record_items(
            media_info_block.items,
            "Invalid audio-import media-clone 0x1001 record.",
        )
        if len(media_info) != profile["media_info_length"]:
            raise ValueError("Invalid audio-import media-clone 0x1001 size.")
        maximum_length = (1 << (8 * profile["media_length_width"])) - 1
        if metadata["length_samples"] > maximum_length:
            raise ValueError(
                f"Audio-import profile {profile['name']!r} supports clips of "
                f"at most {maximum_length} samples."
            )
        length_start = profile["media_length_offset"]
        length_end = length_start + profile["media_length_width"]
        media_info[length_start:length_end] = metadata["length_samples"].to_bytes(
            profile["media_length_width"], "little"
        )
        media_info_block.items = [media_info]

        detail = detail_blocks[0]
        detail_headers = [
            (index, item) for index, item in enumerate(detail.items)
            if (
                isinstance(item, (bytes, bytearray))
                and len(item) == profile["detail_header_length"]
            )
        ]
        detail_tails = [
            (index, item) for index, item in enumerate(detail.items)
            if (
                isinstance(item, (bytes, bytearray))
                and len(item) == profile["detail_tail_length"]
            )
        ]
        if len(detail_headers) != 1 or len(detail_tails) != 1:
            raise ValueError("Invalid audio-import media-clone 0x2106 layout.")
        header_index, header_raw = detail_headers[0]
        header = bytearray(header_raw)
        struct.pack_into("<Q", header, profile["detail_filetime_offset"], filetime)
        struct.pack_into(
            "<I",
            header,
            profile["detail_time_reference_offset"],
            metadata["bwf_time_reference"],
        )
        struct.pack_into(
            "<Q",
            header,
            profile["detail_previous_filetime_offset"],
            max(0, filetime - 10_000_000),
        )
        uuid_offset = profile["detail_uuid_offset"]
        header[uuid_offset:uuid_offset + 16] = uuid.uuid4().bytes
        detail.items[header_index] = header

        tail_index, tail_raw = detail_tails[0]
        tail = bytearray(tail_raw)
        tail[18:50] = metadata["umid"][:32]
        detail.items[tail_index] = tail

    def _configure_imported_audio_clip_definition(
        self, definition, metadata, media_index, profile
    ):
        """Patch one cloned native parent definition and its physical link."""
        import uuid

        identity_span, media_span = self._validated_2629_fixed_records(definition)
        identity_start, identity_end, identity_raw = identity_span
        media_start, media_end, media_raw = media_span

        identity = bytearray(identity_raw)
        struct.pack_into("<I", identity, 0, media_index)
        identity[23:39] = uuid.uuid4().bytes

        media_link = bytearray(media_raw)
        struct.pack_into("<I", media_link, 96, media_index)
        # Replace the later span first. Either fixed record may contain bytes
        # that the generic parser represented as a false empty PTBlock; in
        # that case normalizing the identity first would shift the saved media
        # indices and append a second 104-byte record instead of replacing it.
        definition.items[media_start:media_end] = [media_link]
        definition.items[identity_start:identity_end] = [identity]

        name_blocks = [
            item for item in definition.items
            if isinstance(item, PTBlock) and item.content_type == 0x2628
        ]
        if (
            len(name_blocks) != 1
            or not name_blocks[0].items
            or not isinstance(name_blocks[0].items[0], (bytes, bytearray))
        ):
            raise ValueError("Invalid audio-import clip-clone 0x2628 definition.")
        name_block = name_blocks[0]
        source_payload = name_block.items[0]
        source_name_length = struct.unpack_from("<I", source_payload, 0)[0]
        source_attributes = 4 + source_name_length
        source_length_end = (
            source_attributes + profile["clip_length_offset"]
            + profile["clip_length_width"]
        )
        if (
            source_length_end > len(source_payload)
            or source_payload[source_attributes:source_attributes + 5]
            != profile["clip_prefix"]
            or any(
                source_attributes + offset + 4 > len(source_payload)
                for offset in profile["clip_time_reference_offsets"]
            )
        ):
            raise ValueError(
                "Invalid audio-import clip-clone imported-parent layout."
            )
        source_tail = source_payload[source_attributes:]
        clip_name = metadata["clip_name"].encode("utf-8")
        payload = bytearray(struct.pack("<I", len(clip_name)) + clip_name)
        payload.extend(source_tail)
        attributes = 4 + len(clip_name)
        maximum_length = (1 << (8 * profile["clip_length_width"])) - 1
        if metadata["length_samples"] > maximum_length:
            raise ValueError(
                f"Audio-import profile {profile['name']!r} supports clips of "
                f"at most {maximum_length} samples."
            )
        length_start = attributes + profile["clip_length_offset"]
        length_end = length_start + profile["clip_length_width"]
        payload[length_start:length_end] = metadata["length_samples"].to_bytes(
            profile["clip_length_width"], "little"
        )
        for offset in profile["clip_time_reference_offsets"]:
            struct.pack_into(
                "<I", payload, attributes + offset, metadata["bwf_time_reference"]
            )
        name_block.items = [payload]

    def _replace_imported_audio_catalog_filenames(self, name_block, filenames):
        """Replace the prototype filename record and rebuild native counters."""
        if not filenames:
            raise ValueError("Audio-import filename catalog cannot be empty.")
        payload = bytearray(name_block.items[0])
        current_names, insertion_offset = self._decode_1004_filename_payload(
            payload
        )
        if len(current_names) != 1:
            raise ValueError(
                "Audio-import template filename catalog must contain one prototype."
            )
        counter_offsets = self._decode_1004_catalog_trailer(
            payload, insertion_offset, 1
        )
        folder_length = struct.unpack_from("<I", payload, 9)[0]
        records_start = 13 + folder_length + 4
        record_suffix = bytes(payload[insertion_offset - 4:insertion_offset])
        if record_suffix not in (b"EVAW", b"\x00" * 4):
            raise ValueError("Invalid audio-import template WAV filename suffix.")

        prefix = bytearray(payload[:records_start])
        trailer = bytearray(payload[insertion_offset:])
        count = len(filenames)
        depth = len(counter_offsets)
        struct.pack_into("<I", prefix, 0, count + depth + 2)
        struct.pack_into("<I", prefix, 5, count + depth + 1)
        for index, absolute_offset in enumerate(counter_offsets, start=1):
            relative_offset = absolute_offset - insertion_offset
            struct.pack_into("<I", trailer, relative_offset, count + index)

        records = bytearray()
        for filename in filenames:
            encoded = filename.encode("utf-8")
            records.extend(b"\x02\x00\x00\x00\x00")
            records.extend(struct.pack("<I", len(encoded)))
            records.extend(encoded)
            records.extend(record_suffix)
        name_block.items = [prefix + records + trailer]

    def _append_imported_audio_event(self, playlist, clip_id, start_samples):
        """Append one native audio event with the supplied ID and timestamp."""
        if (
            not playlist.items
            or not isinstance(playlist.items[0], (bytes, bytearray))
            or len(playlist.items[0]) < 8
        ):
            raise ValueError("Invalid audio-import playlist header.")
        header = bytearray(playlist.items[0])
        name_length = struct.unpack_from("<I", header, 0)[0]
        count_offset = 4 + name_length
        header_end = count_offset + 4
        if header_end > len(header):
            raise ValueError("Truncated audio-import playlist event counter.")
        current_events = [
            item for item in playlist.items
            if isinstance(item, PTBlock) and item.content_type == 0x1050
        ]
        current_count = struct.unpack_from("<I", header, count_offset)[0]
        if current_count != len(current_events):
            raise ValueError("Inconsistent audio-import playlist event count.")

        inline_trailer = header[header_end:]
        if inline_trailer:
            if current_events:
                raise ValueError(
                    "Unsupported inline trailer in a populated audio-import playlist."
                )
            playlist.items[0] = header[:header_end]
            playlist.items.append(bytearray(inline_trailer))
            header = bytearray(playlist.items[0])

        for item in playlist.items[1:]:
            if isinstance(item, PTBlock) and item.content_type != 0x1050:
                raise ValueError(
                    "Unsupported non-audio block in an audio-import playlist."
                )
            if not isinstance(item, (PTBlock, bytes, bytearray)):
                raise ValueError("Invalid audio-import playlist item.")

        payload = bytearray(35)
        struct.pack_into("<I", payload, 2, clip_id)
        struct.pack_into("<Q", payload, 7, start_samples)
        payload[15] = 0x03
        payload[16:22] = b"\xfe\xff\x00\x00\x00\x00"
        payload[22:30] = b"\xff" * 8
        payload_block = PTBlock(0x0A, 0x104F, 37)
        payload_block.items = [payload]
        event = PTBlock(0x03, 0x1050, 49)
        event.items = [payload_block, bytearray(b"\x00\x01\x01")]

        insert_at = 1
        for index, item in enumerate(playlist.items[1:], start=1):
            if isinstance(item, PTBlock) and item.content_type == 0x1050:
                insert_at = index + 1
            else:
                break
        playlist.items.insert(insert_at, event)
        struct.pack_into("<I", header, count_offset, current_count + 1)
        playlist.items[0] = header

    def _populate_audio_import_template(self, prepared, template=None):
        """Replace one validated prototype with caller-ordered audio media."""
        import time

        if not prepared:
            raise ValueError("At least one prepared audio source is required.")
        if template is None:
            template = self._validated_audio_import_template()
        profile = template["profile"]
        unknown_tracks = [
            item["track"] for item in prepared
            if item["track"] not in template["playlists"]
        ]
        if unknown_tracks:
            raise ValueError(
                f"Audio-import target track not found in template: "
                f"{unknown_tracks[0]!r}."
            )
        # Validate priority preservation before touching prototypes/catalogs.
        event_placements = _chronological_audio_import_placements(prepared)
        media_template = copy.deepcopy(template["prototype_media"])
        definition_template = copy.deepcopy(template["prototype_definition"])
        base_filetime = _WINDOWS_FILETIME_EPOCH + time.time_ns() // 100

        media_entries = []
        definitions = []
        for index, metadata in enumerate(prepared):
            if index == 0:
                media_entry = template["prototype_media"]
                definition = template["prototype_definition"]
            else:
                media_entry = copy.deepcopy(media_template)
                definition = copy.deepcopy(definition_template)
                self._wipe_offsets_recursive(media_entry)
                self._wipe_offsets_recursive(definition)
            self._configure_imported_audio_media_entry(
                media_entry, metadata, index, base_filetime + index, profile
            )
            self._configure_imported_audio_clip_definition(
                definition, metadata, index, profile
            )
            media_entries.append(media_entry)
            definitions.append(definition)

        catalog = template["catalog"]
        media_positions = [
            index for index, item in enumerate(catalog.items)
            if isinstance(item, PTBlock) and item.content_type == 0x1003
        ]
        if len(media_positions) != 1:
            raise ValueError(
                "Audio-import template media insertion point is ambiguous."
            )
        media_position = media_positions[0]
        catalog.items[media_position:media_position + 1] = media_entries
        catalog_count = bytearray(catalog.items[0])
        struct.pack_into("<I", catalog_count, 0, len(media_entries))
        catalog.items[0] = catalog_count
        self._replace_imported_audio_catalog_filenames(
            template["name_block"],
            [item["physical_filename"] for item in prepared],
        )

        clip_list = template["clip_list"]
        definition_positions = [
            index for index, item in enumerate(clip_list.items)
            if isinstance(item, PTBlock) and item.content_type == 0x2629
        ]
        if len(definition_positions) != 1:
            raise ValueError(
                "Audio-import template clip insertion point is ambiguous."
            )
        definition_position = definition_positions[0]
        clip_list.items[
            definition_position:definition_position + 1
        ] = definitions
        clip_count = bytearray(clip_list.items[0])
        struct.pack_into("<I", clip_count, 0, len(definitions))
        clip_list.items[0] = clip_count

        playlists = template["playlists"]
        for clip_id, metadata in event_placements:
            self._append_imported_audio_event(
                playlists[metadata["track"]],
                clip_id,
                metadata["start_samples"],
            )

        return [
            {
                "order": item["order"],
                "source_path": item["source_path"],
                "physical_filename": item["physical_filename"],
                "clip_name": item["clip_name"],
                "track": item["track"],
                "bwf_time_reference": item["bwf_time_reference"],
                "start_samples": item["start_samples"],
                "length_samples": item["length_samples"],
                "end_samples": item["end_samples"],
            }
            for item in prepared
        ]

    def import_audio(self, track_name, audio_path, start_samples,
                     prototype_clip_name, clip_name=None):
        """Append one full native mono PCM24/48k WAV, returning its clip ID.

        The caller first places the WAV under this session's ``Audio Files``.
        This method reads it but never copies, changes or saves any file. An
        explicit existing parent supplies the verified native PTX geometry;
        arbitrary WAVs and float32 builder templates are not accepted here.
        All preparation and validation precede changes to the current tree.
        """
        import time

        audio_path = os.path.realpath(os.path.abspath(
            _coerce_string_path(audio_path, "audio_path")
        ))
        filename = os.path.basename(audio_path)
        if clip_name is None:
            clip_name = os.path.splitext(filename)[0]
        for label, value in (("track_name", track_name),
                             ("prototype_clip_name", prototype_clip_name),
                             ("clip_name", clip_name), ("filename", filename)):
            if not isinstance(value, str):
                raise TypeError(f"{label} must be a string.")
            if not value or "\x00" in value:
                raise ValueError(f"{label} must be non-empty and NUL-free.")
            try:
                encoded = value.encode("utf-8", "strict")
            except UnicodeEncodeError as exc:
                raise ValueError(f"{label} must be valid UTF-8.") from exc
            if len(encoded) > 0xFFFFFFFF:
                raise OverflowError(f"{label} exceeds the UInt32 name-length field.")
        if isinstance(start_samples, bool) or not isinstance(start_samples, int):
            raise TypeError("start_samples must be an integer.")
        if not 0 <= start_samples <= 0xFFFFFFFFFFFFFFFF:
            raise ValueError("start_samples must fit UInt64.")
        if self.is_bigendian or self.sample_rate != 48000 or self.frame_rate_enum != 0x09:
            raise NotImplementedError("Import requires the verified little-endian 48k/23.976 profile.")
        folder = os.path.realpath(os.path.join(os.path.dirname(self.file_path), "Audio Files"))
        if os.path.normcase(os.path.dirname(audio_path)) != os.path.normcase(folder):
            raise ValueError("Place the imported WAV in this session's Audio Files directory first.")
        if os.path.splitext(filename)[1].lower() != ".wav":
            raise ValueError("Import requires a .wav filename.")
        metadata = _inspect_pcm24_import_wave(audio_path)
        metadata["clip_name"] = clip_name
        if start_samples + metadata["length_samples"] > 0xFFFFFFFFFFFFFFFF:
            raise OverflowError("Imported placement end exceeds UInt64.")

        def direct(container, content_type):
            return [x for x in container.items
                    if isinstance(x, PTBlock) and x.content_type == content_type]

        def single(container, content_type):
            found = direct(container, content_type)
            if len(found) != 1:
                raise ValueError(f"Import requires one direct {content_type:#06x} block.")
            return found[0]

        playlists = self._validated_main_playlists()
        targets = [p for p, name, _ in playlists if name == track_name]
        if len(targets) != 1:
            raise ValueError("Import target track must be unique and present.")
        target = targets[0]
        # No dissolving groups or adapting fade/event variants at insertion.
        for event in direct(target, 0x1050):
            payload = single(event, 0x104f)
            if (event.block_type != 3 or payload.block_type != 10
                or len(event.items) != 2 or bytes(event.items[1]) != b"\x00\x01\x01"
                or len(payload.items) != 1 or len(payload.items[0]) != 35
                or payload.items[0][15] != 3):
                raise NotImplementedError("Import target contains an unverified event/fade/group layout.")

        catalog, media, names, filenames, insertion = self._validated_physical_audio_catalog()
        if (len(catalog.items[0]) != 4
            or any(name.casefold() == filename.casefold() for name in filenames)):
            raise ValueError("Import filename already exists or media counter layout is invalid.")
        roots = self._root_blocks(0x262a)
        if len(roots) != 1:
            raise ValueError("Import requires one audio Clip List.")
        bin_root = roots[0]
        definitions = direct(bin_root, 0x2629)
        if (not bin_root.items or not isinstance(bin_root.items[0], (bytes, bytearray))
            or len(bin_root.items[0]) != 4
            or len(bin_root.items) != len(definitions) + 1
            or struct.unpack_from("<I", bin_root.items[0])[0] != len(definitions)):
            raise ValueError("Import requires a consistent direct audio Clip List counter.")
        prototypes = []
        existing_uuids = set()
        self._check_new_audio_ids(len(definitions), 1)
        for definition in definitions:
            block = single(definition, 0x2628)
            if len(block.items) != 1 or not isinstance(block.items[0], (bytes, bytearray)):
                raise ValueError("Invalid imported-parent name record.")
            info = self._decode_audio_clip_payload(block.items[0])
            if info["name"].casefold() == clip_name.casefold():
                raise ValueError("Imported clip name already exists.")
            if info["name"] == prototype_clip_name:
                prototypes.append(definition)
            (_, _, identity), _ = self._validated_2629_fixed_records(definition)
            existing_uuids.add(bytes(identity[23:39]))
        if len(prototypes) != 1:
            raise ValueError("Import prototype parent must be unique and present.")
        prototype = prototypes[0]
        if (prototype.block_type != 11 or len(prototype.items) != 4
            or not isinstance(prototype.items[1], (bytes, bytearray))
            or not isinstance(prototype.items[3], (bytes, bytearray))
            or bytes(single(prototype, 0x4403).to_bytes()[0]) != bytes.fromhex(
                "5a01001e00000003445a000014000000001000000000000000000000000000000000000000"
            )):
            raise ValueError("Unsupported import prototype definition type.")
        name_block = single(prototype, 0x2628)
        source = bytes(name_block.items[0])
        a = 4 + struct.unpack_from("<I", source)[0]
        profile = _PCM24_AUDIO_IMPORT_PROFILE
        (_, _, identity), (_, _, link) = self._validated_2629_fixed_records(prototype)
        media_index = struct.unpack_from("<I", link, 96)[0]
        if (name_block.block_type != 4 or len(source) != a + 55
            or source[a:a + 5] != profile["clip_prefix"]
            or source[a + 16:a + 36] != bytes.fromhex("feff00000000ffff040004000000000000000000")
            or source[a + 48:] != bytes.fromhex("00ffffffff0000")
            or struct.unpack_from("<II", source, a + 8)[0]
               != struct.unpack_from("<II", source, a + 8)[1]
            or media_index >= len(media)
            or struct.unpack_from("<I", identity)[0] != media_index
            or identity[4:23] != bytes.fromhex("00000000803f0000803f0000000000000000ff")
            or any(identity[39:]) or link[:87] != bytes.fromhex(
                "000001007f4d644368756e01004f0000004d644e4c4203001600000000000000000000000b00000000000000010001000000000000004d64455301000f0000004d6454454c01000400000000000000000000002a000000"
            ) or link[95] != 1 or any(link[100:])):
            raise ValueError("Unsupported or inconsistent PCM24 import parent geometry.")
        donor = media[media_index]
        donor_info = single(donor, 0x1001)
        donor_detail = single(donor, 0x2106)
        if (len(donor_info.items) != 1
            or not isinstance(donor_info.items[0], (bytes, bytearray))
            or len(donor_info.items[0]) != 31
            or bytes(donor_info.items[0][:6]) != bytes.fromhex("80bb00000118")
            or donor.block_type != 9 or donor_info.block_type != 2
            or donor_detail.block_type != 35
            or [len(x) if isinstance(x, (bytes, bytearray)) else x.content_type
                for x in donor_detail.items] != [151, 0x4301, 58]
            or int.from_bytes(source[a + 5:a + 8], "little")
               != int.from_bytes(donor_info.items[0][6:9], "little")
            or struct.unpack_from("<I", source, a + 8)[0]
               != struct.unpack_from("<I", donor_detail.items[0], 100)[0]
            or donor_info.items[0][22:31]
               != b"\x2a" + bytes(donor_detail.items[2][34:42])):
            raise ValueError("Unsupported or inconsistent PCM24 import media geometry.")
        for entry in media:
            media_info = single(entry, 0x1001)
            detail = single(entry, 0x2106)
            raw = self._serialize_fixed_record_items(media_info.items, "Invalid media identity record.")
            if (len(raw) != 31 or raw[:6] != bytes.fromhex("80bb00000118")
                or [len(x) if isinstance(x, (bytes, bytearray)) else x.content_type
                    for x in detail.items] != [151, 0x4301, 58]):
                raise ValueError("Import requires a consistent native31 media catalog.")
            if (raw[22:31] == metadata["file_identifier"]
                or bytes(detail.items[-1][18:50]) == metadata["umid"]):
                raise ValueError("Imported WAV media identity is already registered.")
            if isinstance(detail.items[0], (bytes, bytearray)) and len(detail.items[0]) == 151:
                existing_uuids.add(bytes(detail.items[0][135:151]))

        clip_id, new_media_index = len(definitions), len(media)
        if max(clip_id, new_media_index) >= 0xFFFFFFFF:
            raise OverflowError("Import clip/media counters would overflow UInt32.")
        payload = bytearray(names.items[0])
        counters = self._decode_1004_catalog_trailer(payload, insertion, len(media))
        if (struct.unpack_from("<I", payload, 0)[0] != len(media) + len(counters) + 2
            or struct.unpack_from("<I", payload, 5)[0] != len(media) + len(counters) + 1
            or payload[insertion - 4:insertion] != b"EVAW"):
            raise ValueError("Import filename catalog counters or WAV suffix disagree.")
        for offset in (0, 5, *counters):
            value = struct.unpack_from("<I", payload, offset)[0]
            if value == 0xFFFFFFFF:
                raise OverflowError("Import filename catalog counter would overflow UInt32.")
            struct.pack_into("<I", payload, offset, value + 1)
        encoded = filename.encode("utf-8")
        payload[insertion:insertion] = (b"\x02\x00\x00\x00\x00"
            + struct.pack("<I", len(encoded)) + encoded + b"EVAW")

        # Mutate clones only. No public tree or filesystem changes on refusal.
        new_media = copy.deepcopy(donor)
        filetime = int(time.time() * 10_000_000) + _WINDOWS_FILETIME_EPOCH
        self._configure_imported_audio_media_entry(new_media, metadata, new_media_index, filetime, profile)
        single(new_media, 0x1001).items[0][22:31] = metadata["file_identifier"]
        new_definition = copy.deepcopy(prototype)
        self._configure_imported_audio_clip_definition(
            new_definition, metadata, new_media_index, profile
        )
        new_payload = single(new_definition, 0x2628).items[0]
        a = 4 + len(clip_name.encode("utf-8"))
        new_payload[a + 36:a + 48] = b"\x00" * 12
        (_, _, identity), _ = self._validated_2629_fixed_records(new_definition)
        fresh_uuids = [bytes(identity[23:39]), bytes(single(new_media, 0x2106).items[0][135:151])]
        if (len(set(fresh_uuids)) != 2 or any(not any(x) or x in existing_uuids for x in fresh_uuids)):
            raise ValueError("Imported UUID collision; session remains unchanged.")
        self._wipe_offsets_recursive(new_media)
        self._wipe_offsets_recursive(new_definition)
        new_playlist = copy.copy(target)
        new_playlist.items = list(target.items)
        self._append_imported_audio_event(new_playlist, clip_id, start_samples)
        new_catalog_items = list(catalog.items)
        new_catalog_items.insert(new_catalog_items.index(media[-1]) + 1, new_media)
        new_catalog_items[0] = bytearray(struct.pack("<I", new_media_index + 1))
        new_bin_items = list(bin_root.items) + [new_definition]
        new_bin_items[0] = bytearray(struct.pack("<I", clip_id + 1))
        # All fallible preparation is complete; only assignments remain.
        names.items = [payload]
        catalog.items = new_catalog_items
        bin_root.items = new_bin_items
        target.items = new_playlist.items
        return clip_id

    def relink_clip(
        self,
        track_name,
        clip_name,
        placement_start_samples,
        new_clip_name,
        source_audio_path,
        new_audio_path,
        replacement_audio_path=None,
    ):
        """Clone one WAV identity and relink one exact placement to it.

        The original definition remains in the Clip List, so new_clip_name
        must be unique. The new WAV path must be unused until publication.
        On POSIX, publication requires hard links within the output folder.
        """
        original_root_items = copy.deepcopy(self.root_items)
        original_removed_offsets = list(getattr(self, "_removed_offsets", []))
        try:
            return self._relink_clip_impl(
                track_name,
                clip_name,
                placement_start_samples,
                new_clip_name,
                source_audio_path,
                new_audio_path,
                replacement_audio_path,
            )
        except Exception:
            self.root_items = original_root_items
            self._removed_offsets = original_removed_offsets
            raise

    def create_clip_group(self, track_name, group_name, start_samples,
                          prototype_group_name):
        """Place a native Clip Group cloned from a verified template prototype.

        The source session must already contain one native Clip Group named
        ``prototype_group_name`` and one ordinary audio placement on
        ``track_name`` at ``start_samples``.  The placement is converted to a
        group: its audio is moved into the group's internal hidden timeline,
        so the duration comes from that real source clip.  This deliberately
        does *not* manufacture arbitrary audio data; a silent template region
        works just as safely as a regular audio region.

        ``start_samples`` identifies the exact visible audio placement to
        group.  Pro Tools' verified group-definition profile stores this
        position and its end as UInt32, so larger values are rejected before
        the session is changed.
        """
        for parameter_name, value in (
            ("track_name", track_name),
            ("group_name", group_name),
            ("prototype_group_name", prototype_group_name),
        ):
            if not isinstance(value, str):
                raise TypeError(f"{parameter_name} must be a string.")
            if not value:
                raise ValueError(f"{parameter_name} must be non-empty.")
            if "\x00" in value:
                raise ValueError(f"{parameter_name} cannot contain a NUL character.")
            try:
                value.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError(f"{parameter_name} must be valid UTF-8.") from exc
        if isinstance(start_samples, bool) or not isinstance(start_samples, int):
            raise TypeError("start_samples must be an integer.")
        if start_samples < 0 or start_samples > 0xFFFFFFFF:
            raise ValueError(
                "Clip Group start_samples must fit the verified UInt32 "
                "group-definition layout."
            )

        original_root_items = copy.deepcopy(self.root_items)
        original_removed_offsets = list(getattr(self, "_removed_offsets", []))
        try:
            return self._create_clip_group_impl(
                track_name, group_name, start_samples, prototype_group_name
            )
        except Exception:
            self.root_items = original_root_items
            self._removed_offsets = original_removed_offsets
            raise

    def _new_synthetic_offsets(self, count):
        """Reserve temporary old-offset keys for newly pointer-indexed blocks.

        The PTX pointer table records *old* offsets and save() relocates them
        to their serialized positions.  Blocks newly created in memory have no
        such old offset, so give the three pointer-indexed group records
        unique, otherwise-unused keys for this one save pass.
        """
        if count < 1:
            return []
        occupied = set()

        def collect(block):
            if not isinstance(block, PTBlock):
                return
            if block.original_offset > 0:
                occupied.add(block.original_offset)
            for child in block.items:
                collect(child)

        for item in self.root_items:
            collect(item)
        tables = self._root_blocks(0x0002)
        if len(tables) != 1:
            raise ValueError("A unique root 0x0002 pointer table is required.")
        pointer_payload = self._raw_0002_payload(tables[0])
        occupied.update(
            struct.unpack_from("<I", pointer_payload, offset)[0]
            for offset in range(0, len(pointer_payload) - 3)
        )

        result = []
        candidate = 0xFE000000
        while len(result) < count:
            if candidate not in occupied:
                result.append(candidate)
                occupied.add(candidate)
            candidate -= 1
            if candidate <= 0:
                raise OverflowError("Unable to reserve PTX pointer-table offsets.")
        return result

    def _append_0002_pointer_record(self, anchor_offset, new_offset):
        """Append one pointer record to the run containing ``anchor_offset``."""
        tables = self._root_blocks(0x0002)
        if len(tables) != 1:
            raise ValueError("A unique root 0x0002 pointer table is required.")
        table = tables[0]
        payload = self._raw_0002_payload(table)
        native = _PointerTable.parse(payload)
        if native is not None:
            native.append(payload, anchor_offset, new_offset)
            table.items = [payload]
            return
        records = self._validate_0002_record_layout(payload)
        pointer_format = ">I" if self.is_bigendian else "<I"
        matching = [
            index for index, (_, pointer_position) in enumerate(records)
            if struct.unpack_from(pointer_format, payload, pointer_position)[0]
            == anchor_offset
        ]
        if len(matching) != 1:
            raise ValueError(
                "Cannot locate the prototype's unique 0x0002 pointer record."
            )
        index = matching[0]
        run_start = index
        while (
            run_start > 0
            and records[run_start][0] == records[run_start - 1][0] + 15
        ):
            run_start -= 1
        run_end = index + 1
        while (
            run_end < len(records)
            and records[run_end][0] == records[run_end - 1][0] + 15
        ):
            run_end += 1
        count_position = records[run_start][0] - 2
        declared_count = struct.unpack_from(">H", payload, count_position)[0]
        if declared_count != run_end - run_start:
            raise ValueError("Invalid 0x0002 pointer-record run.")

        insertion_position = records[run_end - 1][0] + 15
        record = bytearray(bytes.fromhex("0000000104000100"))
        record.extend(struct.pack(pointer_format, new_offset))
        record.extend(b"\x00\x00\x00")
        payload[insertion_position:insertion_position] = record
        struct.pack_into(">H", payload, count_position, declared_count + 1)
        table.items = [payload]

    def _create_clip_group_impl(self, track_name, group_name, start_samples,
                                prototype_group_name):
        """Validated implementation for :meth:`create_clip_group`."""
        def direct_blocks(container, content_type):
            return [
                item for item in container.items
                if isinstance(item, PTBlock) and item.content_type == content_type
            ]

        def count_and_blocks(container, content_type, label):
            if (
                not container.items
                or not isinstance(container.items[0], (bytes, bytearray))
                or len(container.items[0]) < 4
            ):
                raise ValueError(f"Invalid {label} counter payload.")
            blocks = direct_blocks(container, content_type)
            declared = struct.unpack_from("<I", container.items[0], 0)[0]
            if declared != len(blocks):
                raise ValueError(
                    f"Inconsistent {label} count: declared={declared}, "
                    f"actual={len(blocks)}."
                )
            return declared, blocks

        def replace_group_name_and_timing(group_block, old_group_id, new_group_id,
                                          name_bytes, new_start, length):
            payload_blocks = direct_blocks(group_block, 0x2628)
            if (
                len(payload_blocks) != 1
                or not payload_blocks[0].items
                or not isinstance(payload_blocks[0].items[0], (bytes, bytearray))
            ):
                raise ValueError("Invalid prototype Clip Group definition.")
            b2628 = payload_blocks[0]
            old_payload = b2628.items[0]
            if not isinstance(old_payload, (bytes, bytearray)) or len(old_payload) < 14:
                raise ValueError("Truncated prototype Clip Group definition.")
            old_name_length = struct.unpack_from("<I", old_payload, 0)[0]
            attributes = 4 + old_name_length
            if attributes + 10 > len(old_payload):
                raise ValueError("Truncated prototype Clip Group attributes.")
            selector_to_width = {0x10: 1, 0x20: 2, 0x30: 3, 0x40: 4}
            old_width = selector_to_width.get(old_payload[attributes + 2])
            if old_width is None:
                raise ValueError("Unsupported prototype Clip Group duration layout.")
            old_length = int.from_bytes(
                old_payload[attributes + 10:attributes + 10 + old_width], "little"
            )
            timing_start = attributes + 10 + old_width
            if (
                timing_start + 8 > len(old_payload)
                or struct.unpack_from("<I", old_payload, timing_start)[0] != prototype_start
                or struct.unpack_from("<I", old_payload, timing_start + 4)[0]
                != prototype_start
            ):
                raise ValueError("Unsupported prototype Clip Group timing layout.")
            width = max(1, (length.bit_length() + 7) // 8)
            if width > 4:
                raise ValueError("Clip Group duration exceeds UInt32.")
            selector = {1: 0x10, 2: 0x20, 3: 0x30, 4: 0x40}[width]
            attributes_bytes = bytearray(old_payload[attributes:attributes + 10])
            attributes_bytes[2] = selector
            tail = bytearray(old_payload[timing_start:])
            struct.pack_into("<I", tail, 0, new_start)
            struct.pack_into("<I", tail, 4, new_start)
            new_payload = bytearray(struct.pack("<I", len(name_bytes)))
            new_payload.extend(name_bytes)
            new_payload.extend(attributes_bytes)
            new_payload.extend(length.to_bytes(width, "little"))
            new_payload.extend(tail)
            b2628.items[0] = new_payload

            b2523_blocks = group_block.get_all_blocks(0x2523)
            if len(b2523_blocks) != 1:
                raise ValueError("Unsupported prototype Clip Group 0x2523 layout.")
            b2523 = b2523_blocks[0]
            raw_positions = [
                index for index, item in enumerate(b2523.items)
                if isinstance(item, (bytes, bytearray)) and len(item) >= 48
            ]
            if len(raw_positions) != 1:
                raise ValueError("Unsupported prototype Clip Group 0x2523 payload.")
            raw_position = raw_positions[0]
            raw = bytearray(b2523.items[raw_position])
            if (
                struct.unpack_from("<I", raw, 0)[0] != prototype_start
                or struct.unpack_from("<I", raw, 16)[0] != old_group_id
                or struct.unpack_from("<I", raw, 44)[0]
                != prototype_start + old_length
            ):
                raise ValueError("Inconsistent prototype Clip Group 0x2523 timing.")
            duration_base = (
                struct.unpack_from("<I", raw, 36)[0] - old_length
            ) & 0xFFFFFFFF
            struct.pack_into("<I", raw, 0, new_start)
            struct.pack_into("<I", raw, 16, new_group_id)
            struct.pack_into("<I", raw, 36, (duration_base + length) & 0xFFFFFFFF)
            struct.pack_into("<I", raw, 44, new_start + length)
            b2523.items[raw_position] = raw

            trailer_positions = [
                index for index, item in enumerate(group_block.items)
                if isinstance(item, (bytes, bytearray)) and len(item) == 9
            ]
            if len(trailer_positions) != 1 or new_group_id > 0xFF:
                raise ValueError("Unsupported Clip Group ID trailer layout.")
            trailer = bytearray(group_block.items[trailer_positions[0]])
            if trailer[0] != 0 or trailer[1] != old_group_id or any(trailer[2:]):
                raise ValueError("Inconsistent prototype Clip Group ID trailer.")
            trailer[1] = new_group_id
            group_block.items[trailer_positions[0]] = trailer

        b262c_roots = self._root_blocks(0x262c)
        b2424_roots = self._root_blocks(0x2424)
        b2426_roots = self._root_blocks(0x2426)
        b2428_roots = self._root_blocks(0x2428)
        if not (
            len(b262c_roots) == len(b2424_roots) == len(b2426_roots)
            == len(b2428_roots) == 1
        ):
            raise ValueError("Unsupported Clip Group template root layout.")
        b262c, b2424, b2426, b2428 = (
            b262c_roots[0], b2424_roots[0], b2426_roots[0], b2428_roots[0]
        )
        group_count, groups = count_and_blocks(b262c, 0x262b, "0x262c group")
        name_count, name_blocks = count_and_blocks(b2424, 0x2423, "0x2424 group-name")
        metadata_count, metadata_blocks = count_and_blocks(
            b2426, 0x2425, "0x2426 group-metadata"
        )
        if group_count != name_count or group_count != metadata_count:
            raise ValueError("Clip Group definition and metadata counts do not match.")
        if group_count >= 0x100:
            raise NotImplementedError(
                "The verified Clip Group ID trailer supports at most 256 groups (IDs 0-255)."
            )

        definition_names = []
        for definition in groups:
            payload_blocks = direct_blocks(definition, 0x2628)
            if (
                len(payload_blocks) != 1
                or not payload_blocks[0].items
                or not isinstance(payload_blocks[0].items[0], (bytes, bytearray))
            ):
                raise ValueError("Invalid Clip Group definition name payload.")
            payload = payload_blocks[0].items[0]
            if len(payload) < 4:
                raise ValueError("Truncated Clip Group definition name payload.")
            name_length = struct.unpack_from("<I", payload, 0)[0]
            if 4 + name_length > len(payload):
                raise ValueError("Truncated Clip Group definition name.")
            self._reject_split_group_edit(payload, name_length)
            try:
                definition_names.append(payload[4:4 + name_length].decode("utf-8"))
            except UnicodeDecodeError as exc:
                raise ValueError("Invalid UTF-8 Clip Group definition name.") from exc
        if group_name in definition_names:
            raise ValueError(f"Clip Group '{group_name}' already exists.")
        existing_groups = self.get_timeline_clip_groups()
        prototype_matches = [
            group for group in existing_groups
            if group["group_name"] == prototype_group_name
        ]
        if len(prototype_matches) != 1:
            raise ValueError(
                "prototype_group_name must identify exactly one placed Clip Group."
            )
        prototype = prototype_matches[0]
        prototype_group_id = prototype["group_id"]
        prototype_start = prototype["start_samples"]
        if prototype_group_id >= group_count:
            raise ValueError("Prototype Clip Group ID is outside the group-definition list.")

        playlists = self._validated_main_playlists()
        target_matches = [playlist for playlist, name, _ in playlists if name == track_name]
        if len(target_matches) != 1:
            raise ValueError(f"Unknown or ambiguous target track '{track_name}'.")
        target_playlist = target_matches[0]

        hidden_roots = direct_blocks(b2428, 0x1054)
        if len(hidden_roots) != 1:
            raise ValueError("Unsupported Clip Group hidden-timeline layout.")
        hidden_1054 = hidden_roots[0]
        hidden_count, hidden_tracks = count_and_blocks(
            hidden_1054, 0x1052, "hidden 0x1054 track"
        )
        if hidden_count != group_count:
            raise ValueError("Clip Group hidden-track count does not match group count.")
        prototype_hidden = hidden_tracks[prototype_group_id]
        hidden_events = direct_blocks(prototype_hidden, 0x1050)
        if hidden_events:
            raise ValueError(
                "The verified creation profile requires an empty prototype "
                "hidden timeline."
            )
        if (
            not prototype_hidden.items
            or not isinstance(prototype_hidden.items[0], (bytes, bytearray))
            or len(prototype_hidden.items[0]) < 8
        ):
            raise ValueError("Invalid prototype Clip Group hidden-track header.")
        prototype_hidden_header = bytearray(prototype_hidden.items[0])
        hidden_name_length = struct.unpack_from("<I", prototype_hidden_header, 0)[0]
        hidden_count_offset = 4 + hidden_name_length
        if (
            hidden_count_offset + 4 > len(prototype_hidden_header)
            or struct.unpack_from("<I", prototype_hidden_header, hidden_count_offset)[0]
            != 0
        ):
            raise ValueError("Invalid empty prototype Clip Group hidden timeline.")

        prototype_group = groups[prototype_group_id]
        prototype_name = name_blocks[prototype_group_id]
        prototype_metadata = metadata_blocks[prototype_group_id]
        prototype_group_payload_blocks = direct_blocks(prototype_group, 0x2628)
        if (
            len(prototype_group_payload_blocks) != 1
            or not prototype_group_payload_blocks[0].items
            or not isinstance(prototype_group_payload_blocks[0].items[0], (bytes, bytearray))
        ):
            raise ValueError("Invalid prototype Clip Group definition payload.")
        prototype_group_payload = prototype_group_payload_blocks[0].items[0]
        prototype_group_name_length = struct.unpack_from(
            "<I", prototype_group_payload, 0
        )[0]
        prototype_group_attributes = 4 + prototype_group_name_length
        if prototype_group_attributes + 10 > len(prototype_group_payload):
            raise ValueError("Truncated prototype Clip Group coordinate origin.")
        # This UInt32 is Pro Tools' internal group-playlist coordinate origin;
        # it is neither the visible macro position nor a timecode sample
        # position.  The native hidden audio event must retain it exactly.
        group_playlist_origin = struct.unpack_from(
            "<I", prototype_group_payload, prototype_group_attributes + 6
        )[0]
        if not prototype_name.items or not isinstance(prototype_name.items[0], (bytes, bytearray)):
            raise ValueError("Invalid prototype Clip Group name record.")
        name_payload = prototype_name.items[0]
        if (
            len(name_payload) < 8
            or struct.unpack_from("<I", name_payload, 0)[0] != prototype_group_id
            or 8 + struct.unpack_from("<I", name_payload, 4)[0] > len(name_payload)
        ):
            raise ValueError("Inconsistent prototype Clip Group name record.")
        if not prototype_metadata.items or not isinstance(prototype_metadata.items[0], (bytes, bytearray)):
            raise ValueError("Invalid prototype Clip Group metadata record.")
        metadata_payload = prototype_metadata.items[0]
        if (
            len(metadata_payload) < 9
            or struct.unpack_from("<I", metadata_payload, 5)[0] != prototype_group_id
        ):
            raise ValueError("Inconsistent prototype Clip Group metadata record.")

        macro_matches = []
        target_audio_matches = []
        for playlist, _, events in playlists:
            for event in events:
                event_payloads = direct_blocks(event, 0x104f)
                tail = b"".join(
                    bytes(item) for item in event.items
                    if isinstance(item, (bytes, bytearray))
                )
                if (
                    len(event_payloads) == 1
                    and event_payloads[0].items
                    and isinstance(event_payloads[0].items[0], (bytes, bytearray))
                ):
                    payload = event_payloads[0].items[0]
                    if (
                        len(payload) == 35
                        and payload[15] == 0x03
                        and tail == b"\x00\x00\x01"
                        and struct.unpack_from("<I", payload, 2)[0] == prototype_group_id
                    ):
                        macro_matches.append(event)
                    if (
                        playlist is target_playlist
                        and len(payload) == 35
                        and self._audio_timeline_event_kind(event, payload) == "audio"
                        and struct.unpack_from("<Q", payload, 7)[0] == start_samples
                    ):
                        target_audio_matches.append(event)
        if len(macro_matches) != 1:
            raise ValueError(
                "The prototype must have exactly one visible Clip Group macro."
            )
        if len(target_audio_matches) != 1:
            raise ValueError(
                "track_name and start_samples must identify exactly one "
                "ordinary audio placement to convert into a Clip Group."
            )
        target_audio = target_audio_matches[0]
        target_audio_payload = direct_blocks(target_audio, 0x104f)[0].items[0]
        source_clip_id = struct.unpack_from("<I", target_audio_payload, 2)[0]
        source_clip = self._editable_audio_clip_info_by_id(source_clip_id)
        duration = source_clip["length"]
        if not duration:
            raise ValueError("The source audio placement has zero duration.")
        if start_samples + duration > 0xFFFFFFFF:
            raise ValueError(
                "Clip Group end exceeds the verified UInt32 group-definition layout."
            )

        new_group_id = group_count
        name_bytes = group_name.encode("utf-8")
        new_group = copy.deepcopy(prototype_group)
        new_name = copy.deepcopy(prototype_name)
        new_metadata = copy.deepcopy(prototype_metadata)
        new_hidden = copy.deepcopy(prototype_hidden)
        new_macro = copy.deepcopy(target_audio)
        new_hidden_audio = copy.deepcopy(target_audio)
        for block in (
            new_group, new_name, new_metadata, new_hidden, new_macro,
            new_hidden_audio,
        ):
            self._wipe_offsets_recursive(block)
        synthetic_name, synthetic_metadata, synthetic_hidden = self._new_synthetic_offsets(3)
        new_name.original_offset = synthetic_name
        new_metadata.original_offset = synthetic_metadata
        new_hidden.original_offset = synthetic_hidden

        replace_group_name_and_timing(
            new_group, prototype_group_id, new_group_id, name_bytes,
            start_samples, duration
        )
        new_name_payload = bytearray(struct.pack("<II", new_group_id, len(name_bytes)))
        new_name_payload.extend(name_bytes)
        new_name_payload.extend(name_payload[8 + struct.unpack_from("<I", name_payload, 4)[0]:])
        new_name.items[0] = new_name_payload
        new_metadata_payload = bytearray(new_metadata.items[0])
        struct.pack_into("<I", new_metadata_payload, 5, new_group_id)
        new_metadata.items[0] = new_metadata_payload

        macro_payload_block = direct_blocks(new_macro, 0x104f)[0]
        macro_payload = bytearray(macro_payload_block.items[0])
        struct.pack_into("<I", macro_payload, 2, new_group_id)
        struct.pack_into("<Q", macro_payload, 7, start_samples)
        # A visible Clip Group macro differs from the source audio event in
        # one further verified flag at +18.  Without it Pro Tools indexes the
        # group in the Clip List but does not instantiate it on the timeline.
        if macro_payload[18] != 0:
            raise ValueError("Unsupported source audio-event macro flag.")
        macro_payload[18] = 1
        macro_payload_block.items[0] = macro_payload
        macro_tails = [
            index for index, item in enumerate(new_macro.items)
            if isinstance(item, (bytes, bytearray))
        ]
        if len(macro_tails) != 1 or bytes(new_macro.items[macro_tails[0]]) not in (
            b"\x00\x01\x01", b"\x01\x01\x01"
        ):
            raise ValueError("Unsupported source audio-event tail layout.")
        new_macro.items[macro_tails[0]] = bytearray(b"\x00\x00\x01")

        hidden_payload_block = direct_blocks(new_hidden_audio, 0x104f)[0]
        hidden_payload = bytearray(hidden_payload_block.items[0])
        # Internal group audio is anchored at the opaque coordinate origin
        # carried by the prototype group definition, not at zero and not at
        # the visible macro's sample position.  The macro supplies placement.
        struct.pack_into("<Q", hidden_payload, 7, group_playlist_origin)
        hidden_payload_block.items[0] = hidden_payload
        # Native Pro Tools moves the two-byte empty-playlist trailer out of
        # the 0x1052 header when the internal playlist receives its first
        # event: [header-with-count][event][01 00].  Leaving it inside the
        # header creates a structurally parsable PTX, but Pro Tools rejects it
        # while translating Audio Region Group Playlists.
        hidden_trailer = bytearray(prototype_hidden_header[hidden_count_offset + 4:])
        if hidden_trailer != b"\x01\x00":
            raise ValueError("Unsupported prototype empty Clip Group trailer.")
        prototype_hidden_header = prototype_hidden_header[:hidden_count_offset + 4]
        new_hidden.items = [prototype_hidden_header, new_hidden_audio, hidden_trailer]
        struct.pack_into("<I", prototype_hidden_header, hidden_count_offset, 1)

        group_insert = max(
            index for index, item in enumerate(b262c.items)
            if isinstance(item, PTBlock) and item.content_type == 0x262b
        ) + 1
        b262c.items.insert(group_insert, new_group)
        name_insert = max(
            index for index, item in enumerate(b2424.items)
            if isinstance(item, PTBlock) and item.content_type == 0x2423
        ) + 1
        b2424.items.insert(name_insert, new_name)
        metadata_insert = max(
            index for index, item in enumerate(b2426.items)
            if isinstance(item, PTBlock) and item.content_type == 0x2425
        ) + 1
        b2426.items.insert(metadata_insert, new_metadata)
        hidden_track_insert = max(
            index for index, item in enumerate(hidden_1054.items)
            if isinstance(item, PTBlock) and item.content_type == 0x1052
        ) + 1
        hidden_1054.items.insert(hidden_track_insert, new_hidden)
        for container, count in (
            (b262c, group_count), (b2424, name_count), (b2426, metadata_count),
            (hidden_1054, hidden_count),
        ):
            payload = bytearray(container.items[0])
            struct.pack_into("<I", payload, 0, count + 1)
            container.items[0] = payload

        target_header = bytearray(target_playlist.items[0])
        track_name_length = struct.unpack_from("<I", target_header, 0)[0]
        count_offset = 4 + track_name_length
        if count_offset + 4 > len(target_header):
            raise ValueError("Invalid target-track event counter.")
        target_events = direct_blocks(target_playlist, 0x1050)
        if struct.unpack_from("<I", target_header, count_offset)[0] != len(target_events):
            raise ValueError("Inconsistent target-track event count.")
        target_index = target_playlist.items.index(target_audio)
        target_playlist.items[target_index] = new_macro

        self._append_0002_pointer_record(prototype_name.original_offset, synthetic_name)
        self._append_0002_pointer_record(
            prototype_metadata.original_offset, synthetic_metadata
        )
        self._append_0002_pointer_record(
            prototype_hidden.original_offset, synthetic_hidden
        )
        return {
            "group_id": new_group_id,
            "group_name": group_name,
            "track": track_name,
            "start_samples": start_samples,
            "length_samples": duration,
            "end_samples": start_samples + duration,
        }

    def create_empty_clip_group(self, track_name, group_name, start_samples,
                                length_samples):
        """Create one native empty Clip Group in the verified blank profile.

        This is intentionally separate from :meth:`create_clip_group`: no
        audio placement or Clip Group prototype is required.  It writes only
        the native empty-group profile observed in a 48 kHz / 23.976 session.
        Existing groups must also be empty groups of that same profile.
        """
        for parameter_name, value in (("track_name", track_name), ("group_name", group_name)):
            if not isinstance(value, str):
                raise TypeError(f"{parameter_name} must be a string.")
            if not value:
                raise ValueError(f"{parameter_name} must be non-empty.")
            if "\x00" in value:
                raise ValueError(f"{parameter_name} cannot contain a NUL character.")
            try:
                value.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError(f"{parameter_name} must be valid UTF-8.") from exc
        for parameter_name, value in (
            ("start_samples", start_samples), ("length_samples", length_samples),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{parameter_name} must be an integer.")
        if start_samples < 0 or start_samples > 0xFFFFFFFF:
            raise ValueError("Empty Clip Group start_samples must fit UInt32.")
        if length_samples < 1 or length_samples > 0xFFFFFFFF:
            raise ValueError("Empty Clip Group length_samples must fit UInt32 and be positive.")
        if start_samples + length_samples > 0xFFFFFFFF:
            raise ValueError("Empty Clip Group end must fit UInt32.")

        original_root_items = copy.deepcopy(self.root_items)
        original_removed_offsets = list(getattr(self, "_removed_offsets", []))
        try:
            return self._create_empty_clip_group_impl(
                track_name, group_name, start_samples, length_samples
            )
        except Exception:
            self.root_items = original_root_items
            self._removed_offsets = original_removed_offsets
            raise

    def _create_empty_clip_group_impl(self, track_name, group_name,
                                      start_samples, length_samples):
        """Validated implementation for :meth:`create_empty_clip_group`."""
        if self.sample_rate != 48_000 or self.frame_rate_enum != 0x09:
            raise ValueError(
                "Empty Clip Group creation requires the verified 48 kHz / "
                "23.976 template profile."
            )

        def direct_blocks(container, content_type):
            return [
                item for item in container.items
                if isinstance(item, PTBlock) and item.content_type == content_type
            ]

        def count_and_blocks(container, content_type, label):
            if (
                not container.items
                or not isinstance(container.items[0], (bytes, bytearray))
                or len(container.items[0]) < 4
            ):
                raise ValueError(f"Invalid {label} counter payload.")
            blocks = direct_blocks(container, content_type)
            count = struct.unpack_from("<I", container.items[0], 0)[0]
            if count != len(blocks):
                raise ValueError(
                    f"Inconsistent {label} count: declared={count}, "
                    f"actual={len(blocks)}."
                )
            return count, blocks

        def group_name_from_definition(definition):
            payload_blocks = direct_blocks(definition, 0x2628)
            if (
                len(payload_blocks) != 1
                or not payload_blocks[0].items
                or not isinstance(payload_blocks[0].items[0], (bytes, bytearray))
            ):
                raise ValueError("Invalid empty Clip Group definition payload.")
            payload = payload_blocks[0].items[0]
            if len(payload) < 4:
                raise ValueError("Truncated empty Clip Group definition name.")
            name_length = struct.unpack_from("<I", payload, 0)[0]
            if 4 + name_length > len(payload):
                raise ValueError("Truncated empty Clip Group name.")
            self._reject_split_group_edit(payload, name_length)
            try:
                return payload[4:4 + name_length].decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("Invalid UTF-8 empty Clip Group name.") from exc

        def insert_counted(container, content_type, new_block, old_count):
            existing = direct_blocks(container, content_type)
            if existing:
                insertion = max(container.items.index(item) for item in existing) + 1
                container.items.insert(insertion, new_block)
            else:
                # The empty native 0x262c counter carries an opaque four-byte
                # trailer in its same raw item.  Split that item before adding
                # its first direct child; other empty counted lists have none.
                first = bytearray(container.items[0])
                container.items[0] = first[:4]
                container.items.insert(1, new_block)
                if len(first) > 4:
                    container.items.insert(2, first[4:])
            counter = bytearray(container.items[0])
            struct.pack_into("<I", counter, 0, old_count + 1)
            container.items[0] = counter

        roots_262c = self._root_blocks(0x262c)
        roots_2424 = self._root_blocks(0x2424)
        roots_2426 = self._root_blocks(0x2426)
        roots_2428 = self._root_blocks(0x2428)
        if not (
            len(roots_262c) == len(roots_2424) == len(roots_2426)
            == len(roots_2428) == 1
        ):
            raise ValueError("Unsupported empty Clip Group template root layout.")
        b262c, b2424, b2426, b2428 = (
            roots_262c[0], roots_2424[0], roots_2426[0], roots_2428[0]
        )
        group_count, groups = count_and_blocks(b262c, 0x262b, "0x262c group")
        name_count, names = count_and_blocks(b2424, 0x2423, "0x2424 group-name")
        metadata_count, metadata = count_and_blocks(
            b2426, 0x2425, "0x2426 group-metadata"
        )
        if group_count != name_count or group_count != metadata_count:
            raise ValueError("Empty Clip Group parallel-list counts do not match.")
        if group_count >= 0x100:
            raise NotImplementedError(
                "The verified empty Clip Group ID trailer supports at most 256 groups (IDs 0-255)."
            )
        if group_name in [group_name_from_definition(group) for group in groups]:
            raise ValueError(f"Clip Group '{group_name}' already exists.")

        hidden_roots = direct_blocks(b2428, 0x1054)
        if len(hidden_roots) != 1:
            raise ValueError("Unsupported empty Clip Group hidden-timeline layout.")
        hidden_1054 = hidden_roots[0]
        hidden_count, hidden_tracks = count_and_blocks(
            hidden_1054, 0x1052, "hidden 0x1054 track"
        )
        if hidden_count != group_count:
            raise ValueError("Empty Clip Group hidden-track count does not match groups.")
        # Insert the first hidden playlist immediately before the opaque
        # trailer; afterwards keep the native playlist run contiguous.
        if hidden_tracks:
            hidden_insert = max(
                index for index, item in enumerate(hidden_1054.items)
                if isinstance(item, PTBlock) and item.content_type == 0x1052
            ) + 1
        else:
            trailers = [index for index, item in enumerate(hidden_1054.items)
                        if isinstance(item, PTBlock) and item.content_type == 0x4828]
            if len(trailers) != 1:
                raise ValueError("The empty hidden timeline requires a unique 0x4828 trailer.")
            hidden_insert = trailers[0]
        expected_hidden_header = b"\x01\x00\x00\x00\x3f\x00\x00\x00\x00\x01\x00"
        for hidden_track in hidden_tracks:
            if (
                len(hidden_track.items) != 1
                or bytes(hidden_track.items[0]) != expected_hidden_header
            ):
                raise ValueError("Existing Clip Group is not the verified empty profile.")

        playlists = self._validated_main_playlists()
        target_matches = [playlist for playlist, name, _ in playlists if name == track_name]
        if len(target_matches) != 1:
            raise ValueError(f"Unknown or ambiguous target track '{track_name}'.")
        target_playlist = target_matches[0]
        target_events = direct_blocks(target_playlist, 0x1050)
        for event in target_events:
            payload_blocks = direct_blocks(event, 0x104f)
            tail = b"".join(
                bytes(item) for item in event.items
                if isinstance(item, (bytes, bytearray))
            )
            if (
                len(payload_blocks) != 1
                or not payload_blocks[0].items
                or not isinstance(payload_blocks[0].items[0], (bytes, bytearray))
                or len(payload_blocks[0].items[0]) != 35
                or payload_blocks[0].items[0][15] != 0x03
                or tail != b"\x00\x00\x01"
            ):
                raise ValueError(
                    "Empty Clip Group target track may contain only verified group macros."
                )

        new_group_id = group_count
        name_bytes = group_name.encode("utf-8")
        width = max(1, (length_samples.bit_length() + 7) // 8)
        selector = {1: 0x10, 2: 0x20, 3: 0x30, 4: 0x40}[width]
        group_payload = bytearray(struct.pack("<I", len(name_bytes)))
        group_payload.extend(name_bytes)
        group_payload.extend(b"\x00\x50" + bytes((selector, 0x44, 0x08, 0x00)))
        group_payload.extend(struct.pack("<I", _EMPTY_CLIP_GROUP_PLAYLIST_ORIGIN))
        group_payload.extend(length_samples.to_bytes(width, "little"))
        group_payload.extend(struct.pack("<II", start_samples, start_samples))
        group_payload.extend(bytes.fromhex("fffffffffffffffffeff00000000ffff0400040001000000"))

        group_timing = bytearray(65)
        struct.pack_into("<I", group_timing, 0, start_samples)
        struct.pack_into("<I", group_timing, 8, 0xFFFFFFFF)
        struct.pack_into("<I", group_timing, 16, new_group_id)
        # 0x2523 stores the shared origin and origin+duration as two
        # unaligned five-byte little-endian values, not as adjacent UInt32s.
        # The one-second and 3:12 native references establish this relation.
        group_timing[29:34] = (
            _EMPTY_CLIP_GROUP_PLAYLIST_ORIGIN << 8
        ).to_bytes(5, "little")
        group_timing[36:41] = (
            (_EMPTY_CLIP_GROUP_PLAYLIST_ORIGIN << 8) + length_samples
        ).to_bytes(5, "little")
        struct.pack_into("<I", group_timing, 44, start_samples + length_samples)
        struct.pack_into("<I", group_timing, 52, 0xFFFFFFFF)
        new_group = PTBlock(1, 0x262b)
        new_definition = PTBlock(4, 0x2628)
        group_properties = PTBlock(9, 0x2523)
        new_group.items = [
            new_definition,
            bytearray((0, new_group_id, 0, 0, 0, 0, 0, 0, 0)),
        ]
        new_definition.items = [
            group_payload,
            group_properties,
            bytearray(bytes.fromhex("0000000000000000000000000000000000ffffffff0000")),
        ]
        group_properties.items = [
            PTBlock(2, 0x2526), group_timing,
        ]
        group_properties.items[0].items = [bytearray(12)]

        new_name = PTBlock(4, 0x2423)
        new_name.items = [
            bytearray(struct.pack("<II", new_group_id, len(name_bytes)) + name_bytes + b"\x00" * 5)
        ]
        new_metadata = PTBlock(2, 0x2425)
        metadata_payload = bytearray(_EMPTY_CLIP_GROUP_METADATA_TEMPLATE)
        struct.pack_into("<I", metadata_payload, 5, new_group_id)
        new_metadata.items = [metadata_payload]
        new_hidden = PTBlock(3, 0x1052)
        new_hidden.items = [bytearray(expected_hidden_header)]
        macro_payload = bytearray(_EMPTY_CLIP_GROUP_MACRO_TEMPLATE)
        struct.pack_into("<I", macro_payload, 2, new_group_id)
        struct.pack_into("<Q", macro_payload, 7, start_samples)
        new_macro_payload = PTBlock(0x0A, 0x104f)
        new_macro_payload.items = [macro_payload]
        new_macro = PTBlock(3, 0x1050)
        new_macro.items = [new_macro_payload, bytearray(b"\x00\x00\x01")]

        synthetic_name, synthetic_metadata, synthetic_hidden = self._new_synthetic_offsets(3)
        new_name.original_offset = synthetic_name
        new_metadata.original_offset = synthetic_metadata
        new_hidden.original_offset = synthetic_hidden

        insert_counted(b262c, 0x262b, new_group, group_count)
        insert_counted(b2424, 0x2423, new_name, name_count)
        insert_counted(b2426, 0x2425, new_metadata, metadata_count)
        hidden_1054.items.insert(hidden_insert, new_hidden)
        hidden_counter = bytearray(hidden_1054.items[0])
        struct.pack_into("<I", hidden_counter, 0, hidden_count + 1)
        hidden_1054.items[0] = hidden_counter

        target_header = bytearray(target_playlist.items[0])
        target_name_length = struct.unpack_from("<I", target_header, 0)[0]
        target_count_offset = 4 + target_name_length
        if (
            target_count_offset + 4 > len(target_header)
            or struct.unpack_from("<I", target_header, target_count_offset)[0]
            != len(target_events)
        ):
            raise ValueError("Invalid empty Clip Group target-track counter.")
        header_end = target_count_offset + 4
        header_trailer = bytearray(target_header[header_end:])
        if target_events:
            if header_trailer:
                raise ValueError("Unexpected target-track header trailer.")
        elif header_trailer != b"\x01\x00":
            raise ValueError("Unsupported empty target-track trailer.")
        if header_trailer:
            target_header = target_header[:header_end]
            target_playlist.items[0] = target_header
        event_slots = [
            index for index, item in enumerate(target_playlist.items)
            if isinstance(item, PTBlock) and item.content_type == 0x1050
        ]
        insertion = event_slots[-1] + 1 if event_slots else 1
        target_playlist.items.insert(insertion, new_macro)
        if header_trailer:
            target_playlist.items.insert(insertion + 1, header_trailer)
        event_slots = [
            index for index, item in enumerate(target_playlist.items)
            if isinstance(item, PTBlock) and item.content_type == 0x1050
        ]
        sorted_events = sorted(
            (target_playlist.items[index] for index in event_slots),
            key=lambda event: struct.unpack_from(
                "<Q", direct_blocks(event, 0x104f)[0].items[0], 7
            ),
        )
        for index, event in zip(event_slots, sorted_events):
            target_playlist.items[index] = event
        struct.pack_into("<I", target_header, target_count_offset, len(target_events) + 1)
        target_playlist.items[0] = target_header

        self._append_0002_pointer_record(b2424.original_offset, synthetic_name)
        self._append_0002_pointer_record(b2426.original_offset, synthetic_metadata)
        self._append_0002_pointer_record(hidden_1054.original_offset, synthetic_hidden)
        return {
            "group_id": new_group_id,
            "group_name": group_name,
            "track": track_name,
            "start_samples": start_samples,
            "length_samples": length_samples,
            "end_samples": start_samples + length_samples,
        }

    @staticmethod
    def _relink_reference_layout(payload, info):
        """Return (offset from attributes, embedded reference), or a root pair.

        Use exactly the same byte-width, marker and bounds checks in both
        preflight and the writer. The generic decoder has already verified
        the name length, selector and source fields.
        """
        a = 4 + struct.unpack_from("<I", payload)[0]
        if payload[a:a + 5] == b"\x00\x00\x30\x44\x00":
            if len(payload) < a + 16 or payload[a + 8:a + 12] != payload[a + 12:a + 16]:
                raise ValueError("Invalid root-audio 0x2628 time-reference pair.")
            return None, None

        flags = info["flags"]
        selector, marker, extra = payload[a + 2:a + 5]
        expected = ((flags >> 8) & 0xf0) | 0x04
        premiere = flags == 0x3001 and selector == 0x30 and marker in (0x04, 0x84)
        rx = flags == 0x3000 and selector == 0x20 and marker == 0x44
        if (flags not in _RELINK_SOURCE_FLAGS or selector not in (0x10, 0x20, 0x30, 0x40)
                or extra != 0x08 or not (marker == expected or premiere or rx)):
            raise ValueError(
                "Relinking requires a verified root or production-virtual 0x2628 layout."
            )
        offset = 5 + (flags >> 12) + (selector >> 4)
        if a + offset + 4 > len(payload):
            raise ValueError("Truncated production-virtual 0x2628 time reference.")
        return offset, struct.unpack_from("<I", payload, a + offset)[0]

    @staticmethod
    def _relink_time_references(start, source_offset, embedded, header):
        """Plan both media and optional clip reference before changing a file."""
        if start > 0xffffffff:
            raise ValueError("The verified relink clip timestamp must fit UInt32.")
        if start < source_offset:
            raise ValueError("Relink placement cannot precede the clip source offset.")
        source = struct.unpack_from("<I", header, len(header) - 51)[0]
        new_media = start - source_offset
        new_embedded = None
        if embedded is not None:
            if embedded < source:
                raise ValueError("Invalid production-virtual 0x2628 time reference.")
            new_embedded = new_media + (embedded - source)
            if new_embedded > 0xffffffff:
                raise OverflowError("Virtual 0x2628 time reference exceeds UInt32.")
        return source, new_media, new_embedded

    def _relink_catalog_counters(self, block, insert, count):
        """Return the exact UInt32 fields incremented by appending one WAV."""
        if len(block.items) != 1:
            raise ValueError("Invalid 0x103a WAV filename catalog structure.")
        payload = block.items[0]
        if payload[insert - 4:insert] not in (b"EVAW", bytes(4)):
            raise ValueError("Invalid 0x103a WAV filename record suffix.")
        trailer = self._decode_1004_catalog_trailer(payload, insert, count)
        top = count + len(trailer) + 2
        if (struct.unpack_from("<I", payload)[0] != top
                or struct.unpack_from("<I", payload, 5)[0] != top - 1):
            raise ValueError("Inconsistent 0x103a relink counters.")
        if top >= 0xffffffff:
            raise OverflowError("0x103a physical-filename count exceeds UInt32.")
        return [0, 5] + trailer

    def _relink_media_template(self, entry):
        """Resolve and validate all fixed media fields before copying any WAV."""
        infos = [b for b in entry.items if isinstance(b, PTBlock) and b.content_type == 0x1001]
        details = [b for b in entry.items if isinstance(b, PTBlock) and b.content_type == 0x2106]
        if len(infos) != 1 or len(details) != 1:
            raise ValueError("Invalid 0x1003 relink media template.")
        raw = self._serialize_fixed_record_items(
            infos[0].items, "Invalid item in a 0x1001 relink media identity."
        )
        if len(raw) != 31:
            raise ValueError("Invalid 0x1001 relink media identity.")
        headers = [i for i, item in enumerate(details[0].items)
                   if isinstance(item, (bytes, bytearray)) and len(item) >= 142]
        tails = [i for i, item in enumerate(details[0].items)
                 if isinstance(item, (bytes, bytearray)) and len(item) == 58]
        if len(headers) != 1 or len(tails) != 1 or headers[0] >= tails[0]:
            raise ValueError("Invalid 0x2106 relink media template.")
        return infos[0], raw, details[0], headers[0], tails[0]

    def _relink_media_index(self, definition):
        (_, _, identity), (_, _, link) = self._validated_2629_fixed_records(definition)
        if identity[22] != 0xff or identity[:4] != link[96:100]:
            raise ValueError("Invalid 0x2629 relink identity or media reference.")
        return struct.unpack_from("<I", link, 96)[0]

    @classmethod
    def _require_relink_event(cls, event, payload):
        """Do not rewrite an audio event whose geometry is read-only."""
        try:
            if cls._audio_timeline_event_kind(event, payload) != "audio":
                raise ValueError("Expected an audio placement for relink.")
            cls._event_anchor(payload)
        except ValueError as exc:
            raise NotImplementedError(str(exc)) from exc

    def _relink_target(self, track_name, clip_id, start):
        """Match in samples, not by the raw tick-encoded timeline field."""
        playlists = [entry for entry in self._validated_main_playlists()
                     if entry[1] == track_name]
        candidates = [(event, block, payload)
                      for _, event, block, payload in self._timeline_events_from_playlists(playlists)
                      if struct.unpack_from("<I", payload, 2)[0] == clip_id
                      and self._audio_timeline_event_kind(event, payload, reading=True) == "audio"]
        anchors = self._timeline_anchor_samples(payload for _, _, payload in candidates)
        matches = [(event, block, payload) for event, block, payload in candidates
                   if self._event_anchor(payload, anchors) == start]
        if len(matches) != 1:
            raise ValueError(
                "Relink target must resolve exactly one placement on the requested track."
            )
        event, block, payload = matches[0]
        self._require_relink_event(event, payload)
        return block

    def get_relink_write_status(
        self,
        track_name,
        clip_name,
        placement_start_samples,
    ):
        """Return whether a clip is safe for the verified relink writer.

        This is a read-only preflight for callers that need to avoid invoking
        :meth:`relink_clip` on a known unsupported virtual-media layout.  A
        ``supported`` result means that this specific known blocker was not
        found; it is not a substitute for the full validation performed by
        ``relink_clip``.
        """
        for value, label in ((track_name, "Track name"), (clip_name, "Clip name")):
            if not isinstance(value, str):
                raise TypeError(f"{label} must be a string.")
            if not value:
                raise ValueError(f"{label} must be non-empty.")
            if "\x00" in value:
                raise ValueError(f"{label} cannot contain a NUL character.")
        if (
            isinstance(placement_start_samples, bool)
            or not isinstance(placement_start_samples, int)
        ):
            raise TypeError("placement_start_samples must be an integer.")
        if placement_start_samples < 0 or placement_start_samples > 0xFFFFFFFFFFFFFFFF:
            raise ValueError("placement_start_samples must fit UInt64.")

        clip_id = self._resolve_unique_clip_id(clip_name)
        clip_list = self._root_blocks(0x262a)[0]
        definitions = [
            item for item in clip_list.items
            if isinstance(item, PTBlock) and item.content_type == 0x2629
        ]
        source_definition = definitions[clip_id]
        source_name_blocks = [
            child for child in source_definition.items
            if isinstance(child, PTBlock) and child.content_type == 0x2628
        ]
        try:
            if len(source_name_blocks) != 1 or len(source_name_blocks[0].items) != 1:
                raise ValueError("Invalid source 0x2628 relink payload.")
            payload = source_name_blocks[0].items[0]
            source_clip_info = self._decode_audio_clip_payload(payload)
        except ValueError:
            return {
                "supported": False,
                "code": "unverified_clip_layout",
                "reason": "La géométrie 0x2628 du clip ne peut pas être vérifiée.",
            }
        try:
            _, embedded = self._relink_reference_layout(payload, source_clip_info)
        except ValueError:
            return {
                "supported": False,
                "code": "unsupported_clip_layout",
                "reason": (
                    "La géométrie 0x2628 du clip n'est pas prise en charge "
                    "par l'écriture de relink."
                ),
            }

        try:
            self._relink_target(track_name, clip_id, placement_start_samples)
        except NotImplementedError as exc:
            return {"supported": False, "code": "unsupported_placement", "reason": str(exc)}

        # A zero-width source offset (0x0001) is not grounds to bypass
        # the physical header: the writer still consumes its time reference.
        try:
            source_media_index = self._relink_media_index(source_definition)
            _, media_entries, name_block, _, insert = self._validated_physical_audio_catalog()
        except ValueError:
            return {
                "supported": False,
                "code": "unverified_media_catalog",
                "reason": "Le lien du clip ou le catalogue média 0x1004 ne peut pas être vérifié.",
            }
        if source_media_index >= len(media_entries):
            return {
                "supported": False,
                "code": "unverified_media_catalog",
                "reason": "L'index média du clip est hors du catalogue 0x1004.",
            }
        try:
            _, _, detail, h, _ = self._relink_media_template(media_entries[source_media_index])
        except ValueError as exc:
            return {"supported": False, "code": "unverified_media_header", "reason": str(exc)}
        header = detail.items[h]
        header_length = len(header)
        if header_length not in (142, 151):
            return {
                "supported": False,
                "code": "premiere_virtual_media",
                "reason": (
                    "Média virtuel à en-tête 0x2106 variable (layout de production "
                    "non pris en charge par l'écriture de relink)."
                ),
                "detail_header_length": header_length,
            }
        try:
            self._relink_catalog_counters(name_block, insert, len(media_entries))
            self._check_new_audio_ids(len(definitions), 1, ignore_visible=True)
        except NotImplementedError as exc:
            return {"supported": False, "code": "unsupported_placement", "reason": str(exc)}
        except (ValueError, OverflowError) as exc:
            return {"supported": False, "code": "unverified_media_catalog", "reason": str(exc)}
        try:
            self._relink_time_references(
                placement_start_samples, source_clip_info["src_offset"], embedded, header
            )
        except (ValueError, OverflowError) as exc:
            return {"supported": False, "code": "invalid_time_reference", "reason": str(exc)}
        # Retain the previous successful code for this zero-offset profile.
        if source_clip_info["flags"] == 0x0001:
            return {"supported": True, "code": "not_virtual_media"}
        return {"supported": True, "code": "verified_virtual_media"}

    def _relink_clip_impl(
        self,
        track_name,
        clip_name,
        placement_start_samples,
        new_clip_name,
        source_audio_path,
        new_audio_path,
        replacement_audio_path,
    ):
        import tempfile
        import uuid

        for value, label in (
            (track_name, "Track name"),
            (clip_name, "Clip name"),
            (new_clip_name, "New clip name"),
        ):
            if not isinstance(value, str):
                raise TypeError(f"{label} must be a string.")
            if not value:
                raise ValueError(f"{label} must be non-empty.")
            if "\x00" in value:
                raise ValueError(f"{label} cannot contain a NUL character.")
        if (
            isinstance(placement_start_samples, bool)
            or not isinstance(placement_start_samples, int)
        ):
            raise TypeError("placement_start_samples must be an integer.")
        if placement_start_samples < 0 or placement_start_samples > 0xFFFFFFFFFFFFFFFF:
            raise ValueError("placement_start_samples must fit UInt64.")
        if placement_start_samples > 0xFFFFFFFF:
            raise ValueError(
                "The verified relink clip timestamp must fit UInt32."
            )

        try:
            new_clip_name_bytes = new_clip_name.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("New clip name must be valid UTF-8.") from exc
        if len(new_clip_name_bytes) > 0xFFFFFFFF:
            raise ValueError("New clip name is too long for the PTX format.")

        source_audio_path = os.path.abspath(
            _coerce_string_path(source_audio_path, "source_audio_path")
        )
        new_audio_path = os.path.abspath(
            _coerce_string_path(new_audio_path, "new_audio_path")
        )
        if replacement_audio_path is not None:
            replacement_audio_path = os.path.abspath(
                _coerce_string_path(
                    replacement_audio_path, "replacement_audio_path"
                )
            )
            if not os.path.isfile(replacement_audio_path):
                raise FileNotFoundError(
                    "Replacement WAV does not exist: "
                    f"{replacement_audio_path}"
                )
        if not os.path.isfile(source_audio_path):
            raise FileNotFoundError(f"Source WAV does not exist: {source_audio_path}")
        destination_dir = os.path.dirname(new_audio_path)
        if not os.path.isdir(destination_dir):
            raise FileNotFoundError(
                f"New WAV directory does not exist: {destination_dir}"
            )
        if os.path.normcase(source_audio_path) == os.path.normcase(new_audio_path):
            raise ValueError("New WAV path must differ from the source WAV path.")
        if os.path.lexists(new_audio_path):
            raise FileExistsError(f"New WAV already exists: {new_audio_path}")
        source_filename = os.path.basename(source_audio_path)
        new_filename = os.path.basename(new_audio_path)
        if not source_filename.lower().endswith(".wav") or not new_filename.lower().endswith(".wav"):
            raise ValueError("Relinking currently supports WAV files only.")
        source_stem = os.path.splitext(source_filename)[0]
        new_stem = os.path.splitext(new_filename)[0]
        try:
            source_stem_bytes = source_stem.encode("utf-8")
            new_stem_bytes = new_stem.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("Physical WAV stems must be valid UTF-8.") from exc
        if len(new_stem_bytes) != len(source_stem_bytes):
            raise ValueError(
                "New WAV stem must have the same UTF-8 byte length as the source."
            )

        clip_id = self._resolve_unique_clip_id(clip_name)
        clip_list = self._root_blocks(0x262a)[0]
        definitions = [
            item for item in clip_list.items
            if isinstance(item, PTBlock) and item.content_type == 0x2629
        ]
        if len(definitions) > 0xFFFFFFFF:
            raise OverflowError("New clip ID exceeds UInt32.")
        self._purge_dangling_audio_timeline_events(len(definitions))
        self._check_new_audio_ids(len(definitions), 1)
        for definition in definitions:
            info = self._decode_audio_definition(definition)
            if info["name"] == new_clip_name:
                raise ValueError(
                    f"Clip name '{new_clip_name}' already exists in the session."
                )
        source_definition = definitions[clip_id]
        source_name_blocks = [
            child for child in source_definition.items
            if isinstance(child, PTBlock) and child.content_type == 0x2628
        ]
        if (
            len(source_name_blocks) != 1
            or len(source_name_blocks[0].items) != 1
            or not isinstance(source_name_blocks[0].items[0], (bytes, bytearray))
        ):
            raise ValueError("Invalid source 0x2628 relink payload.")
        source_clip_payload = source_name_blocks[0].items[0]
        source_clip_info = self._decode_audio_clip_payload(source_clip_payload)
        virtual_embedded_tail_offset, virtual_embedded_reference = self._relink_reference_layout(
            source_clip_payload, source_clip_info
        )
        patch_root_timestamps = virtual_embedded_tail_offset is None
        source_media_index = self._relink_media_index(source_definition)

        catalog, media_entries, name_block, physical_names, name_insert = (
            self._validated_physical_audio_catalog()
        )
        if source_media_index >= len(media_entries):
            raise ValueError("Clip media index is outside the 0x1004 catalog.")
        source_media_entry = media_entries[source_media_index]
        new_media_entry = copy.deepcopy(source_media_entry)
        self._wipe_offsets_recursive(new_media_entry)
        media_info, media_info_payload, media_detail, header_index, tail_index = (
            self._relink_media_template(new_media_entry)
        )
        source_detail_header = media_detail.items[header_index]
        if not patch_root_timestamps and len(source_detail_header) not in (142, 151):
            raise ValueError("Unsupported variable 0x2106 header for virtual relink media.")
        counter_offsets = self._relink_catalog_counters(name_block, name_insert, len(media_entries))
        # A virtual 0x2628 may retain an application-specific embedded
        # reference.  The source WAV identity is instead authored by its
        # physical 0x1003/0x2106 entry, which uses the fixed tail geometry.
        source_time_reference, new_media_time_reference, new_virtual_embedded_reference = (
            self._relink_time_references(
                placement_start_samples, source_clip_info["src_offset"],
                virtual_embedded_reference, source_detail_header,
            )
        )
        if physical_names[source_media_index].casefold() != source_filename.casefold():
            raise ValueError(
                "source_audio_path does not match the clip's physical WAV entry."
            )
        if any(name.casefold() == new_filename.casefold() for name in physical_names):
            raise ValueError(f"Physical WAV '{new_filename}' already exists in the session.")
        new_media_index = len(media_entries)
        if new_media_index > 0xFFFFFFFF:
            raise OverflowError("Verified clip media indexes are limited to UInt32.")
        try:
            new_filename_bytes = new_filename.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("New physical WAV filename must be valid UTF-8.") from exc
        if len(new_filename_bytes) > 0xFFFFFFFF:
            raise ValueError("New physical WAV filename is too long.")

        target_block = self._relink_target(track_name, clip_id, placement_start_samples)

        descriptor = None
        temporary_path = None
        try:
            descriptor, temporary_path = tempfile.mkstemp(
                prefix=f".{new_filename}.", suffix=".tmp", dir=destination_dir
            )
            os.close(descriptor)
            descriptor = None
            identity = _clone_pro_tools_wave(
                source_audio_path,
                temporary_path,
                new_stem,
                source_time_reference,
                new_media_time_reference,
                replacement_audio_path,
            )

            ordinal_payload = bytearray(new_media_entry.items[0])
            struct.pack_into("<I", ordinal_payload, 0, new_media_index + 1)
            new_media_entry.items[0] = ordinal_payload

            media_info_payload[22:31] = identity["file_identifier"]
            media_info.items = [media_info_payload]

            detail_header = bytearray(source_detail_header)
            # The 0x2106 prefix may contain application metadata (Premiere
            # sessions observed at 169/173 bytes).  Its mutable tail retains
            # the same geometry as the native 142- and 151-byte variants.
            time_reference_offset = len(detail_header) - 51
            second_filetime_offset = len(detail_header) - 46
            uuid_offset = len(detail_header) - 16
            struct.pack_into(
                "<Q", detail_header, 29, identity["rounded_filetime"]
            )
            struct.pack_into(
                "<I",
                detail_header,
                time_reference_offset,
                new_media_time_reference,
            )
            struct.pack_into(
                "<Q",
                detail_header,
                second_filetime_offset,
                identity["prior_filetime"],
            )
            detail_header[uuid_offset:uuid_offset + 16] = uuid.uuid4().bytes
            media_detail.items[header_index] = detail_header
            detail_tail = bytearray(media_detail.items[tail_index])
            detail_tail[18:50] = identity["umid"][:32]
            media_detail.items[tail_index] = detail_tail

            name_payload = bytearray(name_block.items[0])
            record_suffix = bytes(name_payload[name_insert - 4:name_insert])
            for offset in counter_offsets:
                trailer_count = struct.unpack_from("<I", name_payload, offset)[0]
                struct.pack_into("<I", name_payload, offset, trailer_count + 1)
            filename_record = bytearray(b"\x02\x00\x00\x00\x00")
            filename_record.extend(struct.pack("<I", len(new_filename_bytes)))
            filename_record.extend(new_filename_bytes)
            filename_record.extend(record_suffix)
            name_payload[name_insert:name_insert] = filename_record
            name_block.items[0] = name_payload

            catalog_count = bytearray(catalog.items[0])
            struct.pack_into("<I", catalog_count, 0, new_media_index + 1)
            catalog.items[0] = catalog_count
            last_media_position = max(
                index for index, item in enumerate(catalog.items)
                if isinstance(item, PTBlock) and item.content_type == 0x1003
            )
            catalog.items.insert(last_media_position + 1, new_media_entry)

            new_definition = copy.deepcopy(source_definition)
            self._wipe_offsets_recursive(new_definition)
            identity_span, media_span = self._validated_2629_fixed_records(
                new_definition
            )
            identity_start, identity_end, clip_identity = identity_span
            media_start, media_end, cloned_record = media_span

            cloned_record = bytearray(cloned_record)
            struct.pack_into("<I", cloned_record, 96, new_media_index)
            new_definition.items[media_start:media_end] = [cloned_record]

            clip_identity = bytearray(clip_identity)
            struct.pack_into("<I", clip_identity, 0, new_media_index)
            clip_identity[23:39] = uuid.uuid4().bytes
            new_definition.items[identity_start:identity_end] = [clip_identity]

            name_blocks = [
                child for child in new_definition.items
                if isinstance(child, PTBlock) and child.content_type == 0x2628
            ]
            if (
                len(name_blocks) != 1
                or not name_blocks[0].items
                or not isinstance(name_blocks[0].items[0], (bytes, bytearray))
            ):
                raise ValueError("Invalid relink 0x2628 clip payload.")
            source_name_payload = name_blocks[0].items[0]
            source_name_length = struct.unpack_from("<I", source_name_payload, 0)[0]
            source_tail = source_name_payload[4 + source_name_length:]
            new_name_payload = bytearray(
                4 + len(new_clip_name_bytes) + len(source_tail)
            )
            struct.pack_into("<I", new_name_payload, 0, len(new_clip_name_bytes))
            new_name_payload[4:4 + len(new_clip_name_bytes)] = new_clip_name_bytes
            new_name_payload[4 + len(new_clip_name_bytes):] = source_tail
            if patch_root_timestamps:
                new_timestamp_offset = 4 + len(new_clip_name_bytes) + 8
                struct.pack_into(
                    "<I",
                    new_name_payload,
                    new_timestamp_offset,
                    placement_start_samples,
                )
                struct.pack_into(
                    "<I",
                    new_name_payload,
                    new_timestamp_offset + 4,
                    placement_start_samples,
                )
            elif new_virtual_embedded_reference is not None:
                new_embedded_reference_offset = (
                    4 + len(new_clip_name_bytes) + virtual_embedded_tail_offset
                )
                struct.pack_into(
                    "<I",
                    new_name_payload,
                    new_embedded_reference_offset,
                    new_virtual_embedded_reference,
                )
            name_blocks[0].items[0] = new_name_payload

            clip_count_payload = bytearray(clip_list.items[0])
            struct.pack_into("<I", clip_count_payload, 0, len(definitions) + 1)
            clip_list.items[0] = clip_count_payload
            last_definition_position = max(
                index for index, item in enumerate(clip_list.items)
                if isinstance(item, PTBlock) and item.content_type == 0x2629
            )
            clip_list.items.insert(last_definition_position + 1, new_definition)

            target_event_payload = bytearray(target_block.items[0])
            struct.pack_into("<I", target_event_payload, 2, len(definitions))
            target_block.items[0] = target_event_payload

            _publish_new_wave(temporary_path, new_audio_path)
            temporary_path = None
            return {
                "clip_id": len(definitions),
                "clip_name": new_clip_name,
                "physical_index": new_media_index,
                "physical_filename": new_filename,
            }
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if temporary_path is not None:
                try:
                    os.remove(temporary_path)
                except FileNotFoundError:
                    pass

    def duplicate_clip(self, clip_name, hh, mm, ss, ff, mute=False):
        """Atomically duplicate one unambiguous visible audio placement."""
        original_root_items = copy.deepcopy(self.root_items)
        original_removed_offsets = list(getattr(self, '_removed_offsets', []))
        try:
            return self._duplicate_clip_impl(clip_name, hh, mm, ss, ff, mute)
        except Exception:
            self.root_items = original_root_items
            self._removed_offsets = original_removed_offsets
            raise

    def _duplicate_clip_impl(self, clip_name, hh, mm, ss, ff, mute=False):
        if not isinstance(mute, bool):
            raise TypeError("mute must be a boolean.")

        engine = TimecodeEngine(self.sample_rate, self.frame_rate_enum)
        new_samples = engine.timecode_to_samples(hh, mm, ss, ff)
        if new_samples > 0xFFFFFFFFFFFFFFFF:
            raise ValueError("Target sample position is outside the UInt64 range.")
        clip_id = self._resolve_unique_clip_id(clip_name)
        timeline_events = self._validated_main_timeline_events()
        placements = []
        for entry in timeline_events:
            _, event, _, payload = entry
            if self._audio_timeline_event_kind(event, payload) != "audio":
                continue
            if struct.unpack_from("<I", payload, 2)[0] == clip_id:
                placements.append(entry)

        if not placements:
            raise ValueError(f"Clip '{clip_name}' has no visible audio placement.")
        if len(placements) != 1:
            raise ValueError(
                f"Clip '{clip_name}' has multiple visible placements; "
                "the duplicate source is ambiguous."
            )

        target_b1052, target_event, _, source_payload = placements[0]
        if len(source_payload) != 35:
            raise ValueError("Audio event 0x104f payload must be exactly 35 bytes.")
        source_start = self._event_anchor(source_payload)
        source_length = self._editable_audio_clip_info_by_id(clip_id)["length"]
        related_fades = self._fade_bindings_for_audio_placement(
            source_start, source_length, target_b1052, timeline_events
        )
        if related_fades or source_payload[33] != 0:
            raise NotImplementedError(
                "Duplicating a clip placement with attached fades is not supported safely yet."
            )

        header = bytearray(target_b1052.items[0])
        nlen = struct.unpack_from("<I", header, 0)[0]
        count_offset = 4 + nlen
        current_count = struct.unpack_from("<I", header, count_offset)[0]
            
        # Duplicate the event
        new_event = copy.deepcopy(target_event)
        # Clear the original_offset so it is treated as a new block (won't inherit 0002 pointer)
        self._wipe_offsets_recursive(new_event)
        
        b104f = next(c for c in new_event.items if isinstance(c, PTBlock) and c.content_type == 0x104f)
        payload = bytearray(b104f.items[0])
        
        payload[0] = 0x01 if mute else 0x00
        struct.pack_into("<Q", payload, 7, new_samples)
            
        b104f.items[0] = payload
        
        # Insert after events at the same timestamp, but before the first later
        # event. The resulting 0x1052 playlist remains chronological.
        insert_idx = 1
        for i in range(1, len(target_b1052.items)):
            event = target_b1052.items[i]
            if not isinstance(event, PTBlock) or event.content_type != 0x1050:
                continue
            event_104f = next((c for c in event.items if isinstance(c, PTBlock) and c.content_type == 0x104f), None)
            if not event_104f or not event_104f.items or not isinstance(event_104f.items[0], (bytes, bytearray)):
                continue
            event_payload = event_104f.items[0]
            if len(event_payload) < 15:
                continue
            event_timestamp = self._event_anchor(event_payload)
            if event_timestamp > new_samples:
                insert_idx = i
                break
            insert_idx = i + 1

        target_b1052.items.insert(insert_idx, new_event)

        struct.pack_into("<I", header, count_offset, current_count + 1)
        target_b1052.items[0] = header
        
        logger.info(
            "Duplicated clip %r to %02d:%02d:%02d:%02d, mute=%s",
            clip_name, hh, mm, ss, ff, mute,
        )
        
        return clip_id

    
    def split_clip(self, track_name, clip_name, cut_hh, cut_mm, cut_ss, cut_ff):
        """Atomically split one audio placement into two virtual sub-clips."""
        components = (cut_hh, cut_mm, cut_ss, cut_ff)
        if any(isinstance(value, bool) or not isinstance(value, int) for value in components):
            raise TypeError("Timecode components must be integers.")
        if (
            cut_hh < 0 or cut_mm < 0 or cut_mm > 59
            or cut_ss < 0 or cut_ss > 59 or cut_ff < 0
        ):
            raise ValueError("Invalid cut timecode components.")

        engine = TimecodeEngine(self.sample_rate, self.frame_rate_enum)
        _, is_drop_frame = engine.get_frame_rate()
        nominal_fps = engine._nominal_fps()
        if cut_ff >= nominal_fps:
            raise ValueError(f"Frame component must be below {nominal_fps}.")
        if is_drop_frame and cut_mm % 10 != 0 and cut_ss == 0 and cut_ff < engine._drop_frame_count():
            raise ValueError("Cut timecode falls on a dropped frame number.")

        original_root_items = copy.deepcopy(self.root_items)
        original_removed_offsets = list(getattr(self, '_removed_offsets', []))
        try:
            return self._split_clip_impl(
                track_name, clip_name, cut_hh, cut_mm, cut_ss, cut_ff
            )
        except Exception:
            self.root_items = original_root_items
            self._removed_offsets = original_removed_offsets
            raise

    def _split_clip_impl(self, track_name, clip_name, cut_hh, cut_mm, cut_ss, cut_ff):
        engine = TimecodeEngine(self.sample_rate, self.frame_rate_enum)
        cut_samples = engine.timecode_to_samples(cut_hh, cut_mm, cut_ss, cut_ff)
        if not isinstance(track_name, str) or not track_name:
            raise ValueError("track_name must be a non-empty string.")
        if not isinstance(clip_name, str) or not clip_name:
            raise ValueError("clip_name must be a non-empty string.")
        
        # 1. Find the clip definition (0x2629)
        clip_lists = self._root_blocks(0x262a)
        if not clip_lists:
            raise ValueError("No clip list (0x262a) found.")
        if len(clip_lists) != 1:
            raise ValueError("Ambiguous session: multiple root 0x262a clip lists.")
        b262a = clip_lists[0]
        if (
            not b262a.items
            or not isinstance(b262a.items[0], (bytes, bytearray))
            or len(b262a.items[0]) < 4
        ):
            raise ValueError("Invalid 0x262a clip counter payload.")

        orig_2629 = None
        orig_clip_id = -1
        clips = [c for c in b262a.items if isinstance(c, PTBlock) and c.content_type == 0x2629]
        declared_clips = struct.unpack_from("<I", b262a.items[0], 0)[0]
        if declared_clips != len(clips):
            raise ValueError(
                f"Inconsistent 0x262a clip count: declared={declared_clips}, "
                f"actual={len(clips)}."
            )

        clip_names = []
        for i, c in enumerate(clips):
            name_blocks = [
                item for item in c.items
                if isinstance(item, PTBlock) and item.content_type == 0x2628
            ]
            if (
                len(name_blocks) != 1
                or not name_blocks[0].items
                or not isinstance(name_blocks[0].items[0], (bytes, bytearray))
                or len(name_blocks[0].items[0]) < 4
            ):
                raise ValueError("Invalid 0x2629 clip definition.")
            pl = name_blocks[0].items[0]
            nlen = struct.unpack_from("<I", pl, 0)[0]
            if 4 + nlen > len(pl):
                raise ValueError("Invalid 0x2628 clip name length.")
            try:
                name = pl[4:4 + nlen].decode('utf-8').strip('\x00')
            except UnicodeDecodeError as exc:
                raise ValueError("Invalid UTF-8 clip name.") from exc
            clip_names.append(name)
            if name == clip_name:
                if orig_2629 is not None:
                    raise ValueError(f"Clip name '{clip_name}' is ambiguous in the session.")
                orig_2629 = c
                orig_clip_id = i

        if not orig_2629:
            raise ValueError(f"Clip '{clip_name}' not found.")
            
        # 2. Extract original length and timestamps
        b2628_orig = next((x for x in orig_2629.items if isinstance(x, PTBlock) and x.content_type == 0x2628), None)
        pl_orig = b2628_orig.items[0]
        nlen = struct.unpack_from("<I", pl_orig, 0)[0]
        offset = 4 + nlen
        if offset + 17 > len(pl_orig):
            raise ValueError("Invalid root 0x2628 clip payload.")
        
        hdr = pl_orig[offset:offset+5]
        if hdr not in (
            b"\x00\x00\x30\x44\x00",
            b"\x00\x00\x40\x44\x00",
            b"\x01\x00\x30\x44\x00",
        ):
            raise ValueError(
                "Clip is already a split or has an unsupported root layout."
            )
            
        # In a UInt24 root the very next byte is already the low byte of
        # the first timestamp; it need not be zero or frame-aligned.
        length_width = hdr[2] >> 4
        timestamps_at = offset + 5 + length_width
        orig_length = int.from_bytes(pl_orig[offset + 5:timestamps_at], "little")
        left_timestamps = struct.unpack_from("<II", pl_orig, timestamps_at)

        # 3. Find the track and event on the timeline
        track_maps = self._root_blocks(0x1054)
        if not track_maps:
            raise ValueError("No track map (0x1054) found.")
        if len(track_maps) != 1:
            raise ValueError("Ambiguous session: multiple root 0x1054 track maps.")
        b1054 = track_maps[0]
        if (
            not b1054.items
            or not isinstance(b1054.items[0], (bytes, bytearray))
            or len(b1054.items[0]) < 4
        ):
            raise ValueError("Invalid 0x1054 track counter payload.")
        tracks = [
            item for item in b1054.items
            if isinstance(item, PTBlock) and item.content_type == 0x1052
        ]
        declared_tracks = struct.unpack_from("<I", b1054.items[0], 0)[0]
        if declared_tracks != len(tracks):
            raise ValueError(
                f"Inconsistent 0x1054 track count: declared={declared_tracks}, "
                f"actual={len(tracks)}."
            )

        matching_tracks = []
        for track in tracks:
            if (
                not track.items
                or not isinstance(track.items[0], (bytes, bytearray))
                or len(track.items[0]) < 8
            ):
                raise ValueError("Invalid 0x1052 playlist header.")
            track_header = track.items[0]
            track_name_length = struct.unpack_from("<I", track_header, 0)[0]
            count_offset = 4 + track_name_length
            if count_offset + 4 > len(track_header):
                raise ValueError("Invalid 0x1052 event counter offset.")
            try:
                parsed_name = track_header[4:count_offset].decode('utf-8').strip('\x00')
            except UnicodeDecodeError as exc:
                raise ValueError("Invalid UTF-8 track name.") from exc
            events = [
                item for item in track.items
                if isinstance(item, PTBlock) and item.content_type == 0x1050
            ]
            declared_events = struct.unpack_from("<I", track_header, count_offset)[0]
            if declared_events != len(events):
                raise ValueError(
                    f"Inconsistent 0x1052 event count: declared={declared_events}, "
                    f"actual={len(events)}."
                )
            if parsed_name == track_name:
                matching_tracks.append(track)

        if not matching_tracks:
            raise ValueError(f"Track '{track_name}' not found.")
        if len(matching_tracks) != 1:
            raise ValueError(f"Track name '{track_name}' is ambiguous in the session.")
        b1052 = matching_tracks[0]
            
        matching_events = []
        for i, ev in enumerate(b1052.items):
            if isinstance(ev, PTBlock) and ev.content_type == 0x1050:
                event_payloads = [
                    item for item in ev.items
                    if isinstance(item, PTBlock) and item.content_type == 0x104f
                ]
                if (
                    len(event_payloads) != 1
                    or not event_payloads[0].items
                    or not isinstance(event_payloads[0].items[0], (bytes, bytearray))
                    or len(event_payloads[0].items[0]) < 16
                ):
                    raise ValueError("Invalid 0x1050 timeline event.")
                payload = event_payloads[0].items[0]
                if self._audio_timeline_event_kind(ev, payload) != "audio":
                    continue
                ev_clip_id = struct.unpack_from("<I", payload, 2)[0]
                if ev_clip_id == orig_clip_id:
                    ts = self._event_anchor(payload)
                    if ts < cut_samples < ts + orig_length:
                        matching_events.append((i, ev, event_payloads[0], ts))

        if not matching_events:
            raise ValueError(f"Could not find an instance of clip '{clip_name}' on track '{track_name}' that spans the cut timecode.")
        if len(matching_events) != 1:
            raise ValueError("Multiple clip placements span the requested cut timecode.")

        orig_1050_idx, orig_1050, orig_104f, event_start_samples = matching_events[0]
        related_fades = self._fade_bindings_for_audio_placement(
            event_start_samples, orig_length, b1052
        )
        if related_fades:
            raise NotImplementedError(
                "Splitting a clip with attached fades is not supported safely yet."
            )
            
        relative_cut_samples = cut_samples - event_start_samples
        rem_length = orig_length - relative_cut_samples
        if relative_cut_samples > 0xFFFFFF:
            raise ValueError(
                "Split source offset must fit in the verified 24-bit field."
            )
        if cut_samples > 0xFFFFFFFF:
            raise ValueError("Split timestamp exceeds the 32-bit 0x2628 timestamp range.")

        suffix_values = []
        prefix = clip_name + "-"
        for existing_name in clip_names:
            if existing_name.startswith(prefix):
                suffix = existing_name[len(prefix):]
                if suffix.isdigit():
                    suffix_values.append(int(suffix))
        left_suffix = max(suffix_values, default=0) + 1
        right_suffix = left_suffix + 1
        new_clip_name_01 = f"{clip_name}-{left_suffix:02d}"
        new_clip_name_02 = f"{clip_name}-{right_suffix:02d}"
        
        # 4. The fragments share the source media and the gain curve (in
        # source coordinates). Only their Clip List IDs and UUIDs are new.
        clip_01, clip_02 = self._virtual_clip_definitions(clips, orig_clip_id, [
            (new_clip_name_01, 0, relative_cut_samples, left_timestamps),
            (new_clip_name_02, relative_cut_samples, rem_length, (cut_samples, cut_samples)),
        ])

        # 5. Append to 0x262a.
        count_ba = bytearray(b262a.items[0])
        old_count = declared_clips
        idx_01, idx_02 = old_count, old_count + 1
        struct.pack_into("<I", count_ba, 0, old_count + 2)
        b262a.items[0] = count_ba
        last_clip_position = max(
            index for index, item in enumerate(b262a.items)
            if isinstance(item, PTBlock) and item.content_type == 0x2629
        )
        b262a.items.insert(last_clip_position + 1, clip_01)
        b262a.items.insert(last_clip_position + 2, clip_02)
        
        # 6. Update Timeline (0x1052)
        cut_abs_ts = cut_samples

        # Create ev_02 as a deep copy with new clip ID and timestamp
        ev_02 = copy.deepcopy(orig_1050)
        self._wipe_offsets_recursive(ev_02)
        ev_02_104f = next(
            item for item in ev_02.items
            if isinstance(item, PTBlock) and item.content_type == 0x104f
        )
        p_02 = bytearray(ev_02_104f.items[0])
        struct.pack_into("<I", p_02, 2, idx_02)
        struct.pack_into("<Q", p_02, 7, cut_abs_ts)
        ev_02_104f.items[0] = bytearray(p_02)
        
        # Mutate the original event IN PLACE to become ev_01.
        # CRITICAL: We must NOT pop() the original event, because its pointer
        # exists in the 0x0002 table. Removing it creates a dangling pointer
        # that causes "Magic ID does not match".
        p_orig = bytearray(orig_104f.items[0])
        struct.pack_into("<I", p_orig, 2, idx_01)
        orig_104f.items[0] = bytearray(p_orig)
        
        # Insert ev_02 AFTER the mutated orig (now ev_01)
        b1052.items.insert(orig_1050_idx + 1, ev_02)
        
        # Update event counter (+1, not +2, because we only inserted one new event)
        hdr = bytearray(b1052.items[0])
        nlen = struct.unpack_from("<I", hdr, 0)[0]
        count_offset = 4 + nlen
        old_count = struct.unpack_from("<I", hdr, count_offset)[0]
        struct.pack_into("<I", hdr, count_offset, old_count + 1)
        b1052.items[0] = bytearray(hdr)
        
        return orig_clip_id, idx_01, idx_02, cut_abs_ts
        
    def add_crossfade(self, track_name, clip_name, cut_hh, cut_mm, cut_ss, cut_ff, fade_hh, fade_mm, fade_ss, fade_ff):
        """Atomically split a clip and add a centered Equal Power crossfade."""
        engine = TimecodeEngine(self.sample_rate, self.frame_rate_enum)
        fade_samples = engine.duration_to_samples(
            fade_hh, fade_mm, fade_ss, fade_ff
        )
        if fade_samples <= 0:
            raise ValueError("Crossfade duration must be greater than zero.")
        if fade_samples > 0xFFFF:
            raise ValueError("Crossfade duration exceeds the 16-bit geometry limit.")

        self._validated_fade_geometry_list()

        # split_clip() necessarily performs several linked mutations. Keep the
        # composite operation transactional so a late structural error cannot
        # leave a half-split session in memory and later be saved accidentally.
        original_root_items = copy.deepcopy(self.root_items)
        original_removed_offsets = list(getattr(self, '_removed_offsets', []))
        try:
            return self._add_crossfade_impl(
                track_name, clip_name,
                cut_hh, cut_mm, cut_ss, cut_ff,
                fade_hh, fade_mm, fade_ss, fade_ff,
            )
        except Exception:
            self.root_items = original_root_items
            self._removed_offsets = original_removed_offsets
            raise

    def _add_crossfade_impl(self, track_name, clip_name, cut_hh, cut_mm, cut_ss, cut_ff, fade_hh, fade_mm, fade_ss, fade_ff):
        """Splits a clip and injects a crossfade at the split point."""
        # Split inside the public transaction. Both halves must provide
        # the samples used by the centered transition (including odd lengths).
        _, idx_01, idx_02, cut_abs_ts = self.split_clip(
            track_name, clip_name, cut_hh, cut_mm, cut_ss, cut_ff
        )
        engine = TimecodeEngine(self.sample_rate, self.frame_rate_enum)
        fade_samples = engine.duration_to_samples(fade_hh, fade_mm, fade_ss, fade_ff)
        half_fade = fade_samples // 2
        if (self._audio_clip_info_by_id(idx_01)["length"] < half_fade
                or self._audio_clip_info_by_id(idx_02)["length"] < fade_samples - half_fade):
            raise ValueError("Centered crossfade extends beyond the original clip.")

        # 2. Geometry (0x262f)
        b2630, geometries = self._validated_fade_geometry_list()
        count_ba = bytearray(b2630.items[0])
        old_count = len(geometries)
        struct.pack_into("<I", count_ba, 0, old_count + 1)
        b2630.items[0] = count_ba
        
        # Native crossfade geometry is a fixed 34-byte payload. Both pre-roll
        # and total duration are UInt16 LE, followed by the Equal Power flags.
        geom_pl = bytearray(34)
        geom_pl[5] = 0x22
        struct.pack_into("<H", geom_pl, 8, half_fade)
        struct.pack_into("<H", geom_pl, 10, fade_samples)
        geom_pl[12] = 0x01
        geom_pl[13] = 0x01
        
        new_262f = PTBlock(2, 0x262f, 0)
        new_262f.items = [bytes(geom_pl)]
        b2630.items.append(new_262f)
        
        # 3. Fade Event (0x1050). Reuse the strict playlist validator so an
        # invalid UTF-8 name or inconsistent count can never be ignored while
        # resolving the target track.
        matching_tracks = [
            playlist
            for playlist, name, _ in self._validated_main_playlists()
            if name == track_name
        ]
        if not matching_tracks:
            raise ValueError(f"Track '{track_name}' not found.")
        if len(matching_tracks) != 1:
            raise ValueError(f"Track name '{track_name}' is ambiguous.")
        b1052 = matching_tracks[0]
                        
        # A Clip Group macro or fade may have the same numeric ID.
        right = self._unique_fade_edge(b1052, self._validated_main_timeline_events(),
                                       idx_02, "start", cut_abs_ts)
        right_104f = right["block"]
        ev_idx = b1052.items.index(right["event"])

        # Pro Tools marks both the fade and the right-hand audio event as
        # linked at byte +33. The fade itself is active (mute byte +0 = 0).
        right_payload = bytearray(right_104f.items[0])
        right_payload[33] = 0x01
        right_104f.items[0] = right_payload

        p104f = bytearray(35)
        p104f[0] = 0x00
        # Fade events index 0x2630 geometries; old_count is the index of the
        # geometry appended above. It is not an audio clip ID.
        struct.pack_into("<I", p104f, 2, old_count)
        struct.pack_into("<q", p104f, 7, cut_abs_ts)
        p104f[15:35] = bytes.fromhex("01feff00000000ffffffffffffffff0000000000")
        p104f[33] = 0x01
        
        new_104f = PTBlock(10, 0x104f, 0)  # block_type=10, NOT 3
        new_104f.items = [bytes(p104f)]
        
        new_1050 = PTBlock(3, 0x1050, 0)
        new_1050.items = [new_104f, b"\x01\x01\x01"]
        
        # Insert exactly at ev_02's index, pushing ev_02 down
        b1052.items.insert(ev_idx, new_1050)
        
        hdr = bytearray(b1052.items[0])
        nlen = struct.unpack_from("<I", hdr, 0)[0]
        count_offset = 4 + nlen
        old_count = struct.unpack_from("<I", hdr, count_offset)[0]
        struct.pack_into("<I", hdr, count_offset, old_count + 1)
        b1052.items[0] = bytearray(hdr)
                
    def add_fade(self, track_name, clip_name, target_hh, target_mm, target_ss, target_ff, fade_type="in", duration_hh=0, duration_mm=0, duration_ss=0, duration_ff=0, fade_shape="power"):
        """Atomically add one standalone fade with a native geometry ID."""
        original_root_items = copy.deepcopy(self.root_items)
        original_removed_offsets = list(getattr(self, '_removed_offsets', []))
        try:
            return self._add_fade_impl(
                track_name, clip_name,
                target_hh, target_mm, target_ss, target_ff,
                fade_type,
                duration_hh, duration_mm, duration_ss, duration_ff,
                fade_shape,
            )
        except Exception:
            self.root_items = original_root_items
            self._removed_offsets = original_removed_offsets
            raise

    def _add_fade_impl(self, track_name, clip_name, target_hh, target_mm, target_ss, target_ff, fade_type="in", duration_hh=0, duration_mm=0, duration_ss=0, duration_ff=0, fade_shape="power"):

        if not isinstance(track_name, str) or not track_name:
            raise ValueError("track_name must be a non-empty string.")
        if not isinstance(clip_name, str) or not clip_name:
            raise ValueError("clip_name must be a non-empty string.")
        if not isinstance(fade_type, str):
            raise TypeError("fade_type must be a string.")
        if not isinstance(fade_shape, str):
            raise TypeError("fade_shape must be a string.")

        # 1. Convert duration to samples
        engine = TimecodeEngine(self.sample_rate, self.frame_rate_enum)
        fade_length_samples = engine.duration_to_samples(duration_hh, duration_mm, duration_ss, duration_ff)
        if fade_length_samples <= 0:
            fade_length_samples = self.sample_rate
        if fade_length_samples > 0xFFFF:
            raise ValueError("Standalone fade length exceeds the 16-bit geometry limit.")

        fade_type = fade_type.lower()
        if fade_type not in ["in", "out"]:
            raise ValueError("fade_type must be 'in' or 'out'")

        fade_shapes = {"power": 0x01, "linear": 0x02}
        fade_shape = fade_shape.lower()
        if fade_shape not in fade_shapes:
            raise ValueError("fade_shape must be 'power' or 'linear'")
        shape_byte = fade_shapes[fade_shape]
            
        target_samples = engine.timecode_to_samples(target_hh, target_mm, target_ss, target_ff)

        # 2. Resolve the parent clip ID and its duration.
        clip_id = self._resolve_unique_clip_id(clip_name)
        clip_info = self._editable_audio_clip_info_by_id(clip_id)
        clip_length = clip_info["length"]
        if clip_length <= 0:
            raise ValueError(f"Clip '{clip_name}' has no positive duration.")

        # 3. Resolve the requested track and the exact clip instance at target.
        matching_tracks = [
            playlist for playlist, name, _ in self._validated_main_playlists()
            if name == track_name
        ]
        if not matching_tracks:
            raise ValueError(f"Track '{track_name}' not found")
        if len(matching_tracks) != 1:
            raise ValueError(f"Track name '{track_name}' is ambiguous in the session.")
        b1052 = matching_tracks[0]

        matching_instances = []
        timeline_events = self._validated_main_timeline_events()
        for playlist, event, _, payload in timeline_events:
            if playlist is not b1052:
                continue
            event_start = self._event_anchor(payload)
            if self._audio_timeline_event_kind(event, payload) != "audio":
                continue
            event_clip_id = struct.unpack_from("<I", payload, 2)[0]
            if event_clip_id != clip_id:
                continue
            event_end = event_start + clip_length
            target_in_instance = (
                event_start <= target_samples < event_end
                if fade_type == "in"
                else event_start < target_samples <= event_end
            )
            if target_in_instance:
                matching_instances.append((event_start, event_end))

        if not matching_instances:
            raise ValueError(
                f"No instance of clip '{clip_name}' on track '{track_name}' contains the requested fade target."
            )
        if len(matching_instances) > 1:
            raise ValueError("Fade target is ambiguous across multiple clip instances.")

        event_start, event_end = matching_instances[0]
        if fade_type == "in" and target_samples + fade_length_samples > event_end:
            raise ValueError("Fade In extends past the end of the clip instance.")
        if fade_type == "out" and target_samples - fade_length_samples < event_start:
            raise ValueError("Fade Out extends before the start of the clip instance.")

        b2630, existing_geometries = self._validated_fade_geometry_list()
        count_ba = bytearray(b2630.items[0])
        geometry_count = len(existing_geometries)
        _, _, existing_fade_bindings = self._validated_fade_geometry_bindings(
            timeline_events
        )
        for entry, _, geometry in existing_fade_bindings:
            if (entry[0] is b1052 and len(geometry.items[0]) in _VARIABLE_CROSSFADES
                    and struct.unpack_from("<Q", entry[3], 7)[0]
                    in (event_start, event_end)):
                raise NotImplementedError(
                    f"Editing audio attached to a compact {len(geometry.items[0])}-byte crossfade "
                    "is not verified."
                )
        self._unique_fade_edge(b1052, timeline_events, clip_id,
                               "start" if fade_type == "in" else "end", target_samples)
        expected_geometry_lengths = (22, 23) if fade_type == "in" else (26, 27, 29)
        if any(
            entry[0] is b1052
            and struct.unpack_from("<Q", entry[3], 7)[0] == target_samples
            and len(geometry.items[0]) in expected_geometry_lengths
            for entry, _, geometry in existing_fade_bindings
        ):
            raise ValueError("A fade already exists for this clip at the target timecode.")

        # 4. Build geometry (0x262f)
        if fade_type == "in":
            # 22-byte format
            fade_geom_payload = bytearray(bytes.fromhex("00000000002000000000030100000000000000000000"))
            fade_geom_payload[8:10] = struct.pack("<H", fade_length_samples & 0xFFFF)
            fade_geom_payload[11] = shape_byte
            fade_ts = target_samples
            insert_after = False
        else:
            # Native Fade Out geometry is 27 bytes. The length is repeated at
            # offsets +8 and +10, followed by mode 0x02 and the shape byte.
            fade_geom_payload = bytearray(bytes.fromhex(
                "000000000022000000000000020200000000000000000000000000"
            ))
            length_bytes = struct.pack("<H", fade_length_samples & 0xFFFF)
            fade_geom_payload[8:10] = length_bytes
            fade_geom_payload[10:12] = length_bytes
            fade_geom_payload[13] = shape_byte
            fade_ts = target_samples
            insert_after = True

        new_262f = PTBlock(2, 0x262f)
        new_262f.original_offset = -1
        new_262f.items = [fade_geom_payload]

        # 5. Build fade event (0x1050)
        p104f = bytearray(35)
        p104f[0] = 0x00
        # Fade events index the global 0x2630 geometry list, not 0x262a.
        new_geometry_id = geometry_count
        struct.pack_into("<I", p104f, 2, new_geometry_id)
        struct.pack_into("<Q", p104f, 7, fade_ts)
        p104f[15:35] = bytes.fromhex("01feff00000000ffffffffffffffff0000000000")

        new_104f = PTBlock(10, 0x104f, 0)
        new_104f.original_offset = -1
        new_104f.items = [bytes(p104f)]

        new_1050 = PTBlock(3, 0x1050, 0)
        new_1050.original_offset = -1
        new_1050.items = [new_104f, b"\x01\x01\x01"]

        # Insert safely by chronological order of timestamp!
        # Instead of searching for the clip and inserting next to it, 
        # just find the correct insertion index to maintain chronological sort.
        insert_idx = 1 # Start after header (index 0)
        for i in range(1, len(b1052.items)):
            ev = b1052.items[i]
            if isinstance(ev, PTBlock) and ev.content_type == 0x1050:
                b104f = next((x for x in ev.items if isinstance(x, PTBlock) and x.content_type == 0x104f), None)
                if b104f and len(b104f.items) > 0 and isinstance(b104f.items[0], (bytes, bytearray)) and len(b104f.items[0]) > 14:
                    ev_ts = struct.unpack_from("<Q", b104f.items[0], 7)[0]
                    # If the timestamp of the existing event is strictly greater than ours, we should insert here.
                    # Wait, for Fade In (insert_after=False), we should be BEFORE an event at the exact same timestamp.
                    # For Fade Out (insert_after=True), we should be AFTER an event at the exact same timestamp.
                    if ev_ts > fade_ts:
                        insert_idx = i
                        break
                    elif ev_ts == fade_ts and not insert_after:
                        insert_idx = i
                        break
                    else:
                        insert_idx = i + 1
        
        b1052.items.insert(insert_idx, new_1050)

        hdr = bytearray(b1052.items[0])
        name_len = struct.unpack_from("<I", hdr, 0)[0]
        count_offset = 4 + name_len
        old_count = struct.unpack_from("<I", hdr, count_offset)[0]
        struct.pack_into("<I", hdr, count_offset, old_count + 1)
        b1052.items[0] = bytearray(hdr)

        # Geometry order is independent of chronological event order. Each
        # event carries its geometry index, so new geometries are appended.
        geometry_positions = [
            index for index, item in enumerate(b2630.items)
            if isinstance(item, PTBlock) and item.content_type == 0x262f
        ]
        if geometry_positions:
            geometry_insert_index = geometry_positions[-1] + 1
        else:
            geometry_insert_index = 1
        b2630.items.insert(geometry_insert_index, new_262f)
        struct.pack_into("<I", count_ba, 0, geometry_count + 1)
        b2630.items[0] = count_ba

        return new_geometry_id

    def _validated_clip_gain_dictionary(self, *, reading=False):
        """Read bounded native static/envelope records, without magic scanning."""
        roots = self._root_blocks(0x2637)
        if not roots:
            raise ValueError("No Clip Gain dictionary (0x2637) found in session.")
        if len(roots) != 1:
            raise ValueError("Ambiguous session: multiple root 0x2637 Clip Gain dictionaries.")
        block = roots[0]
        if (block.block_type != 1 or len(block.items) != 1
                or not isinstance(block.items[0], (bytes, bytearray))
                or len(block.items[0]) < 4):
            raise ValueError("Invalid 0x2637 Clip Gain payload.")
        raw = bytes(block.items[0])
        count = struct.unpack_from("<I", raw, 0)[0]
        if count > (len(raw) - 4) // 30:
            raise ValueError("Inconsistent 0x2637 point count or truncated records.")
        records = []
        offset = 4
        for index in range(count):
            if len(raw) - offset < 8 or raw[offset:offset + 4] != b"\x01\x46\x01\x00":
                raise ValueError("Invalid 0x2637 record header at index %d." % index)
            size = struct.unpack_from("<I", raw, offset + 4)[0]
            end = offset + 8 + size
            if end > len(raw):
                raise ValueError("Truncated 0x2637 record at index %d." % index)
            record = raw[offset:end]
            if size == 0x16:
                # Some native static points have nonzero metadata at +18.
                # The only node is still at +22 (zero), with its scalar at
                # +26. Do not interpret the metadata or generalize to curves.
                if (record[:18] != _STATIC_GAIN_HEADER[:18]
                        or (not reading and record[18:22] != bytes(4))
                        or record[22:26] != bytes(4)
                        or not math.isfinite(struct.unpack_from("<f", record, 26)[0])):
                    raise ValueError("Invalid static Clip Gain record at index %d." % index)
            elif size > 0x16 and (size - 0x16) % 8 == 0:
                node_count = 1 + (size - 0x16) // 8
                if node_count > 65536:
                    raise ValueError("Clip Gain segment count exceeds UInt16.")
                envelope_header = struct.pack(
                    "<4sI2xIHHI", b"\x01\x46\x01\x00", size,
                    node_count, 4, node_count - 1, 0,
                )
                if record[:22] != envelope_header:
                    raise ValueError("Invalid Clip Gain envelope header at index %d." % index)
                nodes = [struct.unpack_from("<If", record, 22 + 8 * i) for i in range(node_count)]
                if (nodes[0][0] != 0 or any(not math.isfinite(value) for _, value in nodes)
                        or any(nodes[i][0] <= nodes[i - 1][0] for i in range(1, node_count))):
                    raise ValueError("Invalid Clip Gain nodes at index %d." % index)
            else:
                raise NotImplementedError("Unsupported Clip Gain record size 0x%x." % size)
            records.append((offset, record))
            offset = end
        if offset != len(raw):
            raise ValueError("Inconsistent 0x2637 point count or trailing bytes.")
        return block, raw, records

    def _clip_gain_link(self, definition, clip_id, *, allow_compact=False, legacy_ids=None):
        """Locate a gain index from the field widths, never from UUID bytes."""
        blocks = [b for b in definition.items
                  if isinstance(b, PTBlock) and b.content_type == 0x2628]
        legacy = legacy_ids is not None and definition.block_type == 6
        if (len(blocks) != 1
                or (legacy and blocks[0].block_type != 2)
                or (not legacy and (definition.block_type != 11
                    or blocks[0].block_type not in ((4, 5) if allow_compact else (4,))))
                or len(blocks[0].items) != 1
                or not isinstance(blocks[0].items[0], (bytes, bytearray))):
            raise ValueError("Invalid Clip Gain definition payload.")
        payload = blocks[0].items[0]
        info = self._decode_audio_clip_payload(payload, block_type=blocks[0].block_type)
        a = 4 + struct.unpack_from("<I", payload)[0]
        length_sync, refs, extra = payload[a + 2:a + 5]
        # The -6 index belongs to the fixed 39-byte suffix of type 4.
        # Verify the boundary from the front, not by testing whether
        # some bytes in a UUID or truncated tail look like a valid index.
        suffix = (a + 5 + (info["flags"] >> 12)
                  + (length_sync >> 4) + (length_sync & 15)
                  + (refs >> 4) + (refs & 15) + extra)
        if legacy:
            # In this read-only profile the entire dictionary is empty.
            # There is no final UInt16 after -1. Never edit using -6.
            tail = payload[suffix:]
            key = bytes(tail[20:32])
            if (len(tail) != 37 or length_sync not in (0x20, 0x30)
                    or refs not in (0, 0x33, 0x44) or extra not in (0, 8)
                    or tail[:20] != bytes.fromhex("feff00000000ffff04000400") + bytes(8)
                    or (key != bytes(12) and key not in legacy_ids)
                    or tail[32:] != b"\0\xff\xff\xff\xff"):
                raise ValueError(f"Unverified legacy Clip Gain link for clip ID {clip_id}.")
            return blocks[0], payload, -1
        if blocks[0].block_type == 5:
            # The compact definition has an extra identity after the
            # terminator. Verify it against the separate 48-byte record.
            (_, _, identity), (_, _, media) = self._validated_2629_fixed_records(definition)
            if (info["flags"] or refs or extra or len(payload) != suffix + 55
                    or payload[suffix:suffix + 33] != bytes.fromhex("feff00000000ffff04000400") + bytes(21)
                    or payload[suffix + 37:suffix + 39] != bytes(2)
                    or identity[22] != 0xff or identity[:4] != media[96:100]
                    or not any(identity[23:39]) or identity[23:39] != payload[-16:]):
                raise ValueError(f"Unverified compact Clip Gain identity for clip ID {clip_id}.")
        elif (extra not in (0, 8) or len(payload) != suffix + 39
                or payload[suffix:suffix + 2] != b"\xfe\xff"
                or payload[-2:] != b"\x00\x00"):
            raise ValueError(f"Unverified Clip Gain index layout for clip ID {clip_id}.")
        index = struct.unpack_from("<i", payload, suffix + 33)[0]
        return blocks[0], payload, index

    def _validated_clip_gain_links(self, record_count, *, reading=False):
        """Validate all per-definition references before a targeted read/write."""
        roots = self._root_blocks(0x262a)
        if len(roots) != 1 or roots[0].block_type != 1:
            raise ValueError("A unique audio Clip List is required for Clip Gain.")
        definitions = [b for b in roots[0].items
                       if isinstance(b, PTBlock) and b.content_type == 0x2629]
        if (not roots[0].items or not isinstance(roots[0].items[0], (bytes, bytearray))
                or len(roots[0].items[0]) < 4
                or struct.unpack_from("<I", roots[0].items[0])[0] != len(definitions)):
            raise ValueError("Invalid audio Clip List count for Clip Gain.")
        legacy_ids = None
        if definitions and all(d.block_type == 6 for d in definitions):
            if not reading or record_count:
                raise NotImplementedError("Legacy Clip Gain requires an empty dictionary and is read-only.")
            mixer = _Mixer(self)
            legacy_ids = set()
            for _, _, owner in mixer._tracks(None):
                identity = mixer._child(mixer._child(owner, 0x102d), 0x2619)
                legacy_ids.add(bytes(identity.items[-1][4:16]))
        links = []
        for clip_id, definition in enumerate(definitions):
            link = self._clip_gain_link(definition, clip_id, allow_compact=True, legacy_ids=legacy_ids)
            index = link[2]
            if index != -1 and not 0 <= index < record_count:
                raise ValueError(f"Clip ID {clip_id} references invalid Clip Gain index {index}.")
            links.append(link)
        return links

    def _gain_clip_id(self, clip_name, clip_id):
        if clip_id is None:
            return self._resolve_unique_clip_id(clip_name)
        if isinstance(clip_id, bool) or not isinstance(clip_id, int):
            raise TypeError("Clip Gain clip_id must be an integer.")
        if not isinstance(clip_name, str) or not clip_name:
            raise ValueError("clip_name must be a non-empty string.")
        if self._audio_clip_info_by_id(clip_id)["name"] != clip_name:
            raise ValueError("Clip Gain clip_id does not match the supplied clip name.")
        return clip_id

    def get_clip_gain_automation(self, clip_name, *, clip_id=None):
        """Return source-relative ``{source_sample, db}`` nodes for a definition.

        Nodes do not move when a placement moves or its source head is trimmed.
        A missing gain record means an implicit constant 0 dB at source sample 0.
        Values are native float32 dB, not inferred display limits/sentinels.
        Pass the matching zero-based Audio clip_id to disambiguate a name.
        """
        clip_id = self._gain_clip_id(clip_name, clip_id)
        _, _, records = self._validated_clip_gain_dictionary(reading=True)
        links = self._validated_clip_gain_links(len(records), reading=True)
        index = links[clip_id][2]
        if index == -1:
            return [{"source_sample": 0, "db": 0.0}]
        record = records[index][1]
        count = struct.unpack_from("<I", record, 10)[0]
        return [{"source_sample": sample, "db": value}
                for sample, value in (struct.unpack_from("<If", record, 22 + 8 * i)
                                      for i in range(count))]

    def set_clip_gain_automation(self, clip_name, nodes, *, clip_id=None):
        """Replace source-relative nodes; clone shared records before editing.

        Accept ``(source_sample, db)`` pairs or the dictionaries returned by
        get_clip_gain_automation(). First sample must be 0; later samples must
        strictly increase. Only finite float32 values are accepted; no guessed
        -infinity sentinel or display clamp is introduced. A supplied clip_id
        must match the name. Save separately.
        """
        clip_id = self._gain_clip_id(clip_name, clip_id)
        self._editable_audio_clip_info_by_id(clip_id)
        if self.is_bigendian:
            raise NotImplementedError("Clip Gain editing requires little-endian PTX.")
        normalized = []
        for item in nodes:
            if isinstance(item, Mapping):
                if set(item) != {"source_sample", "db"}:
                    raise ValueError("Clip Gain nodes require source_sample and db.")
                sample, value = item["source_sample"], item["db"]
            else:
                if isinstance(item, (str, bytes, bytearray)):
                    raise TypeError("Clip Gain nodes must be pairs or mappings.")
                sample, value = item
            if isinstance(sample, bool) or not isinstance(sample, int):
                raise TypeError("Clip Gain source samples must be integers.")
            if not 0 <= sample <= 0xffffffff:
                raise ValueError("Clip Gain source samples must fit UInt32.")
            if isinstance(value, bool):
                raise TypeError("Clip Gain dB must be a finite number.")
            value = float(value)
            if not math.isfinite(value):
                raise ValueError("Clip Gain dB must be finite.")
            try:
                encoded_value = struct.pack("<f", value)
            except (OverflowError, struct.error) as exc:
                raise ValueError("Clip Gain dB must fit finite Float32.") from exc
            if not math.isfinite(struct.unpack("<f", encoded_value)[0]):
                raise ValueError("Clip Gain dB must fit finite Float32.")
            if normalized and sample <= normalized[-1][0]:
                raise ValueError("Clip Gain source samples must strictly increase.")
            normalized.append((sample, encoded_value))
            if len(normalized) > 65536:
                raise ValueError("Clip Gain supports at most 65536 nodes per record.")
        if not normalized or normalized[0][0] != 0:
            raise ValueError("Clip Gain nodes must begin at source sample 0.")
        count = len(normalized)
        size = 0x16 + 8 * (count - 1)
        record = struct.pack("<4sI2xIHHI", b"\x01\x46\x01\x00", size,
                             count, 4, count - 1, 0)
        record += b"".join(struct.pack("<I", sample) + value
                           for sample, value in normalized)
        return self._replace_clip_gain_record(clip_id, record, static_only=False)

    def _replace_clip_gain_record(self, clip_id, record, *, static_only):
        """Validate both sides of every link before replacing or cloning a record."""
        block, raw, records = self._validated_clip_gain_dictionary(reading=True)
        if not isinstance(block.items, list):
            raise ValueError("Clip Gain dictionary must use the editable native profile.")
        links = self._validated_clip_gain_links(len(records))
        target, payload, index = links[clip_id]
        if not isinstance(target.items, list):
            raise ValueError("Clip Gain definition must be editable.")
        # Some static records retain a nonzero field at +18 after trimming.
        # Do not reconstruct it or let an unrelated record suppress all
        # edits. Require a source reference and the observed bound on every
        # linked region; reject unreferenced or contradictory metadata.
        opaque = {i: struct.unpack_from("<I", data, 18)[0]
                  for i, (_, data) in enumerate(records) if data[18:22] != bytes(4)}
        if opaque:
            verified = set()
            for region, raw_clip, gain_id in links:
                if gain_id not in opaque:
                    continue
                info = self._decode_audio_clip_payload(raw_clip, block_type=region.block_type)
                if opaque[gain_id] > info["src_offset"]:
                    raise ValueError("Unverified static Clip Gain metadata for this source offset.")
                verified.add(gain_id)
            if len(verified) != len(opaque):
                raise ValueError("Unreferenced static Clip Gain metadata.")
            if index in opaque:
                if len(record) != 30:
                    raise NotImplementedError("Cannot discard static Clip Gain metadata for an envelope.")
                record = records[index][1][:26] + record[26:]
        if static_only and index != -1 and len(records[index][1]) != 30:
            raise NotImplementedError("Editing a Clip Gain envelope is not supported.")
        if index != -1 and records[index][1] == record:
            return index
        shared = index != -1 and sum(link[2] == index for link in links) > 1
        if index == -1 or shared:
            new_index = len(records)
            if new_index > 0x7fffffff:
                raise OverflowError("Clip Gain index exceeds Int32.")
            updated = struct.pack("<I", new_index + 1) + raw[4:] + record
        else:
            new_index = index
            offset, old_record = records[index]
            updated = raw[:offset] + record + raw[offset + len(old_record):]
        if len(updated) > 0xffffffff - 2:
            raise OverflowError("Clip Gain dictionary exceeds PTX block size.")
        clip_payload = bytearray(payload)
        struct.pack_into("<i", clip_payload, -22 if target.block_type == 5 else -6, new_index)
        block.items[0] = bytearray(updated)
        target.items[0] = clip_payload
        return new_index

    def set_clip_gain(self, clip_name, float_gain_db, *, clip_id=None):
        """Set one uniquely identified clip's static gain without shared writes.

        Existing unshared/shared static targets and first-gain appends have
        native validation. Structurally verified envelopes are preserved here,
        never edited; use set_clip_gain_automation() explicitly for a curve.
        Compact regions require a matching identity after the index.
        The optional zero-based Audio clip_id must match the name.
        """
        negative_infinity_value = struct.unpack(
            "<f", bytes.fromhex("f41a91c3")
        )[0]
        if isinstance(float_gain_db, bool):
            raise TypeError("Clip Gain must be a real number or -inf.")
        if isinstance(float_gain_db, str) and float_gain_db.lower() in (
            "-inf", "-infinity"
        ):
            val = negative_infinity_value
        else:
            try:
                val = float(float_gain_db)
            except (TypeError, ValueError, OverflowError) as exc:
                raise TypeError("Clip Gain must be a real number or -inf.") from exc
            if val == -math.inf:
                val = negative_infinity_value
            elif not math.isfinite(val):
                raise ValueError("Clip Gain must be finite or -inf.")
        try:
            float_bytes = struct.pack("<f", val)
        except OverflowError as exc:
            raise ValueError("Clip Gain exceeds the Float32 range.") from exc

        target_clip_id = self._gain_clip_id(clip_name, clip_id)
        self._editable_audio_clip_info_by_id(target_clip_id)
        if self.is_bigendian:
            raise NotImplementedError("Clip Gain editing requires little-endian PTX.")
        record = _STATIC_GAIN_HEADER + float_bytes
        automation_index = self._replace_clip_gain_record(target_clip_id, record, static_only=True)

        logger.info(
            "Applied Clip Gain of %s dB to clip %r; automation index %d.",
            val, clip_name, automation_index,
        )
        return automation_index

    def get_volume_automation(self, track_name=None):
        """Read the verified named mono/stereo Audio volume-envelope profiles.

        Return fresh entries with track, ordinal, ok, reason, node_count,
        payload_len and nodes (sample, timecode, db). An optional exact track
        name filters the result after complete validation; invalid profiles
        raise rather than return partial/guessed data. Read the live tree only.
        A stereo track has one Volume entry, not one per channel playlist.
        Anonymous/hidden/reordered tracks and alternative state layouts are not
        covered. Writer validation status is documented separately.
        """
        if track_name is not None:
            if not isinstance(track_name, str):
                raise TypeError("track_name must be a string or None.")
            if not track_name or "\x00" in track_name:
                raise ValueError("track_name must be non-empty and contain no NUL.")
            try:
                track_name.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError("track_name must be valid UTF-8.") from exc
        lanes = self._validated_named_audio_volume_lanes()
        if track_name is not None and track_name not in [name for name, _, _ in lanes]:
            raise ValueError("Track not found in verified Audio volume lanes: %r." % track_name)
        engine = TimecodeEngine(self.sample_rate, self.frame_rate_enum)
        result = []
        for ordinal, (name, lane, nodes) in enumerate(lanes):
            if track_name is not None and name != track_name:
                continue
            result.append({"track": name, "ordinal": ordinal, "ok": True, "reason": "",
                           "node_count": len(nodes), "payload_len": len(lane.items[0]),
                           "nodes": [{"sample": timestamp,
                                      "timecode": engine.samples_to_timecode(timestamp),
                                      "db": value / 10.0} for timestamp, value in nodes]})
        return result

    def get_track_pan(self, track_name):
        """Read one verified named mono Audio track's static main-output pan.

        Return an integer in [-100, 100] (-50 means L50, zero is center),
        or None if both verified mono pan containers are empty. A missing
        track, stereo target, target automation or unknown layout raises ValueError;
        absence of a pan lane is not interpreted as centered pan.

        Unreleased read-only profile: use the corroborated named mono/stereo
        Audio identities and primary-state/Volume validation, then validate
        all mono pan containers before selecting the exact track name.
        Supported Pan curves on other mono tracks are accepted unchanged.
        Stereo witnesses are not decoded. Read the live tree only, without
        cached offsets, payload mutation, envelope collapse or implicit save.
        Native mono center-to-L50 comparison and exact API cycles verified.
        """
        value, _ = self._validated_static_pan_target(track_name)
        return value

    def get_pan_automation(self, track_name, right=False):
        """Read verified mono/stereo main-output Pan nodes as [(sample, pan)].

        Samples are absolute UInt32 positions, values signed integers -100..100.
        A static lane returns [(0, value)]; verified absent mono Pan returns
        None, not a guessed centered node. Missing tracks and unknown layouts
        raise. right must be bool: False selects mono/left, True stereo right.
        The exact named Audio identities/state/Volume and all mono envelopes
        are validated before selecting the live track slot. Stereo targets
        additionally require both channels of every stereo track to be valid;
        mono targets keep stereo witnesses opaque. No source-cache
        lookup, UI interpretation, partial node list, mutation or implicit save.
        Native mono and both stereo three-node comparisons/cycles verified.
        """
        self._validate_pan_track_name(track_name)
        if not isinstance(right, bool):
            raise TypeError("right must be a bool.")
        nodes, _ = self._validated_pan_automation_target(track_name, right=right)
        return None if nodes is None else list(nodes)

    def _validated_pan_automation_target(self, track_name, right=False):
        """Resolve one verified live mono/left/right envelope and its lane."""
        tracks = self._validated_mono_pan_tracks(allow_automation=True)
        matches = [(i, width, nodes) for i, (name, width, nodes) in enumerate(tracks)
                   if name == track_name]
        if len(matches) != 1:
            raise ValueError("Track not found in verified Audio pan tracks: %r." % track_name)
        ordinal, width, nodes = matches[0]
        if width == 1 and right:
            raise ValueError("A mono Pan automation target has no right channel.")
        if width == 1 and nodes is None:
            return None, None
        slots = [b for b in self._root_blocks(0x2624)[0].items
                 if isinstance(b, PTBlock) and b.content_type == 0x261c]
        state = slots[ordinal].get_all_blocks(0x260d)[0]
        if width == 2:
            stereo_nodes = {}
            for i, (_, track_width, _) in enumerate(tracks):
                if track_width == 2:
                    track_state = slots[i].get_all_blocks(0x260d)[0]
                    stereo_nodes[i] = tuple(self._decode_verified_static_stereo_pan_container(
                        c, allow_automation=True) for c in track_state.items[8:10])
            channel = int(right)
            return stereo_nodes[ordinal][channel], state.items[8 + channel].items[1]
        return nodes, state.items[8].items[1]

    def set_pan_automation(self, track_name, nodes, right=False):
        """Replace one existing verified mono/stereo main-output Pan envelope.

        nodes is a non-empty iterable of (UInt32 absolute sample, integer Pan)
        pairs. Pan is -100..100, not bool; timestamps must be unique and the
        first sorted timestamp zero. Input order need not be sorted. right
        must be bool: False selects mono/left, True selects stereo right.
        Return the resulting point count, including for an identical payload.
        Stereo targets also validate both channels of every stereo track.
        Validate every existing mono Pan/Audio state/Volume profile, the whole
        input and the prepared payload before a single replacement. No new
        lane, implicit save, UI synchronization or mutation of other tracks.
        Native opening/playback/saving/reopening of the three-node profile
        verified; preserve native-saved positions, never compensate them.
        """
        self._validate_pan_track_name(track_name)
        if not isinstance(right, bool):
            raise TypeError("right must be a bool.")
        _, lane = self._validated_pan_automation_target(track_name, right=right)
        if lane is None:
            raise ValueError("Pan automation writing requires an existing verified lane.")
        try:
            iterator = iter(nodes)
        except TypeError as exc:
            raise TypeError("nodes must be an iterable of (sample, pan) pairs.") from exc
        incoming = {}
        for item in iterator:
            if isinstance(item, (str, bytes, bytearray)):
                raise TypeError("Each Pan node must be a (sample, pan) pair.")
            try:
                sample, value = item
            except (TypeError, ValueError) as exc:
                raise TypeError("Each Pan node must be a (sample, pan) pair.") from exc
            if isinstance(sample, bool) or not isinstance(sample, int):
                raise TypeError("Pan node sample must be an integer, not bool.")
            if not 0 <= sample <= 0xffffffff:
                raise ValueError("Pan node sample must be within UInt32.")
            if sample in incoming:
                raise ValueError("Incoming Pan node timestamps must be unique.")
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError("Pan node value must be an integer, not bool.")
            if not -100 <= value <= 100:
                raise ValueError("Pan node value must be within -100..100.")
            incoming[sample] = value
        if not incoming:
            raise ValueError("At least one Pan node is required for replacement.")
        ordered = sorted(incoming.items())
        count = len(ordered)
        if count > (0xffffffff - 26) // 6:
            raise OverflowError("Pan envelope exceeds the PTX UInt32 block size.")
        current = bytes(lane.items[0])
        header = (current[:4] + struct.pack("<I", 14 + count * 6) + current[8:10]
                  + struct.pack("<I", count) + current[14:16]
                  + struct.pack("<I", count - 1) + current[20:22])
        body = header + b"".join(struct.pack("<Ih", *node) for node in ordered) + current[-2:]
        self._decode_verified_mono_pan_payload(body)
        if body != current:
            lane.items[0] = body
        return count

    def get_track_pan_lr(self, track_name):
        """Read verified static main-output Pan from named mono/stereo Audio.

        Return (left, right) for stereo, (pan, None) for mono, or
        (None, None) for the verified mono profile without a Pan lane.
        Missing/invalid names, automation or unknown geometry raise.
        Both stereo lanes must exist and match the full static profile.
        Validate the entire session's Audio state/Volume and mono/stereo Pan
        profiles before selecting the exact name. Valid Pan curves on other
        tracks are accepted unchanged; the requested track must be static.
        Use live track slots,
        never channel-playlist indexes, cached bytes or UI mirror fields.
        Unreleased read-only profile corroborated by a native left-only edit;
        this reader performs no collapse, payload mutation or implicit save.
        """
        self._validate_pan_track_name(track_name)
        tracks = self._validated_mono_pan_tracks(static_target=track_name)
        result = self._validated_static_audio_pan_values(tracks, static_target=track_name)
        matches = [values for name, values in result if name == track_name]
        if len(matches) != 1:
            raise ValueError("Track not found in verified Audio pan tracks: %r." % track_name)
        return matches[0]

    def _validated_static_audio_pan_values(self, tracks, static_target=None):
        """Validate stereo lanes; only the named target must be static.

        Other tracks may return decoded curves internally. Public static
        readers select only their strictly static target, never a first point.
        """
        slots = ([b for b in self._root_blocks(0x2624)[0].items
                  if isinstance(b, PTBlock) and b.content_type == 0x261c] if tracks else [])
        result = []
        for ordinal, (name, width, value) in enumerate(tracks):
            if width == 1:
                values = (value, None)
            else:
                state = slots[ordinal].get_all_blocks(0x260d)[0]
                values = tuple(self._decode_verified_static_stereo_pan_container(
                    c, allow_automation=static_target is not None and name != static_target)
                               for c in state.items[8:10])
            result.append((name, values))
        return result

    @staticmethod
    def _decode_verified_static_stereo_pan_container(container, allow_automation=False):
        """Validate the direct container; static calls retain their exact profile."""
        def fail(reason):
            profile = "Pan automation" if allow_automation else "static pan"
            raise ValueError("Unsupported stereo %s profile (%s)." % (profile, reason))
        if (container.block_type != 2 or container.content_type != 0x260c
                or len(container.items) != 3
                or not isinstance(container.items[0], (bytes, bytearray))
                or bytes(container.items[0]) != b"\x01"
                or not isinstance(container.items[2], (bytes, bytearray))
                or bytes(container.items[2]) != bytes(13)):
            fail("container geometry or selectors")
        lane = container.items[1]
        if (not isinstance(lane, PTBlock) or lane.block_type != 1
                or lane.content_type != 0x260a or len(lane.items) != 1
                or not isinstance(lane.items[0], (bytes, bytearray))):
            fail("pan lane ownership, type or payload")
        p = bytes(lane.items[0])
        if allow_automation:
            return ProToolsSession._decode_verified_mono_pan_payload(p)
        prefix = bytes.fromhex("0146010014000000000001000000020000000000000000000000")
        if len(p) != 30 or p[:26] != prefix or p[28:] != bytes(2):
            fail("static payload header, timestamp or terminator")
        value = struct.unpack_from("<h", p, 26)[0]
        if not -100 <= value <= 100:
            fail("static value outside -100..100")
        return value

    def set_track_pan(self, track_name, left, right=None):
        """Set existing verified mono/stereo Audio static main-output Pan.

        left must be an integer in [-100, 100], not bool; -50 means L50.
        For mono, right must be None. For stereo, right has the same integer
        contract; None preserves its existing value. Return 1 if the track
        changed, 0 if identical. Save separately. Validate inputs, Audio
        state/Volume and all mono Pan profiles; stereo targets also require
        every stereo Pan profile to be valid. Other tracks may have validated
        Pan curves, preserved unchanged; both target channels must be static.
        Prepare all changed payloads
        before replacing either channel. Missing lanes and automation are rejected, never
        created or collapsed. Preserve opaque UI state and other payloads.
        Unreleased profile validated by Pro Tools opening/playback/resaving.
        """
        if not isinstance(left, int) or isinstance(left, bool):
            raise TypeError("left must be an integer, not bool.")
        if not -100 <= left <= 100:
            raise ValueError("left must be within -100..100.")
        value, lane = self._validated_static_pan_target(track_name, allow_stereo=True)
        if isinstance(value, tuple):
            if right is not None and (not isinstance(right, int) or isinstance(right, bool)):
                raise TypeError("right must be an integer, not bool, or None.")
            if right is not None and not -100 <= right <= 100:
                raise ValueError("right must be within -100..100.")
            values, lanes = value, lane
            targets = (left, values[1] if right is None else right)
        else:
            if right is not None:
                raise ValueError("A right Pan channel is not supported by the mono writer.")
            values, lanes, targets = (value,), (lane,), (left,)
        if lane is None:
            raise ValueError("Pan writing requires an existing verified static mono lane.")
        replacements = []
        for old, target, target_lane in zip(values, targets, lanes):
            if old != target:
                payload = bytearray(target_lane.items[0])
                struct.pack_into("<h", payload, 26, target)
                replacements.append((target_lane, bytes(payload)))
        for target_lane, replacement in replacements:
            target_lane.items[0] = replacement
        return int(bool(replacements))

    @staticmethod
    def _validate_pan_track_name(track_name):
        """Shared exact-name contract; no lookup or mutation."""
        if not isinstance(track_name, str):
            raise TypeError("track_name must be a string.")
        if not track_name or "\x00" in track_name:
            raise ValueError("track_name must be non-empty and contain no NUL.")
        try:
            track_name.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("track_name must be valid UTF-8.") from exc

    def _validated_static_pan_target(self, track_name, allow_stereo=False):
        """Validate live state, then resolve one exact target and existing lanes."""
        self._validate_pan_track_name(track_name)
        tracks = self._validated_mono_pan_tracks(static_target=track_name)
        matches = [(i, width, value) for i, (name, width, value) in enumerate(tracks)
                   if name == track_name]
        if len(matches) != 1:
            raise ValueError("Track not found in verified Audio pan tracks: %r." % track_name)
        ordinal, width, value = matches[0]
        if width != 1 and not allow_stereo:
            raise ValueError("Only the verified mono static pan profile is supported.")
        if width == 1 and value is None:
            return None, None
        slots = [b for b in self._root_blocks(0x2624)[0].items
                 if isinstance(b, PTBlock) and b.content_type == 0x261c]
        state = slots[ordinal].get_all_blocks(0x260d)[0]
        if width == 2:
            values = self._validated_static_audio_pan_values(
                tracks, static_target=track_name)[ordinal][1]
            return values, tuple(c.items[1] for c in state.items[8:10])
        return value, state.items[8].items[1]

    def _validated_mono_pan_tracks(self, allow_automation=False, static_target=None):
        """Resolve live slots; static targets keep their exact payload profile.

        With static_target, other mono tracks may use the already supported
        automation schema; their bytes and object identities remain untouched.
        """
        def fail(reason):
            raise ValueError("Unsupported mono static pan profile (%s)." % reason)

        # Reuse the existing corroborated identities and 13-item primary state.
        # This conservative profile also requires every Volume lane to be valid.
        volumes = self._validated_named_audio_volume_lanes()
        if not volumes:
            return []
        tracks = self._validated_audio_track_identities(len(volumes), allow_stereo=True)
        slots = [b for b in self._root_blocks(0x2624)[0].items
                 if isinstance(b, PTBlock) and b.content_type == 0x261c]
        prefix = bytes.fromhex("0146010014000000000001000000020000000000000000000000")
        result = []
        for (name, width), slot in zip(tracks, slots):
            if width != 1:
                result.append((name, width, None))
                continue
            state = slot.get_all_blocks(0x260d)[0]
            first, second = state.items[8:10]
            if (len(second.items) != 1 or not isinstance(second.items[0], (bytes, bytearray))
                    or bytes(second.items[0]) != bytes(14)):
                fail("second mono pan container is not empty")
            if (len(first.items) == 1 and isinstance(first.items[0], (bytes, bytearray))
                    and bytes(first.items[0]) == bytes(14)):
                result.append((name, width, None))
                continue
            if (len(first.items) != 3 or not isinstance(first.items[0], (bytes, bytearray))
                    or bytes(first.items[0]) != b"\x01"
                    or not isinstance(first.items[2], (bytes, bytearray))
                    or bytes(first.items[2]) != bytes(13)):
                fail("first mono pan container geometry or selectors")
            lane = first.items[1]
            if (not isinstance(lane, PTBlock) or lane.block_type != 1
                    or lane.content_type != 0x260a or len(lane.items) != 1
                    or not isinstance(lane.items[0], (bytes, bytearray))):
                fail("pan lane ownership, type or payload")
            p = bytes(lane.items[0])
            if allow_automation or (static_target is not None and name != static_target):
                result.append((name, width, self._decode_verified_mono_pan_payload(p)))
                continue
            if len(p) != 30 or p[:26] != prefix or p[28:] != bytes(2):
                fail("static payload header, timestamp or terminator")
            value = struct.unpack_from("<h", p, 26)[0]
            if not -100 <= value <= 100:
                fail("static value outside -100..100")
            result.append((name, width, value))
        return result

    @staticmethod
    def _decode_verified_mono_pan_payload(payload):
        """Decode the full corroborated node geometry, never truncated records."""
        def fail(reason):
            raise ValueError("Invalid verified mono Pan envelope (%s)." % reason)
        if (len(payload) < 30 or payload[:4] != b"\x01\x46\x01\x00"
                or payload[8:10] != bytes(2) or payload[-2:] != bytes(2)):
            fail("identifier, minimum size, padding or terminator")
        count = struct.unpack_from("<I", payload, 10)[0]
        if (count == 0 or len(payload) != 24 + count * 6
                or struct.unpack_from("<I", payload, 4)[0] != len(payload) - 10):
            fail("size or node count")
        if (payload[14:16] != b"\x02\x00" or payload[20:22] != bytes(2)
                or struct.unpack_from("<I", payload, 16)[0] != count - 1):
            fail("flags or segment count")
        nodes = [struct.unpack_from("<Ih", payload, 22 + i * 6) for i in range(count)]
        if nodes[0][0] != 0 or any(nodes[i][0] <= nodes[i - 1][0] for i in range(1, count)):
            fail("first timestamp must be zero, then unique and increasing")
        if any(not -100 <= value <= 100 for _, value in nodes):
            fail("pan value outside -100..100")
        return nodes

    def _validated_named_audio_volume_lanes(self):
        """Resolve one native Volume lane per corroborated Audio track slot."""
        playlists = self._validated_main_playlists()
        if not playlists:
            return []
        roots = self._root_blocks(0x1015)
        if len(roots) != 1:
            raise ValueError("Unsupported Audio volume profile (track descriptor root).")
        count = len([b for b in roots[0].items if isinstance(b, PTBlock) and b.content_type == 0x1014])
        try:
            tracks = self._validated_audio_track_identities(count, allow_stereo=True)
        except ValueError as exc:
            raise ValueError("Unsupported Audio volume profile (unverified track identities or widths).") from exc
        expanded = [name for name, width in tracks for _ in range(width)]
        if expanded != [name for _, name, _ in playlists]:
            raise ValueError("Unsupported Audio volume profile (channel playlist names or order).")
        if all(width == 1 for _, width in tracks):
            return self._validated_mono_volume_lanes()
        return self._validated_volume_state_lanes([name for name, _ in tracks])

    def _validated_mono_volume_lanes(self):
        """Resolve only the corroborated named mono state, not all 0x260a lanes."""
        def fail(reason):
            raise ValueError("Unsupported mono volume profile (%s)." % reason)

        playlists = self._validated_main_playlists()
        if not playlists:
            return []
        try:
            names = self._validated_anonymous_mono_track_names(len(playlists))
        except ValueError as exc:
            raise ValueError("Unsupported mono volume profile (unverified Audio track identities).") from exc
        if names != [name for _, name, _ in playlists]:
            fail("playlist and catalog names disagree")
        return self._validated_volume_state_lanes(names)

    def _validated_volume_state_lanes(self, names):
        """Common verified 13-item state; identities are validated by the caller."""
        def fail(reason):
            raise ValueError("Unsupported mono volume profile (%s)." % reason)

        def direct(parent, kind):
            return [b for b in parent.items if isinstance(b, PTBlock) and b.content_type == kind]

        root = self._root_blocks(0x2624)[0]
        slots = direct(root, 0x261c)
        if len(root.get_all_blocks(0x261c)) != len(slots):
            fail("nested track slots")
        kinds = {0: (0x1029, 0x0d), 2: (0x260e, 0x09), 4: (0x260a, 0x01),
                 6: (0x260a, 0x01), 8: (0x260c, 0x02), 9: (0x260c, 0x02),
                 11: (0x260a, 0x01)}
        raw = {1: b"\x01\x00", 3: b"\x01", 5: b"\x01", 7: b"\x00",
               10: b"\x01", 12: bytes(8)}
        result = []
        for name, slot in zip(names, slots):
            definitions = direct(slot, 0x261b)
            states = direct(definitions[0], 0x260d)
            if (slot.block_type != 0x04 or definitions[0].block_type != 0x0d
                    or len(states) != 1 or len(slot.get_all_blocks(0x260d)) != 1
                    or states[0].block_type != 0x05):
                fail("principal state ownership or type")
            state = states[0]
            if len(state.items) != 13:
                fail("principal state geometry")
            for index, (kind, block_type) in kinds.items():
                item = state.items[index]
                if (not isinstance(item, PTBlock) or item.content_type != kind
                        or item.block_type != block_type):
                    fail("principal state lane order or type")
            for index, value in raw.items():
                item = state.items[index]
                if not isinstance(item, (bytes, bytearray)) or bytes(item) != value:
                    fail("principal state raw selectors")
            # Native edit changes only the first DIRECT lane, not the two
            # other direct 0x260a siblings or a pan lane nested in 0x260c.
            lane = state.items[4]
            if len(lane.items) != 1 or not isinstance(lane.items[0], (bytes, bytearray)):
                fail("volume lane is not a single raw payload")
            payload = bytes(lane.items[0])
            nodes = self._decode_verified_mono_volume_payload(payload)
            result.append((name, lane, nodes))
        return result

    @staticmethod
    def _decode_verified_mono_volume_payload(payload):
        """Decode the observed envelope; no signature search or partial nodes."""
        def fail(reason):
            raise ValueError("Invalid verified mono volume envelope (%s)." % reason)
        if (len(payload) < 30 or payload[:4] != b"\x01\x46\x01\x00"
                or payload[8:10] != bytes(2) or payload[-2:] != bytes(2)):
            fail("identifier, minimum size, padding or terminator")
        count = struct.unpack_from("<I", payload, 10)[0]
        if (count == 0 or len(payload) != 24 + count * 6
                or struct.unpack_from("<I", payload, 4)[0] != len(payload) - 10):
            fail("payload size or node count")
        if (payload[14:16] != b"\x02\x00" or payload[20:22] != bytes(2)
                or struct.unpack_from("<I", payload, 16)[0] != count - 1):
            fail("flags or segment count")
        nodes = [struct.unpack_from("<Ih", payload, 22 + i * 6) for i in range(count)]
        if any(nodes[i][0] <= nodes[i - 1][0] for i in range(1, count)):
            fail("timestamps must be unique and increasing")
        return nodes

    def set_volume_automation(self, track_name, nodes, replace=True, ordinal=None):
        """Replace or merge one verified named mono/stereo Audio Volume envelope.

        nodes is an iterable of (UInt32 sample, finite dB value) pairs. Duplicate
        incoming timestamps are rejected; input order need not be sorted.
        replace=True replaces all points and requires at least one. False merges
        by timestamp (incoming points win); an empty merge leaves it unchanged.
        Optional ordinal must match this track's zero-based live slot index.
        Return [(ordinal, point_count)], including for an identical envelope.

        Validate every existing Volume lane, parameters and all incoming points,
        then prepare the complete payload/result before the single replacement.
        Keep the lane/offset, sibling automation, pan, opaque 0x1029 fields and
        deletion metadata intact. One lane per track, not per L/R playlist;
        no multi-target writer or implicit save.
        Native envelope equality and authored-output opening/saving/reopening in
        Pro Tools are verified for the named mono/stereo profiles. Pro Tools-
        resaved files pass exact API cycles and replacement/merge compositions.
        Call save() separately.
        """
        if not isinstance(track_name, str):
            raise TypeError("track_name must be a string.")
        if not track_name or "\x00" in track_name:
            raise ValueError("track_name must be non-empty and contain no NUL.")
        try:
            track_name.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("track_name must be valid UTF-8.") from exc
        if not isinstance(replace, bool):
            raise TypeError("replace must be a bool.")
        if ordinal is not None:
            if isinstance(ordinal, bool) or not isinstance(ordinal, int):
                raise TypeError("ordinal must be an integer or None.")
            if ordinal < 0:
                raise ValueError("ordinal must be non-negative.")
        # Do not bypass malformed existing envelopes even when replacing them.
        lanes = self._validated_named_audio_volume_lanes()
        matches = [(index, lane, old_nodes) for index, (name, lane, old_nodes) in enumerate(lanes)
                   if name == track_name]
        if len(matches) != 1:
            raise ValueError("Track not found in verified Audio volume lanes: %r." % track_name)
        index, lane, old_nodes = matches[0]
        if ordinal is not None and ordinal != index:
            raise ValueError("ordinal does not match the verified Audio track index.")
        try:
            iterator = iter(nodes)
        except TypeError as exc:
            raise TypeError("nodes must be an iterable of (sample, db) pairs.") from exc
        incoming = {}
        for item in iterator:
            if isinstance(item, (str, bytes, bytearray)):
                raise TypeError("Each volume node must be a (sample, db) pair.")
            try:
                sample, value = item
            except (TypeError, ValueError) as exc:
                raise TypeError("Each volume node must be a (sample, db) pair.") from exc
            if isinstance(sample, bool) or not isinstance(sample, int):
                raise TypeError("Volume node sample must be an integer.")
            if not 0 <= sample <= 0xffffffff:
                raise ValueError("Volume node sample must be within UInt32.")
            if sample in incoming:
                raise ValueError("Incoming volume node timestamps must be unique.")
            if isinstance(value, bool):
                raise TypeError("Volume node dB must be a real number.")
            try:
                value = float(value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise TypeError("Volume node dB must be a real number.") from exc
            if not math.isfinite(value):
                raise ValueError("Volume node dB must be finite.")
            scaled = value * 10
            if not math.isfinite(scaled):
                raise ValueError("Volume node dB exceeds signed Int16 deci-dB.")
            encoded = int(round(scaled))
            if not -32768 <= encoded <= 32767:
                raise ValueError("Volume node dB exceeds signed Int16 deci-dB.")
            incoming[sample] = encoded
        merged = {} if replace else dict(old_nodes)
        merged.update(incoming)
        if not merged:
            raise ValueError("At least one volume node is required for replacement.")
        count = self._write_volume_nodes(lane, merged)
        return [(index, count)]

    def _write_volume_nodes(self, lane, merged):
        """Serialize the already validated nonempty sample -> deci-dB map."""
        ordered = sorted(merged.items())
        count = len(ordered)
        if count > (0xffffffff - 26) // 6:
            raise OverflowError("Volume envelope exceeds the PTX UInt32 block size.")
        current = bytes(lane.items[0])
        # Preserve verified fixed flags and padding rather than borrow another lane.
        header = (current[:4] + struct.pack("<I", 14 + count * 6) + current[8:10]
                  + struct.pack("<I", count) + current[14:16]
                  + struct.pack("<I", count - 1) + current[20:22])
        body = header + b"".join(struct.pack("<Ih", sample, value) for sample, value in ordered) + current[-2:]
        self._decode_verified_mono_volume_payload(body)
        if body != current:
            lane.items[0] = body
        return count

    def add_volume_node(self, track_name, hh, mm, ss, ff, db_value):
        if not isinstance(track_name, str):
            raise TypeError("track_name must be a string.")
        if not track_name:
            raise ValueError("track_name must be non-empty.")
        if "\x00" in track_name:
            raise ValueError("track_name cannot contain a NUL character.")

        engine = TimecodeEngine(self.sample_rate, self.frame_rate_enum)
        target_samples = engine.timecode_to_samples(hh, mm, ss, ff)
        if target_samples < 0 or target_samples > 0xFFFFFFFF:
            raise ValueError("Volume automation timestamp exceeds UInt32.")

        if isinstance(db_value, bool):
            raise TypeError("Volume automation value must be a real number.")
        try:
            db_value = float(db_value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise TypeError("Volume automation value must be a real number.") from exc
        if not math.isfinite(db_value):
            raise ValueError("Volume automation value must be finite.")
        scaled_db_value = db_value * 10
        if not math.isfinite(scaled_db_value):
            raise ValueError("Volume automation value exceeds signed Int16 deci-dB.")
        target_val = int(round(scaled_db_value))
        if target_val < -32768 or target_val > 32767:
            raise ValueError("Volume automation value exceeds signed Int16 deci-dB.")

        visible_names = [name for _, name, _ in self._validated_main_playlists()]
        if self._root_blocks(0x2624):
            if visible_names and track_name not in visible_names:
                raise ValueError("Track not found in the named Audio playlists.")
            lane = _Mixer(self).audio_volume_lane(track_name)
        else:
            lane = self._legacy_direct_volume_lane(track_name, visible_names)
        if (lane.block_type != 1 or len(lane.items) != 1
                or not isinstance(lane.items[0], (bytes, bytearray))):
            raise ValueError("Invalid 0x260a Volume lane.")
        nodes = dict(self._decode_verified_mono_volume_payload(lane.items[0]))
        nodes[target_samples] = target_val
        return self._write_volume_nodes(lane, nodes)

    def _legacy_direct_volume_lane(self, track_name, visible_names):
        """The old direct layout has no current mixer identity catalog."""
        all_261c = self._root_blocks(0x261c)

        internal_names = []
        for b261c in all_261c:
            b2619s = b261c.get_all_blocks(0x2619)
            if len(b2619s) != 1:
                raise ValueError("Each 0x261c track definition must contain one 0x2619 name.")
            b2619 = b2619s[0]
            if (
                not b2619.items
                or not isinstance(b2619.items[0], (bytes, bytearray))
                or len(b2619.items[0]) < 4
            ):
                raise ValueError("Invalid 0x2619 track-name payload.")
            payload = b2619.items[0]
            name_len = struct.unpack_from("<I", payload, 0)[0]
            if 4 + name_len > len(payload):
                raise ValueError("Invalid 0x2619 track-name length.")
            try:
                internal_name = payload[4:4 + name_len].decode("utf-8").rstrip("\x00")
            except UnicodeDecodeError as exc:
                raise ValueError("Invalid UTF-8 0x2619 track name.") from exc
            internal_names.append(internal_name)

        # The public name is the 0x1052 timeline name. It must take precedence
        # over stale 0x2619 names retained after track renames.
        matching_visible = [
            index for index, name in enumerate(visible_names)
            if name == track_name
        ]
        if len(matching_visible) > 1:
            raise ValueError(f"Visible track name '{track_name}' is ambiguous.")
        if matching_visible:
            if len(visible_names) != len(all_261c):
                raise ValueError(
                    "Cannot safely associate visible tracks with 0x261c definitions by ordinal."
                )
            target_261c = all_261c[matching_visible[0]]
        else:
            matching_internal = [
                index for index, name in enumerate(internal_names)
                if name == track_name
            ]
            if len(matching_internal) > 1:
                raise ValueError(
                    f"Track name '{track_name}' is ambiguous in 0x2619 definitions."
                )
            target_261c = (
                all_261c[matching_internal[0]] if matching_internal else None
            )

        if target_261c is None:
            raise ValueError(f"Track '{track_name}' or its volume automation block not found.")

        b260ds = target_261c.get_all_blocks(0x260d)
        if len(b260ds) != 1:
            raise ValueError("A track must contain one unambiguous 0x260d container.")
        state = b260ds[0]
        lanes = [item for item in state.items
                 if isinstance(item, PTBlock) and item.content_type == 0x260a]
        if state not in target_261c.items or len(lanes) != 1:
            raise ValueError("Expected one direct legacy Volume lane in 0x260d.")
        return lanes[0]

    def _wipe_offsets_recursive(self, node):
        if isinstance(node, PTBlock):
            node.original_offset = -1
            for child in node.items:
                self._wipe_offsets_recursive(child)

    def _refresh_original_offsets(self):
        """Replace every block's load-time offset with its current offset.

        The 0x0002 payload is patched in place during save().  Keeping the
        offsets from the initially loaded file after that patch makes a later
        save unable to match the already-updated pointers.  Refreshing the
        tree only after a successful write keeps subsequent edits and saves
        anchored to the file layout represented by the current 0x0002 table.
        """
        fmt_size = ">I" if self.is_bigendian else "<I"

        def _refresh_block(block, base_offset):
            block_bytes, _ = block.to_bytes(self.is_bigendian, base_offset)
            block.original_offset = base_offset

            block_size = struct.unpack_from(fmt_size, block_bytes, 3)[0]
            current_offset = base_offset + (7 if block_size == 0 else 9)

            for child in block.items:
                if isinstance(child, PTBlock):
                    child_size = _refresh_block(child, current_offset)
                    current_offset += child_size
                else:
                    current_offset += len(child)

            return len(block_bytes)

        current_offset = 0x14
        for item in self.root_items:
            if isinstance(item, PTBlock):
                current_offset += _refresh_block(item, current_offset)
            else:
                current_offset += len(item)

    def _decode_0002_records(self, payload):
        """
        Return the old scalar view (prefix_start, pointer_offset_in_payload).
        Native record headers start three bytes after this virtual prefix.
        Never use this scalar view to relocate or edit a native group.
        """
        native = _PointerTable.parse(payload)
        if native is not None:
            return native.single
        PREFIX = bytes.fromhex("0000000104000100")
        records = []
        pos = 0
        while pos < len(payload):
            idx = payload.find(PREFIX, pos)
            if idx == -1:
                break
            ptr_pos = idx + len(PREFIX)  # position of the 32-bit pointer within payload
            records.append((idx, ptr_pos))
            pos = idx + 1
        return records

    def _validate_0002_record_layout(self, payload):
        """Return scalar references after native or isolated-record validation."""
        native = _PointerTable.parse(payload)
        if native is not None:
            return native.single
        records = self._decode_0002_records(payload)
        record_size = 15
        starts = [start for start, _ in records]

        for start, pointer_position in records:
            record_end = start + record_size
            if (
                record_end > len(payload)
                or payload[pointer_position + 4:record_end] != b"\x00\x00\x00"
            ):
                raise ValueError("Invalid standard 0x0002 pointer record.")

        index = 0
        while index < len(starts):
            run_start = starts[index]
            run_length = 1
            while (
                index + run_length < len(starts)
                and starts[index + run_length]
                == run_start + run_length * record_size
            ):
                run_length += 1

            count_position = run_start - 2
            if count_position < 0:
                raise ValueError("Missing 0x0002 pointer-run counter.")
            declared_count = struct.unpack_from(">H", payload, count_position)[0]
            if declared_count != run_length:
                raise ValueError(
                    "Inconsistent 0x0002 pointer-run count: "
                    f"declared={declared_count}, actual={run_length}."
                )
            index += run_length

        return records

    @staticmethod
    def _raw_0002_payload(b0002):
        """Return the flat pointer-table payload without dropping valid bytes."""
        if not isinstance(b0002, PTBlock) or b0002.content_type != 0x0002:
            raise ValueError("Expected a root 0x0002 pointer table.")

        payload = bytearray()
        for item in b0002.items:
            if not isinstance(item, (bytes, bytearray)):
                raise ValueError("The root 0x0002 table must contain only raw bytes.")
            payload.extend(item)
        return payload

    def _purge_0002_records(
        self, b0002, removed_offsets, is_bigendian, record_starts=None,
        metadata_spans=None,
    ):
        """
        Strip 0x0002 records whose pointer targets a block that no longer
        exists in the tree (deleted via e.g. delete_clip_group()).

        _rebuild_0002() only ever *patches* pointer values for blocks still
        present in global_mapping; it never drops a record. If we pop() a
        block without removing its record here, the record keeps pointing at
        whatever now lives at that stale offset -> "Magic ID does not match"
        in Pro Tools. ``record_starts`` can capture the exact record
        identities before relocation; this avoids treating a relocated live
        offset which happens to equal an old removed offset as stale.
        """
        if not removed_offsets:
            return 0
        fmt = ">I" if is_bigendian else "<I"
        payload = self._raw_0002_payload(b0002)

        if _PointerTable.parse(payload) is not None:
            raise ValueError("Use native 0x0002 group rebuilding before relocation.")
        records = self._decode_0002_records(payload)
        if not records:
            b0002.items = [payload]
            return 0

        removed_set = set(removed_offsets)
        requested_starts = None
        if record_starts is not None:
            requested_starts = set(record_starts)
            if not requested_starts:
                return 0

        # A pointer record is exactly 15 bytes. Bytes between records belong
        # to independent metadata and must not be removed with the preceding
        # record. Pro Tools' grouped/ungrouped files differ by exactly 15 bytes
        # for each removed pointer.
        record_size = 15
        spans_to_remove = list(metadata_spans or [])
        for start, end in spans_to_remove:
            if (
                not isinstance(start, int)
                or not isinstance(end, int)
                or start < 0
                or end <= start
                or end > len(payload)
            ):
                raise ValueError("Invalid captured 0x0002 metadata span.")
        spans_to_remove.sort()
        if any(
            end > next_start
            for (_, end), (next_start, _) in zip(spans_to_remove, spans_to_remove[1:])
        ):
            raise ValueError("Overlapping captured 0x0002 metadata spans.")
        removals_by_run = {}
        purged = 0
        decoded_starts = [start for start, _ in records]
        record_start_set = set(decoded_starts)
        if requested_starts is not None and not requested_starts.issubset(record_start_set):
            raise ValueError("Invalid captured 0x0002 pointer-record positions.")
        for start, ptr_pos in records:
            if ptr_pos + 4 > len(payload):
                continue
            if requested_starts is None:
                ptr_val = struct.unpack_from(fmt, payload, ptr_pos)[0]
                should_remove = ptr_val in removed_set
            else:
                should_remove = start in requested_starts
            if not should_remove:
                continue
            end = start + record_size
            if end > len(payload) or payload[ptr_pos + 4:end] != b"\x00\x00\x00":
                raise ValueError("Invalid 15-byte 0x0002 pointer record.")
            contained_by_metadata = any(
                metadata_start <= start and end <= metadata_end
                for metadata_start, metadata_end in spans_to_remove
            )
            if not contained_by_metadata:
                spans_to_remove.append((start, end))
            run_start = start
            while run_start - record_size in record_start_set:
                run_start -= record_size
            removals_by_run[run_start] = removals_by_run.get(run_start, 0) + 1
            purged += 1

        # Each consecutive run of records is preceded by its UInt16 BE count.
        # Removing records without updating this count makes Pro Tools consume
        # the following metadata as records and fail with "End of stream".
        for run_start, removed_count in removals_by_run.items():
            run_length = 1
            while run_start + run_length * record_size in record_start_set:
                run_length += 1
            count_pos = run_start - 2
            if count_pos < 0:
                raise ValueError("Missing 0x0002 pointer-run counter.")
            declared_count = struct.unpack_from(">H", payload, count_pos)[0]
            if declared_count != run_length or removed_count > declared_count:
                raise ValueError(
                    "Inconsistent 0x0002 pointer-run count: "
                    f"declared={declared_count}, actual={run_length}."
                )
            struct.pack_into(">H", payload, count_pos, declared_count - removed_count)

        spans_to_remove.sort()
        if any(
            end > next_start
            for (_, end), (next_start, _) in zip(spans_to_remove, spans_to_remove[1:])
        ):
            raise ValueError("Overlapping 0x0002 pointer-removal spans.")
        for start, end in reversed(spans_to_remove):
            del payload[start:end]

        b0002.items = [payload]
        return purged

    def _rebuild_0002(self, b0002, global_mapping, is_bigendian):
        """
        Relocate every 32-bit block offset stored in the 0x0002 payload.

        Native tables use only their decoded paths and vectors. The older
        metadata convention below applies to isolated scalar records only.

        The parser deliberately keeps this payload flat. Reassemble every raw
        bytes/bytearray segment before patching, then normalize it to one
        bytearray so no valid immutable segment can be dropped.
        """
        fmt = ">I" if is_bigendian else "<I"
        payload = self._raw_0002_payload(b0002)

        native = _PointerTable.parse(payload)
        if native is not None:
            patched = native.relocate(payload, global_mapping)
            b0002.items = [payload]
            return patched
        original_payload = bytes(payload)
        records = self._decode_0002_records(original_payload)
        pointer_positions = {ptr_pos for _, ptr_pos in records}
        record_coverage = bytearray(len(original_payload))
        for start, _ in records:
            end = min(start + 15, len(record_coverage))
            record_coverage[start:end] = b"\x01" * (end - start)

        patches = []
        for pos in range(0, len(original_payload) - 3):
            # Metadata offsets may appear at any byte alignment, but a scan
            # must never interpret bytes crossing a standard record boundary
            # as a pointer. Inside a record, only its real +8 field is valid.
            overlaps_record = any(record_coverage[pos:pos + 4])
            if overlaps_record and pos not in pointer_positions:
                continue
            old_ptr = struct.unpack_from(fmt, original_payload, pos)[0]
            new_ptr = global_mapping.get(old_ptr)
            if new_ptr is not None and new_ptr != old_ptr:
                patches.append((pos, new_ptr))

        # Metadata offsets are aligned in the source PTX file, but the raw
        # ``0x0002`` payload itself can start at an unaligned address.  A
        # neighbouring byte sequence may therefore imitate a second offset
        # after an edit moves the referenced blocks.  Preserve the strict
        # rejection unless one and only one candidate is source-file aligned;
        # standard 15-byte pointer records are never resolved this way.
        resolved_patches = []
        patch_index = 0
        payload_file_offset = b0002.original_offset + 7
        while patch_index < len(patches):
            overlap_group = [patches[patch_index]]
            group_end = patches[patch_index][0] + 4
            patch_index += 1
            while patch_index < len(patches) and patches[patch_index][0] < group_end:
                overlap_group.append(patches[patch_index])
                group_end = max(group_end, patches[patch_index][0] + 4)
                patch_index += 1
            if len(overlap_group) == 1:
                resolved_patches.extend(overlap_group)
                continue
            if any(position in pointer_positions for position, _ in overlap_group):
                raise ValueError("Overlapping 0x0002 pointer relocations.")
            aligned = [
                patch for patch in overlap_group
                if (payload_file_offset + patch[0]) % 4 == 0
            ]
            if len(aligned) != 1:
                raise ValueError("Overlapping 0x0002 pointer relocations.")
            resolved_patches.append(aligned[0])
        patches = resolved_patches

        for pos, new_ptr in patches:
            struct.pack_into(fmt, payload, pos, new_ptr)

        patched_count = len(patches)

        # Replace all items with a single bytearray so to_bytes() does not
        # re-expand the phantom blocks a second time.
        b0002.items = [payload]

        return patched_count

    def _validate_save_structure(self):
        """Return the unique final pointer table after validating save invariants."""
        if not self.root_items or not isinstance(self.root_items[0], PTBlock):
            raise ValueError("Missing initial 0x0001 pointer block before save.")

        pointer_block = self.root_items[0]
        pointer_bytes, _ = pointer_block.to_bytes(self.is_bigendian, 0x14)
        fmt_type = ">H" if self.is_bigendian else "<H"
        fmt_size = ">I" if self.is_bigendian else "<I"
        if (
            len(pointer_bytes) != 11
            or pointer_bytes[0] != ZMARK
            or struct.unpack_from(fmt_type, pointer_bytes, 1)[0] != 0x0001
            or struct.unpack_from(fmt_size, pointer_bytes, 3)[0] != 4
        ):
            raise ValueError("Invalid initial 0x0001 pointer block before save.")

        pointer_tables = self._root_blocks(0x0002)
        if len(pointer_tables) != 1:
            raise ValueError("A unique root 0x0002 pointer table is required before save.")
        pointer_table = pointer_tables[0]
        if self.root_items[-1] is not pointer_table:
            raise ValueError("The 0x0002 pointer table must be the final root block before save.")
        if pointer_table.original_size == 0 and not pointer_table.items:
            raise ValueError("The root 0x0002 pointer table cannot serialize as an empty block.")
        if any(not isinstance(item, (bytes, bytearray)) for item in pointer_table.items):
            raise ValueError("Invalid nested block inside root 0x0002 table before save.")
        self._validate_0002_record_layout(
            self._raw_0002_payload(pointer_table)
        )

        # Keep the public timing attributes synchronized with the exact tree
        # being serialized and reject incomplete metadata before writing.
        self._parse_session_metadata()
        return pointer_table, len(self.root_items) - 1

    def _iter_serialized_root_items(self):
        """Yield each root item as bytes plus its unique-offset mapping."""
        current_offset = 0x14
        for item in self.root_items:
            if isinstance(item, (bytes, bytearray)):
                block_bytes = bytearray(item)
                mapping = {}
            elif isinstance(item, PTBlock):
                block_bytes, mapping = item.to_bytes(
                    self.is_bigendian, current_offset
                )
                block_bytes = bytearray(block_bytes)
            else:
                raise TypeError(
                    "Session root items must be bytes, bytearray, or PTBlock."
                )
            yield block_bytes, mapping
            current_offset += len(block_bytes)

    def save(self, out_path):
        """Atomically serialize the session and restore memory on failure."""
        out_path = _coerce_string_path(out_path, "out_path")

        original_root_items = copy.deepcopy(self.root_items)
        original_removed_offsets = list(getattr(self, '_removed_offsets', []))
        original_removed_block_types = dict(
            getattr(self, '_removed_block_types', {})
        )
        original_file_path = getattr(self, 'file_path', None)
        try:
            return self._save_impl(out_path)
        except Exception:
            self.root_items = original_root_items
            self._removed_offsets = original_removed_offsets
            self._removed_block_types = original_removed_block_types
            if original_file_path is not None:
                self.file_path = original_file_path
            raise

    def _save_impl(self, out_path):

        # Pass 1: Compute new absolute offsets for every block.
        # to_bytes() builds a mapping of {old_original_offset -> new_computed_offset}
        # for every block that has original_offset > 0.
        global_mapping = {}
        for _, mapping in self._iter_serialized_root_items():
            _merge_unique_offset_mapping(global_mapping, mapping)

        b0002, block_0002_idx = self._validate_save_structure()

        # Pass 2: read addresses from the original table. A live block can
        # move onto an old removed offset; a relocated number cannot identify
        # a removed target. Never scan counters or path keys as addresses.
        removed = set(getattr(self, "_removed_offsets", ()))
        types = getattr(self, "_removed_block_types", {})
        raw_table = self._raw_0002_payload(b0002)
        native = _PointerTable.parse(raw_table)
        if native is not None:
            if removed:
                roots = {kind: self._root_blocks(kind) for kind in (0x2519, 0x2624)}
                raw_table = native.rebuild(raw_table, global_mapping, removed, types, roots)
                native = _PointerTable(raw_table)
            else:
                native.relocate(raw_table, global_mapping)
            valid_offsets = set(global_mapping.values())
            if any(struct.unpack_from("<I", raw_table, pos)[0] not in valid_offsets
                   for pos in native.targets):
                raise ValueError("Unresolved 0x0002 pointer after relocation.")
            b0002.items = [raw_table]
        else:
            if any(t in (0x251a, 0x261c) for t in types.values()):
                raise ValueError("Track deletion requires a structured native 0x0002 table.")
            stale = {start for start, pos in self._validate_0002_record_layout(raw_table)
                     if struct.unpack_from("<I", raw_table, pos)[0] in removed}
            self._rebuild_0002(b0002, global_mapping, self.is_bigendian)
            if removed:
                self._purge_0002_records(b0002, removed, self.is_bigendian, record_starts=stale)

        # Pass 3: Fix the 0x0001 block's pointer to 0x0002.
        # 0x0001 is a special 11-byte block: unlike normal non-empty blocks it
        # has no content_type field. Its four bytes after the 7-byte header are
        # directly the absolute pointer to 0x0002.
        # Pass 4: Final serialization — build the output binary
        out_blocks = [
            block_bytes
            for block_bytes, _ in self._iter_serialized_root_items()
        ]

        # Patch 0x0001 -> 0x0002 pointer after we know the exact offset of 0x0002
        new_0002_offset = 0x14 + sum(len(b) for b in out_blocks[:block_0002_idx])
        fmt_ptr = ">I" if self.is_bigendian else "<I"
        fmt_type = ">H" if self.is_bigendian else "<H"
        first_block = out_blocks[0]
        if (
            len(first_block) < 11
            or first_block[0] != ZMARK
            or struct.unpack_from(fmt_type, first_block, 1)[0] != 0x0001
            or struct.unpack_from(fmt_ptr, first_block, 3)[0] != 4
        ):
            raise ValueError("Invalid or missing special 0x0001 pointer block.")
        pointer_bytes = struct.pack(fmt_ptr, new_0002_offset)
        first_block[7:11] = pointer_bytes

        # The parser represents the special pointer's first two bytes in the
        # content_type field and its remaining two bytes as raw payload. Keep
        # that in-memory representation synchronized with the patched output.
        pointer_block = self.root_items[0]
        pointer_block.content_type = struct.unpack_from(fmt_type, pointer_bytes, 0)[0]
        pointer_block.items = [bytearray(pointer_bytes[2:])]

        # Assemble and write
        out_data = bytearray()
        out_data.extend(self.data[:0x14])
        for block_bytes in out_blocks:
            out_data.extend(block_bytes)

        if getattr(self, "_damaged_pointer_table", False) and out_data != self.data:
            raise ValueError("Damaged initial 0x0002 path: only an unchanged copy is safe.")

        import tempfile

        destination = os.path.abspath(out_path)
        destination_dir = os.path.dirname(destination)
        if not os.path.isdir(destination_dir):
            raise FileNotFoundError(
                f"Output directory does not exist: {destination_dir}"
            )

        temp_path = None
        logger.info("Re-encrypting and saving to %s...", destination)
        try:
            descriptor, temp_path = tempfile.mkstemp(
                prefix=f".{os.path.basename(destination)}.",
                suffix=".tmp",
                dir=destination_dir,
            )
            os.close(descriptor)
            xor_session(out_data, temp_path)

            # Complete all in-memory work before the atomic replacement. If
            # refreshing fails, the destination still contains its old bytes.
            self._refresh_original_offsets()
            self._removed_offsets = []
            self._removed_block_types = {}
            os.replace(temp_path, destination)
            temp_path = None
            self.data = out_data
            self.file_path = destination
        finally:
            if temp_path is not None:
                try:
                    os.remove(temp_path)
                except FileNotFoundError:
                    pass

    def _virtual_clip_definitions(self, clips, clip_id, fragments):
        """Prepare clones without touching the source, media or gain dictionary."""
        import uuid

        self._check_new_audio_ids(len(clips), len(fragments))
        source = clips[clip_id]
        _, _, gain_index = self._clip_gain_link(source, clip_id)
        if gain_index != -1:
            _, _, records = self._validated_clip_gain_dictionary(reading=True)
            if not 0 <= gain_index < len(records):
                raise ValueError(f"Clip ID {clip_id} references invalid Clip Gain index {gain_index}.")
        (i, j, original), (k, m, media) = self._validated_2629_fixed_records(source)
        if original[22] != 0xff or original[:4] != media[96:100]:
            raise ValueError("Invalid 0x2629 sub-clip identity or media reference.")
        used = {bytes(x[23:39]) for d in clips for x in d.items
                if isinstance(x, (bytes, bytearray)) and len(x) == 48}
        used.add(bytes(original[23:39]))
        result = []
        for name, offset, length, timestamps in fragments:
            try:
                encoded = name.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError("new_name must be valid UTF-8.") from exc
            sw = 0 if not offset else (3 if offset <= 0xffffff else 4)
            lw = 3 if length <= 0xffffff else 4
            payload = (
                struct.pack("<I", len(encoded)) + encoded
                + bytes((1, sw << 4, lw << 4, 0x44, 8))
                + offset.to_bytes(sw, "little") + length.to_bytes(lw, "little")
                + struct.pack("<II", *timestamps) + b"\xff" * 8
                + b"\xfe\xff\x00\x00\x00\x00\xff\xff\x04\x00\x04\x00"
                + bytes(21) + struct.pack("<iH", gain_index, 0)
            )
            fresh = uuid.uuid4().bytes
            if fresh in used or not any(fresh):
                raise ValueError("A generated sub-clip UUID is invalid or already exists.")
            used.add(fresh)
            identity = bytearray(original)
            identity[23:39] = fresh
            clone = copy.deepcopy(source)
            self._wipe_offsets_recursive(clone)
            clone.items[k:m] = [bytes(media)]
            clone.items[i:j] = [bytes(identity)]
            clone.items[i - 1].items[0] = payload
            result.append(clone)
        return result

    def create_subclip(self, orig_clip_id, new_name, src_offset, length):
        """Create a virtual definition retaining source media and Clip Gain."""
        return self._create_subclip(orig_clip_id, new_name, src_offset, length, (0, 0))

    def _create_subclip(self, orig_clip_id, new_name, src_offset, length, timestamps):
        if isinstance(orig_clip_id, bool) or not isinstance(orig_clip_id, int):
            raise TypeError("orig_clip_id must be an integer.")
        if not isinstance(new_name, str) or not new_name:
            raise ValueError("new_name must be a non-empty string.")
        if "\x00" in new_name:
            raise ValueError("new_name cannot contain a NUL character.")
        if any(
            isinstance(value, bool) or not isinstance(value, int)
            for value in (src_offset, length)
        ):
            raise TypeError("Sub-clip source offset and length must be integers.")
        if src_offset < 0 or length <= 0:
            raise ValueError("Sub-clip source offset must be >= 0 and length must be > 0.")
        if src_offset > 0xFFFFFFFF or length > 0xFFFFFFFF:
            raise ValueError("Sub-clip source offset and length must fit UInt32.")
        if src_offset == 0 and length > 0x00FFFFFF:
            raise ValueError(
                "The zero-offset long sub-clip layout has not been verified."
            )
        if src_offset > 0x00FFFFFF and length > 0x00FFFFFF:
            raise ValueError(
                "The combined UInt32 source-offset/length layout has not been verified."
            )

        clip_roots = self._root_blocks(0x262a)
        if len(clip_roots) != 1:
            raise ValueError("A unique root 0x262a clip list is required.")
        b262a = clip_roots[0]
        if not b262a.items or not isinstance(b262a.items[0], (bytes, bytearray)) or len(b262a.items[0]) < 4:
            raise ValueError("Invalid 0x262a clip counter payload.")

        clips = [
            item for item in b262a.items
            if isinstance(item, PTBlock) and item.content_type == 0x2629
        ]

        count_payload = bytearray(b262a.items[0])
        declared_count = struct.unpack_from("<I", count_payload, 0)[0]
        if declared_count != len(clips):
            raise ValueError(
                f"Inconsistent 0x262a clip count: declared={declared_count}, actual={len(clips)}."
            )

        if orig_clip_id < 0 or orig_clip_id >= len(clips):
            raise ValueError(f"Unknown original clip ID {orig_clip_id}.")

        self._editable_audio_clip_info_by_id(orig_clip_id)

        existing_names = {self._decode_audio_definition(d)["name"] for d in clips}
        if new_name in existing_names:
            raise ValueError(f"Clip name '{new_name}' already exists.")

        new_clip_id = len(clips)
        new_clip, = self._virtual_clip_definitions(clips, orig_clip_id, [
            (new_name, src_offset, length, timestamps),
        ])

        last_clip_idx = len(b262a.items) - 1
        for idx in range(len(b262a.items) - 1, -1, -1):
            if isinstance(b262a.items[idx], PTBlock) and b262a.items[idx].content_type == 0x2629:
                last_clip_idx = idx
                break

        b262a.items.insert(last_clip_idx + 1, new_clip)
        struct.pack_into("<I", count_payload, 0, declared_count + 1)
        b262a.items[0] = count_payload
        return new_clip_id

    def trim_clip_head(self, clip_name, cut_samples):
        """Trim [start, cut) in place; cut is an absolute session sample position.

        Keep the name/definition ID; return that ID, save separately. Only the
        native 0x1001/UInt24-length profile with unshifted timestamps, no gain
        and no attached fade is verified. Unknown layouts,
        width growth, hidden references or repeated placements are refused.
        Native comparison and Pro Tools opening/native save are verified.
        """
        return self._trim_clip_inplace(clip_name, cut_samples, head=True)

    def trim_clip_tail(self, clip_name, cut_samples):
        """Trim [cut, end) in place with the same strict profile as head.

        cut_samples is an absolute session sample position, not an amount or
        WAV-relative offset. Keep start/source offset/timestamps/name/ID;
        return the definition ID. This does not create a backup bin entry.
        """
        return self._trim_clip_inplace(clip_name, cut_samples, head=False)

    def _trim_clip_inplace(self, clip_name, cut_samples, *, head):
        if isinstance(cut_samples, bool) or not isinstance(cut_samples, int):
            raise TypeError("cut_samples must be an integer, not bool.")
        if not 0 <= cut_samples <= 0xffffffff:
            raise ValueError("cut_samples must fit UInt32.")
        if not isinstance(clip_name, str):
            raise TypeError("clip_name must be a string.")
        if not clip_name or "\x00" in clip_name:
            raise ValueError("clip_name must be non-empty and contain no NUL.")
        try:
            clip_name.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("clip_name must be valid UTF-8.") from exc
        if self.is_bigendian:
            raise ValueError("In-place trim requires the verified little-endian profile.")
        clip_id = self._resolve_unique_clip_id(clip_name)
        entries = self._validated_main_timeline_events()
        targets = [entry for entry in entries
                   if self._audio_timeline_event_kind(entry[1], entry[3]) == "audio"
                   and struct.unpack_from("<I", entry[3], 2)[0] == clip_id]
        if len(targets) != 1:
            raise ValueError("In-place trim requires exactly one main audio placement.")
        all_events = [event for root in self._content_root_items()
                      if isinstance(root, PTBlock) for event in root.get_all_blocks(0x1050)]
        if {id(event) for event in all_events} != {id(entry[1]) for entry in entries}:
            raise ValueError("In-place trim does not support hidden or alternative timeline events.")
        playlist, _, event_block, event_payload = targets[0]
        if (len(event_payload) != 35 or event_payload[33] != 0
                or not isinstance(event_block.items, list)):
            raise ValueError("Unsupported in-place trim audio event profile.")
        info = self._editable_audio_clip_info_by_id(clip_id)
        start = self._event_anchor(event_payload)
        end = start + info["length"]
        if not start < cut_samples < end:
            raise ValueError("In-place trim cut must lie strictly inside the clip.")
        self._validated_fade_geometry_bindings(entries)
        if any(pl is playlist and self._is_fade_event(e, r) for pl, e, _, r in entries):
            raise NotImplementedError("In-place trim on a playlist containing fades is not verified.")
        definitions = [item for item in self._root_blocks(0x262a)[0].items
                       if isinstance(item, PTBlock) and item.content_type == 0x2629]
        block = next(item for item in definitions[clip_id].items
                     if isinstance(item, PTBlock) and item.content_type == 0x2628)
        payload = block.items[0]
        attr = 4 + struct.unpack_from("<I", payload, 0)[0]
        verified_tail = bytes.fromhex(
            "fffffffffffffffffeff00000000ffff04000400") + bytes(21) + bytes.fromhex("ffffffff0000")
        if (block.block_type != 4 or not isinstance(block.items, list) or len(block.items) != 1
                or bytes(payload[4:attr]) != clip_name.encode("utf-8")
                or bytes(payload[attr:attr + 5]) != b"\x01\x10\x30\x44\x08"
                or len(payload) != attr + 64 or bytes(payload[attr + 17:]) != verified_tail
                or info["src_offset"] == 0):
            raise ValueError("Unsupported in-place trim clip profile (expected native UInt8 virtual/UInt24 length, no gain).")
        if struct.unpack_from("<II", payload, attr + 9) != (start, start):
            raise ValueError("In-place trim requires unshifted, defined native timestamps.")
        new_offset = info["src_offset"] + (cut_samples - start if head else 0)
        new_length = end - cut_samples if head else cut_samples - start
        if new_offset > 0xff:
            raise ValueError("In-place trim source offset exceeds the verified UInt8 width.")
        updated = bytearray(payload)
        updated[attr + 5] = new_offset
        updated[attr + 6:attr + 9] = new_length.to_bytes(3, "little")
        updated_event = None
        if head:
            struct.pack_into("<II", updated, attr + 9, cut_samples, cut_samples)
            updated_event = bytearray(event_payload)
            struct.pack_into("<Q", updated_event, 7, cut_samples)
        # Stage both payloads before either assignment; no deep-copy rollback
        # replacing callers' objects, no deletion/TOC change or hidden edits.
        block.items[0] = updated
        if updated_event is not None:
            event_block.items[0] = updated_event
        return clip_id

    def keep_clip_regions(self, clip_name, regions):
        """Keep sorted, non-overlapping absolute sample ranges of one audio clip.

        Preserve the first definition/name/ID; append one uniquely named
        definition per additional range. Return fragment count; save separately.
        Verified little-endian historical virtual profiles only: positive
        UInt8/UInt24 source offsets, UInt16/UInt24 lengths, defined timestamps
        matching placement, no gain/fades/hidden references. WAVs are untouched.
        """
        import uuid

        if not isinstance(clip_name, str):
            raise TypeError("clip_name must be a string.")
        if not clip_name or "\x00" in clip_name:
            raise ValueError("clip_name must be non-empty and contain no NUL.")
        try:
            encoded_name = clip_name.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("clip_name must be valid UTF-8.") from exc
        if isinstance(regions, (str, bytes, bytearray, dict)):
            raise TypeError("regions must be an iterable of sample pairs.")
        normalized = []
        for pair in regions:
            if isinstance(pair, (str, bytes, bytearray, dict)):
                raise TypeError("Each region must be a pair of integers.")
            values = tuple(pair)
            if len(values) != 2:
                raise ValueError("Each region must contain start and end.")
            if any(isinstance(v, bool) or not isinstance(v, int) for v in values):
                raise TypeError("Region bounds must be integers, not bool.")
            start, end = values
            if not 0 <= start < end <= 0xffffffff:
                raise ValueError("Region bounds must be increasing UInt32 positions.")
            normalized.append((start, end))
        if not normalized:
            raise ValueError("regions must not be empty.")
        normalized.sort()
        if any(b[0] < a[1] for a, b in zip(normalized, normalized[1:])):
            raise ValueError("Regions must not overlap.")
        if self.is_bigendian:
            raise ValueError("Keeping regions requires the verified little-endian profile.")
        clip_id = self._resolve_unique_clip_id(clip_name)
        entries = self._validated_main_timeline_events()
        targets = [entry for entry in entries
                   if self._audio_timeline_event_kind(entry[1], entry[3]) == "audio"
                   and struct.unpack_from("<I", entry[3], 2)[0] == clip_id]
        if len(targets) != 1:
            raise ValueError("Keeping regions requires exactly one main audio placement.")
        all_events = [e for root in self._content_root_items() if isinstance(root, PTBlock)
                      for e in root.get_all_blocks(0x1050)]
        if {id(e) for e in all_events} != {id(entry[1]) for entry in entries}:
            raise ValueError("Keeping regions does not support hidden or alternative events.")
        playlist, event, event_block, event_payload = targets[0]
        if (not isinstance(playlist.items, list) or not isinstance(event.items, list)
                or event.block_type != 3 or len(event.items) != 2 or event.items[0] is not event_block
                or event_block.block_type != 10
                or not isinstance(event_block.items, list) or len(event_block.items) != 1
                or len(event_payload) != 35 or event_payload[33] != 0
                or bytes(event.items[1]) != b"\x00\x01\x01"):
            raise ValueError("Unsupported region-retention event profile.")
        info = self._editable_audio_clip_info_by_id(clip_id)
        old_start = self._event_anchor(event_payload)
        old_end = old_start + info["length"]
        if not 0 <= old_start < old_end <= 0xffffffff:
            raise ValueError("Unsupported region-retention placement bounds.")
        if any(start < old_start or end > old_end for start, end in normalized):
            raise ValueError("Every retained region must lie inside the original clip.")
        self._validated_fade_geometry_bindings(entries)
        if any(pl is playlist and self._is_fade_event(e, r) for pl, e, _, r in entries):
            raise NotImplementedError("Keeping regions on a playlist containing fades is not verified.")
        clip_list = self._root_blocks(0x262a)[0]
        definitions = [x for x in clip_list.items if isinstance(x, PTBlock) and x.content_type == 0x2629]
        for entry in entries:
            if (entry[0] is playlist and entry[1] is not event
                    and self._audio_timeline_event_kind(entry[1], entry[3]) == "audio"):
                other_id = struct.unpack_from("<I", entry[3], 2)[0]
                if other_id >= len(definitions):
                    raise ValueError(f"Unknown clip ID {other_id}.")
                other_info = self._decode_audio_definition(definitions[other_id])
                other_start = self._audio_placement_start(entry[3], other_info)
                other_length = other_info["length"]
                if other_start < old_end and old_start < other_start + other_length:
                    raise ValueError("Keeping regions does not support overlapping audio placements.")
        if (not isinstance(clip_list.items, list) or len(clip_list.items) != len(definitions) + 1
                or not isinstance(clip_list.items[0], (bytes, bytearray)) or len(clip_list.items[0]) != 4
                or any(x is not y for x, y in zip(clip_list.items[1:], definitions))):
            raise ValueError("Unsupported region-retention clip list structure.")
        template = definitions[clip_id]
        if (template.block_type != 11 or not isinstance(template.items, list) or len(template.items) != 4
                or not isinstance(template.items[0], PTBlock) or template.items[0].content_type != 0x2628
                or not isinstance(template.items[1], (bytes, bytearray)) or len(template.items[1]) != 48
                or not isinstance(template.items[2], PTBlock)
                or not isinstance(template.items[3], (bytes, bytearray)) or len(template.items[3]) != 104):
            raise ValueError("Unsupported region-retention definition structure.")
        block, identity, opaque, link = template.items
        if block.block_type != 4 or not isinstance(block.items, list) or len(block.items) != 1:
            raise ValueError("Unsupported region-retention audio payload structure.")
        payload = block.items[0]
        attr = 4 + struct.unpack_from("<I", payload, 0)[0]
        widths = {b"\x01\x10\x20\x44\x08": (1, 2), b"\x01\x10\x30\x44\x08": (1, 3),
                  b"\x01\x30\x20\x44\x08": (3, 2), b"\x01\x30\x30\x44\x08": (3, 3)}
        tail = bytes.fromhex("fffffffffffffffffeff00000000ffff04000400") + bytes(21) + bytes.fromhex("ffffffff0000")
        profile = widths.get(bytes(payload[attr:attr + 5]))
        if profile is None or bytes(payload[4:attr]) != encoded_name or info["src_offset"] <= 0:
            raise ValueError("Unsupported region-retention clip header or source offset.")
        source_width, length_width = profile
        timestamps = attr + 5 + source_width + length_width
        if (len(payload) != timestamps + 8 + len(tail) or bytes(payload[timestamps + 8:]) != tail
                or struct.unpack_from("<II", payload, timestamps) != (old_start, old_start)):
            raise ValueError("Keeping regions requires the exact no-gain tail and defined unshifted timestamps.")
        if (identity[:4] != link[96:100]
                or bytes(identity[4:23]) != bytes.fromhex("00000000803f0000803f0000000000000000ff")
                or bytes(identity[39:]) != bytes(9)
                or opaque.to_bytes()[0] != bytes.fromhex("5a01001e00000003445a000014000000001000000000000000000000000000000000000000")
                or bytes(link[:87]) != bytes.fromhex("000001007f4d644368756e01004f0000004d644e4c4203001600000000000000000000000b00000000000000010001000000000000004d64455301000f0000004d6454454c01000400000000000000000000002a000000")
                or link[95] != 1 or bytes(link[100:]) != bytes(4)):
            raise ValueError("Unsupported region-retention identity or media-link profile.")
        names = [clip_name] + [f"{clip_name}#{start}" for start, _ in normalized[1:]]
        existing_names = {self._decode_audio_definition(d)["name"] for d in definitions}
        if any(name in existing_names for name in names[1:]):
            raise ValueError("A generated region name already exists.")
        self._check_new_audio_ids(len(definitions), len(normalized) - 1)
        header = playlist.items[0]
        name_length = struct.unpack_from("<I", header, 0)[0]
        counter_offset = 4 + name_length
        direct_events = [x for x in playlist.items if isinstance(x, PTBlock) and x.content_type == 0x1050]
        if (len(header) != counter_offset + 4
                or struct.unpack_from("<I", header, counter_offset)[0] != len(direct_events)
                or len(direct_events) + len(normalized) - 1 > 0xffffffff):
            raise ValueError("Invalid region-retention playlist counter.")
        if normalized == [(old_start, old_end)]:
            return 1

        # Prepare every payload/clone/counter before mutating ANY live object.
        new_definitions, new_events, prepared = [], [], []
        uuids = {bytes(x[23:39]) for d in definitions for x in d.items
                 if isinstance(x, (bytes, bytearray)) and len(x) == 48}
        for i, ((start, end), name) in enumerate(zip(normalized, names)):
            offset = info["src_offset"] + start - old_start
            length = end - start
            if offset > 0xffffff or length > 0xffffff:
                raise ValueError("Retained source offset and length must fit the verified UInt24 profiles.")
            sw, lw = (1 if offset <= 0xff else 3), (2 if length <= 0xffff else 3)
            n = name.encode("utf-8")
            p = (struct.pack("<I", len(n)) + n + bytes((1, sw << 4, lw << 4, 0x44, 8))
                 + offset.to_bytes(sw, "little") + length.to_bytes(lw, "little")
                 + struct.pack("<II", start, start) + tail)
            ep = bytearray(event_payload)
            struct.pack_into("<I", ep, 2, clip_id if i == 0 else len(definitions) + i - 1)
            struct.pack_into("<Q", ep, 7, start)
            prepared.append((p, ep))
            if i:
                new_def = copy.deepcopy(template)
                new_event = copy.deepcopy(event)
                self._wipe_offsets_recursive(new_def)
                self._wipe_offsets_recursive(new_event)
                ident = bytearray(identity)
                new_uuid = uuid.uuid4().bytes
                if new_uuid in uuids:
                    raise ValueError("A generated region UUID already exists.")
                uuids.add(new_uuid)
                ident[23:39] = new_uuid
                new_def.items[1] = bytes(ident)
                new_def.items[0].items[0] = p
                new_event.items[0].items[0] = ep
                new_definitions.append(new_def)
                new_events.append(new_event)
        new_count = struct.pack("<I", len(definitions) + len(new_definitions))
        new_header = bytearray(header)
        struct.pack_into("<I", new_header, counter_offset, len(direct_events) + len(new_events))
        new_clip_items = [new_count] + clip_list.items[1:] + new_definitions
        new_playlist_items = list(playlist.items)
        at = new_playlist_items.index(event) + 1
        new_playlist_items[at:at] = new_events
        new_playlist_items[0] = new_header
        block.items[0], event_block.items[0] = prepared[0]
        clip_list.items = new_clip_items
        playlist.items = new_playlist_items
        return len(normalized)

    def trim_clip_start(self, clip_name, amount_samples):
        """Coupe le début d'un clip de 'amount_samples' échantillons."""
        return self._trim_clip(clip_name, amount_samples, trim_start=True)

    def trim_clip_end(self, clip_name, amount_samples):
        """Coupe la fin d'un clip de 'amount_samples' échantillons."""
        return self._trim_clip(clip_name, amount_samples, trim_start=False)

    def _trim_clip(self, clip_name, amount_samples, *, trim_start):
        if isinstance(amount_samples, bool) or not isinstance(amount_samples, int):
            raise TypeError("amount_samples must be an integer.")
        if amount_samples <= 0:
            raise ValueError("amount_samples must be greater than zero.")

        original_root_items = copy.deepcopy(self.root_items)
        original_removed_offsets = list(getattr(self, '_removed_offsets', []))
        try:
            clip_id = self._resolve_unique_clip_id(clip_name)
            clip_info = self._editable_audio_clip_info_by_id(clip_id)
            if amount_samples >= clip_info["length"]:
                raise ValueError("Trim amount must be smaller than the clip length.")

            timeline_events = self._validated_main_timeline_events()
            placements = []
            for entry in timeline_events:
                _, event, _, payload = entry
                if self._audio_timeline_event_kind(event, payload) != "audio":
                    continue
                if struct.unpack_from("<I", payload, 2)[0] == clip_id:
                    placements.append(entry)

            if not placements:
                raise ValueError(f"Clip '{clip_name}' has no visible audio placement.")
            if len(placements) != 1:
                raise ValueError(
                    f"Clip '{clip_name}' has multiple visible placements; "
                    "the trim target is ambiguous."
                )

            playlist, _, b104f, source_payload = placements[0]
            if len(source_payload) != 35:
                raise ValueError("Audio event 0x104f payload must be exactly 35 bytes.")
            start_samples = self._event_anchor(source_payload)
            related_fades = self._fade_bindings_for_audio_placement(
                start_samples, clip_info["length"], playlist, timeline_events
            )
            if related_fades or source_payload[33] != 0:
                raise NotImplementedError(
                    "Trimming a clip placement with attached fades is not supported safely yet."
                )

            new_length = clip_info["length"] - amount_samples
            new_source_offset = clip_info["src_offset"] + (
                amount_samples if trim_start else 0
            )

            clip_root = self._root_blocks(0x262a)[0]
            definitions = [
                item for item in clip_root.items
                if isinstance(item, PTBlock) and item.content_type == 0x2629
            ]
            existing_names = {self._decode_audio_definition(d)["name"] for d in definitions}
            suffix = "tS" if trim_start else "tE"
            base_name = f"{clip_name}-{suffix}"
            new_name = base_name
            sequence = 2
            while new_name in existing_names:
                new_name = f"{base_name}-{sequence:02d}"
                sequence += 1

            if trim_start:
                new_start_samples = start_samples + amount_samples
                if new_start_samples > 0xFFFFFFFF:
                    raise ValueError("Trim start timestamp exceeds the UInt32 0x2628 range.")
                timestamps = (new_start_samples, new_start_samples)
            else:
                # A tail edit does not move the source start. Keep both
                # UInt32 fields independently (including a user sentinel).
                # A single reference or opaque variable field is not a pair.
                timestamps = (0, 0)
                _, payload, _ = self._clip_gain_link(definitions[clip_id], clip_id)
                a = 4 + struct.unpack_from("<I", payload)[0]
                if payload[a + 3] == 0x44:
                    t = a + 5 + (clip_info["flags"] >> 12) + (payload[a + 2] >> 4)
                    timestamps = struct.unpack_from("<II", payload, t)

            new_clip_id = self._create_subclip(
                clip_id, new_name, new_source_offset, new_length, timestamps
            )
            updated_payload = bytearray(source_payload)
            struct.pack_into("<I", updated_payload, 2, new_clip_id)
            if trim_start:
                struct.pack_into("<Q", updated_payload, 7, new_start_samples)
            b104f.items[0] = bytes(updated_payload)
            direction = "start" if trim_start else "end"
            logger.info(
                "Trim %s applied to %r; new clip: %r.",
                direction, clip_name, new_name,
            )
            return new_clip_id
        except Exception:
            self.root_items = original_root_items
            self._removed_offsets = original_removed_offsets
            raise


def _validate_generated_audio_session(session, prepared, template_tracks):
    """Verify the saved PTX semantically before publishing its directory."""
    if session.get_tracks() != template_tracks:
        raise ValueError("Generated audio session has an unexpected track layout.")
    expected_events = {track: [] for track in template_tracks}
    for clip_id, metadata in _chronological_audio_import_placements(prepared):
        expected_events[metadata["track"]].append((clip_id, metadata["start_samples"]))
    playlists = session._validated_main_playlists()
    playlist_names = {id(playlist): name for playlist, name, _ in playlists}
    actual_events = {name: [] for _, name, _ in playlists}
    for playlist, _, _, payload in session._validated_main_timeline_events():
        actual_events[playlist_names[id(playlist)]].append((
            struct.unpack_from("<I", payload, 2)[0],
            struct.unpack_from("<Q", payload, 7)[0],
        ))
    # get_timeline_clips() sorts its output and cannot verify physical order.
    if actual_events != expected_events:
        raise ValueError("Generated audio playlist event order is inconsistent.")
    expected_names = [item["physical_filename"] for item in prepared]
    if session._validated_physical_audio_catalog()[3] != expected_names:
        raise ValueError("Generated physical-media catalog is inconsistent.")

    clips = session.get_clips()
    if [clip["name"] for clip in clips] != [
        item["clip_name"] for item in prepared
    ]:
        raise ValueError("Generated audio Clip List is inconsistent.")
    clip_roots = session._root_blocks(0x262A)
    if len(clip_roots) != 1:
        raise ValueError("Generated audio clip-definition root is inconsistent.")
    definitions = [
        item for item in clip_roots[0].items
        if isinstance(item, PTBlock) and item.content_type == 0x2629
    ]
    if len(definitions) != len(prepared):
        raise ValueError("Generated audio clip-definition count is inconsistent.")
    for expected_index, definition in enumerate(definitions):
        identity_span, media_span = session._validated_2629_fixed_records(
            definition
        )
        identity = identity_span[2]
        media_link = media_span[2]
        if (
            struct.unpack_from("<I", identity, 0)[0] != expected_index
            or struct.unpack_from("<I", media_link, 96)[0] != expected_index
        ):
            raise ValueError(
                "Generated audio clip identity/media index is inconsistent."
            )

    timeline = session.get_timeline_clips()
    if len(timeline) != len(prepared) or any(item["is_fade"] for item in timeline):
        raise ValueError("Generated audio timeline event count is inconsistent.")
    expected = {
        item["clip_name"]: (
            item["track"],
            item["start_samples"],
            item["length_samples"],
            item["physical_filename"],
        )
        for item in prepared
    }
    actual = {
        item["clip_name"]: (
            item["track"],
            item["start_samples"],
            item["length_samples"],
            item["physical_filename"],
        )
        for item in timeline
    }
    if actual != expected:
        raise ValueError("Generated audio timeline placements are inconsistent.")


def build_audio_session(
    template_ptx_path,
    clip_specs,
    output_session_directory,
    session_name=None,
):
    """Build one self-contained PTX/Audio Files directory atomically.

    The source WAV bytes are copied unchanged. The PTX is created from one
    verified template containing exactly one imported prototype in the Clip
    List and empty timeline playlists. Each descriptor supplies audio_path and
    track_name. Catalogs/IDs retain input order; playlist events are stable
    chronological. Reordering must preserve the order of overlapping pairs.
    """
    import shutil
    import tempfile

    template_ptx_path = os.path.abspath(
        _coerce_string_path(template_ptx_path, "template_ptx_path")
    )
    if not os.path.isfile(template_ptx_path):
        raise FileNotFoundError(
            f"Audio-session template does not exist: {template_ptx_path}"
        )
    if not template_ptx_path.lower().endswith(".ptx"):
        raise ValueError("Audio-session template path must use the .ptx extension.")

    output_session_directory = os.path.abspath(
        _coerce_string_path(
            output_session_directory, "output_session_directory"
        )
    )
    output_parent = os.path.dirname(output_session_directory)
    if not os.path.isdir(output_parent):
        raise FileNotFoundError(
            f"Audio-session output parent directory does not exist: {output_parent}"
        )
    if os.path.lexists(output_session_directory):
        raise FileExistsError(
            f"Audio-session output directory already exists: "
            f"{output_session_directory}"
        )

    if session_name is None:
        session_filename = os.path.basename(output_session_directory) + ".ptx"
    else:
        if not isinstance(session_name, str):
            raise TypeError("session_name must be a string or None.")
        if not session_name or "\x00" in session_name:
            raise ValueError("session_name must be non-empty and contain no NUL.")
        if os.path.basename(session_name) != session_name or any(
            separator and separator in session_name
            for separator in (os.sep, os.altsep, "/", "\\")
        ):
            raise ValueError("session_name must be a filename, not a path.")
        session_filename = session_name
        if not session_filename.lower().endswith(".ptx"):
            session_filename += ".ptx"
    if session_filename.casefold() == ".ptx":
        raise ValueError("session_name must include a basename before .ptx.")

    session = ProToolsSession(template_ptx_path)
    template = session._validated_audio_import_template()
    profile = template["profile"]
    maximum_length_samples = min(
        (1 << (8 * profile["clip_length_width"])) - 1,
        (1 << (8 * profile["media_length_width"])) - 1,
    )
    prepared, target_tracks = _prepare_template_audio_clips(
        clip_specs, maximum_length_samples
    )
    template_tracks = list(template["playlists"])
    clip_manifest = session._populate_audio_import_template(prepared, template)

    temporary_directory = tempfile.mkdtemp(
        prefix=f".{os.path.basename(output_session_directory)}.",
        suffix=".tmp",
        dir=output_parent,
    )
    try:
        temporary_audio_directory = os.path.join(
            temporary_directory, "Audio Files"
        )
        os.mkdir(temporary_audio_directory)
        for item in prepared:
            destination = os.path.join(
                temporary_audio_directory, item["physical_filename"]
            )
            shutil.copyfile(item["source_path"], destination)

        temporary_session_path = os.path.join(
            temporary_directory, session_filename
        )
        session.save(temporary_session_path)
        verification = ProToolsSession(temporary_session_path)
        _validate_generated_audio_session(
            verification, prepared, template_tracks
        )

        if os.path.lexists(output_session_directory):
            raise FileExistsError(
                f"Audio-session output directory appeared during generation: "
                f"{output_session_directory}"
            )
        os.replace(temporary_directory, output_session_directory)
        temporary_directory = None
    finally:
        if temporary_directory is not None:
            shutil.rmtree(temporary_directory)

    final_audio_directory = os.path.join(
        output_session_directory, "Audio Files"
    )
    for item in clip_manifest:
        item["output_audio_path"] = os.path.join(
            final_audio_directory, item["physical_filename"]
        )
    return {
        "session_path": os.path.join(output_session_directory, session_filename),
        "audio_files_directory": final_audio_directory,
        "track_count": len(target_tracks),
        "tracks": target_tracks,
        "clips": clip_manifest,
    }


if __name__ == "__main__":
    # Test loading and saving a session without modification (bit-perfect test)
    import sys
    if len(sys.argv) > 2:
        sess = ProToolsSession(sys.argv[1])
        sess.save(sys.argv[2])
    else:
        print("Usage: python pt_api.py <input.ptx> <output.ptx>")
