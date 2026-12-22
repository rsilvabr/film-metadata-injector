#!/usr/bin/env python3
"""
Tests of the text rules (v1.1.0-dev3): keywords, the character set and the
digest of an IPTC block, IPTC:DateCreated, UserComment, maker notes. The
states of the file itself are also rows of the shape table (tests/shapes.py);
here are the full grid of IPTC blocks and the rules seen from several runs.

Run:  python -m unittest discover -s tests -v
"""

import shutil
import sys
import unicodedata
import unittest
from pathlib import Path
from typing import Any, List

sys.path.insert(0, str(Path(__file__).resolve().parent))
from shapes import exif_dates  # noqa: E402
from test_dates import DatesCase  # noqa: E402
from test_restore_backup import raw_value  # noqa: E402

import film_metadata_injector as fmi  # noqa: E402

GOLD, PORTRA = "Kodak Gold 200", "Kodak Portra 400"


class TextCase(DatesCase):
    def edit(self, img: Path, *args: str) -> None:
        """Another program."""
        fmi.run_exiftool_with_args_file(["-overwrite_original", "-P", *args, str(img)])

    def keywords(self, img: Path) -> Any:
        """(IPTC, XMP) keyword lists, exactly as they are in the file."""
        snapshot = fmi.read_tag_snapshot(img)
        return fmi._items(snapshot.get("IPTC:Keywords")), fmi._items(snapshot.get("XMP-dc:Subject"))


