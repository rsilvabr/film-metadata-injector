#!/usr/bin/env python3
"""
Tests of the text rules (v1.1.0-dev3): keywords, the character set and the
digest of an IPTC block, IPTC:DateCreated, UserComment, maker notes. The
states of the file itself are also rows of the shape table (tests/shapes.py);
here are the full grid of IPTC blocks and the rules seen from several runs.

Run:  python -m unittest discover -s tests -v
"""

import sys
import unittest
from pathlib import Path
from typing import Any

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
