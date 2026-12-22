#!/usr/bin/env python3
"""
Tests of the fields of v1.1.0-dev5: roll, lab number, headline, author and
copyright, and the tags that ExifTool invents. The states of the file are
rows of the shape table (tests/shapes.py: A1_*, C2_*, and every other row
once more with all the new fields); here are the rules seen from several
runs and the command line. The names are invented.

Run:  python -m unittest discover -s tests -v
"""

import json
import shutil
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shapes  # noqa: E402
from shapes import ARTIST, BYLINE, COPYRIGHT, CREATOR, FIELDS, IPTC_BLOCKS, NOTICE, RIGHTS, exif_dates  # noqa: E402
from test_keywords_iptc import GOLD, TextCase  # noqa: E402

import film_metadata_injector as fmi  # noqa: E402

ANA, TEXT = "Ana Exemplo", "\u00a9 2026 Ana Exemplo"


class FieldCase(TextCase):
    def field(self, img: Path, key: str) -> List[Optional[str]]:
        return self.tags(img, *FIELDS[key])


class TestRoll(FieldCase):
    def test_the_number_is_padded_so_that_rolls_sort(self) -> None:
        for roll, text in (("23", "Roll 0023"), (23, "Roll 0023"), ("0023", "Roll 0023"), ("12345", "Roll 12345"),
                           ("125-126", "Roll 0125-0126"), ("BW 7", "Roll BW 7"), ("12a", "Roll 12a"), ("", ""), (None, "")):
            self.assertEqual(fmi.roll_reference(roll), text)

    def test_roll_and_lab_number_in_the_comment(self) -> None:
        img = self.roll(exif=exif_dates())
        before = self.dump(img)
        ini = f"film={GOLD}\ncamera_make=Olympus\nroll=23\nlab_no=1005\ndev=C-41\nnotes=Lab: x | Roll: y\n"
        self.apply(img.parent, ini)
        self.assertEqual(self.tags(img, "ExifIFD:UserComment"),
                         [f"Roll: 23 | Film: {GOLD} | Scanner: EPSON | Dev: C-41 | Lab: 1005 | Notes: Lab: x | Roll: y"])
        for keep_backups in (True, False):
            shutil.rmtree(self.backups) if not keep_backups else None
            self.assertIn("No changes needed", self.apply(img.parent, ini))
        self.apply(img.parent, ini.replace("1005", "1006"))
        self.assertIn("| Lab: 1006 | Notes: Lab: x", self.tags(img, "ExifIFD:UserComment")[0])
        self.assertIsNotNone(before)

    def test_a_comment_of_an_earlier_version_is_still_the_tools(self) -> None:
        img = self.roll(exif=exif_dates())
        self.edit(img, f"-ExifIFD:UserComment=Film: {GOLD} | Scanner: EPSON | Notes: trip")
        out = self.apply(img.parent, f"film={GOLD}\nroll=23\nnotes=trip\n")
        self.assertNotIn("WARNING", out)
        self.assertEqual(self.tags(img, "ExifIFD:UserComment"), [f"Roll: 23 | Film: {GOLD} | Scanner: EPSON | Notes: trip"])

    def test_a_roll_number_alone_is_anybodys_note(self) -> None:
        for text in ("Roll: 12", "Roll: 12 | Lab: 5", "Lab: 5"):
            self.assertIsNone(fmi.parse_own_usercomment(text))
        self.assertEqual(fmi.parse_own_usercomment("Roll: 12 | Film: a | Lab: 5"), {"Roll": "12", "Film": "a", "Lab": "5"})
        img = self.roll(exif=exif_dates())
        self.apply(img.parent, "roll=12\n")
        self.apply(img.parent, "roll=13\n")  # the backup knows it
        self.assertEqual(self.tags(img, "ExifIFD:UserComment"), ["Roll: 13"])
        self.edit(img, "-ExifIFD:UserComment=Roll: 99")
        self.assertIn("was changed by another program", self.apply(img.parent, "roll=13\n"))

    def test_limits(self) -> None:
        for key, size in (("roll", 27), ("headline", 256), ("author", 32), ("copyright", 128)):
            self.assertIsNone(fmi.metadata_problem({key: "x" * size}))
            self.assertIn(f"{key} is {fmi.INI_KEYS[key].limit + 1} bytes long", fmi.metadata_problem({key: "x" * (size + 1)}))
        self.assertIn("33 bytes", fmi.metadata_problem({"author": "\u4f0a" * 11}))
        for key in ("roll", "lab_no"):
            self.assertIn("'|'", fmi.metadata_problem({key: "a|b"}))


