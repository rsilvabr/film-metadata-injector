#!/usr/bin/env python3
"""
Regression tests for the restore and the backup (v1.1.0).

The same end-to-end style as test_injector.py: real files, the script run as a
subprocess, the result read back with ExifTool. Metadata files are INI, so
these tests also run where PyYAML is not installed.

The multi-page TIFFs are built byte by byte below (uncompressed, 8-bit gray),
so the suite still needs no image library; the same small parser reads each
page's pixels back.

Run:  python -m unittest discover -s tests -v
"""

import importlib.util
import json
import os
import stat
import struct
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_injector import InjectorTestCase  # noqa: E402

import film_metadata_injector as fmi  # noqa: E402

INI = (
    "camera_make=Olympus\ncamera_model=Pen-F\nfilm=Kodak Gold 200\niso=200\n"
    "date=2023-03-01\nlens=D.Zuiko 38mm f/1.8\ndev=C-41\nnotes=trip\n"
)

# Pointers into the file: ExifTool lays the blocks out again whenever it
# rewrites a file, so these change without any metadata changing.
LAYOUT_TAGS = {"StripOffsets", "StripByteCounts", "ThumbnailOffset", "TileOffsets"}
SKIP_GROUPS = ("System", "File", "Composite", "ExifTool")


# ---------------------------------------------------------------------------
# Minimal multi-page TIFF writer / reader
# ---------------------------------------------------------------------------
def make_tiff(path: Path, pages: List[Tuple[int, int, int]], make: Optional[str] = None,
              seed: int = 0) -> List[bytes]:
    """
    Write an uncompressed 8-bit grayscale TIFF. pages: (width, height,
    NewSubfileType) per page - 0 main image, 1 reduced resolution, 4 mask, as
    SilverFast writes them. Returns each page's pixel bytes.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    out = bytearray(b"II*\x00" + struct.pack("<I", 0))
    pixels: List[bytes] = []
    prev_next_ptr = 4
    for index, (w, h, subfile) in enumerate(pages):
        data = bytes((x * 7 + y * 13 + index * 51 + seed * 97) % 256 for y in range(h) for x in range(w))
        pixels.append(data)
        strip_at = len(out)
        out += data
        if len(out) % 2:
            out += b"\x00"
        extra = bytearray()
        make_bytes = (make.encode("ascii") + b"\x00") if (make and index == 0) else b""
        entries = [
            (254, 4, 1, subfile),
            (256, 4, 1, w),
            (257, 4, 1, h),
            (258, 3, 1, 8),
            (259, 3, 1, 1),
            (262, 3, 1, 1),
        ]
        if make_bytes:
            entries.append((271, 2, len(make_bytes), None))
        entries += [
            (273, 4, 1, strip_at),
            (277, 3, 1, 1),
            (278, 4, 1, h),
            (279, 4, 1, len(data)),
        ]
        ifd_at = len(out)
        ifd_size = 2 + 12 * len(entries) + 4
        extra_at = ifd_at + ifd_size
        ifd = bytearray(struct.pack("<H", len(entries)))
        for tag, typ, count, value in entries:
            if tag == 271:
                ifd += struct.pack("<HHII", tag, typ, count, extra_at + len(extra))
                extra += make_bytes
            elif typ == 3:
                ifd += struct.pack("<HHIHH", tag, typ, count, value, 0)
            else:
                ifd += struct.pack("<HHII", tag, typ, count, value)
        next_ptr_at = ifd_at + len(ifd)
        ifd += struct.pack("<I", 0)
        out += ifd + extra
        if len(out) % 2:
            out += b"\x00"
        struct.pack_into("<I", out, prev_next_ptr, ifd_at)
        prev_next_ptr = next_ptr_at
    path.write_bytes(bytes(out))
    return pixels


def read_tiff_pages(path: Path) -> List[Tuple[int, bytes]]:
    """(NewSubfileType, pixel bytes) of every page of a single-strip TIFF."""
    raw = path.read_bytes()
    endian = "<" if raw[:2] == b"II" else ">"
    offset = struct.unpack_from(endian + "I", raw, 4)[0]
    pages = []
    while offset:
        count = struct.unpack_from(endian + "H", raw, offset)[0]
        fields: Dict[int, int] = {}
        for i in range(count):
            tag, typ, n, value = struct.unpack_from(endian + "HHI4s", raw, offset + 2 + 12 * i)
            if n == 1 and typ == 3:
                fields[tag] = struct.unpack_from(endian + "H", value)[0]
            elif n == 1 and typ == 4:
                fields[tag] = struct.unpack_from(endian + "I", value)[0]
        start, size = fields[273], fields[279]
        pages.append((fields.get(254, 0), raw[start:start + size]))
        offset = struct.unpack_from(endian + "I", raw, offset + 2 + 12 * count)[0]
    return pages


class RestoreTestCase(InjectorTestCase):
    """Helpers: a backup root outside the roll folder and a full tag dump."""

    def setUp(self) -> None:
        super().setUp()
        self.backups = self.tmp / "backups"

    def inject(self, folder: Path, *extra: str):
        return self.run_injector(str(folder), "--apply", "--backup-root", str(self.backups), *extra)

    def restore(self, folder: Path, *extra: str):
        return self.run_injector(str(folder), "--restore", "--backup-root", str(self.backups), *extra)

    def dump(self, path: Path) -> dict:
        """`exiftool -a -G1 -s -n` of the whole file, as the brief compares it."""
        result = fmi.run_exiftool_with_args_file(
            ["-j", "-a", "-G1", "-s", "-n", "-api", "RequestTags=ImageDataHash",
             "-all:all", "-ImageDataHash", str(path)]
        )
        data = json.loads(result.stdout, parse_float=str, parse_int=str)[0]
        out = {}
        for key, value in data.items():
            group, _, name = key.partition(":")
            if key == "SourceFile" or group in SKIP_GROUPS or name in LAYOUT_TAGS:
                continue
            out[key] = value
        return out

    def assert_same_file(self, before: dict, path: Path, msg: str = "") -> None:
        after = self.dump(path)
        changed = {
            k: (before.get(k), after.get(k))
            for k in sorted(set(before) | set(after))
            if before.get(k) != after.get(k)
        }
        self.assertEqual(changed, {}, f"{msg}: tags differ from the original (before, after)")

    def tiff_roll(self, folder: Path, name: str = "scan.tif", pages=((64, 48, 0), (16, 12, 1)),
                  seed: int = 0) -> Path:
        img = folder / name
        make_tiff(img, list(pages), make="EPSON", seed=seed)
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        return img


class TestRestoreMultiPageTiff(RestoreTestCase):
    """B1: the old restore wrote the LAST page's SubfileType into IFD0, so the
    main image of a SilverFast TIFF came back flagged as a thumbnail or a mask
    (and jxl-photo then treated it as one)."""

    def check_roundtrip(self, pages) -> None:
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder, pages=pages)
        before = self.dump(img)
        pixels_before = read_tiff_pages(img)

        result = self.inject(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.read_tags(img).get("EXIF:Make"), "Olympus")  # sanity

        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Total images restored: 1", result.stdout + result.stderr)
        self.assertEqual(read_tiff_pages(img), pixels_before,
                         "every page must keep its SubfileType and its pixels")
        self.assert_same_file(before, img, "restored TIFF")

    def test_main_image_and_thumbnail(self) -> None:
        self.check_roundtrip(((64, 48, 0), (16, 12, 1)))

    def test_main_image_thumbnail_and_mask(self) -> None:
        self.check_roundtrip(((64, 48, 0), (16, 12, 1), (64, 48, 4)))


class TestRestoreRespectsOtherPrograms(RestoreTestCase):
    """B1: the old restore re-imported every tag of the backup, so edits made
    later by Lightroom or any other program were undone."""

    def test_edits_made_after_the_run_survive(self) -> None:
        folder = self.tmp / "roll"
        img = self.make_image(folder / "r.jpg")
        self.set_tags(img, **{"EXIF:Make": "NORITSU KOKI", "EXIF:Model": "QSS-32_33",
                              "XMP-crs:Exposure2012": "0"})
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        self.inject(folder)

        # Another program edits the file after the injection.
        self.set_tags(img, **{"XMP-crs:Exposure2012": "+0.75", "XMP-xmp:Rating": "5",
                              "IPTC:Keywords+": "Sendai", "XMP-dc:Subject+": "Sendai"})

        result = self.restore(folder)
        output = result.stdout + result.stderr
        tags = self.read_tags(img)
        self.assertEqual(tags.get("EXIF:Make"), "NORITSU KOKI", "the managed tag must go back")
        self.assertNotIn("EXIF:ISO", tags, "a managed tag the run created must go")
        self.assertIn(str(tags.get("XMP:Exposure2012")), ("+0.75", "0.75"),
                      "a develop setting changed after the run must stay")
        self.assertEqual(str(tags.get("XMP:Rating")), "5")
        self.assertEqual(tags.get("IPTC:Keywords"), ["Kodak Gold 200", "Sendai"],
                         "keywords another program changed must stay as they are")
        self.assertIn("IPTC:Keywords was changed after this tool wrote it", output)

    def test_managed_tag_changed_after_the_run_is_left_and_reported(self) -> None:
        folder = self.tmp / "roll"
        img = self.make_image(folder / "r.jpg")
        self.set_tags(img, **{"EXIF:Make": "NORITSU KOKI", "EXIF:Model": "QSS-32_33"})
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        self.inject(folder)
        self.set_tags(img, **{"EXIF:Make": "Leica"})

        result = self.restore(folder)
        output = result.stdout + result.stderr
        tags = self.read_tags(img)
        self.assertEqual(tags.get("EXIF:Make"), "Leica")
        self.assertEqual(tags.get("EXIF:Model"), "QSS-32_33")
        self.assertIn("IFD0:Make was changed after this tool wrote it", output)


@unittest.skipUnless(os.name == "nt", "needs Windows: a read-only file makes ExifTool's write fail")
class TestRestoreLeavesUnchangedFilesAlone(RestoreTestCase):
    """B1: the old backup was taken before the write, and --restore rewrote
    every file that had one - also files the run had failed to change."""

    def test_file_the_run_could_not_write_is_not_touched(self) -> None:
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        before_bytes = img.read_bytes()
        before_mtime = img.stat().st_mtime_ns

        os.chmod(img, stat.S_IREAD)
        try:
            result = self.inject(folder)
        finally:
            os.chmod(img, stat.S_IREAD | stat.S_IWRITE)
        self.assertNotEqual(result.returncode, 0, "the write was meant to fail")
        self.assertEqual(img.read_bytes(), before_bytes)
        # The failed write leaves ExifTool's temp file behind (audit M13, a
        # later round); it would make any later write fail, so remove it.
        for leftover in folder.glob("*_exiftool_tmp"):
            os.chmod(leftover, stat.S_IREAD | stat.S_IWRITE)
            leftover.unlink()

        self.restore(folder)
        self.assertEqual(img.read_bytes(), before_bytes, "restore must not rewrite an unchanged file")
        self.assertEqual(img.stat().st_mtime_ns, before_mtime)


class TestBackup(RestoreTestCase):
    """M14 + question 4: the backup holds only the managed tags, in one place
    outside the photo library, and never loses the first (true) original."""

    def test_backup_is_small_and_outside_the_roll_folder(self) -> None:
        folder = self.tmp / "190815_Film_伊豆沼_夏 [FINAL] 50%"
        img = self.tiff_roll(folder, name="a [1] 50%off.tif")
        result = self.inject(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        self.assertFalse((folder / fmi.BACKUP_DIR_NAME).exists(), "no backup inside the roll folder")
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["a [1] 50%off.tif", "film-metadata.ini"])
        backup = fmi.backup_path_for(img, self.backups)
        self.assertTrue(backup.is_file(), f"backup missing at {backup}")
        self.assertTrue(fmi.is_within(backup, self.backups))
        self.assertLess(backup.stat().st_size, 4096)

        data = json.loads(backup.read_text(encoding="utf-8"))
        self.assertEqual(data["format_version"], 2)
        allowed = {
            "IFD0:Make", "IFD0:Model", "ExifIFD:ISO", "ExifIFD:LensModel",
            "ExifIFD:DateTimeOriginal", "ExifIFD:CreateDate", "ExifIFD:UserComment",
            "IPTC:Keywords", "XMP-dc:Subject", "XMP-exif:DateTimeDigitized",
        } | set(fmi.SIDE_EFFECT_TAGS)
        entry = data["entries"][0]
        self.assertEqual(entry["before"], {"IFD0:Make": "EPSON"})
        self.assertLessEqual(set(entry["after"]), allowed, "only managed tags are kept")
        self.assertNotIn("SubfileType", json.dumps(data))

    def test_backup_root_inside_the_folder_is_refused(self) -> None:
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        before = img.read_bytes()
        result = self.run_injector(str(folder), "--apply", "--backup-root", str(folder / "bk"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("outside the photo library", result.stdout + result.stderr)
        self.assertEqual(img.read_bytes(), before)
        self.assertFalse((folder / "bk").exists())

    def test_second_run_keeps_the_first_backup(self) -> None:
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        before = self.dump(img)
        self.inject(folder)
        (folder / "film-metadata.ini").write_text(
            INI.replace("iso=200", "iso=400").replace("Kodak Gold 200", "Kodak Pro Image 100"),
            encoding="utf-8",
        )
        self.inject(folder)
        self.assertEqual(str(self.read_tags(img).get("EXIF:ISO")), "400")

        data = json.loads(fmi.backup_path_for(img, self.backups).read_text(encoding="utf-8"))
        self.assertEqual(len(data["entries"]), 2)
        self.assertEqual(data["entries"][0]["before"], {"IFD0:Make": "EPSON"},
                         "the first entry must still hold the true original")

        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_same_file(before, img, "restore after two runs")

    def test_restore_twice_is_a_no_op(self) -> None:
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        self.inject(folder)
        self.restore(folder)
        restored = img.read_bytes()
        result = self.restore(folder)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("changed after this tool wrote it", result.stdout + result.stderr)
        self.assertEqual(img.read_bytes(), restored)

    def test_damaged_backup_fails_loudly_and_touches_nothing(self) -> None:
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        self.inject(folder)
        backup = fmi.backup_path_for(img, self.backups)
        backup.write_text("{not json", encoding="utf-8")
        injected = img.read_bytes()

        result = self.restore(folder)
        self.assertNotEqual(result.returncode, 0, "a failed restore must not exit 0")
        self.assertEqual(img.read_bytes(), injected)

        # ...and a new run does not overwrite that backup either.
        result = self.inject(folder)
        self.assertEqual(backup.read_text(encoding="utf-8"), "{not json")

    def test_interrupted_run_is_still_restorable(self) -> None:
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        before = self.dump(img)
        self.inject(folder)
        # As if the run had been killed between its write and its record.
        backup = fmi.backup_path_for(img, self.backups)
        data = json.loads(backup.read_text(encoding="utf-8"))
        data["entries"][-1]["status"] = "pending"
        del data["entries"][-1]["after"]
        backup.write_text(json.dumps(data), encoding="utf-8")

        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_same_file(before, img, "restore of an interrupted run")

    def test_restore_puts_back_spaces_exactly(self) -> None:
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        # The Frontier's blank date, and values with leading/trailing spaces
        # in tags the run rewrites.
        fmi.run_exiftool_with_args_file(
            ["-overwrite_original", "-EXIF:DateTimeOriginal#^=    :  :     :  :  ",
             "-EXIF:Model#^=  QSS-32_33  ", "-EXIF:UserComment#^=  old\tnote  ", str(img)],
        )
        before = self.dump(img)
        self.assertEqual(before["ExifIFD:DateTimeOriginal"], "    :  :     :  :  ")
        self.assertTrue(before["IFD0:Model"].startswith("  QSS"))  # ExifTool drops trailing spaces
        (folder / "film-metadata.ini").write_text(INI + "camera_model=F3\n", encoding="utf-8")
        self.inject(folder)
        self.restore(folder)
        self.assert_same_file(before, img, "values with leading/trailing spaces")


class TestFileDates(RestoreTestCase):
    """M1: every write moved the file's modified date to 'now', and the
    restore did not give it back. For most scans it is the only scan date."""

    def test_apply_and_restore_keep_the_modified_date(self) -> None:
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        os.utime(img, ns=(1_488_000_000_123_456_789,) * 2)  # 2017-02-25, sub-second
        old = img.stat().st_mtime_ns  # as the file system stores it (NTFS: 100 ns)

        self.inject(folder)
        self.assertEqual(self.read_tags(img).get("EXIF:Make"), "Olympus")
        self.assertEqual(img.stat().st_mtime_ns, old, "--apply must keep the modified date")

        self.restore(folder)
        self.assertEqual(self.read_tags(img).get("EXIF:Make"), "EPSON")
        self.assertEqual(img.stat().st_mtime_ns, old, "--restore must keep the modified date")


class TestLegacyBackup(RestoreTestCase):
    """Migration: --restore still reads a v1.0.0 backup (a full ExifTool dump
    inside the roll folder), but now only for the managed tags."""

    def test_old_in_folder_backup_is_restored_without_breaking_the_tiff(self) -> None:
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder, pages=((64, 48, 0), (16, 12, 1), (64, 48, 4)))
        before = self.dump(img)
        pixels_before = read_tiff_pages(img)

        # The v1.0.0 backup: `exiftool -j -G -b -a`, in the roll folder.
        legacy_dir = folder / fmi.BACKUP_DIR_NAME
        legacy_dir.mkdir()
        dump = fmi.run_exiftool_with_args_file(["-j", "-G", "-b", "-a", str(img)])
        (legacy_dir / f"{img.name}.exif-backup.json").write_text(dump.stdout, encoding="utf-8")
        # ...and what the v1.0.0 injection wrote.
        self.set_tags(img, **{"EXIF:Make": "Olympus", "EXIF:Model": "Pen-F", "EXIF:ISO": "200",
                              "EXIF:UserComment": "Film: Kodak Gold 200 | Scanner: EPSON",
                              "IPTC:Keywords": "Kodak Gold 200", "XMP-dc:Subject": "Kodak Gold 200"})

        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Total images restored: 1", result.stdout + result.stderr)
        self.assertEqual(read_tiff_pages(img), pixels_before)
        self.assert_same_file(before, img, "restore from a v1.0.0 backup")


class TestHostilePaths(RestoreTestCase):
    def test_long_path(self) -> None:
        folder = self.tmp / ("L" * 110) / ("190815_Film_伊豆沼_夏 [FINAL] 50% " + "o" * 90)
        img = self.tiff_roll(folder, name="a [1] 50%off " + "n" * 40 + ".tif")
        self.assertGreater(len(str(img)), 260)
        before = self.dump(img)
        result = self.inject(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.read_tags(img).get("EXIF:Make"), "Olympus")
        self.assertTrue(fmi.backup_path_for(img, self.backups).is_file())
        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_same_file(before, img, "long path")


def raw_value(path: Path, tag: str) -> bytes:
    """A tag's value exactly as stored (`exiftool -b`), list items joined by \x1f."""
    result = subprocess.run(
        ["exiftool", "-b", "-sep", "\x1f", f"-{tag}", str(path)],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
    )
    return result.stdout


