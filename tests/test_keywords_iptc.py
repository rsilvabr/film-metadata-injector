#!/usr/bin/env python3
"""
Tests of the text rules (v1.1.0-dev3): keywords, the character set and the
digest of an IPTC block, IPTC:DateCreated, UserComment, maker notes. The
states of the file itself are also rows of the shape table (tests/shapes.py);
here are the full grid of IPTC blocks and the rules seen from several runs.

Run:  python -m unittest discover -s tests -v
"""

import contextlib
import io
import shutil
import struct
import sys
import unicodedata
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shapes  # noqa: E402
from shapes import exif_dates  # noqa: E402
from test_dates import DatesCase  # noqa: E402
from test_restore_backup import HAS_TIFFFILE, raw_value  # noqa: E402

import film_metadata_injector as fmi  # noqa: E402

GOLD, PORTRA = "Kodak Gold 200", "Kodak Portra 400"


class TextCase(DatesCase):
    def edit(self, img: Path, *args: str) -> None:
        """Another program."""
        fmi.run_exiftool_with_args_file(["-overwrite_original", "-P", *args, str(img)])

    def run_here(self, folder: Path, **metadata: str) -> Any:
        """A run in this process: (modified, failed, skipped), and what it logged."""
        with self.assertLogs("film_metadata_injector", "INFO") as logs, contextlib.redirect_stdout(io.StringIO()):
            counts = fmi.process_folder(folder, metadata, True, backup_root=self.backups)
        return counts, "\n".join(logs.output)

    def restore_here(self, folder: Path) -> Any:
        """(restored, failed, backups found), and what it logged."""
        with self.assertLogs("film_metadata_injector", "INFO") as logs:
            counts = fmi.restore_folder(folder, self.backups)
        return counts, "\n".join(logs.output)

    def block(self, img: Path) -> Optional[bytes]:
        blocks: List[bytes] = []
        fmi.metadata_layout(img, blocks)
        return blocks[0] if blocks else None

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


def ds(record: int, number: int, value: bytes) -> bytes:
    return bytes([0x1C, record, number]) + struct.pack(">H", len(value)) + value


UTF8_MARK, V4 = ds(1, 90, b"\x1b%G"), ds(2, 0, b"\0\x04")
CAFE, FUJI = "Caf\u00e9 100", "Fuji \u696d\u52d9\u7528400"


def text_block(encoding: str, mark: bytes = b"") -> bytes:
    """Another program's IPTC block: two keywords, a time, a city, a caption."""
    city, caption = ("Sendai", "beach") if encoding == "ascii" else ("Bragan\u00e7a", "A\u00e7a\u00ed")
    if encoding == "shift_jis":
        city, caption = "\u4ed9\u53f0", "\u590f\u306e\u6d77"
    return (mark + V4 + ds(2, 25, caption.encode(encoding)) + ds(2, 25, b"x, y") + ds(2, 60, b"150212")
            + ds(2, 90, city.encode(encoding)) + ds(2, 120, caption.encode(encoding)))


# The blocks of section 4.3 of the plan: id -> (block, its state, whether text that is not ASCII can go in).
BLOCKS = {
    "I0_none": (None, fmi.IPTC_NONE, True),
    "I1_utf8": (text_block("utf-8", ds(1, 0, b"\0\x04") + UTF8_MARK), fmi.IPTC_UTF8, True),
    "I1e_lightroom_empty": (UTF8_MARK + ds(2, 0, b"\0\0"), fmi.IPTC_UTF8, True),
    "I2_ascii": (text_block("ascii"), fmi.IPTC_ASCII, True),
    "I2_silverfast_date": (ds(2, 55, b"20190508") + b"\0" * 3, fmi.IPTC_ASCII, True),
    "I3_latin": (text_block("latin-1"), fmi.IPTC_OTHER, False),
    "I3_shift_jis": (text_block("shift_jis"), fmi.IPTC_OTHER, False),
    "I3_unmarked_utf8": (text_block("utf-8"), fmi.IPTC_OTHER, False),
    "I3_binary_dataset": (text_block("ascii") + ds(2, 202, b"\xff\xd8\0\1"), fmi.IPTC_OTHER, False),
    "I4_latin_mark": (text_block("latin-1", ds(1, 90, b"\x1b.A")), fmi.IPTC_OTHER, False),
    "I5_over_the_limit": (V4 + ds(2, 25, b"K" * 80) + ds(2, 90, b"C" * 40), fmi.IPTC_ASCII, True),
}


