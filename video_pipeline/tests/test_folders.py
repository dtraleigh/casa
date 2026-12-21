"""The folder pickers' rules: staying inside the root, folders only, and Windows names."""
import os
import shutil
import tempfile
from pathlib import Path

from django.test import SimpleTestCase, TestCase, override_settings

from video_pipeline import folders
from video_pipeline.tests.base import StagingMixin


class NameTests(SimpleTestCase):
    def test_good_names(self):
        for name in ("Christmas", "2026", "Beach trip (day 2)", "Ünïcødé ✓", "a" * 255, "con-test", "CONSOLE",
                     "COM10", "v1.2"):
            self.assertIsNone(folders.name_problem(name), name)

    def test_bad_names(self):
        cases = {
            "": "Type a name.",
            "a" * 256: "at most 255 characters",
            "Beach: day 1": "can't contain :",
            'a<b>c"d': 'can\'t contain " < >',
            "a/b": "can't contain /",
            "a\\b": "can't contain \\",
            "why?": "can't contain ?",
            "star*": "can't contain *",
            "pipe|": "can't contain |",
            "tab\there": "control characters",
            "trailing.": "can't end with a dot or a space",
            "trailing ": "can't end with a dot or a space",
            "..": "can't end with a dot",
            "CON": "reserved",
            "con": "reserved",
            "Nul.txt": "reserved",
            "COM1": "reserved",
            "LPT9": "reserved",
            "COM¹": "reserved",
        }
        for name, expected in cases.items():
            problem = folders.name_problem(name)
            self.assertIsNotNone(problem, name)
            self.assertIn(expected, problem, name)

    def test_safe_filename(self):
        cases = {
            "Beach Day.MOV": "Beach Day.MOV",
            "Beach: Day?.mov": "Beach_ Day_.mov",
            "CON.mp4": "CON_.mp4",
            "trailing. .mov": "trailing.mov",
            "a\x01b.mov": "a_b.mov",
            "noext": "noext",
            ".mov": ".mov",
            "x" * 300 + ".mp4": "x" * 251 + ".mp4",
        }
        for name, expected in cases.items():
            self.assertEqual(folders.safe_filename(name), expected, name)

    def test_safe_base(self):
        cases = {
            "PXL_20261219_153012345": "PXL_20261219_153012345",
            "Beach: Day?": "Beach_ Day_",
            "  spaced  ": "spaced",
            "dots...": "dots",
            "aux": "aux_",
            "": "video",
            "???": "___",
            "y" * 250: "y" * 200,
        }
        for name, expected in cases.items():
            self.assertEqual(folders.safe_base(name), expected, name)
            self.assertIsNone(folders.name_problem(folders.safe_base(name) + "_n.mp4"), name)


class FolderTests(StagingMixin, TestCase):
    def setUp(self):
        super().setUp()
        for rel in ("2026/Christmas", "2026/Beach", "apple", "Banana", "cherry",
                    ".sync", "$RECYCLE.BIN", "System Volume Information"):
            (self.root / rel).mkdir(parents=True)
        (self.root / "recovery-codes.txt").write_text("secret")
        (self.root / "2026" / "notes.txt").write_text("not a folder")

    def test_display(self):
        self.assertEqual(folders.display(""), r"\\server\share\Archive")
        self.assertEqual(folders.display("2026/Christmas"), r"\\server\share\Archive\2026\Christmas")

    def test_resolve(self):
        self.assertEqual(folders.resolve("")[1], "")
        path, rel = folders.resolve("/2026/Christmas/")
        self.assertEqual((path, rel), ((self.root / "2026" / "Christmas").resolve(), "2026/Christmas"))

    def test_resolve_refuses(self):
        cases = {
            "..": "isn't a folder under the archive root",
            "../staging": "isn't a folder under the archive root",
            "2026/../..": "isn't a folder under the archive root",
            "2026//Christmas": "isn't a folder under the archive root",
            "2026/../2026": "isn't a folder under the archive root",  # stays inside, but ".." is refused anyway
            ".sync": "isn't a folder under the archive root",
            "$recycle.bin": "isn't a folder under the archive root",
            "2026\\Christmas": "isn't a folder under the archive root",
            "missing": "doesn't exist any more",
            "recovery-codes.txt": "isn't a folder",
        }
        for rel, expected in cases.items():
            with self.assertRaises(folders.FolderError, msg=rel) as caught:
                folders.resolve(rel)
            self.assertIn(expected, str(caught.exception), rel)

    def test_listing_is_folders_only(self):
        listing = folders.listing("")
        self.assertEqual([f["name"] for f in listing["folders"]], ["2026", "apple", "Banana", "cherry"])
        self.assertNotIn("recovery-codes", str(listing))
        self.assertEqual(listing["crumbs"], [{"name": "Archive", "path": ""}])

    def test_listing_a_subfolder(self):
        listing = folders.listing("2026")
        self.assertEqual(listing["folders"], [{"name": "Beach", "path": "2026/Beach"},
                                              {"name": "Christmas", "path": "2026/Christmas"}])
        self.assertEqual(listing["crumbs"], [{"name": "Archive", "path": ""}, {"name": "2026", "path": "2026"}])
        self.assertEqual(listing["display"], r"\\server\share\Archive\2026")
        self.assertNotIn("notes.txt", str(listing))

    def test_symlinks_out_of_the_root(self):
        outside = Path(tempfile.mkdtemp(prefix="vp-outside-"))
        self.addCleanup(shutil.rmtree, outside, True)
        try:
            os.symlink(outside, self.root / "escape", target_is_directory=True)
        except (OSError, NotImplementedError):
            # Windows without the symlink privilege: a junction does the same.
            try:
                import _winapi
                _winapi.CreateJunction(str(outside), str(self.root / "escape"))
            except (ImportError, AttributeError, OSError):
                self.skipTest("this account can't make symlinks or junctions")
        with self.assertRaises(folders.FolderError):
            folders.resolve("escape")
        self.assertNotIn("escape", [f["name"] for f in folders.listing("")["folders"]])

    def test_create(self):
        self.assertEqual(folders.create("2026", "  New Year  "), "2026/New Year")
        self.assertTrue((self.root / "2026" / "New Year").is_dir())
        self.assertEqual(folders.create("", "2027"), "2027")

    def test_create_refuses(self):
        cases = [
            ("2026", "christmas", '"Christmas" already exists here'),
            ("2026", "NOTES.TXT", '"notes.txt" already exists here'),
            ("2026", "Beach: day 2", "can't contain :"),
            ("2026", ".hidden", "can't start with a dot"),
            ("2026", "", "Type a name."),
            ("missing", "x", "doesn't exist any more"),
            ("..", "x", "isn't a folder under the archive root"),
        ]
        for parent, name, expected in cases:
            with self.assertRaises(folders.FolderError, msg=name) as caught:
                folders.create(parent, name)
            self.assertIn(expected, str(caught.exception), name)
        self.assertEqual(sorted(p.name for p in (self.root / "2026").iterdir()), ["Beach", "Christmas", "notes.txt"])

    def test_an_unmounted_disk(self):
        with override_settings(VIDEO_PIPELINE_REQUIRE_MOUNT=str(self.root)):
            with self.assertRaisesMessage(folders.FolderError, "isn't mounted"):
                folders.listing("")

    def test_a_missing_root(self):
        with override_settings(VIDEO_PIPELINE_ROOT=str(self.root / "gone")):
            with self.assertRaisesMessage(folders.FolderError, "can't be reached"):
                folders.resolve("")