def write_exact(path: Path, *args: str) -> None:
    fmi.run_exiftool_with_args_file(["-overwrite_original", "-P", *args, str(path)])


class TestExactValues(RestoreTestCase):
    """Fix pass B1: values that are not valid UTF-8 came back as the text
    "base64:...", and TRUE/true/false came back as True/False, while the
    restore said "restored"."""

    def check(self, img: Path, tags: List[str]) -> None:
        folder = img.parent
        before = {t: raw_value(img, t) for t in tags}
        self.assertTrue(all(before.values()), before)
        result = self.inject(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual({t: raw_value(img, t) for t in tags}, before)

    def test_latin1_make_and_model(self) -> None:
        folder = self.tmp / "roll"
        img = self.make_image(folder / "r.jpg")
        write_exact(img, "-charset", "exif=latin", "-IFD0:Make=Café Scan", "-IFD0:Model=Modèle 1")
        self.assertEqual(raw_value(img, "IFD0:Make"), "Café Scan".encode("latin-1"))
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        self.check(img, ["IFD0:Make", "IFD0:Model"])

    def test_values_that_look_like_booleans_numbers_or_base64(self) -> None:
        folder = self.tmp / "roll"
        img = self.make_image(folder / "r.jpg")
        words = ["TRUE", "true", "False", "1.50", "1e5", "007", "base64:QUJD", " lead"]
        write_exact(img, "-IFD0:Make=TRUE", "-IFD0:Model=1.50",
                    *[f"-IPTC:Keywords={w}" for w in words], *[f"-XMP-dc:Subject={w}" for w in words])
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        self.check(img, ["IFD0:Make", "IFD0:Model", "IPTC:Keywords", "XMP-dc:Subject"])

    def test_long_iptc_keyword_from_another_program(self) -> None:
        folder = self.tmp / "roll"
        img = self.make_image(folder / "r.jpg")
        write_exact(img, "-m", "-IPTC:Keywords=" + "K" * 80, "-IPTC:Keywords=short")
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        self.check(img, ["IPTC:Keywords"])

    def test_usercomment_that_cannot_be_written_back_blocks_the_image(self) -> None:
        # A UserComment in Shift-JIS with an undefined character code: ExifTool
        # reads it as bytes and cannot write it back as it was.
        folder = self.tmp / "roll"
        img = self.make_image(folder / "r.jpg")
        write_exact(img, "-ExifIFD:UserComment=XXXXXXXXXX")
        raw = img.read_bytes()
        old = b"ASCII\x00\x00\x00XXXXXXXXXX"
        self.assertEqual(raw.count(old), 1)
        img.write_bytes(raw.replace(old, b"\x00" * 8 + "写真屋さん".encode("shift_jis")))
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        before = img.read_bytes()

        result = self.inject(folder)
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ExifIFD:UserComment", output)
        self.assertIn("could not write it back exactly", output)
        self.assertEqual(img.read_bytes(), before, "the image must not be changed")


class TestImageIdentity(RestoreTestCase):
    """Fix pass B2: the restore found a backup by file name only, so files
    renamed onto each other's names got each other's original values."""

    def swapped_roll(self) -> Tuple[Path, Path, Path, bytes, bytes]:
        folder = self.tmp / "roll"
        a = self.tiff_roll(folder, name="a.tif", seed=1)
        b = self.tiff_roll(folder, name="b.tif", seed=2)
        write_exact(a, "-IFD0:Make=SCANNER A")
        write_exact(b, "-IFD0:Make=SCANNER B")
        self.inject(folder)
        a.rename(folder / "t.tif")
        b.rename(a)
        (folder / "t.tif").rename(b)
        return folder, a, b, a.read_bytes(), b.read_bytes()

    def test_files_swapped_after_the_run_are_refused(self) -> None:
        folder, a, b, a_bytes, b_bytes = self.swapped_roll()
        result = self.restore(folder)
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("were made on other image data", output)
        self.assertEqual(a.read_bytes(), a_bytes, "a swapped file must not be touched")
        self.assertEqual(b.read_bytes(), b_bytes)

    def test_files_swapped_back_restore_normally(self) -> None:
        folder, a, b, _, _ = self.swapped_roll()
        a.rename(folder / "t.tif")
        b.rename(a)
        (folder / "t.tif").rename(b)
        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.read_tags(a).get("EXIF:Make"), "SCANNER A")
        self.assertEqual(self.read_tags(b).get("EXIF:Make"), "SCANNER B")

    def test_renamed_file_is_left_and_named(self) -> None:
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        self.inject(folder)
        img.rename(folder / "renamed.tif")
        injected = (folder / "renamed.tif").read_bytes()
        result = self.restore(folder)
        self.assertIn("Backup without its image", result.stdout + result.stderr)
        self.assertEqual((folder / "renamed.tif").read_bytes(), injected)