class TestAuthorAndCopyright(FieldCase):
    def test_nothing_configured_writes_nothing(self) -> None:
        img = self.roll(exif=exif_dates())
        self.apply(img.parent, "film=x\nauthor=\ncopyright=none\n")
        self.assertEqual(self.field(img, "author") + self.field(img, "copyright"), [None] * 6)

    def test_command_line_and_metadata_files(self) -> None:
        root = self.tmp / "rolls"
        wanted: Dict[str, Any] = {}
        for name, ini, author, text in (
            ("a", "film=x\n", ANA, TEXT), ("b", "author=Jos\u00e9\n", "Jos\u00e9", TEXT),
            ("c", "author=None\ncopyright=NONE\nfilm=x\n", None, None), ("d", "copyright=\n", ANA, TEXT), ("e", "", ANA, TEXT),
        ):
            img = self.roll(folder=f"rolls/{name}", exif=exif_dates())
            (img.parent / "film-metadata.ini").write_text(ini, encoding="utf-8")
            wanted[name] = ([author] * 3, [text] * 3)
        no_roll = self.roll(folder="rolls/f", exif=exif_dates())
        raw = no_roll.read_bytes()
        for _ in range(2):
            result = self.inject(root, "--recursive", f"--author={ANA}", "--copyright", TEXT)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual({n: (self.field(root / n / "a.jpg", "author"), self.field(root / n / "a.jpg", "copyright"))
                              for n in wanted}, wanted)
        self.assertIn("Total images applied: 0", result.stderr)
        self.assertEqual(no_roll.read_bytes(), raw, "a folder without a metadata file is not a roll")

    def test_copyright_from_a_photo(self) -> None:
        img = self.roll(exif=exif_dates())
        (img.parent / "film-metadata.ini").write_text("film=x\n", encoding="utf-8")
        photo = self.roll("mine \u5199\u771f.jpg", "other", exif=exif_dates())
        raw = photo.read_bytes()
        for value, said in ((None, "has no EXIF Copyright"), ("x" * 129, "copyright is 129 bytes long")):
            self.edit(photo, f"-IFD0:Copyright={value or ''}")
            result = self.inject(img.parent, "--copyright-from", str(photo))
            self.assertEqual(result.returncode, 1)
            self.assertIn(said, result.stderr)
        self.assertEqual(self.inject(img.parent, "--copyright-from", str(photo), "--copyright", "x").returncode, 2)
        self.assertEqual(self.inject(img.parent, "--copyright-from", str(photo.parent / "none.jpg")).returncode, 1)
        self.assertEqual(self.field(img, "copyright"), [None] * 3)
        self.assertNotEqual(photo.read_bytes(), raw)  # by this test
        self.edit(photo, f"-IFD0:Copyright={TEXT}")
        raw = photo.read_bytes()
        result = self.inject(img.parent, "--copyright-from", str(photo))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.field(img, "copyright"), [TEXT] * 3)
        self.assertEqual(photo.read_bytes(), raw)
        self.assertNotIn(TEXT, result.stdout + result.stderr, "the text is not repeated in the log")

    def test_a_wrong_option_stops_the_run_before_any_folder(self) -> None:
        img = self.roll(exif=exif_dates())
        raw = img.read_bytes()
        (img.parent / "film-metadata.ini").write_text("film=x\n", encoding="utf-8")
        result = self.inject(img.parent, "--author", "x" * 33)
        self.assertEqual((result.returncode, img.read_bytes()), (1, raw))
        self.assertIn("author is 33 bytes long", result.stderr)

    def test_own_text_is_corrected_and_another_programs_stays(self) -> None:
        img = self.roll(exif=exif_dates())
        before = self.dump(img)
        self.apply(img.parent, f"author={ANA}\ncopyright={TEXT}\n")
        self.apply(img.parent, "author=Ana E.\ncopyright=(c) Ana\n")
        self.assertEqual(self.field(img, "author") + self.field(img, "copyright"), ["Ana E."] * 3 + ["(c) Ana"] * 3)
        self.assertEqual(self.restore(img.parent).returncode, 0)
        self.assert_same_file(before, img, "restore")

        self.apply(img.parent, f"author={ANA}\ncopyright={TEXT}\n")
        self.edit(img, "-XMP-dc:Creator=Somebody Else")
        for ini in (f"author={ANA}\n", "author=Ana E.\n"):
            self.assertIn("its author is not from this tool, or was changed since (XMP-dc:Creator 'Somebody Else')",
                          self.apply(img.parent, ini))
            self.assertEqual(self.field(img, "author"), [ANA, "Somebody Else", ANA])
        # A second author added to the list is an edit too.
        self.edit(img, f"-XMP-dc:Creator={ANA}", "-XMP-dc:Creator=B")
        self.assertIn("its author is not from this tool", self.apply(img.parent, "author=Ana E.\n"))

    def test_none_after_a_run_leaves_what_was_written(self) -> None:
        img = self.roll(exif=exif_dates())
        self.apply(img.parent, f"copyright={TEXT}\n")
        out = self.apply(img.parent, "copyright=none\n")
        self.assertIn("copyright=none, but an earlier run wrote one; it stays", out)
        self.assertEqual(self.field(img, "copyright"), [TEXT] * 3)

    def test_other_languages_of_the_rights_survive_the_restore(self) -> None:
        img = self.roll(exif=exif_dates())
        self.apply(img.parent, f"copyright={TEXT}\n")
        self.edit(img, "-XMP-dc:Rights-pt-BR=Direitos")
        self.assertNotIn("WARNING", self.apply(img.parent, f"copyright={TEXT}\n"), "there is nothing to write")
        self.assertIn("its copyright is not from this tool", self.apply(img.parent, "copyright=(c) Ana\n"))
        self.assertEqual(self.restore(img.parent).returncode, 0)
        self.assertEqual(self.tags(img, COPYRIGHT, RIGHTS, NOTICE, "XMP-dc:Rights-pt-BR"), [None, None, None, "Direitos"])

    def test_without_the_backup_an_earlier_text_is_left(self) -> None:  # S6
        img = self.roll(exif=exif_dates())
        self.apply(img.parent, f"author={ANA}\n")
        shutil.rmtree(self.backups)
        self.assertIn("No changes needed", self.apply(img.parent, f"author={ANA}\n"))
        self.assertIn("its author is not from this tool", self.apply(img.parent, "author=Ana E.\n"))
        self.assertEqual(self.tags(img, ARTIST, CREATOR, BYLINE), [ANA] * 3)


