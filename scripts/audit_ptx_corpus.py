"""Offline, non-destructive PTX regression check. Run from the repository root.

    python -m scripts.audit_ptx_corpus path/to/sessions [other/path ...]

No PTX or WAV is written beside the originals. This compares stored bytes,
not audio playback or the behavior of a particular Pro Tools version.
"""
import argparse
from collections import Counter
import hashlib
from pathlib import Path
import tempfile

from pt_api import ProToolsSession


def _inputs(paths):
    for path in paths:
        if path.is_dir():
            files = sorted(p for p in path.rglob("*")
                           if p.suffix.lower() == ".ptx" and p.is_file())
        elif path.is_file() and path.suffix.lower() == ".ptx":
            files = [path]
        else:
            raise ValueError(f"Expected a PTX file or a directory: {path}")
        for item in files:
            if not item.name.startswith("._"):
                yield item


def _check_maps(session, counts, reject):
    for label, read, edit in (
        ("tempo", session.get_tempo_map, session.set_tempo_map),
        ("meter", session.get_meter_map, session.set_meter_map),
    ):
        try:
            original = read()
        except (ValueError, NotImplementedError) as exc:
            reject(f"{label} read", exc)
            continue
        if not original:
            continue
        try:
            edit(original)
        except (ValueError, NotImplementedError) as exc:
            reject(f"{label} edit", exc)
            continue
        if read() != original:
            raise AssertionError(f"Reapplying {label} changed the decoded map.")
        counts[label] += 1


def _check_gain(session, counts, reject):
    if not session._root_blocks(0x2637) or not session._root_blocks(0x262a):
        return
    try:
        records = session._validated_clip_gain_dictionary(reading=True)[2]
        links = session._validated_clip_gain_links(len(records), reading=True)
    except (ValueError, NotImplementedError) as exc:
        reject("gain dictionary", exc)
        return
    counts["definitions"] += len(links)
    for clip_id, (region, payload, index) in enumerate(links):
        # A setter call on -1 would materialize an implicit zero.
        if index == -1:
            if region.block_type == 2:
                name = session._decode_audio_clip_payload(payload, block_type=2)["name"]
                if session.get_clip_gain_automation(name, clip_id=clip_id) != [
                        {"source_sample": 0, "db": 0.0}]:
                    raise AssertionError("Unexpected implicit legacy Clip Gain.")
            continue
        try:
            name = session._decode_audio_clip_payload(payload, block_type=region.block_type)["name"]
            nodes = session.get_clip_gain_automation(name, clip_id=clip_id)
            updated = session.set_clip_gain_automation(name, nodes, clip_id=clip_id)
        except (ValueError, NotImplementedError) as exc:
            reject("gain", exc)
            continue
        if updated != index or session.get_clip_gain_automation(name, clip_id=clip_id) != nodes:
            raise AssertionError("Reapplying Clip Gain changed a record or link.")
        counts["gain"] += 1


def _check_timeline(session, counts, reject):
    if not session._root_blocks(0x1054):
        return
    try:
        audio = session.get_timeline_clips(include_fades=False)
        counts["audio"] += len(audio)
        full = session.get_timeline_clips()
    except (ValueError, NotImplementedError, OverflowError) as exc:
        reject("timeline", exc)
    else:
        if audio != [row for row in full if not row["is_fade"]]:
            raise AssertionError("Reading fades changed the audio placements.")
        counts["fades"] += len(full) - len(audio)
        counts["timelines"] += 1
        if full and session._root_blocks(0x1004):
            try:
                paths = session.get_timeline_clips(include_paths=True)
            except ValueError as exc:
                reject("media paths", exc)
            else:
                for row in paths:
                    path = row.pop("physical_path")
                    if path is not None:
                        if not row["physical_filename"] or not path.endswith("/" + row["physical_filename"]):
                            raise AssertionError("Media path and filename disagree.")
                        counts["paths"] += 1
                if paths != full:
                    raise AssertionError("Reading media paths changed the timeline.")
    try:
        counts["groups"] += len(session.get_timeline_clip_groups())
    except (ValueError, NotImplementedError, OverflowError) as exc:
        reject("clip groups", exc)


def _check_metadata(session, counts, reject):
    """Cross-check the native frame copies and the opt-in catalog readers."""
    rate = session._root_blocks(0x204d)
    if rate and rate[0].block_type == 5:
        try:
            origin = session.get_session_start()
            encoded = session.set_session_start(frames=origin["frames"])
            if encoded != origin["frames"] or session.get_session_start() != origin:
                raise AssertionError("Reapplying Session Start changed the origin.")
            counts["origins"] += 1
        except (ValueError, NotImplementedError) as exc:
            reject("session start", exc)
    try:
        disks = session.get_referenced_volumes()
        if disks != sorted(set(disks)):
            raise AssertionError("Volumes were not uniquely sorted.")
        counts["volumes"] += len(disks)
    except ValueError as exc:
        reject("volumes", exc)
    if session._root_blocks(0x1055):
        try:
            video = session.get_video_clips()
            positions = [clip["position_frames"] for clip in video]
            if positions != sorted(positions) or any(clip["length_frames"] <= 0 for clip in video):
                raise AssertionError("Invalid video placement order or length.")
            counts["video"] += len(video)
        except (ValueError, NotImplementedError) as exc:
            reject("video", exc)