class TestConcurrentRuns(RestoreTestCase):
    """Fix pass m1: two runs at once on the same image could delete its backup."""

    def test_an_image_locked_by_another_run_is_left_alone(self) -> None:
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        before = img.read_bytes()
        backup = fmi.backup_path_for(img, self.backups)
        with fmi._image_lock(backup):
            result = self.inject(folder)
            with self.assertRaises(fmi.BackupBusy):
                with fmi._image_lock(backup):
                    pass
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("another run is working on this image", output)
        self.assertEqual(img.read_bytes(), before)
        # The lock is gone with its holder: the next run works.
        result = self.inject(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(backup.is_file())
        self.assertFalse(backup.with_name(backup.name + ".lock").exists())


class TestRestoreFollowUps(RestoreTestCase):
    """Fix pass minors about the restore and the backup."""

    def test_a_tag_left_once_is_restored_once_the_other_change_is_undone(self) -> None:  # m2
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        self.inject(folder)
        self.set_tags(img, **{"EXIF:Make": "Leica"})
        result = self.restore(folder)
        self.assertIn("IFD0:Make was changed after this tool wrote it", result.stdout + result.stderr)
        self.assertEqual(self.read_tags(img).get("EXIF:Make"), "Leica")
        self.set_tags(img, **{"EXIF:Make": "Olympus"})  # the other change is undone
        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.read_tags(img).get("EXIF:Make"), "EPSON")

    def test_edit_after_an_interrupted_run_is_not_taken_for_the_runs(self) -> None:  # m4
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        original = img.read_bytes()
        self.inject(folder)
        backup = fmi.backup_path_for(img, self.backups)
        data = json.loads(backup.read_text(encoding="utf-8"))
        data["entries"][-1]["status"] = "pending"
        del data["entries"][-1]["after"]
        backup.write_text(json.dumps(data), encoding="utf-8")
        img.write_bytes(original)  # the image write never happened...
        self.set_tags(img, **{"EXIF:Make": "Leica"})  # ...and another program edits it
        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.read_tags(img).get("EXIF:Make"), "Leica")

    def test_damaged_entry_is_refused_without_a_traceback(self) -> None:  # m9
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        self.inject(folder)
        backup = fmi.backup_path_for(img, self.backups)
        data = json.loads(backup.read_text(encoding="utf-8"))
        del data["entries"][0]["before"]
        backup.write_text(json.dumps(data), encoding="utf-8")
        injected = img.read_bytes()
        # A run with something to write must not touch the image either.
        (folder / "film-metadata.ini").write_text(INI.replace("iso=200", "iso=800"), encoding="utf-8")
        for run in (self.restore, self.inject):
            result = run(folder)
            output = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Traceback", output)
            self.assertIn("Damaged or unknown backup file", output)
            self.assertEqual(img.read_bytes(), injected)

    def test_no_backup_found_is_reported(self) -> None:  # m3
        folder = self.tmp / "roll"
        self.tiff_roll(folder)
        self.inject(folder)
        result = self.run_injector(str(folder), "--restore", "--backup-root", str(self.tmp / "elsewhere"))
        self.assertIn("No backup found under", result.stdout + result.stderr)

    def test_small_date_drift_is_put_back_on_a_full_restore(self) -> None:  # m10
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        original = img.stat().st_mtime_ns
        self.inject(folder)
        st = img.stat()
        os.utime(img, ns=(st.st_atime_ns, original + 4_000))  # 4 microseconds off
        self.restore(folder)
        self.assertEqual(img.stat().st_mtime_ns, original)

    def test_backup_root_given_with_a_long_path_prefix_is_still_refused(self) -> None:  # m5
        if os.name != "nt":
            self.skipTest("Windows path prefix")
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        before = img.read_bytes()
        root = "\\\\?\\" + str(folder / "bk")
        result = self.run_injector(str(folder), "--apply", "--backup-root", root)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("outside the photo library", result.stdout + result.stderr)
        self.assertEqual(img.read_bytes(), before)

    def test_backup_root_through_a_junction_is_still_refused(self) -> None:  # m5
        if os.name != "nt":
            self.skipTest("Windows junction")
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        (folder / "bk").mkdir()
        link = self.tmp / "link-to-bk"
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(folder / "bk")],
                              stdin=subprocess.DEVNULL, capture_output=True)
        if made.returncode != 0:
            self.skipTest("cannot make a junction here")
        self.addCleanup(lambda: os.rmdir(link))
        before = img.read_bytes()
        result = self.run_injector(str(folder), "--apply", "--backup-root", str(link))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("outside the photo library", result.stdout + result.stderr)
        self.assertEqual(img.read_bytes(), before)