class TestCharset(TextCase):
    """Every kind of IPTC block x ASCII, Latin and Japanese film x JPEG and TIFF."""

    def check(self, name: str, file_name: str) -> None:
        block, state, takes_all = BLOCKS[name]
        self.assertEqual(fmi.iptc_text_state(block), state)
        for i, film in enumerate((GOLD, CAFE, FUJI)):
            with self.subTest(film):
                img = self.roll(file_name, f"r{i}", iptc=block)
                folder, raw, before = img.parent, img.read_bytes(), self.dump(img)
                old = fmi.iptc_datasets(block or b"")
                counts, log = self.run_here(folder, film=film)
                if not (takes_all or film.isascii()):
                    self.assertEqual(counts, (0, 1, 0), log)
                    self.assertIn("is not marked as UTF-8 and holds other text", log)
                    self.assertEqual(img.read_bytes(), raw)
                    self.assertFalse(fmi.backup_path_for(img, self.backups).exists())
                    continue
                self.assertEqual(counts, (1, 0, 0), log)
                new = fmi.iptc_datasets(self.block(img))
                mark = state == fmi.IPTC_NONE or (state == fmi.IPTC_ASCII and not film.isascii())
                added = [(2, 25, film.encode("utf-8"))] + [(1, 90, b"\x1b%G")] * mark
                for item in added:
                    self.assertIn(item, new)
                    new.remove(item)
                # ExifTool adds a record version where it is missing; all else is as it was, in order.
                self.assertEqual([d for d in new if d in old or d[1] != 0], old)
                self.assertEqual(self.keywords(img)[1], [film])
                self.assertEqual(self.keywords(img)[0][-1], film)
                self.assertEqual(self.run_here(folder, film=film)[0], (0, 0, 0))
                self.assertEqual(self.run_here(folder, film=PORTRA)[0], (1, 0, 0))
                self.assertEqual(self.keywords(img)[1], [PORTRA])
                self.assertEqual(self.keywords(img)[0][-1], PORTRA)
                self.assertEqual(self.run_here(folder, film=PORTRA)[0], (0, 0, 0))
                self.assertEqual(self.restore_here(folder)[0], (1, 0, 1))
                self.assert_same_file(before, img, "restore")
                # Byte for byte. (A TIFF's block is padded to 4 bytes; the padding of a JPEG's is not kept.)
                self.assertEqual(self.block(img), None if block is None else block + b"\0" * (-len(block) % 4)
                                 if file_name.endswith("tif") else b"".join(ds(*d) for d in old))

    def test_more_states(self) -> None:
        for block, state in ((b"", fmi.IPTC_NONE), (b"\0" * 4, fmi.IPTC_NONE), (V4, fmi.IPTC_ASCII),
                             (UTF8_MARK, fmi.IPTC_UTF8), (UTF8_MARK + UTF8_MARK, fmi.IPTC_UTF8),
                             (UTF8_MARK + ds(1, 90, b"\x1b.A") + V4, fmi.IPTC_OTHER),
                             (V4 + ds(2, 25, b"a") + UTF8_MARK, fmi.IPTC_OTHER),
                             (ds(2, 120, b"a" * 200), fmi.IPTC_ASCII)):  # the length byte is over 0x7F, the text is not
            self.assertEqual(fmi.iptc_text_state(block), state, block)

    def test_film_the_iptc_field_cannot_hold(self) -> None:
        """Seen before any image is opened; exactly 64 bytes are fine."""
        for i, (film, reason) in enumerate((("F" * 64, ""), ("F" * 65, "65 bytes"), ("\u696d" * 21 + "a", ""),
                                            ("\u696d" * 22, "66 bytes"), ("Fuji | 400", "'|'"))):
            with self.subTest(film):
                img = self.roll(folder=f"r{i}")
                raw = img.read_bytes()
                (img.parent / "b.jpg").write_bytes(b"not an image")
                output = self.apply(img.parent, f"film={film}\niso=200\n", rc=1)
                if reason:
                    self.assertIn(reason, output)
                    self.assertIn("Total images with failures: 2", output)
                    self.assertNotIn("b.jpg", output)
                    self.assertEqual(img.read_bytes(), raw)
                else:
                    self.assertEqual(self.keywords(img), ([film], [film]))

    def test_the_mark_stays_for_another_programs_text(self) -> None:
        """A restore takes the tool's UTF-8 mark away only if no other text needs it."""
        for i, (args, kept) in enumerate(((["-IPTC:City=\u4ed9\u53f0"], True), (["-IPTC:City=Sendai"], False),
                                          (["-IPTC:Keywords+=\u4ed9\u53f0"], True), (["-IPTC:Keywords+=a"], True))):
            for block in (None, BLOCKS["I2_ascii"][0]):
                with self.subTest(args=args, block=block):
                    img = self.roll(folder=f"r{i}{block is None}", iptc=block)
                    self.assertEqual(self.run_here(img.parent, film=FUJI)[0], (1, 0, 0))
                    self.edit(img, *args)
                    city = self.dump(img).get("IPTC:City")
                    for _ in range(2):
                        self.restore_here(img.parent)
                        tags = self.dump(img)
                        self.assertEqual(tags.get("IPTC:City"), city)
                        self.assertEqual("IPTC:CodedCharacterSet" in tags, kept)
                    self.assertEqual(self.run_here(img.parent, film=GOLD)[1].count("ERROR"), 0)
                    self.assertEqual(self.dump(img).get("IPTC:City"), city)

    def test_block_changed_between_the_analysis_and_the_write(self) -> None:
        """City is not in the backup, so only the block itself tells."""
        img = self.roll(iptc=BLOCKS["I2_ascii"][0])
        analysis = fmi.analyse_image(img, {"film": FUJI}, 0, self.backups, fmi.AnalysisOptions())
        self.edit(img, "-IPTC:City=Bragan\u00e7a")
        raw = img.read_bytes()
        with self.assertLogs("film_metadata_injector", "ERROR") as logs:
            result = fmi.backup_and_apply(img, analysis.commands, self.backups, analysed=analysis.snapshot)
        self.assertEqual((result, img.read_bytes()), (fmi.FAILED, raw))
        self.assertIn("run again", logs.output[0])