class TestCharacterSet(FieldCase):
    def test_a_sign_the_block_cannot_hold_refuses_the_file(self) -> None:
        for i, block in enumerate(("I3_latin", "I4_latin_mark", "I3_shift_jis")):
            img = self.roll(folder=f"r{i}", exif=exif_dates(), iptc=IPTC_BLOCKS[block][0])
            raw = img.read_bytes()
            for option in ((), ("--apply",)):
                (img.parent / "film-metadata.ini").write_text(f"copyright={TEXT}\n", encoding="utf-8")
                result = self.run_injector(str(img.parent), *option)
                self.assertEqual((result.returncode, img.read_bytes()), (1, raw))
                self.assertIn("is not marked as UTF-8 and holds other text", result.stderr)
            self.apply(img.parent, "copyright=(c) 2026 Ana Exemplo\n")
            self.assertEqual(self.field(img, "copyright"), ["(c) 2026 Ana Exemplo"] * 3)

    def test_the_mark_stays_for_another_programs_text(self) -> None:
        for i, (city, kept) in enumerate((("\u4ed9\u53f0", True), ("Sendai", False))):
            img = self.roll(folder=f"r{i}", exif=exif_dates(), iptc=IPTC_BLOCKS["I2_ascii"][0])
            self.apply(img.parent, f"copyright={TEXT}\nheadline=\u91d1\u6ca2\n")
            self.edit(img, f"-IPTC:City={city}")
            self.assertEqual(self.restore(img.parent).returncode, 0)
            self.assertEqual(self.tags(img, "IPTC:City", NOTICE), [city, None])
            self.assertEqual("IPTC:CodedCharacterSet" in self.dump(img), kept)


