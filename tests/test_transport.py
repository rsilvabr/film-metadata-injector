#!/usr/bin/env python3
"""
Tests of how the script talks to ExifTool (v1.1.0-dev2): the arguments go in
on standard input, and what ExifTool says on stderr after a write decides
whether the new version may replace the image.

Run:  python -m unittest discover -s tests -v
"""

import os
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_restore_backup import RestoreTestCase  # noqa: E402

import film_metadata_injector as fmi  # noqa: E402

COMMANDS = [("-EXIF:Make", "", "Olympus", "camera_make")]


class TestTransport(RestoreTestCase):
    def test_temp_folder_with_japanese_in_its_name(self) -> None:
        """Cross audit A4: the arguments went through a file in TEMP, and
        ExifTool could not open it when TEMP's own name was not ANSI."""
        folder = self.tmp / "roll"
        img = self.make_image(folder / "r.jpg")
        # A value with a line break goes through a value file in TEMP on restore.
        value_file = self.tmp / "uc.txt"
        value_file.write_bytes(b"line1\r\nline2")
        fmi.run_exiftool_with_args_file(
            ["-overwrite_original", f"-ExifIFD:UserComment#<={value_file}", "-EXIF:Make=NORITSU", str(img)])
        (folder / "film-metadata.ini").write_text(
            "camera_make=Olympus\nfilm=Kodak Gold 200\nnotes=\u4f0a\u8c46\u6cbc\n", encoding="utf-8")
        before = self.dump(img)
        temp = self.tmp / "\u4e00\u6642 \U0001f39e"
        temp.mkdir()
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "TEMP": str(temp), "TMP": str(temp)}
        for action, make in (("--apply", "Olympus"), ("--restore", "NORITSU")):
            result = subprocess.run(
                [sys.executable, str(fmi.__file__), str(folder), action, "--backup-root", str(self.backups)],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=env, timeout=300,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.read_tags(img).get("EXIF:Make"), make)
        self.assert_same_file(before, img, "restored with TEMP in a Japanese folder")
        self.assertEqual(list(temp.iterdir()), [], "nothing left in TEMP")

    def test_arguments_need_no_temp_file(self) -> None:
        img = self.make_image(self.tmp / "roll" / "r.jpg")
        real = fmi.tempfile.mkstemp, fmi.tempfile.NamedTemporaryFile
        fmi.tempfile.mkstemp = fmi.tempfile.NamedTemporaryFile = None  # any use of them fails
        try:
            self.assertEqual(fmi.read_tag_snapshot(img), {})
        finally:
            fmi.tempfile.mkstemp, fmi.tempfile.NamedTemporaryFile = real

    def test_sorting_the_warnings(self) -> None:
        minor = "Warning: [minor] Entries in IFD0 were out of sequence. Fixed. - a.jpg"
        cut = "Warning: [Minor] IPTC:Keywords exceeds length limit (truncated)"
        latin = "Warning: Some character(s) could not be encoded in Latin"
        self.assertEqual(fmi.exiftool_warnings(""), ([], []))
        self.assertEqual(fmi.exiftool_warnings(f"{minor}\r\n{cut}\n\n{latin}\n"), ([minor], [cut, latin]))
        self.assertEqual(fmi.exiftool_warnings("anything else"), ([], ["anything else"]))

    def test_film_name_the_iptc_block_cannot_hold_leaves_the_image_alone(self) -> None:
        """B4 / m2: ExifTool wrote "?" for it, warned, and the run said "Applied".
        The script now asks for UTF-8 or refuses the file before the write; here
        that rule is switched off, to see that the warning still stops it."""
        img = self.make_image(self.tmp / "roll" / "r.jpg")
        commands = [("-IPTC:Keywords+=", "", "\u696d\u52d9\u7528400", "film (Keywords)")]
        before = img.read_bytes()
        for rule, said in ((fmi.iptc_text_problem, "not marked as UTF-8"),
                           (lambda state, commands: None, "could not be encoded in Latin")):
            with mock.patch.object(fmi, "iptc_text_problem", rule):
                with self.assertLogs("film_metadata_injector", "ERROR") as logs:
                    self.assertEqual(fmi.backup_and_apply(img, commands, self.backups), fmi.FAILED)
            self.assertIn(said, "\n".join(logs.output))
            self.assertIn("was not changed", logs.output[0])
            self.assertEqual(img.read_bytes(), before)
            self.assertFalse(fmi.backup_path_for(img, self.backups).exists(), "nothing changed, nothing recorded")
            self.assertEqual([p.name for p in img.parent.iterdir()], ["r.jpg"])

    def write_with_stderr(self, img: Path, line: str) -> str:
        real = fmi.run_exiftool_with_args_file

        def run(args: Any, timeout: int = 60) -> Any:
            result = real(args, timeout=timeout)
            if "-o" in args:
                result.stderr = line + "\n"
            return result

        fmi.run_exiftool_with_args_file = run
        try:
            return fmi.backup_and_apply(img, COMMANDS, self.backups)
        finally:
            fmi.run_exiftool_with_args_file = real

    def test_only_minor_warnings_let_the_new_version_in(self) -> None:
        img = self.make_image(self.tmp / "roll" / "r.jpg")
        before = img.read_bytes()
        for line in ("Warning: [Minor] X exceeds length limit (truncated) - r.jpg", "Warning: something - r.jpg",
                     "something else"):
            with self.subTest(line):
                with self.assertLogs("film_metadata_injector", "ERROR") as logs:
                    self.assertEqual(self.write_with_stderr(img, line), fmi.FAILED)
                self.assertIn(line, "\n".join(logs.output))
                self.assertEqual(img.read_bytes(), before)
                self.assertFalse(fmi.backup_path_for(img, self.backups).exists())
                self.assertEqual([p.name for p in img.parent.iterdir()], ["r.jpg"], "no side file left")
        self.assertEqual(self.write_with_stderr(img, "Warning: [minor] Fixed something - r.jpg"), fmi.APPLIED)
        self.assertEqual(self.read_tags(img).get("EXIF:Make"), "Olympus")


if __name__ == "__main__":
    unittest.main(verbosity=2)