def _check_midi(session, counts, reject):
    if not session._root_blocks(0x1058):
        return
    try:
        tracks = session.get_midi_tracks()
        rows = session.get_timeline_midi_clips()
    except (ValueError, NotImplementedError) as exc:
        reject("MIDI", exc)
        return
    if any(row["track"] not in tracks for row in rows):
        raise AssertionError("MIDI placement not on a main MIDI playlist.")
    counts["midi_tracks"] += len(tracks)
    counts["midi_clips"] += len(rows)
    counts["midi_notes"] += sum(len(row["notes"]) for row in rows)


def _check_mixer(session, counts, reject):
    if not session._root_blocks(0x2624):
        return
    try:
        inserts = session.get_track_inserts()
        slots = {(r["track_index"], r["slot"]): r for r in inserts}
        if len(slots) != len(inserts):
            raise AssertionError("Duplicate mixer insert slot.")
        counts["inserts"] += len(inserts)
        _check_controls(session, inserts, counts, reject)
        lanes = session.get_plugin_automation()
        checked = set()
        for row in lanes:
            key = row["track_index"], row["slot"]
            if key not in slots or any(row[k] != v for k, v in slots[key].items()):
                raise AssertionError("Plug-in automation is not linked to its insert.")
            counts["parameters"] += 1
            counts["plugin_nodes"] += len(row["nodes"])
            if (row["multi_mono"] or row["state_count"] != 1 or not row["enabled"]
                    or row["bypass"] or len(row["nodes"]) < 2 or key in checked
                    or row["nodes"][1]["value"] is None):
                continue
            # Exercise one existing breakpoint per insert. The round-trip
            # comparison also checks every byte outside the selected lane.
            checked.add(key)
            node = row["nodes"][1]
            try:
                code = session.set_plugin_automation_value(
                    row["track"], row["slot"], row["parameter_index"],
                    node["position"], node["value"])
            except (ValueError, NotImplementedError) as exc:
                reject("plug-in edit", exc)
                continue
            if code != node["raw"]:
                raise AssertionError("Plug-in automation value changed on re-encoding.")
    except (ValueError, NotImplementedError) as exc:
        reject("inserts", exc)
    try:
        sends = session.get_track_sends()
    except (ValueError, NotImplementedError) as exc:
        reject("sends", exc)
        return
    if len({(r["track_index"], r["slot"]) for r in sends}) != len(sends):
        raise AssertionError("Duplicate mixer send slot.")
    counts["sends"] += len(sends)
    for row in sends:
        try:
            session.set_track_send(row["track"], row["slot"], pre_fader=row["pre_fader"],
                                   level_db=row["level_db"] if len(row["level_nodes"]) == 1 else None)
        except (ValueError, NotImplementedError) as exc:
            reject("send edit", exc)
    if session._root_blocks(0x2603):
        _check_spatial(session, sends, counts, reject)


def _check_controls(session, inserts, counts, reject):
    """Check named control tables separately from opaque or missing states."""
    checked = set()
    for row in inserts:
        if not row["state_count"]:
            continue
        target = row["track"], row["slot"]
        try:
            values = session.get_plugin_state(*target)
        except NotImplementedError:
            counts["opaque_states"] += 1
            continue
        except ValueError as exc:
            reject("control table", exc)
            continue
        counts["state_tables"] += 1
        counts["controls"] += len(values)
        profile = row["catalog_index"], row["state_code"], tuple(values)
        if row["multi_mono"] or profile in checked:
            continue
        checked.add(profile)
        try:
            copied = session.copy_plugin_state(*target, *target)
        except (ValueError, NotImplementedError) as exc:
            reject("control copy", exc)
            continue
        if copied != len(values) or session.get_plugin_state(*target) != values:
            raise AssertionError("Reapplying plug-in controls changed the table.")