def make_tiff_exif_per_page(path: Path, exif_per_page: List[List[Tuple[int, int, Any]]]) -> None:
    """Little-endian TIFF, one 8x8 RGB strip per page, each page with its own ExifIFD."""
    out = bytearray(b"II*\0" + struct.pack("<I", 0))
    pix = bytes(range(192))
    layout = []
    for i, exif in enumerate(exif_per_page):
        data_off = len(out)
        out += pix
        entries_exif = []
        for tag, typ, value in exif:
            if typ == 2:
                raw = value.encode() + b"\0"
                voff = len(out)
                out += raw + (b"\0" if len(raw) % 2 else b"")
                entries_exif.append((tag, 2, len(raw), voff))
            else:
                entries_exif.append((tag, 3, 1, value))
        exif_off = len(out)
        out += struct.pack("<H", len(entries_exif))
        for entry in sorted(entries_exif):
            out += struct.pack("<HHII", *entry)
        out += struct.pack("<I", 0)
        bps_off = len(out)
        out += struct.pack("<HHH", 8, 8, 8)
        entries = [(254, 4, 1, 0 if i == 0 else 2), (256, 3, 1, 8), (257, 3, 1, 8), (258, 3, 3, bps_off),
                   (259, 3, 1, 1), (262, 3, 1, 2), (273, 4, 1, data_off), (277, 3, 1, 3), (278, 3, 1, 8),
                   (279, 4, 1, 192), (34665, 4, 1, exif_off)]
        ifd_off = len(out)
        out += struct.pack("<H", len(entries))
        for entry in entries:
            out += struct.pack("<HHII", *entry)
        layout.append((ifd_off, len(out)))
        out += struct.pack("<I", 0)
    struct.pack_into("<I", out, 4, layout[0][0])
    for (_, pos), (nxt, _) in zip(layout, layout[1:]):
        struct.pack_into("<I", out, pos, nxt)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))