class TestReadBack(TextCase):
    """Every value a run writes must read back exactly, or the image is not replaced."""

    def write_as(self, img: Path, metadata: Dict[str, str], change: Callable[[str], Optional[str]]) -> str:
        """A run whose ExifTool gets other arguments than the run gave (None: that one is dropped)."""
        real = fmi.run_exiftool_with_args_file

        def run(args: Any, timeout: int = 60) -> Any:
            return real([b for b in map(change, args) if b is not None] if "-o" in args else args, timeout=timeout)

        raw = img.read_bytes()
        with mock.patch.object(fmi, "run_exiftool_with_args_file", run):
            counts, log = self.run_here(img.parent, **metadata)
        self.assertEqual(counts, (0, 1, 0), log)
        self.assertEqual(img.read_bytes(), raw)
        self.assertEqual([p.name for p in img.parent.iterdir()], [img.name], "no side file left")
        self.assertFalse(fmi.backup_path_for(img, self.backups).exists())
        return log

    def test_a_value_that_does_not_read_back_is_thrown_away(self) -> None:
        img = self.roll()
        for i, (wrong, field, reads) in enumerate((
            (lambda a: a.replace("Gold", "????") if "Subject" in a else a, "XMP-dc:Subject", "Kodak ???? 200"),  # another text
            (lambda a: a[:-3] if a.startswith("-IPTC:K") else a, "IPTC:Keywords", "Kodak Gold"),  # cut
            (lambda a: None if a.startswith("-IPTC:") else a, "IPTC:CodedCharacterSet", "None"),  # not written
            (lambda a: None if "ISO" in a else a, "ExifIFD:ISO", "None"),
            (lambda a: a + "x" if "Make" in a else a, "IFD0:Make", "Olympusx"),
        )):
            with self.subTest(i):
                log = self.write_as(img, {"film": GOLD, "iso": "200", "camera_make": "Olympus"}, wrong)
                self.assertRegex(log, f"the run's {field} does not read back from it")
                self.assertIn(reads, log)
        self.assertEqual(self.run_here(img.parent, film=GOLD)[0], (1, 0, 0))

    def test_values_exiftool_does_not_keep_as_they_are_still_settle(self) -> None:
        """White space at the end, line breaks, tabs, odd characters: written once, then nothing to do."""
        img = self.roll(exif=exif_dates())
        before = self.dump(img)
        metadata = {"camera_make": "Nikon ", "camera_model": " F3\t", "film": "a\tb ", "lens": "50mm  f/1.4 \n",
                    "dev": "C-41 ", "notes": "one\r\ntwo\nthree \u4f0a\u8c46\u6cbc \U0001f39e  $ % @ # \\ \"q\" "}
        self.assertEqual(self.run_here(img.parent, **metadata)[0], (1, 0, 0))
        self.assertEqual(self.run_here(img.parent, **metadata)[0], (0, 0, 0))
        self.assertEqual(self.dump(img)["ExifIFD:UserComment"], "Film: a\tb | Scanner: EPSON | Dev: C-41 | Notes: one two "
                         "three \u4f0a\u8c46\u6cbc \U0001f39e  $ % @ # \\ \"q\"")
        self.assertEqual(self.restore_here(img.parent)[0], (1, 0, 1))
        self.assert_same_file(before, img, "restore")


