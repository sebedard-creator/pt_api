"""Portable validation of the local corpus runner without private data."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.audit_ptx_corpus import main
from tests.test_clip_gain import make_session as gain_session
from tests.test_loading import minimal_ptx
from tests.test_tempo_gain_170 import make_musical_session
from tests.test_timeline_read import definition, event, geometry, make_session, playlist


class CorpusChecks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.path = self.folder / "input.PTX"

    def check(self, *options, expected=0):
        with redirect_stdout(StringIO()) as output:
            status = main([str(self.folder), *options])
        self.assertEqual(status, expected, output.getvalue())
        return output.getvalue()

    def test_maps_and_active_gain_are_reapplied_without_touching_private_inputs(self):
        music = make_musical_session()
        gain, _, _, _ = gain_session()
        gain.set_clip_gain_automation("A", [(0, 0), (90, -6)])
        middle = b"".join(block.to_bytes()[0] for block in music.root_items + gain.root_items)
        self.path.write_bytes(minimal_ptx(middle=middle))
        nested = self.folder / "nested"
        nested.mkdir()
        (nested / "duplicate.ptx").write_bytes(self.path.read_bytes())
        (nested / "._resource.ptx").write_bytes(b"sidecar")
        (self.folder / "a.wav").write_bytes(b"not a PTX")
        before = {p: p.read_bytes() for p in self.folder.rglob("*") if p.is_file()}
        self.assertIn("identical=1 duplicates=1 definitions=2 gain=1 tempo=1 meter=1 "
                      "timelines=0 audio=0 fades=0 groups=0 "
                      "restricted=0 refused=0 errors=0",
                      self.check("--strict"))
        self.assertEqual(before, {p: p.read_bytes() for p in self.folder.rglob("*") if p.is_file()})

    def test_corpus_cross_checks_audio_with_and_without_fades(self):
        audio = event(0, 0)
        out = event(0, 48_000, secondary_prefix=1)
        out.items[0].block_type = 10
        curve = bytes.fromhex("000000000022000080258025020100000000000000000000000000")
        s = make_session([definition("TAKE", 48_000)],
                         [playlist("A", [audio, out])], [geometry(curve)])
        middle = b"".join(block.to_bytes()[0] for block in s.root_items)
        self.path.write_bytes(minimal_ptx(middle=middle))
        self.assertIn("timelines=1 audio=1 fades=1 groups=0", self.check("--strict"))
        with patch("pt_api.ProToolsSession.get_timeline_clips",
                   side_effect=[[{"is_fade": False}], []]):
            self.assertIn("changed the audio placements", self.check(expected=1))
        out.items[0].items[0][2] = 1
        middle = b"".join(block.to_bytes()[0] for block in s.root_items)
        self.path.write_bytes(minimal_ptx(middle=middle))
        self.assertIn("unknown geometry ID", self.check("--strict", expected=1))

    def test_start_disks_and_video_are_checked_without_loading_the_files(self):
        from tests.test_session_metadata import metadata
        from tests.test_video_media_paths import block, catalog, video_track, video_event, video_region, u32

        info = block(1, 0x1028, bytes(2) + u32(48000)) + block(5, 0x204d, metadata())
        disk = catalog(0x1006, [(0, 0xffffffff, "Disk"), (2, 0, "Film.mov")], [1])
        regions = block(1, 0x262e, u32(1) + video_region("Film"))
        raw = minimal_ptx(middle=info + disk + regions + video_track([video_event(0, 20)]),
                          include_metadata=False)
        self.path.write_bytes(raw)
        self.assertIn("origins=1 volumes=1 video=1 paths=0", self.check("--strict"))
        self.assertEqual(self.path.read_bytes(), raw)
        with patch("pt_api.ProToolsSession.set_session_start", return_value=2):
            self.assertIn("changed the origin", self.check(expected=1))
        self.path.write_bytes(raw.replace(metadata(), metadata(7)[:44] + metadata()[44:]))
        self.assertIn("session start", self.check("--strict", expected=1))

    def test_midi_tallies_are_per_placement_including_repeated_sources(self):
        from tests.test_midi_timeline import mixed_ptx

        self.path.write_bytes(mixed_ptx())
        self.assertIn("midi_tracks=3 midi_clips=4 midi_notes=7", self.check("--strict"))
        self.path.write_bytes(mixed_ptx().replace(b"MdChun", b"MdChux"))
        self.assertIn("REFUSED", self.check("--strict", expected=1))

    def test_mixer_links_and_reapplied_breakpoints_are_cross_checked(self):
        from tests.test_mixer import mixer_ptx

        self.path.write_bytes(mixer_ptx())
        self.assertIn("inserts=1 parameters=2 plugin_nodes=5 sends=2", self.check("--strict"))
        with patch("pt_api.ProToolsSession.get_track_inserts", return_value=[]):
            self.assertIn("not linked to its insert", self.check(expected=1))
        with patch("pt_api.ProToolsSession.set_plugin_automation_value", return_value=-1):
            self.assertIn("changed on re-encoding", self.check(expected=1))
        self.path.write_bytes(mixer_ptx(legacy=True))
        self.assertIn("sends=0", self.check("--strict"))

    def test_spatial_routes_banks_and_static_values_are_cross_checked(self):
        from tests.test_spatial_mixer import spatial_ptx

        for options, totals in ((dict(kind="dual"), "2 objects=1 beds=0 channels=12 banks=2 spatial_checks=1"),
                                (dict(kind="bed"), "1 objects=0 beds=1 channels=10 banks=2 spatial_checks=0"),
                                (dict(old_send=9), "2 objects=1 beds=0 channels=2 banks=1 spatial_checks=1")):
            self.path.write_bytes(spatial_ptx(**options))
            self.assertIn("routes=" + totals, self.check("--strict"))
        with patch("pt_api.ProToolsSession.get_mixer_routes", return_value=[]):
            self.assertIn("not linked to its mixer path", self.check(expected=1))
        with patch("pt_api.ProToolsSession.set_spatial_pan", return_value=1):
            self.assertIn("caused a write", self.check(expected=1))
        self.path.write_bytes(spatial_ptx(bad_route=True))
        self.assertIn("REFUSED", self.check("--strict", expected=1))

    def test_control_tables_are_counted_separately_from_opaque_states(self):
        from tests.test_mixer import mixer_ptx, controls

        self.path.write_bytes(mixer_ptx())
        self.assertIn("state_tables=0 controls=0 opaque_states=1", self.check("--strict"))
        self.path.write_bytes(mixer_ptx(state_pair=(controls(.5, 1), controls(.8, 0))))
        self.assertIn("state_tables=2 controls=4 opaque_states=0", self.check("--strict"))
        with patch("pt_api.ProToolsSession.copy_plugin_state", return_value=0):
            self.assertIn("changed the table", self.check(expected=1))

    def test_refused_edit_reported_separately_from_binary_regression(self):
        nested_tempo = make_musical_session().root_items[0].to_bytes()[0]
        self.path.write_bytes(minimal_ptx(middle=nested_tempo))
        report = self.check()
        self.assertIn("REFUSED", report)
        self.assertIn("identical=1", report)
        self.assertIn("restricted=1 refused=1 errors=0", report)
        self.check("--strict", expected=1)

        def bad_save(session, output):
            output.write_bytes(b"different")

        with patch("pt_api.ProToolsSession.save", bad_save):
            self.assertIn("Output differs", self.check(expected=1))

    def test_invalid_input_does_not_prevent_checking_next_session(self):
        (self.folder / "bad.ptx").write_bytes(b"not a session")
        self.path.write_bytes(minimal_ptx())
        report = self.check(expected=1)
        self.assertIn("identical=1", report)
        self.assertIn("errors=1", report)

    def test_missing_or_empty_input_is_not_a_success(self):
        for arg in (self.folder, self.path):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as exc:
                main([str(arg)])
            self.assertEqual(exc.exception.code, 2)