class TestKeywords(TextCase):
    def test_number_like_keywords_stay_as_they_are(self) -> None:  # M12
        words = ["1.50", "1e5", "007", "TRUE", "+1", "0x10"]
        img = self.roll(exif=exif_dates())
        self.edit(img, *[f"-IPTC:Keywords={w}" for w in words], *[f"-XMP-dc:Subject={w}" for w in words])
        self.apply(img.parent, f"film={GOLD}\n")
        self.assertEqual(raw_value(img, "IPTC:Keywords").decode().split("\x1f"), words + [GOLD])
        self.assertEqual(self.keywords(img), (words + [GOLD], words + [GOLD]))
        self.assertIn("No changes needed", self.apply(img.parent, f"film={GOLD}\n"))

    def test_lists_that_differ_stay_different(self) -> None:  # K1
        img = self.roll(exif=exif_dates())
        self.edit(img, "-IPTC:Keywords=a", "-IPTC:Keywords=b", "-IPTC:Keywords=a", "-XMP-dc:Subject=c, d; e")
        before = self.dump(img)
        for mode in ((), ("--dedup-mode", "normalize"), ("--dedup-mode", "preserve")):
            output = self.apply(img.parent, f"film={GOLD}\n", *mode)
            self.assertEqual("--dedup-mode is no longer used" in output, bool(mode))
            self.assertEqual(self.keywords(img), (["a", "b", "a", GOLD], ["c, d; e", GOLD]))
        self.assertEqual(self.restore(img.parent).returncode, 0)
        self.assert_same_file(before, img, "restore")

    def test_film_already_there(self) -> None:  # K2
        """In another letter case, with spaces around it, or in the other Unicode form."""
        nfd = unicodedata.normalize("NFD", "Caf\u00e9 100")
        for i, (film, there) in enumerate(((GOLD, "kodak gold 200"), (GOLD, GOLD + " "), ("Caf\u00e9 100", nfd),
                                           (nfd, "CAF\u00c9 100"))):
            with self.subTest(there):
                img = self.roll(folder=f"r{i}", exif=exif_dates())
                self.edit(img, "-IPTC:CodedCharacterSet=UTF8", f"-IPTC:Keywords={there}", f"-XMP-dc:Subject={there}")
                self.apply(img.parent, f"film={film}\n")
                self.assertEqual(self.keywords(img), ([there], [there]))
                self.assertIn("No changes needed", self.apply(img.parent, f"film={film}\n"))

    def test_film_in_one_list_only(self) -> None:
        img = self.roll(exif=exif_dates())
        self.edit(img, f"-XMP-dc:Subject={GOLD}", "-XMP-dc:Subject=x")
        self.apply(img.parent, f"film={GOLD}\n")
        self.assertEqual(self.keywords(img), ([GOLD], [GOLD, "x"]))
        self.apply(img.parent, f"film={PORTRA}\n")  # the one in the XMP is not this tool's
        self.assertEqual(self.keywords(img), ([PORTRA], [GOLD, "x", PORTRA]))

    def test_film_corrected(self) -> None:  # K3, B3
        img = self.roll(exif=exif_dates())
        self.edit(img, "-IPTC:Keywords=a", "-XMP-dc:Subject=a")
        before = self.dump(img)
        self.apply(img.parent, "film=kodak gold 200\n")
        self.apply(img.parent, f"film={GOLD}\n")  # only the letter case
        self.assertEqual(self.keywords(img), (["a", GOLD], ["a", GOLD]))
        self.apply(img.parent, f"film={PORTRA}\n")
        self.assertEqual(self.keywords(img), (["a", PORTRA], ["a", PORTRA]))
        self.assertIn("No changes needed", self.apply(img.parent, f"film={PORTRA}\n"))
        self.assertEqual(self.restore(img.parent).returncode, 0)
        self.assert_same_file(before, img, "restore")

    def test_film_corrected_after_another_program_rewrote_the_lists(self) -> None:
        img = self.roll(exif=exif_dates())
        self.apply(img.parent, f"film={GOLD}\n")
        lists = [f"-{t}={w}" for t in ("IPTC:Keywords", "XMP-dc:Subject") for w in ("Sendai", GOLD, "beach", "Aki")]
        self.edit(img, *lists)
        self.apply(img.parent, f"film={GOLD}\niso=200\n")
        self.apply(img.parent, f"film={PORTRA}\niso=200\n")
        self.assertEqual(self.keywords(img), (["Sendai", PORTRA, "beach", "Aki"],) * 2)
        # The film another program added again after it had been taken out is not the tool's.
        self.edit(img, f"-IPTC:Keywords+={GOLD}", f"-XMP-dc:Subject+={GOLD}")
        self.apply(img.parent, f"film={PORTRA}\niso=400\n")
        self.apply(img.parent, "film=Tri-X 400\niso=400\n")
        self.assertEqual(self.keywords(img), (["Sendai", "Tri-X 400", "beach", "Aki", GOLD],) * 2)

    def test_no_film_in_the_metadata_file_touches_no_keyword(self) -> None:
        img = self.roll(exif=exif_dates())
        self.apply(img.parent, f"film={GOLD}\n")
        self.apply(img.parent, "iso=200\n")
        self.assertEqual(self.keywords(img), ([GOLD], [GOLD]))

    def test_without_the_backup_no_keyword_is_removed(self) -> None:  # S6
        img = self.roll(exif=exif_dates())
        self.apply(img.parent, f"film={GOLD}\n")
        shutil.rmtree(self.backups)
        self.apply(img.parent, f"film={PORTRA}\n")
        self.assertEqual(self.keywords(img), ([GOLD, PORTRA],) * 2)

    def test_what_the_tool_added(self) -> None:
        def run(before: Any, after: Any, **more: Any) -> dict:
            return {"action": "inject", "status": "done", "before": {"T": before}, "after": {"T": after}, **more}

        def added(now: Any, *entries: dict) -> List[str]:
            return fmi.tool_added_items({"entries": list(entries)}, {"T": now}, "T")

        self.assertEqual(fmi.tool_added_items(None, {"T": "a"}, "T"), [])
        first, second = run("a", ["a", "f1"]), run(["f1", "a", "b"], ["f2", "a", "b"])
        self.assertEqual(added(["a", "f1"], first), ["f1"])
        self.assertEqual(added(["b", "f2", "f1"], first, second), ["f2"])
        self.assertEqual(added("a", first), [])
        restored = {"action": "restore", "before": {"T": ["a", "f1"]}, "after": {"T": "a"}, "restored": ["T"], "left": []}
        self.assertEqual(added(["a", "f1"], first, restored), [])
        left = {**restored, "after": {"T": ["a", "f1"]}, "restored": [], "left": ["T"]}
        self.assertEqual(added(["a", "f1"], first, left), ["f1"])
        # dev2 copied the other list's keywords too: only its film counts.
        old = run(None, ["Sendai", "f1"], tool_version="1.1.0-dev2")
        self.assertEqual(added(["Sendai", "f1"], old), [])
        old["after"]["ExifIFD:UserComment"] = "Film: f1 | Notes: x"
        self.assertEqual(added(["Sendai", "f1"], old), ["f1"])

    def test_predicted_lists(self) -> None:
        def after(before: Any, *commands: Any) -> Any:
            return fmi.intended_values({"IPTC:Keywords": before}, [(f"-IPTC:Keywords{op}", "", v, "") for op, v in commands]
                                       )["IPTC:Keywords"]

        self.assertEqual(after(["A", "old", "B", "old"], ("-=", "old"), ("+=", "new")), ["A", "new", "B"])
        self.assertEqual(after(["o1", "A", "o2"], ("-=", "o2"), ("-=", "o1"), ("+=", "n1"), ("+=", "n2")), ["n1", "n2", "A"])
        self.assertEqual(after("old", ("-=", "old")), None)
        self.assertEqual(after(None, ("-=", "old"), ("+=", "new")), "new")


if __name__ == "__main__":
    unittest.main(verbosity=2)
