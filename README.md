Thank you to **Damien Zammit and Robin Gareus**, creators of [ptformat](https://github.com/zamaudio/ptformat), for their foundational work on the Pro Tools session format and decryption. Their project was an important reference and inspiration when pt_api began.

# pt_api

## [v1.7.1](https://github.com/sebedard-creator/pt_api/releases/tag/v1.7.1) — Crossfade reading fix

`get_timeline_clips()` now reads two more native crossfade layouts that previously stopped timeline loading. It reports the exact start, duration and end in samples, including asymmetric fades and durations above 65,535 samples. These layouts are read-only. Audio-only reads (`include_fades=False`) are unchanged.

## [v1.7.0](https://github.com/sebedard-creator/pt_api/releases/tag/v1.7.0) — Musical timing, MIDI, mixing and video

- **Tempo and Clip Gain:** read and edit tempo and meter maps, convert bars and beats to samples, and edit gain envelopes in source coordinates.
- **MIDI and mixing:** inspect notes, inserts, sends, routes and Atmos assignments. Edit individual pitches, plug-in automation points, compatible control tables, send settings and supported static spatial positions.
- **Video and media:** read video placements with timecodes, inspect recorded volumes and audio paths, and change Session Start without moving audio.
- **Editing and markers:** move a specific occurrence by sample, number duplicate clip names, delete empty tracks on supported compact templates, and work with two-property markers, comments and colors.
- **Reliability:** preserve gain and media links during splits and trims, reject ambiguous fades, align relink checks with actual writes and handle pointer lists longer than 255 entries.

A heartfelt thank you to **[KatzZero (@katzzero)](https://github.com/katzzero)** for the [format research](https://github.com/sebedard-creator/pt_api/issues/4), [Clip Gain](https://github.com/sebedard-creator/pt_api/issues/5) and [tempo](https://github.com/sebedard-creator/pt_api/issues/6) findings, and to **[JF Viguie (@oudileoudi)](https://github.com/oudileoudi)** for generously sharing his fixes and discoveries on markers, video, Session Start and compact sessions. Your careful comparisons made this release possible.

Support depends on the session layout. New MIDI, mixer and compact writing profiles have automated coverage, not local Pro Tools playback certification. Work on copies.

## v1.6.3 — Sync Point and fade reading fixes

Fixes timeline reading for supported Sync Points and compact post-splice crossfades, while preserving unused fade definitions and keeping editing safeguards unchanged.

## v1.6.2 — Chronological audio timeline fix

Fixes generated timelines appearing incomplete in Pro Tools when input files are not in chronological order. The builder now sorts playlist events by sample position, preserves catalog IDs and overlap priority, and validates the physical event order. Audio files and clip positions remain unchanged.

## v1.6.1 — Exact frame rates and timecode fixes

Thank you to **[KatzZero (@katzzero)](https://github.com/katzzero)** for the exact-rate field research and proposed 19-rate table.

- Read the full exact PTX frame-rate enum, correctly distinguishing 24/48 and 23.976/47.952 sessions.
- Support 19 exact rate enums, with correct high-rate drop-frame calculations and consistent move/split frame limits.
- Use exact rational rounding to avoid one-sample errors at long positions; preserve public signatures and colon-separated timecodes.
- **655 local regression tests pass.** The three final API-generated sessions were validated in Pro Tools; their native resaves preserve the expected placements and pass byte-identical API save cycles. Existing creation/import profiles remain unchanged.

## v1.6.0 — Expanded editing and automation

A heartfelt thank you to **[JF Viguie (@oudileoudi)](https://github.com/oudileoudi)** for his generous contributions, fixes and shared format research. His work helped identify edge cases and substantially expand the API. The contributions were reviewed, adapted to the supported native profiles and covered by regression tests and Pro Tools checks.

### New capabilities

- **Routing and automation:** inspect and change supported mono/stereo bus outputs on mono Audio tracks; read, replace and merge mono/stereo Track Volume envelopes; read and write static Pan and mono/stereo Pan automation.
- **Audio editing:** delete supported timeline placements, trim compact virtual clips in place, retain selected sample ranges and append native mono 24-bit / 48 kHz WAVs to existing sessions.
- **Markers:** delete supported point markers, create markers with UTF-8 comments and read their comments without changing the default reader output.
- **AAF-derived sessions:** resolve verified anonymous or mixed named/anonymous mono playlists and explicitly fill missing playlist names from corroborated track identities.
- **Format coverage:** 25 fps non-drop timecode conversion, the verified long fade-out reader and compact virtual-clip reading.

### Fixes and reliability

- Protect playlist counters from being mistaken for block headers, including the 90-playlist edge case.
- Keep Volume associated with the correct track in mixed mono/stereo sessions; preserve supported Clip Gain envelopes while editing independent static gains, including shared and newly allocated gain points.
- Update the legacy marker-ruler population flag so API-created markers can be imported directly through Pro Tools Import Session Data.
- Preserve supported Pan curves on other tracks when editing a static target; reject ambiguous references, unknown layouts and overflows rather than guessing.
- Add regression coverage and a Windows/Linux CI workflow. **638 tests pass with the local reference corpus**; private native fixtures are optional and explicitly skipped when absent. The configured remote CI matrix is not presented as already executed.

v1.6.0 did not include universal AAF support, MXF editing or two-property marker creation. See the v1.7.0 section above and the full [changelog](changelog.md) for later changes.

## About pt_api

**pt_api is a standalone Python API for reading, editing and saving Pro Tools `.ptx` sessions without running Pro Tools.** It requires Python 3.8 or later and has no third-party runtime dependencies.

It exposes tracks, audio clips, Clip Groups, markers, routing and supported automation as programmatic operations. Applications provide the names, sample positions and durations; the API validates the binary structure and references, then rebuilds and re-encrypts the session on save. Existing templates are required for authoring; the API does not render audio or create arbitrary tracks from scratch.

## API capabilities

The table covers the public session, builder, timecode and binary APIs. **Support is profile-based:** reading a session does not imply that every editing operation is supported on it. Names and positions are caller-defined within the documented bounds, not restricted to audit examples.

| Capability | Public API | Scope and main limits |
|---|---|---|
| Open and save sessions | `ProToolsSession(path)`, `save()` | Parse/decrypt existing PTX files; rebuild references and save encrypted output atomically. Supported little-endian profiles only. |
| Inspect tracks and audio | `get_tracks()`, `get_clips()`, `get_timeline_clips()` | Main-playlist names, Clip List definitions and timeline audio/fades with sample ranges, source offsets and media filenames where resolvable. Track names are playlist-based: stereo may expose two channel playlists. Missing names require matching channel and track identities. |
| Inspect stored media references | `get_referenced_volumes()`, `get_timeline_clips(include_paths=True)` | List recorded disk names or mount aliases without checking availability. Add `physical_path` only on request; `None` if no indexed path is known. A stored path is not a local relink target. |
| Session Start | `get_session_start()`, `set_session_start()` | Read mirrored frame counts and timecode; set by timecode or frame count on verified non-drop profiles at nominal 24/25/30 fps. Does not move clips or shift audio and marker API coordinates. |
| Video timeline | `get_video_clips()` | Main placements in frames, source ranges and timecodes including Session Start. Use the video clip index, not file order. Filename matching is by unique stem, not a verified media link. Read-only. |
| Rename and show template tracks | `rename_track()`, `set_visible_tracks()` | Rename existing verified slots and show the requested selection/display order, hiding the others. No creation or structural reordering of tracks. |
| Delete template tracks | `delete_tracks()` | Delete a subset of an empty Audio pool, leaving at least one track. The compact variant requires corroborated mono identities and interchangeable states; tested on binary copies only. Not populated-track deletion. |
| Fill missing playlist names | `fill_anonymous_playlist_names()` | Corroborated mono/stereo Audio identities; preserve existing names and all events. Mono AAF-derived output validated in Pro Tools; anonymous stereo composition tested automatically, not manually. |
| Build an audio session | `build_audio_session()`, `validate_audio_import_template()` | Populate existing empty template tracks, create catalogs/placements and copy source WAVs unchanged. Two strict mono float32 / 48 kHz / 23.976 profiles; valid BWF required. Stable chronological playlist order, caller catalog/ID order preserved; conflicting overlap priorities rejected. |
| Import native audio | `import_audio()` | Append a full native mono PCM24 / 48 kHz WAV using an explicit compatible parent prototype. Session must be 48 kHz / 23.976; WAV already in its `Audio Files` directory, with required native metadata. No copy or conversion. |
| Preflight and relink media | `get_relink_write_status()`, `relink_clip()` | Check a specific placement, then clone compatible native WAV/media/clip identities and retarget only that placement. Unique new clip name; optional compatible rendered PCM replacement. Existing WAVs are never overwritten; POSIX output volumes must support hard links. Unsupported inherited-media layouts are rejected. |
| Rename, mute, move and duplicate audio | `rename_clip()`, `mute_clip()`, `move_clip()`, `duplicate_clip()` | Exact, unambiguous audio targets. Mute affects all visible placements of that definition; move/duplicate require one placement and reject attached fades. Not Clip Group macro editing. |
| Target repeated audio clips | `move_clip_samples()`, `make_clip_names_unique()` | Move one occurrence by exact source and destination timeline samples; optional `track=` and `clip_id=` narrow the match. Or number duplicate Audio definitions in catalog order, preserving channel suffixes. Neither operation renames media. |
| Split and define subclips | `split_clip()`, `create_subclip()` | Split a supported root placement, or add a definition without placing it. Preserve media and source-relative gain. Relative cut limited to UInt24; not all long offset/length combinations are writable. |
| Trim by amount | `trim_clip_start()`, `trim_clip_end()` | Non-destructive sample trims via virtual subclips, retaining the original gain curve. One placement, no attached fades. |
| Trim in place | `trim_clip_head()`, `trim_clip_tail()` | Absolute session sample cuts; preserve name/definition ID on the verified compact virtual/no-gain profile. No field-width growth or unsupported fade layouts. |
| Retain selected ranges | `keep_clip_regions()` | Keep non-overlapping absolute sample ranges, preserving the first fragment's identity and creating named additional fragments. Supported historical virtual/no-gain/no-fade profiles only. |
| Delete an audio placement | `delete_clip()` | Timeline-only: one unique plain placement, or placement with the verified single long fade-out. Keep Clip List/media; other fades, crossfades and ambiguous placements rejected. |
| Read timeline Clip Groups | `get_timeline_clip_groups()` | Every main-timeline group occurrence, including repeated placements: ID, name, track, sample range and timecodes. Separate from audio timeline events. |
| Create and name Clip Groups | `create_empty_clip_group()`, `create_clip_group()` | Place named empty groups at requested start/duration in the verified 48 kHz / 23.976 profile; or group one exact audio placement using an existing compatible group prototype. Existing tracks required. |
| Dissolve a Clip Group | `delete_clip_group()` | Ungroup the supported simple single-track profile and restore its components. Not arbitrary nested/multi-group editing; no separate existing-group rename API. |
| Read markers | `get_markers()` | Index, name and timecode, optionally filtered by marker ruler. `include_comments=True` validates both UTF-8 copies and property counts on recognized point profiles. |
| Add and delete markers | `add_marker()`, `delete_marker()` | Add points with optional comments. Empty rulers default to one property; `profile="modern"` selects two. Delete verified points on ruler zero by index and/or name, including comments. No range creation or general Memory Location editing. |
| Marker colors | `get_marker_color()`, `set_marker_color()` | Primary color by unique marker index. RGB bytes or a native seven-byte input. Secondary color and assignment are preserved. |
| Fades and crossfades | `add_fade()`, `add_crossfade()` | Linear/Equal Power fades on a unique clip edge, centered Equal Power crossfades with enough material on both sides. UInt16 duration when writing. |
| Static Clip Gain | `set_clip_gain()` | Set one definition's static gain, allocating or isolating a shared point if needed. Optional `clip_id=` must agree with the name. Never flattens an existing envelope. |
| Clip Gain envelopes | `get_clip_gain_automation()`, `set_clip_gain_automation()` | Source-sample positions and raw Float32 dB, per definition, not per placement. Start at 0; increasing UInt32 positions. Shared records are isolated on edit. Optional `clip_id=` for duplicate names. Standard and identity-checked compact layouts. Older 37-byte tails: implicit zero only, read-only. |
| Tempo and meter | `get_tempo_map()`, `set_tempo_map()`, `get_meter_map()`, `set_meter_map()` | Read stored tempo steps and supported meter changes. Write matching native map pairs at 44.1 or 48 kHz: quarter-note tempos and whole-bar x/4 meters. On supported non-quarter tempo maps, only BPMs can change. No transport-mode change, ramp synthesis or automatic retiming of audio. |
| Musical positions | `beats_to_samples()`, `samples_to_beats()`, `bar_beat_to_samples()`, `samples_to_bar_beat()` | Samples relative to musical origin. Quarter-note beats start at 0; bar and beat numbers start at 1. No implicit timecode offset. |
| Track Volume | `get_volume_automation()`, `set_volume_automation()`, `add_volume_node()` | Read, replace or merge verified named mono/stereo envelopes, one lane per track. The timecode node writer checks mixer identity and separates main faders from sends. UInt32 samples / Int16 deci-dB; no empty replacement envelope. |
| Static Pan | `get_track_pan()`, `get_track_pan_lr()`, `set_track_pan()` | Mono reader or mono/stereo left-right reader/writer; integer −100…100, existing verified static target lanes. Supported neighboring curves retained; target curves never flattened. |
| Pan automation | `get_pan_automation()`, `set_pan_automation()` | Read/replace an existing mono or selected stereo-channel envelope. UInt32 samples, unique ordered positions starting at zero; no general multichannel or new-lane authoring. |
| Principal output routing | `get_track_outputs()`, `set_track_output()` | Mono Audio tracks to verified autonomous mono/stereo buses. Strict identity/code/pan checks; unused targets require consistent two-bus calibration. No bus creation or hardware-output editing. |
| MIDI | `get_midi_tracks()`, `get_timeline_midi_clips()`, `set_midi_note_pitch()` | Read main placements and active source notes in native ticks or samples. Change one pitch in a verified unshared sequence. No new notes, retiming or velocity edits. |
| Inserts and plug-in automation | `get_track_inserts()`, `get_plugin_automation()`, `set_plugin_automation_value()` | Occupied slots (0–10) and stored curves. Change a breakpoint on an enabled, non-bypass drawn curve with one state and no multi-mono wrapper. Native samples/ticks, normalized or discrete values, not plug-in display units. |
| Plug-in controls | `get_plugin_state()`, `copy_plugin_state()` | Read a named controls table. Copy between matching single-state inserts in the same session, preserving automation. No arbitrary preset import. |
| Sends | `get_track_sends()`, `set_track_send()` | Read occupied slots (0–9), destination, snapshot and level/mute nodes. Change pre/post-fader or a static level with matching copies. No creation, routing or mute changes. |
| Multichannel routing | `get_mixer_routes()`, `get_mixer_panners()` | Read main or send paths, bus channels, recognized Atmos bed/object assignments, snapshots and automation. Assignment does not imply audibility. |
| Spatial panning | `set_spatial_pan()` | On verified static main paths: mono X/Y/elevation; linked stereo Y/elevation or mirrored X/Y depending on format. No automated, unlinked or send panner edits. |
| Timecode conversion | `TimecodeEngine`: `get_frame_rate()`, `samples_to_timecode()`, `timecode_to_samples()`, `duration_to_samples()` | 19 exact enums covering 23.976, 24, 25, 29.97, 30, 47.952, 48, 50, 59.94, 60, 100, 119.88 and 120, with the documented ND/DF variants. Colon-separated output retained; DF skips 2/4/8 labels at nominals 30/60/120. Authoring profiles remain narrower. |
| Low-level binary tools | `PTBlock` (`to_bytes()`, `get_all_blocks()`), `unxor_session()`, `xor_session()` | Query/serialize block trees and decrypt/encrypt PTX bytes. Advanced operations remain subject to bounds, tree validation and reference integrity. |

Editing methods normally change the loaded session in memory: call `save()` explicitly. The builder publishes its own output directory; relinking also creates a new WAV. Keep session/media together and preserve the originals.

There is **no single global audio-duration limit**. The historical float32 builder profile and PCM24 append-import use UInt24 lengths (about 5:49.525 at 48 kHz); the newer builder profile uses UInt32. Split/trim limits depend on the verified offset/length combination. Consult the method's documented profile rather than extrapolating from another operation.

ZIP/CSV processing, AAF import/export, MXF editing, arbitrary track creation/deletion, video editing, plug-in installation, arbitrary preset editing, and the creation or reassignment of multichannel and Atmos paths are outside this API. Unknown PTX revisions or layouts are not guaranteed compatible.

Technical contracts and limitations: [pt_format_specs.md](pt_format_specs.md). Architecture overview: [architecture.md](architecture.md). Development continuity and validation history: [handoff.md](handoff.md). The detailed documentation is primarily in French.

Run the tests with `python -W error -m unittest discover -s tests`. Native manual checks use Pro Tools Ultimate 2024.3.1; a passing automated suite does not certify every PTX variant or replace validation of a new writing profile.

To audit your own sessions from the repository root, run `python -m scripts.audit_ptx_corpus "path/to/sessions"`. The script deduplicates PTX files, checks Session Start, volumes, stored media paths, audio, video and MIDI placements, checks plug-in controls, bus assignments and panner links, reapplies selected existing tempo, meter, Clip Gain, plug-in, send and static spatial settings, and checks temporary saves against the originals byte for byte. It does not edit the originals or test playback. Refused profiles are reported separately; use `--strict` to treat refusals as failures too.

## Reverse engineering, license and disclaimer

pt_api is an **unofficial reverse-engineering and interoperability project**, developed through analysis of session files and comparisons with native Pro Tools behavior, with ptformat acknowledged as an initial reference. **No official Avid PTX-format documentation was used.** It is not affiliated with, endorsed by or supported by Avid; Pro Tools is an Avid product.

The current source distribution is licensed under **GNU LGPL-2.1-or-later**. See [LICENSE](LICENSE), [COPYING](COPYING) and [NOTICE.md](NOTICE.md) for license texts, upstream attribution and modification notices. Acknowledgment does not imply upstream endorsement, and the ongoing provenance review is not represented as legally resolved.

Provided **without warranty**. Work on copies, keep backups and validate generated or edited sessions in Pro Tools before production use.