class TestDigest(TextCase):
    """The IPTCDigest: current after a run where it was current before, else left as it was."""

    BLOCK = V4 + ds(2, 25, b"one") + ds(2, 90, b"Sendai!!")  # 28 bytes: a TIFF's padding adds nothing
    FILES = (("a.jpg", {}), ("a.tif", {}), ("a.tif", {"pages": 3}), ("a.tif", {"copy": True}))

    def digests(self, img: Path) -> Tuple[Optional[str], Optional[str]]:
        """(the digest in the file, the one of its IPTC block as ExifTool reads it)"""
        snapshot = fmi.read_tag_snapshot(img, extra=(fmi.CURRENT_DIGEST_TAG,))
        return snapshot.get(fmi.DIGEST_TAG), snapshot.get("@" + fmi.CURRENT_DIGEST_TAG)

    def images(self, **blocks: Any) -> Iterator[Path]:
        for i, (name, more) in enumerate(self.FILES):
            if name.endswith("jpg") or HAS_TIFFFILE:
                with self.subTest(name, **more):
                    yield self.roll(name, f"r{i}", **{"iptc": self.BLOCK, **blocks, **more})

    def test_current_stays_current(self) -> None:  # G1
        for img in self.images(digest=shapes.CURRENT):
            before = self.dump(img)
            old, now = self.digests(img)
            self.assertEqual(old, now)
            for film in (GOLD, PORTRA):
                self.assertEqual(self.run_here(img.parent, film=film)[0], (1, 0, 0))
                new, now = self.digests(img)
                self.assertEqual(new, now)
                self.assertNotEqual(new, old)
                self.assertEqual(self.run_here(img.parent, film=film)[0], (0, 0, 0))
            self.assertEqual([p.name for p in img.parent.iterdir()], [img.name])
            self.assertEqual(self.restore_here(img.parent)[0], (1, 0, 1))
            self.assert_same_file(before, img, "restore")
            self.assertEqual(self.digests(img), (old, old))

    def test_digest_of_nothing(self) -> None:  # G2: SilverFast's
        for img in self.images(iptc=None, digest=shapes.CURRENT):
            before = self.dump(img)
            self.assertEqual(self.digests(img)[0], fmi.NO_IPTC_DIGEST)
            self.assertEqual(self.run_here(img.parent, film=GOLD)[0], (1, 0, 0))
            new, now = self.digests(img)
            self.assertEqual(new, now)
            self.assertEqual(self.run_here(img.parent, film=GOLD)[0], (0, 0, 0))
            self.assertEqual(self.restore_here(img.parent)[0], (1, 0, 1))
            self.assert_same_file(before, img, "restore")
            self.assertEqual(self.digests(img)[0], fmi.NO_IPTC_DIGEST)

    def test_absent_or_stale_is_left(self) -> None:  # G0, G3
        for digest in (None, b"\0" * 16, b"0123456789abcdef"):
            for img in self.images(digest=digest):
                self.assertEqual(self.run_here(img.parent, film=GOLD)[0], (1, 0, 0))
                self.assertEqual(self.digests(img)[0], digest and digest.hex())
                shutil.rmtree(img.parent)
                shutil.rmtree(self.backups)

    def test_no_iptc_change_leaves_the_digest(self) -> None:
        for img in self.images(digest=shapes.CURRENT):
            old = self.digests(img)
            self.assertEqual(self.run_here(img.parent, iso="200")[0], (1, 0, 0))
            self.assertEqual(self.digests(img), old)

    def second_pass(self, action: Callable[[Path], None]) -> Any:
        """Something happens when ExifTool is about to write a side file in place."""
        real = fmi.run_exiftool_with_args_file

        def run(args: Any, timeout: int = 60) -> Any:
            if "-overwrite_original" in args and str(args[-1]).endswith(fmi.WRITE_TMP_SUFFIX):
                action(Path(args[-1]))
            return real(args, timeout=timeout)

        return mock.patch.object(fmi, "run_exiftool_with_args_file", run)

    @unittest.skipUnless(HAS_TIFFFILE, "tifffile not installed")
    def test_killed_in_the_second_pass(self) -> None:  # S3
        class Killed(BaseException):
            pass

        def kill(tmp: Path) -> None:
            tmp.with_name(tmp.name + "_exiftool_tmp").write_bytes(b"half a file")
            raise Killed

        img = self.roll("a.tif", iptc=self.BLOCK, digest=shapes.CURRENT)
        raw, before = img.read_bytes(), self.dump(img)
        with self.second_pass(kill), self.assertRaises(Killed):
            self.run_here(img.parent, film=GOLD)
        self.assertEqual(img.read_bytes(), raw)
        self.assertEqual(len(list(img.parent.iterdir())), 3, "the image, the side file, ExifTool's own")
        self.assertEqual(self.run_here(img.parent, film=GOLD)[0], (1, 0, 0))
        self.assertEqual([p.name for p in img.parent.iterdir()], ["a.tif"])
        self.assertEqual(*self.digests(img))
        self.assertEqual(self.restore_here(img.parent)[0], (1, 0, 1))
        self.assert_same_file(before, img, "restore")

    def test_killed_right_after_the_swap(self) -> None:
        """The entry must already hold the digest that was written, or the restore would not know it."""
        for img in self.images(digest=shapes.CURRENT):
            before = self.dump(img)
            real, saves = fmi._save_backup, []

            def save(path: Path, record: Any) -> None:
                saves.append(1)
                if len(saves) < 3:
                    real(path, record)

            with mock.patch.object(fmi, "_save_backup", save):
                self.assertEqual(self.run_here(img.parent, film=GOLD)[0], (1, 0, 0))
            self.assertEqual(len(saves), 3)
            self.assertIn('"pending"', fmi.backup_path_for(img, self.backups).read_text(encoding="utf-8"))
            counts, log = self.restore_here(img.parent)
            self.assertEqual(counts, (1, 0, 1), log)
            self.assert_same_file(before, img, "restore")

    @unittest.skipUnless(HAS_TIFFFILE, "tifffile not installed")
    def test_digest_that_cannot_be_made_current_leaves_the_image(self) -> None:
        img = self.roll("a.tif", iptc=self.BLOCK, digest=shapes.CURRENT)
        raw = img.read_bytes()
        with mock.patch.object(fmi, "refresh_digest", lambda path, timeout: ""):
            counts, log = self.run_here(img.parent, film=GOLD)
        self.assertEqual((counts, img.read_bytes()), ((0, 1, 0), raw))
        self.assertIn("Photoshop:IPTCDigest does not read back", log)