def patch_bytes(path: Path, old: bytes, new: bytes) -> None:
    raw = path.read_bytes()
    assert raw.count(old) == 1 and len(old) == len(new), (old, raw.count(old))
    path.write_bytes(raw.replace(old, new))


class TestDollarAndAt(RestoreTestCase):
    """Fix pass 2, B1: the restore wrote its arguments as #[CSTR] lines, and
    ExifTool 13.59 keeps a backslash before $ and @ there: a path with $ or @
    could not be restored at all ("File not found"), and a value with them
    came back with a backslash before the $ or the @."""

    def test_paths_and_values_with_dollar_at_percent_hash_quotes_and_japanese(self) -> None:
        folder = self.tmp / "180823_FilmBW_P3200@6400 US$5 %d #1 'q' 伊豆沼"
        img = self.tiff_roll(folder, name="a@b $5 %f #2 'x'.tif")
        write_exact(img, "-IFD0:Make#^=Scan@Home $5", "-IFD0:Model#^=a\\b \"q\" %d #x 日本 ",
                    "-IPTC:Keywords#^=@home", "-IPTC:Keywords#^=$5 film", "-IPTC:Keywords#^=back\\slash",
                    "-XMP-dc:Subject#^=@home")
        value_file = self.tmp / "uc.txt"
        value_file.write_bytes("line1\r\nUS$5 @x\t".encode("utf-8"))
        write_exact(img, f"-ExifIFD:UserComment#<={value_file}")
        (folder / "film-metadata.ini").write_text(INI.replace("notes=trip", "notes=US$5 @home 100% #3"),
                                                  encoding="utf-8")
        tags = ["IFD0:Make", "IFD0:Model", "IPTC:Keywords", "XMP-dc:Subject", "ExifIFD:UserComment"]
        before = {t: raw_value(img, t) for t in tags}
        dump_before = self.dump(img)

        result = self.inject(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("US$5 @home 100% #3", str(self.read_tags(img).get("EXIF:UserComment")))
        self.assertTrue(fmi.backup_path_for(img, self.backups).is_file())

        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual({t: raw_value(img, t) for t in tags}, before)
        self.assert_same_file(dump_before, img, "path and values with $ @ % # quotes")

        result = self.restore(folder)  # nothing left, nothing taken for another program's edit
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("changed after this tool wrote it", result.stdout + result.stderr)

    def test_percent_in_temp_only_matters_for_value_files(self) -> None:
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        self.inject(folder)
        temp = self.tmp / "temp 100%"
        temp.mkdir()
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "TEMP": str(temp), "TMP": str(temp)}
        result = subprocess.run(
            [sys.executable, str(fmi.__file__), str(folder), "--restore", "--backup-root", str(self.backups)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=300,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.read_tags(img).get("EXIF:Make"), "EPSON")


def lossless_recompress(path: Path) -> None:
    """Rewrite a TIFF with Deflate, keeping every page's pixels and the metadata."""
    import tifffile
    with tifffile.TiffFile(str(path)) as tif:
        pages = [(p.asarray(), int(p.subfiletype)) for p in tif.pages]
    new = path.with_name("recompressed.tif")
    with tifffile.TiffWriter(str(new)) as writer:
        for pixels, subfile in pages:
            writer.write(pixels, photometric="minisblack", compression="zlib", subfiletype=subfile,
                         metadata=None)
    fmi.run_exiftool_with_args_file(["-overwrite_original", "-P", "-tagsFromFile", str(path),
                                     "-all:all", "-unsafe", str(new)])
    os.replace(new, path)


@unittest.skipUnless(importlib.util.find_spec("tifffile") is not None, "tifffile not installed")
class TestRecompressedTiff(RestoreTestCase):
    """Fix pass 2, B2: after run 1, a lossless recompression and run 2, the
    restore undid only run 2 (run 1's values stayed, "restored", exit 0) and
    closed run 1 for good. A TIFF is now recognised by page 1's pixels."""

    MANAGED = ["EXIF:Make", "EXIF:Model", "EXIF:ISO", "EXIF:LensModel", "EXIF:DateTimeOriginal",
               "EXIF:UserComment", "IPTC:Keywords", "XMP:Subject"]

    def check(self, steps: str) -> None:
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        original = {t: self.read_tags(img).get(t) for t in self.MANAGED}
        before_hash = self.read_tags(img).get("File:ImageDataHash")
        run = 0
        for step in steps:
            if step == "r":
                run += 1
                ini = INI.replace("iso=200", f"iso={200 * run}").replace("Kodak Gold 200", f"Film {run}")
                (folder / "film-metadata.ini").write_text(ini, encoding="utf-8")
                result = self.inject(folder)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            else:
                lossless_recompress(img)
        self.assertNotEqual(self.read_tags(img).get("EXIF:Make"), original["EXIF:Make"])
        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual({t: self.read_tags(img).get(t) for t in self.MANAGED}, original)
        del before_hash

    def test_run_compress_run_restore(self) -> None:
        self.check("rcr")

    def test_run_compress_run_compress_run_restore(self) -> None:
        self.check("rcrcr")

    def test_swapped_tiffs_are_still_refused(self) -> None:
        folder = self.tmp / "roll"
        a = self.tiff_roll(folder, name="a.tif", seed=1)
        b = self.tiff_roll(folder, name="b.tif", seed=2)
        self.inject(folder)
        lossless_recompress(a)
        lossless_recompress(b)
        a.rename(folder / "t.tif")
        b.rename(a)
        (folder / "t.tif").rename(b)
        a_bytes, b_bytes = a.read_bytes(), b.read_bytes()
        result = self.restore(folder)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((a.read_bytes(), b.read_bytes()), (a_bytes, b_bytes))


class TestExifBlockOnEveryPage(RestoreTestCase):
    """Fix pass 2, B3: ExifTool's JSON keeps one value per tag and group, so
    a TIFF with an EXIF block on every page was backed up with one page's
    value, and the restore wrote it into every page. Such a file is refused."""

    def check(self, exif_per_page) -> None:
        folder = self.tmp / "roll"
        img = folder / "a.tif"
        make_tiff_exif_per_page(img, exif_per_page)
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        before = img.read_bytes()
        result = self.inject(folder, "--scanner-threshold", "2100-01-01")
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("EXIF block on 2 pages", output)
        self.assertEqual(img.read_bytes(), before, "the file must not be changed")

    def test_date_on_both_pages(self) -> None:
        self.check([[(0x9003, 2, "2001:01:01 10:00:00")], [(0x9003, 2, "2001:01:02 10:00:00")]])

    def test_only_unmanaged_tags_on_both_pages(self) -> None:
        self.check([[(0xA001, 3, 1)], [(0xA001, 3, 1)]])


class TestFixPass2Minors(RestoreTestCase):
    def test_xmp_toolkit_that_is_not_utf8_blocks_the_image(self) -> None:  # m1
        folder = self.tmp / "roll"
        img = self.make_image(folder / "r.jpg")
        write_exact(img, "-XMP-x:XMPToolkit=KKKKKKKK", "-XMP-dc:Subject=keep")
        patch_bytes(img, b"KKKKKKKK", "Café Kit".encode("latin-1"))
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        before = img.read_bytes()
        result = self.inject(folder)
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("XMP-x:XMPToolkit", output)
        self.assertEqual(img.read_bytes(), before)

    def test_interrupted_run_with_a_cut_value_is_named(self) -> None:  # m3
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        long_film = "F" * 80  # the IPTC keyword is cut to 64 bytes on write
        (folder / "film-metadata.ini").write_text(f"film={long_film}\n", encoding="utf-8")
        self.inject(folder)
        backup = fmi.backup_path_for(img, self.backups)
        data = json.loads(backup.read_text(encoding="utf-8"))
        data["entries"][-1]["status"] = "pending"
        del data["entries"][-1]["after"]
        backup.write_text(json.dumps(data), encoding="utf-8")
        result = self.restore(folder)
        output = result.stdout + result.stderr
        self.assertIn("IPTC:Keywords holds neither its value from before", output)


class TestMenuBackupRoot(unittest.TestCase):
    """The menu offers the backup folder and passes it on."""

    def setUp(self) -> None:
        import importlib.util
        import shutil
        import tempfile
        if importlib.util.find_spec("rich") is None:
            self.skipTest("rich not installed")
        self.tmp = Path(tempfile.mkdtemp(prefix="fmi-menu-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_backup_root_is_passed_and_must_be_outside_the_folder(self) -> None:
        import film_metadata_menu as menu

        args = menu.build_args({"path": "D:/2017", "backup_root": "E:/fmi-backups"}, apply=True)
        self.assertEqual(args[-2:], ["--backup-root", "E:/fmi-backups"])

        cfg = menu.ConfigManager.__new__(menu.ConfigManager)
        cfg.config = menu.MenuConfig()
        cfg.config_path = self.tmp / "config.json"
        folder = self.tmp / "roll"
        answers = iter([str(folder / "bk"), str(self.tmp / "bk")])
        original = menu.ask
        menu.ask = lambda p, d=None: next(answers)
        try:
            chosen = menu.ask_backup_root(cfg, folder)
        finally:
            menu.ask = original
        self.assertEqual(chosen, str(self.tmp / "bk"), "a folder inside the roll must be refused")
        self.assertEqual(cfg.config.backup_root, str(self.tmp / "bk"), "the choice is kept")


class TestBackupPath(unittest.TestCase):
    """Pure function: where a backup goes."""

    def test_mirrors_the_image_path(self) -> None:
        root = Path("E:/fmi-backups")
        if os.name == "nt":
            self.assertEqual(
                fmi.backup_path_for(Path(r"d:\2017\170401_Film4 [x] 50%\a.jpg"), root),
                root / "D" / "2017" / "170401_Film4 [x] 50%" / ("a.jpg" + fmi.BACKUP_SUFFIX),
            )
            self.assertEqual(
                fmi.backup_path_for(Path(r"\\nas\photos\2017\a.tif"), root),
                root / "UNC" / "nas" / "photos" / "2017" / ("a.tif" + fmi.BACKUP_SUFFIX),
            )
        else:
            self.assertEqual(
                fmi.backup_path_for(Path("/photos/2017/a.jpg"), root),
                root / "photos" / "2017" / ("a.jpg" + fmi.BACKUP_SUFFIX),
            )

    def test_is_within(self) -> None:
        self.assertTrue(fmi.is_within(Path("D:/2017/roll/bk"), Path("D:/2017")))
        self.assertTrue(fmi.is_within(Path("D:/2017"), Path("D:/2017")))
        self.assertFalse(fmi.is_within(Path("E:/bk"), Path("D:/2017")))
        self.assertFalse(fmi.is_within(Path("D:/2017b"), Path("D:/2017")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