class TestTwice(FieldCase):
    def test_a_field_that_is_twice_in_the_iptc_refuses_the_file(self) -> None:
        for i, number in enumerate((103, 105, 116)):
            block = shapes.V4 + shapes.ds(2, number, b"a") + shapes.ds(2, number, b"b")
            img = self.roll(folder=f"r{i}", exif=exif_dates(), iptc=block)
            raw = img.read_bytes()
            self.assertIn("occurs more than once", self.apply(img.parent, "film=x\n", rc=1))
            self.assertEqual(img.read_bytes(), raw)


class TestBackups(FieldCase):
    def test_a_record_of_dev4_gets_the_new_fields(self) -> None:
        """An older entry never read these tags; the restore still takes them out."""
        img = self.roll(exif=exif_dates(), more_ifd0=[shapes.text_entry(0x013B, "Lab")])
        before = self.dump(img)
        self.apply(img.parent, f"film={GOLD}\n")
        path = fmi.backup_path_for(img, self.backups)
        record = json.loads(path.read_text(encoding="utf-8"))
        record["format_version"] = 4
        for entry in record["entries"]:
            entry["tool_version"] = "1.1.0-dev4"
            for tags in (entry["before"], entry["after"]):
                for tag in [t for t in tags if fmi._first_format(t) == 5]:
                    del tags[tag]
        path.write_text(json.dumps(record), encoding="utf-8")
        ini = f"film={GOLD}\nroll=23\nauthor={ANA}\ncopyright={TEXT}\n"
        self.assertIn("its author is not from this tool", self.apply(img.parent, ini))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["format_version"], 5)
        self.apply(img.parent, ini)
        self.assertEqual(self.restore(img.parent).returncode, 0)
        self.assert_same_file(before, img, "restore")

    def test_which_format_knows_which_tag(self) -> None:
        new = {tag for tags in FIELDS.values() for tag in tags} | {"IPTC2:Headline", "XMP-dc:Rights-pt-BR", "IFD1:Artist"}
        self.assertEqual({fmi._first_format(tag) for tag in new}, {5})
        for tag, version in (("IFD0:Make", 2), ("IPTC:Keywords", 2), (shapes.SUB_O, 3), ("IPTC2:DateCreated", 4)):
            self.assertEqual(fmi._first_format(tag), version)


class TestInventedTags(FieldCase):
    def test_only_what_the_file_does_not_have_is_kept_out(self) -> None:
        exif = [("-EXIF:Make", "", "x", "")]
        new = ["-ExifIFD:ExifVersion=", "-ExifIFD:ColorSpace=", "-ExifIFD:ComponentsConfiguration="]
        for name, blocks, args in (
            ("a.jpg", {"exif": None}, [*new, "-IFD0:YCbCrPositioning="]), ("b.jpg", {"exif": None, "ifd0_only": True}, new),
            ("c.jpg", {}, [*new]), ("d.jpg", {"exif": exif_dates(shapes.OLD)}, []), ("e.tif", {"exif": None, "pages": 3}, new),
            ("f.tif", {"exif": exif_dates(shapes.OLD)}, []),
        ):
            img = self.roll(name, **blocks)
            self.assertEqual(fmi.invented_tag_args(img, fmi.metadata_layout(img), exif), args, name)
            self.assertEqual(fmi.invented_tag_args(img, fmi.metadata_layout(img), [("-XMP-dc:Subject+=", "", "x", "")]), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