class TestUserComment(TextCase):
    INI = f"camera_make=Olympus\ncamera_model=Pen-F\nfilm={GOLD}\n"

    def comment(self, img: Path) -> Optional[str]:
        return self.dump(img).get("ExifIFD:UserComment")

    def test_parser(self) -> None:
        for text, fields in (
            ("Film: a", {"Film": "a"}),
            ("Film: a | Scanner: b c | Dev: d | Notes: e", {"Film": "a", "Scanner": "b c", "Dev": "d", "Notes": "e"}),
            ("Scanner: b | Notes: x | Scanner: y | Film: z", {"Scanner": "b", "Notes": "x | Scanner: y | Film: z"}),
            ("Film: a | Dev: C-41 | push 1", {"Film": "a", "Dev": "C-41 | push 1"}),
            ("Film:   a | Notes: Scanner: y", {"Film": "  a", "Notes": "Scanner: y"}),
            ("", None), ("Bought at the market", None), ("Dev: a | Film: b", {"Dev": "a | Film: b"}),
            ("film: a", None), ("Film:a", None), ("x Film: a", None), ("Film: a | b", None),
        ):
            self.assertEqual(fmi.parse_own_usercomment(text), fields, text)

    def test_notes_that_look_like_fields_settle_in_one_run(self) -> None:  # M17
        for i, notes in enumerate(("Scanner: broken | see Dev: x", "Film: other | Scanner: y", "a | b | c",
                                   "\u5199\u771f Scanner: \u4f0a\u8c46\u6cbc | Notes: z")):
            with self.subTest(notes):
                img = self.roll(folder=f"r{i}", exif=exif_dates())
                before = self.dump(img)
                ini = self.INI + f"notes={notes}\n"
                self.apply(img.parent, ini)
                self.assertEqual(self.comment(img), f"Film: {GOLD} | Scanner: EPSON | Notes: {notes}")
                self.assertIn("No changes needed", self.apply(img.parent, ini))
                shutil.rmtree(self.backups) if i % 2 else None  # with and without the backup
                self.assertIn("No changes needed", self.apply(img.parent, ini))
                self.apply(img.parent, ini.replace(GOLD, PORTRA))
                self.assertEqual(self.comment(img), f"Film: {PORTRA} | Scanner: EPSON | Notes: {notes}")
                if i % 2 == 0:
                    self.assertEqual(self.restore(img.parent).returncode, 0)
                    self.assert_same_file(before, img, "restore")

    def test_another_programs_text_is_left(self) -> None:  # U2, M7
        img = self.roll(exif=exif_dates())
        self.edit(img, "-ExifIFD:UserComment=Bought at the market")
        before = self.dump(img)
        for _ in range(2):
            output = self.apply(img.parent, self.INI)
            self.assertIn("a.jpg: its UserComment is not from this tool ('Bought at the market')", output)
            self.assertEqual(self.comment(img), "Bought at the market")
            self.assertEqual(self.tags(img, "IFD0:Make", "IPTC:Keywords"), ["Olympus", GOLD])
        # Asked for later: the scanner is still known, though Make and Model are the camera's by now.
        self.apply(img.parent, self.INI, "--replace-usercomment")
        self.assertEqual(self.comment(img), f"Film: {GOLD} | Scanner: EPSON")
        self.assertIn("No changes needed", self.apply(img.parent, self.INI))
        self.assertEqual(self.restore(img.parent).returncode, 0)
        self.assert_same_file(before, img, "restore")

    def test_the_tools_text_changed_by_another_program_is_left(self) -> None:  # invariant 8
        img = self.roll(exif=exif_dates())
        self.apply(img.parent, self.INI + "notes=trip\n")
        edited = f"Film: {GOLD} | Scanner: EPSON | Notes: trip with Aki"
        self.edit(img, f"-ExifIFD:UserComment={edited}")
        for ini in (self.INI + "notes=trip\n", self.INI + "notes=trip\niso=400\n"):
            self.assertIn("was changed by another program after this tool wrote it", self.apply(img.parent, ini))
            self.assertEqual(self.comment(img), edited)
        self.apply(img.parent, self.INI + "notes=x\n", "--replace-usercomment")
        self.assertEqual(self.comment(img), f"Film: {GOLD} | Scanner: EPSON | Notes: x")

    def test_blank_comments_are_replaced(self) -> None:  # U0
        for i, text in enumerate(("", "   ")):
            img = self.roll(folder=f"r{i}", exif=exif_dates())
            self.edit(img, f"-ExifIFD:UserComment^={text}")
            before = self.dump(img)
            self.apply(img.parent, self.INI)
            self.assertEqual(self.comment(img), f"Film: {GOLD} | Scanner: EPSON")
            self.assertEqual(self.restore(img.parent).returncode, 0)
            self.assert_same_file(before, img, "restore")

    def test_the_tools_own_camera_is_never_the_scanner(self) -> None:
        """A file without Make: a corrected camera must not make the first one the scanner."""
        img = self.roll(exif=exif_dates(), make=False)
        self.apply(img.parent, self.INI)
        self.apply(img.parent, self.INI.replace("Olympus", "Nikon").replace("Pen-F", "F3"))
        self.assertEqual(self.comment(img), f"Film: {GOLD}")
        self.assertEqual(self.tags(img, "IFD0:Make", "IFD0:Model"), ["Nikon", "F3"])


def _charset_test(name: str, file_name: str) -> Any:
    def test(self: TestCharset) -> None:
        if file_name.endswith("tif") and not HAS_TIFFFILE:
            self.skipTest("tifffile not installed")
        self.check(name, file_name)
    return test


for _name in BLOCKS:
    for _file_name in ("a.jpg", "a.tif"):
        setattr(TestCharset, f"test_{_name}__{_file_name[2:]}", _charset_test(_name, _file_name))


if __name__ == "__main__":
    unittest.main(verbosity=2)
