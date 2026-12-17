"""Check package naming and prevent accidental publication of private fixtures."""
from contextlib import redirect_stdout
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
import zipfile

from pt_api import __version__
from scripts.check_distribution import check, _normalized_project_name


def archives(folder, name, *, extra_wheel=None, extra_source=None):
    root = Path(__file__).resolve().parents[1]
    files = {name: (root / name).read_bytes()
             for name in ("pt_api.py", "LICENSE", "COPYING", "NOTICE.md")}
    metadata = ("Metadata-Version: 2.1\nName: " + name + "\nVersion: " + __version__
                + "\nLicense: LGPL-2.1-or-later\nRequires-Python: >=3.8\n\n").encode("ascii")
    with zipfile.ZipFile(Path(folder) / "pt_api.whl", "w") as stream:
        for key, value in files.items():
            stream.writestr(key, value)
        if extra_wheel:
            stream.writestr(extra_wheel, b"private")
        stream.writestr("pt_api.dist-info/METADATA", metadata)
    if extra_source:
        files[extra_source] = b"private"
    with tarfile.open(Path(folder) / "pt_api.tar.gz", "w:gz") as stream:
        for key, value in list(files.items()) + [("PKG-INFO", metadata)]:
            entry = tarfile.TarInfo("pt_api/" + key)
            entry.size = len(value)
            stream.addfile(entry, io.BytesIO(value))


class DistributionNameChecks(unittest.TestCase):
    def test_normalization_accepts_only_same_valid_project_name(self):
        for name in ("pt_api", "pt-api", "PT.API", "pt-._api"):
            self.assertEqual(_normalized_project_name(name), "pt-api")
        for name in (None, "", "pt_api\n", "pt/api", "-pt-api", "pt-api-", "pt_ápi"):
            self.assertIsNone(_normalized_project_name(name))
        self.assertNotEqual(_normalized_project_name("pt-api-other"), "pt-api")

    def test_checker_accepts_equivalent_backend_metadata_names(self):
        for name in ("pt_api", "pt-api", "PT.API"):
            with tempfile.TemporaryDirectory() as folder:
                archives(folder, name)
                with redirect_stdout(io.StringIO()):
                    check(folder)

    def test_checker_still_rejects_another_project(self):
        with tempfile.TemporaryDirectory() as folder:
            archives(folder, "pt-api-other")
            with self.assertRaisesRegex(ValueError, "metadata disagrees"):
                check(folder)

    def test_private_data_rejected_in_either_archive(self):
        for name in ("session.PtX", "legacy.PTF", "oracles/chords.MID",
                     "input.midi", "audio/sample.WAV", "media.aaf",
                     r"tests\fixtures\notes.md", "Tests/Fixtures/data.json"):
            for location in ("extra_wheel", "extra_source"):
                with self.subTest(name=name, location=location), tempfile.TemporaryDirectory() as folder:
                    archives(folder, "pt-api", **{location: name})
                    with redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, "Private media"):
                        check(folder)


if __name__ == "__main__":
    unittest.main()