def _check_spatial(session, sends, counts, reject):
    """Cross-check independent send, bus and panner views, including sparse slots."""
    checked = set()
    for slot in [None] + sorted({row["slot"] for row in sends}):
        try:
            paths = session.get_mixer_routes(send_slot=slot)
            indexed = {row["track_index"]: row for row in paths}
            if len(indexed) != len(paths) or any(row["send_slot"] != slot for row in paths):
                raise AssertionError("Duplicate or misplaced mixer path.")
            if slot is not None:
                expected = {(r["track_index"], r["track"], r["destination"])
                            for r in sends if r["slot"] == slot}
                actual = {(r["track_index"], r["track"], dest["destination"])
                          for r in paths for dest in r["routes"]}
                if actual != expected:
                    raise AssertionError("Mixer paths and send destinations disagree.")
            for row in paths:
                for dest in row["routes"]:
                    counts["routes"] += 1
                    counts["objects"] += dest["role"] == "object"
                    counts["beds"] += dest["role"] in ("bed", "bed_subpath")
                    counts["channels"] += len(dest["channels"])
            banks = session.get_mixer_panners(send_slot=slot)
            if len({(r["track_index"], r["bank"]) for r in banks}) != len(banks):
                raise AssertionError("Duplicate panner bank.")
            stereo = {r["track_index"] for r in banks if r["bank"] == 1}
            for bank in banks:
                path = indexed.get(bank["track_index"])
                if path is None or any(bank[k] != v for k, v in path.items()):
                    raise AssertionError("Panner not linked to its mixer path.")
                counts["banks"] += 1
                if slot is not None or bank["bank"] != 0:
                    continue
                # One static no-op per candidate profile. Do not try to edit
                # compact banks or replace automation with its initial value.
                profile = tuple(sorted((r["role"], r["format_code"], len(r["channels"]))
                                       for r in path["routes"]))
                linked = bank["track_index"] in stereo
                if bank["link_flags"] != ("010101" if linked else "000000"):
                    continue
                profiles = ((("bus", "0a14", 16),), (("bus", "0e11", 10),),
                            (("bus", "0e11", 10), ("object", "0101", 2))) if linked else (
                                (("object", "0000", 1),), (("bus", "0a14", 16),),
                                (("bus", "0a0e", 14),))
                if (profile, linked) in checked or profile not in profiles:
                    continue
                lanes = bank["lanes"]
                if len(lanes) != 14 or any(len(l["nodes"]) != 1 or l["timebase"] != "samples"
                                           for l in lanes):
                    continue
                checked.add((profile, linked))
                try:
                    changed = session.set_spatial_pan(bank["track"], y=lanes[2]["nodes"][0]["value"])
                except (ValueError, NotImplementedError) as exc:
                    reject("spatial edit", exc)
                    continue
                if changed:
                    raise AssertionError("Unchanged spatial value caused a write.")
                counts["spatial_checks"] += 1
        except (ValueError, NotImplementedError) as exc:
            reject("main paths" if slot is None else f"send {slot} paths", exc)


def audit(paths):
    """Report each unsupported operation separately from a round-trip failure."""
    counts = Counter()
    known = set()
    for path in _inputs(paths):
        refusals = Counter()

        def reject(label, exc):
            counts["refused"] += 1
            refusals[(label, str(exc))] += 1

        try:
            original = path.read_bytes()
            digest = hashlib.sha256(original).digest()
            if digest in known:
                counts["duplicates"] += 1
                continue
            known.add(digest)
            session = ProToolsSession(path)
            if session._damaged_pointer_table:
                reject("pointer table", "Damaged native 0x0002 path: unchanged copy only.")
            _check_metadata(session, counts, reject)
            _check_timeline(session, counts, reject)
            _check_midi(session, counts, reject)
            _check_mixer(session, counts, reject)
            _check_maps(session, counts, reject)
            _check_gain(session, counts, reject)
            with tempfile.TemporaryDirectory() as folder:
                output = Path(folder) / "check.ptx"
                session.save(output)
                if output.read_bytes() != original:
                    raise AssertionError("Output differs from the source.")
            counts["identical"] += 1
        except Exception as exc:
            # Keep diagnosing the remaining sessions, but fail the command.
            print(f"ERROR {path} [{type(exc).__name__}]: {exc}")
            counts["errors"] += 1
        if refusals:
            counts["restricted"] += 1
            for (label, message), amount in refusals.items():
                print(f"REFUSED {path} [{label}, {amount}x]: {message}")
    if not known and not counts["errors"]:
        raise ValueError("No PTX files found.")
    return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", type=Path, nargs="+")
    parser.add_argument("--strict", action="store_true",
                        help="Also exit nonzero on any refused edit or read.")
    args = parser.parse_args(argv)
    try:
        counts = audit(args.paths)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(" ".join(f"{key}={counts[key]}" for key in
                   ("identical", "duplicates", "definitions", "gain", "tempo",
                    "meter", "timelines", "audio", "fades", "groups",
                    "restricted", "refused", "errors", "midi_tracks", "midi_clips", "midi_notes",
                    "inserts", "parameters", "plugin_nodes", "sends",
                    "routes", "objects", "beds", "channels", "banks", "spatial_checks",
                    "state_tables", "controls", "opaque_states",
                    "origins", "volumes", "video", "paths")))
    return int(bool(counts["errors"] or (args.strict and counts["refused"])))


if __name__ == "__main__":
    raise SystemExit(main())
