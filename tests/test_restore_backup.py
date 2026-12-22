#!/usr/bin/env python3
"""
Regression tests for the restore and the backup (v1.1.0).

The same end-to-end style as test_injector.py: real files, the script run as a
subprocess, the result read back with ExifTool. Metadata files are INI, so
these tests also run where PyYAML is not installed.

The multi-page TIFFs are built byte by byte below (uncompressed, 8-bit gray),
and the same small parser reads each page's pixels back. The script writes a
TIFF only with the hash of its pixels, so the tests that write TIFFs need
tifffile and skip themselves without it.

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
        if importlib.util.find_spec("tifffile") is None:
            # The script writes a TIFF only with the hash of its pixels.
            self.skipTest("tifffile not installed")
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
        self.assertEqual(data["format_version"], fmi.BACKUP_FORMAT_VERSION)
        allowed = {
            "IFD0:Make", "IFD0:Model", "ExifIFD:ISO", "ExifIFD:LensModel",
            "ExifIFD:DateTimeOriginal", "ExifIFD:CreateDate", "ExifIFD:UserComment",
            "IPTC:Keywords", "IPTC:CodedCharacterSet", "XMP-dc:Subject", "XMP-exif:DateTimeDigitized",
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


def record_a_cut_keyword(backup: Path) -> None:
    """
    Turn a done run whose film is 64 characters long into the record of a run
    that meant to write 80 and was killed before it recorded its result, as
    1.1.0-dev1 left it when ExifTool cut the IPTC keyword to 64 bytes. (Since
    1.1.0-dev2 no run writes a cut value: ExifTool's warning is a failure.)
    """
    data = json.loads(backup.read_text(encoding="utf-8"))
    entry = data["entries"][-1]
    entry["status"] = "pending"
    del entry["after"]
    assert entry["intended"]["IPTC:Keywords"] == "F" * 64
    entry["intended"]["IPTC:Keywords"] = "F" * 80
    backup.write_text(json.dumps(data), encoding="utf-8")


def write_exact(path: Path, *args: str) -> None:
    fmi.run_exiftool_with_args_file(["-overwrite_original", "-P", *args, str(path)])


class TestExactValues(RestoreTestCase):
    """Fix pass B1: values that are not valid UTF-8 came back as the text
    "base64:...", and TRUE/true/false came back as True/False, while the
    restore said "restored"."""

    def check(self, img: Path, tags: List[str], *options: str) -> None:
        folder = img.parent
        before = {t: raw_value(img, t) for t in tags}
        self.assertTrue(all(before.values()), before)
        result = self.inject(folder, *options)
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
        # Since 1.1.0-dev3 a run adds the film and writes no other keyword, so
        # ExifTool does not cut the long one (I5 of the shape table).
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

        result = self.inject(folder, "--replace-usercomment")
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ExifIFD:UserComment", output)
        self.assertIn("could not write it back exactly", output)
        self.assertEqual(img.read_bytes(), before, "the image must not be changed")
        # Without the flag it is another program's text: left, and the rest is written.
        self.check(img, ["ExifIFD:UserComment"])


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
        # Make holds neither its old value nor the run's: the restore cannot
        # tell another program's edit from a value ExifTool cut, so it leaves
        # it, names it, and (fix pass 3, m3) exits 1: not back to the original.
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("IFD0:Make holds neither", result.stdout + result.stderr)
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

        result = self.inject(folder, "--replace-usercomment")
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
        (folder / "film-metadata.ini").write_text(f"film={'F' * 64}\n", encoding="utf-8")
        self.inject(folder)
        record_a_cut_keyword(fmi.backup_path_for(img, self.backups))
        result = self.restore(folder)
        output = result.stdout + result.stderr
        self.assertIn("IPTC:Keywords holds neither its value from before", output)


HAS_TIFFFILE = importlib.util.find_spec("tifffile") is not None


def tiff_with_blocks(path: Path, pages: List[Dict[str, Any]], e: str = "<") -> None:
    """
    A TIFF (little-endian, or big-endian with e=">"), one 8x8 RGB strip per page, with metadata blocks
    where asked. Per page: "subfile" (its SubfileType), "ifd" [(tag, type, bytes)], "exif" and
    "subifd_exif" [(tag, type, bytes)] (an ExifIFD of the page, or of a
    SubIFD of it), "xmp", "iptc" and "irb" (a Photoshop block) as bytes.
    Types: 2 ASCII, 3 SHORT, 4 LONG, 5 RATIONAL, 7 UNDEFINED.
    """
    out = bytearray((b"II*\0" if e == "<" else b"MM\0*") + struct.pack(e + "I", 0))

    def blob(data: bytes) -> int:
        offset = len(out)
        out.extend(data + (b"\0" if len(data) % 2 else b""))
        return offset

    def ifd(entries: List[Tuple[int, int, int, bytes]]) -> Tuple[int, int]:
        fields = []
        for tag, typ, count, raw in sorted(entries):
            fields.append((tag, typ, count, struct.pack(e + "I", blob(raw)) if len(raw) > 4 else raw.ljust(4, b"\0")))
        offset = len(out)
        out.extend(struct.pack(e + "H", len(fields)))
        for tag, typ, count, raw in fields:
            out.extend(struct.pack(e + "HHI", tag, typ, count) + raw)
        next_at = len(out)
        out.extend(struct.pack(e + "I", 0))
        return offset, next_at

    def field(tag: int, typ: int, raw: bytes) -> Tuple[int, int, int, bytes]:
        return (tag, typ, len(raw) // {3: 2, 4: 4, 5: 8}.get(typ, 1), raw)

    def image(seed: int, subfile: int) -> List[Tuple[int, int, int, bytes]]:
        strip = blob(bytes((seed * 7 + i) % 256 for i in range(192)))
        bps = blob(struct.pack(e + "HHH", 8, 8, 8))
        return [(254, 4, 1, struct.pack(e + "I", subfile)), (256, 3, 1, struct.pack(e + "HH", 8, 0)),
                (257, 3, 1, struct.pack(e + "HH", 8, 0)), (258, 3, 3, struct.pack(e + "I", bps)),
                (259, 3, 1, struct.pack(e + "HH", 1, 0)), (262, 3, 1, struct.pack(e + "HH", 2, 0)),
                (273, 4, 1, struct.pack(e + "I", strip)), (277, 3, 1, struct.pack(e + "HH", 3, 0)),
                (278, 3, 1, struct.pack(e + "HH", 8, 0)), (279, 4, 1, struct.pack(e + "I", 192))]

    links = []
    for i, page in enumerate(pages):
        entries = image(i + 1, page.get("subfile", 0 if i == 0 else 2)) + [field(*f) for f in page.get("ifd", [])]
        if "exif" in page:
            entries.append((34665, 4, 1, struct.pack(e + "I", ifd([field(*f) for f in page["exif"]])[0])))
        if "subifd_exif" in page:
            exif_at = ifd([field(*f) for f in page["subifd_exif"]])[0]
            sub_at = ifd(image(50 + i, 1) + [(34665, 4, 1, struct.pack(e + "I", exif_at))])[0]
            entries.append((330, 4, 1, struct.pack(e + "I", sub_at)))
        for key, tag in (("xmp", 700), ("iptc", 33723), ("irb", 34377)):
            if key in page:
                entries.append(field(tag, 1 if key == "xmp" else 7, page[key]))
        links.append(ifd(entries))
    struct.pack_into(e + "I", out, 4, links[0][0])
    for (_, next_at), (offset, _) in zip(links, links[1:]):
        struct.pack_into(e + "I", out, next_at, offset)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))


def xmp_packet(subject: Optional[str] = None, toolkit: Optional[str] = None) -> bytes:
    tk = f" x:xmptk='{toolkit}'" if toolkit else ""
    subj = f"<dc:subject><rdf:Bag><rdf:li>{subject}</rdf:li></rdf:Bag></dc:subject>" if subject else ""
    return (f"<?xpacket begin='﻿' id='W5M0MpCehiHzreSzNTczkc9d'?><x:xmpmeta xmlns:x='adobe:ns:meta/'{tk}>"
            "<rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'><rdf:Description rdf:about='' "
            f"xmlns:dc='http://purl.org/dc/elements/1.1/'>{subj}</rdf:Description></rdf:RDF></x:xmpmeta>"
            "<?xpacket end='w'?>").encode("utf-8")


def iptc_block(keyword: str) -> bytes:
    def dataset(number: int, data: bytes) -> bytes:
        return bytes([0x1C, 2, number]) + struct.pack(">H", len(data)) + data
    return dataset(0, b"\x00\x04") + dataset(25, keyword.encode("ascii"))


def photoshop_block(*resources: Tuple[int, bytes]) -> bytes:
    return b"".join(b"8BIM" + struct.pack(">H", rid) + b"\0\0" + struct.pack(">I", len(data)) + data
                    + (b"\0" if len(data) % 2 else b"") for rid, data in resources)


DATE_1 = (0x9003, 2, b"2001:01:01 10:00:00\0")
DATE_2 = (0x9003, 2, b"2001:01:02 10:00:00\0")
COLOR_SPACE = (0xA001, 3, struct.pack("<H", 1))
MAKE_EPSON = (0x010F, 2, b"EPSON\0")


@unittest.skipUnless(HAS_TIFFFILE, "tifffile not installed (a TIFF is written only with its pixel identity)")
class TestFixPass3BlockShapes(RestoreTestCase):
    """Fix pass 3, B1/B2: a TIFF whose EXIF, XMP or IPTC is not in IFD0 (on a
    later page, in a SubIFD, inside the Photoshop block) was written: ExifTool
    added a second block in IFD0, "Applied", exit 0, and every later restore
    refused the file (or lost the IPTC2 keyword). Such files are refused
    before anything is written, with the reason."""

    SHAPES = {
        "exif_page2_only_date": ([{"ifd": [MAKE_EPSON]}, {"exif": [DATE_2]}], "EXIF block in IFD1"),
        "exif_page2_only_unmanaged": ([{"ifd": [MAKE_EPSON]}, {"exif": [COLOR_SPACE]}], "EXIF block in IFD1"),
        "subifd_exif_only": ([{"ifd": [MAKE_EPSON], "subifd_exif": [DATE_2]}], "EXIF block in IFD0.SubIFD0"),
        "subifd_exif_plus_page1": ([{"exif": [DATE_1], "subifd_exif": [COLOR_SPACE]}], "IFD0.SubIFD0"),
        "xmp_page2_only": ([{}, {"xmp": xmp_packet("two", "TK2")}], "XMP packet in IFD1"),
        "xmp_page2_and_empty_page1": ([{"xmp": xmp_packet()}, {"xmp": xmp_packet("two", "TK2")}],
                                      "XMP packet in IFD1"),
        "xmp_in_photoshop_block": ([{"exif": [DATE_1], "irb": photoshop_block((0x0424, xmp_packet("ps", "PSTK")))}],
                                   "XMP inside the Photoshop block"),
        "xmp_ifd0_no_subject_and_photoshop_subject": (
            [{"exif": [DATE_1], "xmp": xmp_packet(), "irb": photoshop_block((0x0424, xmp_packet("two", "TK2")))}],
            "XMP inside the Photoshop block"),
        "iptc_only_in_photoshop_block": ([{"exif": [DATE_1], "irb": photoshop_block((0x0404, iptc_block("ps")))}],
                                         "IPTC block inside the Photoshop block"),
        "iptc_on_both_pages": ([{"iptc": iptc_block("one")}, {"iptc": iptc_block("two")}], "IPTC block in IFD1"),
    }

    def check_refused(self, name: str) -> None:
        pages, reason = self.SHAPES[name]
        folder = self.tmp / name
        img = folder / "a.tif"
        tiff_with_blocks(img, pages)
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        before = img.read_bytes()
        result = self.inject(folder, "--scanner-threshold", "2100-01-01")
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn(reason, output)
        self.assertNotIn("Applied:", output)
        self.assertEqual(img.read_bytes(), before, f"{name}: the file must not be changed")
        self.assertFalse(fmi.backup_path_for(img, self.backups).exists(), "nothing changed, nothing recorded")
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["a.tif", "film-metadata.ini"])

    def test_exif_page2_only_date(self) -> None:
        self.check_refused("exif_page2_only_date")

    def test_exif_page2_only_unmanaged(self) -> None:
        self.check_refused("exif_page2_only_unmanaged")

    def test_subifd_exif_only(self) -> None:
        self.check_refused("subifd_exif_only")

    def test_subifd_exif_plus_page1(self) -> None:
        self.check_refused("subifd_exif_plus_page1")

    def test_xmp_page2_only(self) -> None:
        self.check_refused("xmp_page2_only")

    def test_xmp_page2_and_empty_page1(self) -> None:
        self.check_refused("xmp_page2_and_empty_page1")

    def test_xmp_in_photoshop_block(self) -> None:
        self.check_refused("xmp_in_photoshop_block")

    def test_xmp_ifd0_no_subject_and_photoshop_subject(self) -> None:
        self.check_refused("xmp_ifd0_no_subject_and_photoshop_subject")

    def test_iptc_only_in_photoshop_block(self) -> None:  # B2
        self.check_refused("iptc_only_in_photoshop_block")

    def test_iptc_on_both_pages(self) -> None:  # B2
        self.check_refused("iptc_on_both_pages")

    def test_iptc_copy_in_photoshop_block_still_restores(self) -> None:
        """The library's two-IPTC-block TIFF: IFD0's IPTC block and the same
        bytes again in the Photoshop block. ExifTool writes IPTC into both,
        so the copy (IPTC2) follows the first block, and the restore checks it."""
        folder = self.tmp / "copy"
        img = folder / "a.tif"
        block = iptc_block("one")
        tiff_with_blocks(img, [{"exif": [DATE_1], "iptc": block, "irb": photoshop_block((0x0404, block))}])
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        before = self.dump(img)
        result = self.inject(folder, "--scanner-threshold", "2100-01-01")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tags = fmi.read_tag_snapshot(img)
        self.assertEqual(tags["IPTC:Keywords"], ["one", "Kodak Gold 200"])
        self.assertEqual(tags["IPTC2:Keywords"], tags["IPTC:Keywords"])
        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_same_file(before, img, "IPTC block with its Photoshop copy")

    def test_check_after_the_write_throws_away_a_new_block(self) -> None:
        """The second layer: if ExifTool still adds, moves or duplicates a
        block (the check before the write is made to miss it here), its new
        version is thrown away and the image is not replaced."""
        folder = self.tmp / "after"
        img = folder / "a.tif"
        tiff_with_blocks(img, self.SHAPES["exif_page2_only_date"][0])
        before = img.read_bytes()
        commands = [("-EXIF:Make", "EPSON", "Olympus", "camera_make"),
                    ("-EXIF:DateTimeOriginal", "", "2023:03:01 00:00:00", "date")]
        real = fmi.layout_problem
        calls: List[int] = []

        def misses_the_first(kind: str, blocks: List[Tuple[str, str]]) -> Optional[str]:
            calls.append(1)
            return None if len(calls) == 1 else real(kind, blocks)

        fmi.layout_problem = misses_the_first
        try:
            with self.assertLogs("film_metadata_injector", "ERROR") as logs:
                ok = fmi.backup_and_apply(img, commands, self.backups)
        finally:
            fmi.layout_problem = real
        self.assertFalse(ok)
        self.assertIn("thrown away", "\n".join(logs.output))
        self.assertIn("EXIF block on 2 pages", "\n".join(logs.output))
        self.assertEqual(img.read_bytes(), before, "the image must not be replaced")
        self.assertFalse(fmi.backup_path_for(img, self.backups).exists())
        self.assertEqual([p.name for p in folder.iterdir()], ["a.tif"], "no side file left")


class TestLayoutRules(unittest.TestCase):
    """Pure functions: the shapes accepted, and the changes a write may make."""

    def test_accepted_and_refused_shapes(self) -> None:
        ok = [("IFD0", "EXIF"), ("IFD0", "XMP"), ("IFD0", "IPTC"), ("IFD0", "IRB-IPTC-copy")]
        self.assertIsNone(fmi.layout_problem("tiff", ok))
        self.assertIsNone(fmi.layout_problem("tiff", []))
        for bad in ([("IFD1", "EXIF")], [("IFD0", "EXIF"), ("IFD1", "EXIF")], [("IFD0.SubIFD0", "EXIF")],
                    [("IFD1", "XMP")], [("IFD0", "IRB-XMP")], [("IFD0", "IRB-IPTC")], [("IFD1", "IPTC")]):
            self.assertIsNotNone(fmi.layout_problem("tiff", bad), bad)
        self.assertIsNone(fmi.layout_problem("jpeg", [("APP1", "EXIF"), ("APP1", "XMP"), ("APP13", "IPTC")]))
        self.assertIsNotNone(fmi.layout_problem("jpeg", [("APP1", "EXIF"), ("APP1", "EXIF")]))

    def test_changes_a_write_may_make(self) -> None:
        before = [("IFD0", "EXIF")]
        self.assertIsNone(fmi.layout_change_problem(
            "tiff", before, [("IFD0", "EXIF"), ("IFD0", "XMP"), ("IFD0", "IPTC")]))
        self.assertIn("moved or removed", fmi.layout_change_problem("tiff", before, []))
        self.assertIsNotNone(fmi.layout_change_problem("tiff", [("IFD1", "XMP")], [("IFD0", "XMP")]))
        self.assertIn("added", fmi.layout_change_problem(
            "tiff", [], [("IFD0", "IPTC"), ("IFD0", "IRB-IPTC-copy")]))


class TestFixPass3Restore(RestoreTestCase):
    @unittest.skipUnless(HAS_TIFFFILE, "tifffile not installed")
    def test_a_restore_that_failed_its_check_never_ends_in_exit_0(self) -> None:  # B2
        """IPTC only in the Photoshop block (IPTC2) of a TIFF written by an
        earlier build (the check before the write is switched off here): the
        restore cannot write IPTC2, said so, but the second restore took the
        first one's work for another program's edits, left everything and
        exited 0 with the keyword lost. Now every restore of it exits 1."""
        folder = self.tmp / "roll"
        img = folder / "a.tif"
        tiff_with_blocks(img, [{"exif": [DATE_1], "irb": photoshop_block((0x0404, iptc_block("ps")))}])
        commands = fmi.build_exif_commands({"film": "Kodak Gold 200", "camera_make": "Olympus"},
                                           {})
        saved = {name: getattr(fmi, name, None) for name in ("layout_problem", "iptc2_problem")}
        fmi.layout_problem = lambda kind, blocks: None
        fmi.iptc2_problem = lambda snapshot, layout=None: None
        try:
            self.assertTrue(fmi.backup_and_apply(img, commands, self.backups))
        finally:
            for name, check in saved.items():
                if check is None:
                    delattr(fmi, name)
                else:
                    setattr(fmi, name, check)
        self.assertIn("Kodak Gold 200", raw_value(img, "IPTC2:Keywords").decode("utf-8"))

        for attempt in (1, 2, 3):
            result = self.restore(folder)
            output = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, f"restore {attempt}: {output}")
            self.assertIn("IPTC2", output)
            self.assertNotIn("changed after this tool wrote it", output)

    def test_a_failed_restore_is_not_taken_for_another_programs_edits(self) -> None:  # B2
        """The same with a value no write can bring back (an IPTC2 value put
        into the backup by hand): the first restore fails its check; the next
        ones take what it wrote for its own, try again and fail again."""
        folder = self.tmp / "roll"
        img = self.make_image(folder / "r.jpg")
        self.set_tags(img, **{"EXIF:Make": "NORITSU KOKI"})
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        self.assertEqual(self.inject(folder).returncode, 0)
        backup = fmi.backup_path_for(img, self.backups)
        data = json.loads(backup.read_text(encoding="utf-8"))
        data["entries"][0]["before"]["IPTC2:Keywords"] = "lost"
        backup.write_text(json.dumps(data), encoding="utf-8")

        for attempt in (1, 2, 3):
            result = self.restore(folder)
            output = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, f"restore {attempt}: {output}")
            self.assertIn("did not give back the exact value of: IPTC2:Keywords", output)
            self.assertNotIn("changed after this tool wrote it", output)
            self.assertEqual(self.read_tags(img).get("EXIF:Make"), "NORITSU KOKI")

    def test_interrupted_run_with_a_cut_value_exits_1(self) -> None:  # m3
        folder = self.tmp / "roll"
        img = self.make_image(folder / "r.jpg")
        (folder / "film-metadata.ini").write_text(f"film={'F' * 64}\n", encoding="utf-8")
        self.inject(folder)
        record_a_cut_keyword(fmi.backup_path_for(img, self.backups))
        for _ in range(2):
            result = self.restore(folder)
            output = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, output)
            self.assertIn("not back to its original", output)

    def test_relative_root_and_a_name_with_a_leading_space(self) -> None:  # m4
        folder = self.tmp / "roll"
        spaced = self.make_image(folder / " x.jpg")
        plain = self.make_image(folder / "x.jpg")
        self.set_tags(spaced, **{"EXIF:Make": "SPACED"})
        self.set_tags(plain, **{"EXIF:Make": "PLAIN"})
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        dumps = {p: self.dump(p) for p in (spaced, plain)}

        def run(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, str(fmi.__file__), ".", *args, "--backup-root", str(self.backups)],
                cwd=str(folder), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", errors="replace", env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                timeout=300,
            )

        result = run("--apply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.read_tags(spaced).get("EXIF:Make"), "Olympus")
        self.assertEqual(self.read_tags(plain).get("EXIF:Make"), "Olympus")
        result = run("--restore")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for path, dump in dumps.items():
            self.assert_same_file(dump, path, repr(path.name))

    def test_injected_value_keeps_its_leading_spaces(self) -> None:  # m5
        folder = self.tmp / "roll"
        img = self.make_image(folder / "r.jpg")
        (folder / "film-metadata.ini").write_text(
            'camera_make="  Lead"\ncamera_model=" M"\nfilm="  Film"\n', encoding="utf-8")
        result = self.inject(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(raw_value(img, "IFD0:Make"), b"  Lead")
        self.assertEqual(raw_value(img, "IFD0:Model"), b" M")
        self.assertEqual(raw_value(img, "IPTC:Keywords"), b"  Film")

    def test_side_file_of_a_killed_run_is_removed(self) -> None:
        folder = self.tmp / "roll"
        img = self.make_image(folder / "r.jpg")
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        stale = fmi.write_tmp_path(img)
        stale.write_bytes(b"half a file")
        result = self.inject(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(stale.exists())
        self.assertEqual(self.read_tags(img).get("EXIF:Make"), "Olympus")
        stale.write_bytes(b"half a file")  # the restore removes one too
        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(stale.exists())


@unittest.skipUnless(HAS_TIFFFILE, "tifffile not installed")
class TestFixPass3PixelIdentity(RestoreTestCase):
    def test_planar_separate_tiff_restores_after_a_contiguous_recompress(self) -> None:  # m1
        import numpy
        import tifffile
        folder = self.tmp / "roll"
        img = folder / "planar.tif"
        folder.mkdir(parents=True)
        pixels = (numpy.arange(3 * 16 * 24) % 251).astype("uint8").reshape(3, 16, 24)
        tifffile.imwrite(str(img), pixels, photometric="rgb", planarconfig="separate", metadata=None)
        self.set_tags(img, **{"EXIF:Make": "EPSON"})
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        before = {t: self.read_tags(img).get(t) for t in ("EXIF:Make", "EXIF:Model", "EXIF:ISO", "IPTC:Keywords")}
        self.assertEqual(self.inject(folder).returncode, 0)

        new = folder / "contig.tmp.tif"
        with tifffile.TiffFile(str(img)) as tif:
            contiguous = numpy.moveaxis(tif.pages[0].asarray(), 0, -1)
        tifffile.imwrite(str(new), contiguous, photometric="rgb", planarconfig="contig", compression="zlib",
                         metadata=None)
        fmi.run_exiftool_with_args_file(["-overwrite_original", "-P", "-tagsFromFile", str(img),
                                         "-all:all", "-unsafe", str(new)])
        os.replace(new, img)

        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual({t: self.read_tags(img).get(t) for t in before}, before)

    def test_tiff_without_pixel_identity_is_not_written(self) -> None:  # m2
        folder = self.tmp / "roll"
        img = self.tiff_roll(folder)
        before = img.read_bytes()
        shim = self.tmp / "shim"
        shim.mkdir()
        (shim / "tifffile.py").write_text("raise ImportError('blocked for the test', name='tifffile')\n",
                                          encoding="utf-8")
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(shim)}
        result = subprocess.run(
            [sys.executable, str(fmi.__file__), str(folder), "--apply", "--backup-root", str(self.backups)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=300,
        )
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("pixels of its first page cannot be read", output)
        self.assertIn("recompression", output)
        self.assertEqual(img.read_bytes(), before)


# ---------------------------------------------------------------------------
# Fix pass 4
# ---------------------------------------------------------------------------
PS_SIG = b"Photoshop 3.0\0"
XMP_SIG = b"http://ns.adobe.com/xap/1.0/\0"


def iptc_city(city: str) -> bytes:
    """An IPTC block holding only City (2:90): no keyword, no record version."""
    return bytes([0x1C, 2, 90]) + struct.pack(">H", len(city)) + city.encode("ascii")


def jpeg_with_segments(path: Path, segments: List[Tuple[int, bytes]]) -> Path:
    """The test JPEG with these (marker, payload) segments right after its APP0."""
    from test_injector import TINY_JPEG
    cut = 4 + struct.unpack(">H", TINY_JPEG[4:6])[0]
    segs = b"".join(b"\xff" + bytes([m]) + struct.pack(">H", len(p) + 2) + p for m, p in segments)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(TINY_JPEG[:cut] + segs + TINY_JPEG[cut:])
    return path


class TestFixPass4SecondIptcBlock(RestoreTestCase):
    """Fix-check 3, B1 + m7: the shape check kept only the first IPTC resource
    of a Photoshop block, so a second IPTC block (ExifTool's IPTC2, or a third,
    IPTC3) was not seen; ExifTool wrote the keywords into it too ("Applied",
    exit 0), and no restore could ever take them out again. Such a file is
    now refused before writing, and the check after the write compares every
    block, not one of each kind."""

    JPEG_SHAPES = {
        # checker's k09 j07: two APP13 segments, an XMP segment between them
        "j07_two_app13_apart": [(0xED, PS_SIG + photoshop_block((0x0404, iptc_block("one")))),
                                (0xE1, XMP_SIG + xmp_packet("one", "TK")),
                                (0xED, PS_SIG + photoshop_block((0x0404, iptc_city("Sendai"))))],
        # k09 j09: one APP13 segment with two IPTC resources
        "j09_two_iptc_resources": [(0xED, PS_SIG + photoshop_block((0x0404, iptc_block("one")),
                                                                   (0x0404, iptc_city("Sendai"))))],
        # k09b jb1: the second APP13 after the XMP segment, City only
        "jb1_second_app13_city_only": [(0xED, PS_SIG + photoshop_block((0x0404, iptc_block("one")))),
                                       (0xE1, XMP_SIG + xmp_packet("one", "TK")),
                                       (0xED, PS_SIG + photoshop_block((0x0404, iptc_city("Sendai"))))],
        # k09b jb3: two adjacent APP13 segments
        "jb3_adjacent_app13": [(0xED, PS_SIG + photoshop_block((0x0404, iptc_block("one")))),
                               (0xED, PS_SIG + photoshop_block((0x0404, iptc_city("Sendai"))))],
        # a third IPTC block (IPTC3)
        "three_iptc_resources": [(0xED, PS_SIG + photoshop_block((0x0404, iptc_block("one")),
                                                                 (0x0404, iptc_city("Sendai")),
                                                                 (0x0404, iptc_city("Tokyo"))))],
    }

    def tiff_shapes(self) -> Dict[str, List[Dict[str, Any]]]:
        block = iptc_block("one")
        return {
            # k09b tb1: IFD0's IPTC, its copy in the Photoshop block, and one more there (IPTC3)
            "tb1_copy_plus_city": [{"exif": [DATE_1], "iptc": block,
                                    "irb": photoshop_block((0x0404, block), (0x0404, iptc_city("Sendai")))}],
            # the copy, then two more IPTC resources (IPTC3, IPTC4)
            "copy_plus_two": [{"exif": [DATE_1], "iptc": block,
                               "irb": photoshop_block((0x0404, block), (0x0404, iptc_city("Sendai")),
                                                      (0x0404, iptc_city("Tokyo")))}],
            # the copy twice
            "copy_twice": [{"exif": [DATE_1], "iptc": block,
                            "irb": photoshop_block((0x0404, block), (0x0404, block))}],
        }

    def check_refused(self, folder: Path, img: Path) -> None:
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        before = img.read_bytes()
        result = self.inject(folder, "--scanner-threshold", "2100-01-01")
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("IPTC blocks", output)
        self.assertNotIn("Applied:", output)
        self.assertEqual(img.read_bytes(), before, "the file must not be changed")
        self.assertFalse(fmi.backup_path_for(img, self.backups).exists(), "nothing changed, nothing recorded")
        self.assertEqual(sorted(p.name for p in folder.iterdir()), sorted([img.name, "film-metadata.ini"]))

    def test_jpeg_with_a_second_or_third_iptc_block_is_refused(self) -> None:
        for name, segments in self.JPEG_SHAPES.items():
            with self.subTest(name):
                folder = self.tmp / name
                self.check_refused(folder, jpeg_with_segments(folder / "a.jpg", segments))

    def test_tiff_with_more_than_one_iptc_block_in_its_photoshop_block_is_refused(self) -> None:
        for name, pages in self.tiff_shapes().items():
            with self.subTest(name):
                folder = self.tmp / name
                img = folder / "a.tif"
                tiff_with_blocks(img, pages)
                self.check_refused(folder, img)

    def apply_with_layout_check(self, img: Path, misses: str) -> Tuple[str, str]:
        """backup_and_apply with the check before the write made to miss the
        shape (the first layout_problem call, or every call)."""
        commands = [("-EXIF:Make", "", "Olympus", "camera_make"),
                    ("-IPTC:Keywords=", "one", "Kodak Gold 200", "film")]
        real = fmi.layout_problem
        calls: List[int] = []

        def missing(kind: str, blocks: List[Tuple[str, str]]) -> Optional[str]:
            calls.append(1)
            return None if misses == "every" or len(calls) == 1 else real(kind, blocks)

        fmi.layout_problem = missing
        try:
            with self.assertLogs("film_metadata_injector", "ERROR") as logs:
                result = fmi.backup_and_apply(img, commands, self.backups)
        finally:
            fmi.layout_problem = real
        return result, "\n".join(logs.output)

    def test_check_after_the_write_sees_every_iptc_block(self) -> None:
        for misses, reason in (("first", "2 IPTC blocks"), ("every", "IPTC2")):
            with self.subTest(misses):
                folder = self.tmp / misses
                img = jpeg_with_segments(folder / "a.jpg", self.JPEG_SHAPES["j09_two_iptc_resources"])
                before = img.read_bytes()
                result, output = self.apply_with_layout_check(img, misses)
                self.assertFalse(result)
                self.assertIn("thrown away", output)
                self.assertIn(reason, output)
                self.assertEqual(img.read_bytes(), before, "the image must not be replaced")
                self.assertFalse(fmi.backup_path_for(img, self.backups).exists())
                self.assertEqual([p.name for p in folder.iterdir()], ["a.jpg"], "no side file left")

    def test_parser_and_snapshot_rules(self) -> None:
        img = jpeg_with_segments(self.tmp / "a.jpg", self.JPEG_SHAPES["three_iptc_resources"])
        self.assertEqual(fmi.metadata_layout(img), ("jpeg", [("APP13", "IPTC")] * 3))
        a, c = iptc_city("A"), iptc_city("C")  # fix pass 5: an IPTC resource must hold IPTC datasets
        res = fmi._irb_resources(photoshop_block((0x0404, a), (0x03ED, b"bb"), (0x0404, c)))
        self.assertEqual(res, [(0x0404, a), (0x03ED, b"bb"), (0x0404, c)])
        copy = ("tiff", [("IFD0", "IPTC"), ("IFD0", "IRB-IPTC-copy")])
        same = {"IPTC:Keywords": "k", "IPTC2:Keywords": "k"}
        self.assertIsNone(fmi.iptc2_problem(same, copy))
        self.assertIsNone(fmi.iptc2_problem(same))
        self.assertIn("IPTC2", fmi.iptc2_problem(same, ("jpeg", [("APP13", "IPTC")])))
        self.assertIn("IPTC3", fmi.iptc2_problem({**same, "IPTC3:Keywords": "k"}, copy))
        self.assertIn("3 IPTC blocks", fmi.iptc2_problem({"IPTC:City": "a", "IPTC3:City": "a"}))
        self.assertEqual(fmi._block("IPTC3:Keywords"), "IPTC:")
        self.assertEqual(fmi._block("IPTC2:Keywords"), "IPTC:")
        args = fmi._restore_args(img, {"IPTC3:Keywords": (None, True), "IPTC:Keywords": ("k", True)}, {},
                                 lambda data: self.tmp / "v.bin")
        self.assertFalse(any("IPTC3" in a for a in args), args)


class TestFixPass4SideFile(RestoreTestCase):
    """Fix-check 3, m1 / m3 / m6: the side file's name, the restore through
    it, and another program holding the image open."""

    def test_percent_codes_in_folder_and_file_names(self) -> None:  # m1
        """ExifTool's -o reads %c / %C (a copy number) even in the expanded
        name: the side file landed under another name, the image was not
        written, and the log still said "Applied"."""
        folder = self.tmp / "Roll 100%Color %c %C %d"
        names = ["scan %c.jpg", "b %d %f %E %% %c %C %2c %-c %.3C %+lc.jpg", "100%.jpg", "%.jpg"]
        images = [self.make_image(folder / n) for n in names]
        for img in images:
            self.set_tags(img, **{"EXIF:Make": "NORITSU KOKI"})
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        dumps = {img: self.dump(img) for img in images}
        expected = sorted(names + ["film-metadata.ini"])

        result = self.inject(folder)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertEqual(output.count("Applied:"), len(images), output)
        for img in images:
            self.assertEqual(self.read_tags(img).get("EXIF:Make"), "Olympus", img.name)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), expected, "no side file anywhere")

        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for img, dump in dumps.items():
            self.assert_same_file(dump, img, img.name)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), expected, "no side file anywhere")

    def test_exiftool_success_without_a_side_file_is_a_failure(self) -> None:  # m1
        img = self.make_image(self.tmp / "roll" / "a.jpg")
        before = img.read_bytes()
        real = fmi.apply_exif_commands
        fmi.apply_exif_commands = lambda *a, **k: True  # "ok", but nothing written where asked
        try:
            with self.assertLogs("film_metadata_injector", "ERROR") as logs:
                result = fmi.backup_and_apply(img, [("-EXIF:Make", "", "Olympus", "camera_make")], self.backups)
        finally:
            fmi.apply_exif_commands = real
        self.assertFalse(result)
        self.assertIn("did not write its new version", "\n".join(logs.output))
        self.assertEqual(img.read_bytes(), before)
        self.assertFalse(fmi.backup_path_for(img, self.backups).exists())

    def test_exiftools_own_leftover_does_not_block_a_restore(self) -> None:  # m3
        """A restore killed while ExifTool rewrote the image in place left
        <name>_exiftool_tmp, and every later restore failed with "Temporary
        file already exists". The restore now writes through the side file."""
        folder = self.tmp / "roll"
        img = self.make_image(folder / "r.jpg")
        self.set_tags(img, **{"EXIF:Make": "NORITSU KOKI"})
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        dump = self.dump(img)
        self.assertEqual(self.inject(folder).returncode, 0)
        leftover = folder / (img.name + "_exiftool_tmp")
        leftover.write_bytes(b"half a file")
        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_same_file(dump, img, "restored next to ExifTool's leftover")
        self.assertFalse(fmi.write_tmp_path(img).exists())

    @unittest.skipUnless(os.name == "nt" and HAS_TIFFFILE, "Windows (taskkill) and tifffile")
    def test_a_killed_restore_leaves_the_image_and_the_next_restore_works(self) -> None:  # m3
        """Kill the whole --restore (the injector and its ExifTool) as soon as
        ExifTool starts writing: the image is still the injected version, and
        the next restore puts back the original."""
        import numpy
        import tifffile
        folder = self.tmp / "roll"
        folder.mkdir(parents=True)
        img = folder / "big.tif"
        row = (numpy.arange(5000 * 3) % 251).astype("uint8")
        pixels = (numpy.arange(4000, dtype="uint8")[:, None] + row[None, :]).reshape(4000, 5000, 3)
        tifffile.imwrite(str(img), pixels, photometric="rgb", metadata=None)  # 60 MB
        self.set_tags(img, **{"EXIF:Make": "EPSON"})
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        dump = self.dump(img)
        self.assertEqual(self.inject(folder).returncode, 0)
        injected = img.read_bytes()
        temps = [fmi.write_tmp_path(img), folder / (img.name + "_exiftool_tmp")]

        proc = subprocess.Popen(
            [sys.executable, str(fmi.__file__), str(folder), "--restore", "--backup-root", str(self.backups)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        killed = False
        while proc.poll() is None:
            if any(t.exists() for t in temps):
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                               capture_output=True)
                killed = True
                break
        proc.wait(60)
        if killed:
            self.assertEqual(img.read_bytes(), injected, "a killed restore must not change the image")

        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_same_file(dump, img, "restored after the kill")
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["big.tif", "film-metadata.ini"])

    def hold_while_replacing(self, release_after: Optional[float]):
        """Open the image (as a viewer does: no delete sharing) right before
        the side file is to replace it; let go after release_after seconds."""
        import threading
        real = fmi.read_tag_snapshot
        handles: List[Any] = []

        def reading(path: Path, *args: Any, **kwargs: Any) -> Any:
            out = real(path, *args, **kwargs)
            if str(path).endswith(fmi.WRITE_TMP_SUFFIX) and not handles:
                handles.append(open(str(path)[:-len(fmi.WRITE_TMP_SUFFIX)], "rb"))
                if release_after is not None:
                    threading.Timer(release_after, handles[0].close).start()
            return out

        fmi.read_tag_snapshot = reading

        def undo() -> None:
            fmi.read_tag_snapshot = real
            for h in handles:
                h.close()
        return undo

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_replace_retries_while_another_program_holds_the_image(self) -> None:  # m6
        commands = [("-EXIF:Make", "", "Olympus", "camera_make")]
        img = self.make_image(self.tmp / "roll" / "a.jpg")
        undo = self.hold_while_replacing(release_after=0.3)
        try:
            self.assertEqual(fmi.backup_and_apply(img, commands, self.backups), fmi.APPLIED)
        finally:
            undo()
        self.assertEqual(self.read_tags(img).get("EXIF:Make"), "Olympus")

        other = self.make_image(self.tmp / "roll2" / "b.jpg")
        before = other.read_bytes()
        undo = self.hold_while_replacing(release_after=None)
        try:
            with self.assertLogs("film_metadata_injector", "ERROR") as logs:
                result = fmi.backup_and_apply(other, commands, self.backups)
        finally:
            undo()
        self.assertFalse(result)
        self.assertIn("another program may be holding it open", "\n".join(logs.output))
        self.assertEqual(other.read_bytes(), before, "untouched")
        self.assertFalse(fmi.backup_path_for(other, self.backups).exists())
        self.assertEqual([p.name for p in other.parent.iterdir()], ["b.jpg"], "no side file left")

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_restore_held_open_fails_cleanly_then_works(self) -> None:  # m4 / m6
        folder = self.tmp / "roll"
        img = self.make_image(folder / "r.jpg")
        self.set_tags(img, **{"EXIF:Make": "NORITSU KOKI"})
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        dump = self.dump(img)
        self.assertEqual(self.inject(folder).returncode, 0)
        injected = img.read_bytes()
        backup = fmi.backup_path_for(img, self.backups)
        undo = self.hold_while_replacing(release_after=None)
        try:
            with self.assertLogs("film_metadata_injector", "ERROR"):
                self.assertEqual(fmi.restore_image(img, backup, None), "failed")
        finally:
            undo()
        self.assertEqual(img.read_bytes(), injected, "untouched")
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["film-metadata.ini", "r.jpg"])
        undo = self.hold_while_replacing(release_after=0.3)
        try:
            self.assertEqual(fmi.restore_image(img, backup, None), "restored")
        finally:
            undo()
        self.assert_same_file(dump, img, "restored once the other program let go")


def irb_record(rid: int, data: bytes, typ: bytes = b"8BIM", name: bytes = b"") -> bytes:
    """One Photoshop record of any type, with a Pascal name (padded to even) and even padding."""
    pascal = bytes([len(name)]) + name
    pascal += b"\0" * (len(pascal) % 2)
    return typ + struct.pack(">H", rid) + pascal + struct.pack(">I", len(data)) + data + b"\0" * (len(data) % 2)


# An IPTC block whose first dataset claims 0x2c02 bytes: ExifTool's reader
# shows no IPTC tag of it, its writer still adds the run's keywords.
DAMAGED_IPTC = b"\x1c\x02\x00\x2c\x02\x00\x04" + bytes([0x1C, 2, 25]) + struct.pack(">H", 3) + b"one"
OLD_PS_SIG = b"Adobe_Photoshop2.5:" + b"\0" * 8


def damage_image_data(path: Path, original: Path) -> None:
    """Flip one byte of the image data (not the metadata): a JPEG's scan
    data, a TIFF's first strip (found by the original's strip bytes)."""
    data = bytearray(path.read_bytes())
    if data[:2] == b"\xff\xd8":
        sos = data.rindex(b"\xff\xda")
        start, end = sos + 2 + struct.unpack(">H", data[sos + 2:sos + 4])[0], data.rindex(b"\xff\xd9")
        i = next(k for k in range((start + end) // 2, end) if data[k] not in (0, 0xFE, 0xFF) and data[k - 1] != 0xFF)
    else:
        strip = read_tiff_pages(original)[0][1]
        i = data.find(strip) + len(strip) // 2
    data[i] ^= 0x01
    path.write_bytes(bytes(data))


class TestFixPass5HiddenIptc(RestoreTestCase):
    """Fix-check 4, B1: in three shapes ExifTool writes the run's keywords
    into an IPTC block that its own reader (so the backup, the check after
    the write and the restore) never sees: "Applied", then "Restored", and
    the keywords stay. (a) a rare Photoshop record (PHUT, DCSR, AgHg, MeSa)
    right after the IPTC resource; (b) an old 'Adobe_Photoshop2.5:' APP13
    segment before the 'Photoshop 3.0' one; (c) an IPTC block with a damaged
    dataset length. They are refused before writing now; a second guard
    after the write checks that the run's IPTC values read back."""

    KW = iptc_block("one")
    CITY = iptc_city("Sendai")
    JPEG_SHAPES = {
        # the checker's p01 shapes
        "jA01_iptc_then_MeSa_iptc": ([(0xED, PS_SIG + irb_record(0x0404, KW) + irb_record(0x0404, CITY, b"MeSa"))],
                                     "'MeSa' record"),
        "jA02_iptc_then_PHUT_iptc": ([(0xED, PS_SIG + irb_record(0x0404, KW) + irb_record(0x0404, CITY, b"PHUT"))],
                                     "'PHUT' record"),
        "jA09_iptc_then_MeSa_named": ([(0xED, PS_SIG + irb_record(0x0404, KW)
                                        + irb_record(0x0404, CITY, b"MeSa", b"abc"))], "'MeSa' record"),
        "jE08_old_then_new_header": ([(0xED, OLD_PS_SIG + irb_record(0x0404, CITY)),
                                      (0xED, PS_SIG + irb_record(0x0404, KW))], "Adobe_Photoshop2.5"),
        "jD06_iptc_bad_dataset_length": ([(0xED, PS_SIG + irb_record(0x0404, DAMAGED_IPTC))], "is damaged"),
        "jD07_iptc_bad_length_no_keyword": ([(0xED, PS_SIG + irb_record(0x0404, DAMAGED_IPTC[:7]))], "is damaged"),
        # the checker's random p02 shapes (seed 20261218): an AgHg record after
        # a renamed PHUT one, a flipped dataset length
        "rj024_type": ([(0xED, PS_SIG + bytes.fromhex(
            "3842494d03ed0361626300000010012c000000010001012c0000000100013842494d0404027879000000000f1c02000002"
            "00041c021900036f6e650050485554040400000000000b1c025a000653656e64616900416748670425000000000010000102"
            "030405060708090a0b0c0d0e0f"))], "'PHUT' record"),
        "rj109_flip": ([(0xED, PS_SIG + bytes.fromhex(
            "3842494d03ed016100000010012c000000010001012c0000000100013842494d0404027879000000000f1c02002c020004"
            "1c021900036f6e65003842494d0425000000000010000102030405060708090a0b0c0d0e0f"))], "is damaged"),
    }

    def tiff_shapes(self) -> Dict[str, Tuple[List[Dict[str, Any]], str]]:
        kw = self.KW
        return {
            # p01 tA02: IFD0's IPTC, its Photoshop copy, then a MeSa record holding IPTC
            "tA02_copy_then_MeSa_iptc": ([{"exif": [DATE_1], "iptc": kw, "irb": irb_record(0x0404, kw)
                                           + irb_record(0x0404, self.CITY, b"MeSa")}], "'MeSa' record"),
            # p01 tB01: IFD0's IPTC block with a damaged dataset length
            "tB01_ifd0_iptc_bad_dataset_length": ([{"exif": [DATE_1], "iptc": DAMAGED_IPTC}], "is damaged"),
            # p02 rt007 (seed 20261218): the copy, then an AgHg record holding IPTC
            "rt007_size": ([{"exif": [DATE_1], "iptc": kw, "irb": bytes.fromhex(
                "3842494d03ed0361626300000010012c000000010001012c0000000100013842494d0404027879000000000f1c0200"
                "000200041c021900036f6e650041674867040400000000000b1c025a000653656e646169003842494d042500000000"
                "000d000102030405060708090a0b0c0d0e0f")}], "'AgHg' record"),
        }

    def check_refused(self, folder: Path, img: Path, reason: str) -> None:
        (folder / "film-metadata.ini").write_text(INI, encoding="utf-8")
        before = img.read_bytes()
        result = self.inject(folder, "--scanner-threshold", "2100-01-01")
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn(reason, output)
        self.assertNotIn("Applied:", output)
        self.assertEqual(img.read_bytes(), before, "the file must not be changed")
        self.assertFalse(fmi.backup_path_for(img, self.backups).exists(), "nothing changed, nothing recorded")
        self.assertEqual(sorted(p.name for p in folder.iterdir()), sorted([img.name, "film-metadata.ini"]))
        # The restore refuses such a file too, and leaves it as it is.
        self.assertIsNotNone(fmi.shape_problem(img))

    def test_jpeg_shapes_are_refused_before_writing(self) -> None:
        for name, (segments, reason) in self.JPEG_SHAPES.items():
            with self.subTest(name):
                folder = self.tmp / name
                self.check_refused(folder, jpeg_with_segments(folder / "a.jpg", segments), reason)

    @unittest.skipUnless(HAS_TIFFFILE, "tifffile not installed (a TIFF is written only with its pixel identity)")
    def test_tiff_shapes_are_refused_before_writing(self) -> None:
        for name, (pages, reason) in self.tiff_shapes().items():
            with self.subTest(name):
                folder = self.tmp / name
                img = folder / "a.tif"
                tiff_with_blocks(img, pages)
                self.check_refused(folder, img, reason)

    def apply_without(self, img: Path, check: str) -> Tuple[str, str]:
        """backup_and_apply with one of the checks before the write switched off."""
        commands = [("-EXIF:Make", "", "Olympus", "camera_make"),
                    ("-IPTC:Keywords=", "", "Kodak Gold 200", "film")]
        name, off = {"iptc_damage": ("iptc_damage", lambda data: None),
                     "old_header": ("_PHOTOSHOP_OLD_SIGNATURE", b"\0not a header")}[check]
        real = getattr(fmi, name)
        setattr(fmi, name, off)
        try:
            with self.assertLogs("film_metadata_injector", "ERROR") as logs:
                result = fmi.backup_and_apply(img, commands, self.backups)
        finally:
            setattr(fmi, name, real)
        return result, "\n".join(logs.output)

    def test_check_after_the_write_sees_iptc_that_does_not_read_back(self) -> None:
        for name, check in (("jD06_iptc_bad_dataset_length", "iptc_damage"),
                            ("jE08_old_then_new_header", "old_header")):
            with self.subTest(name):
                folder = self.tmp / name
                img = jpeg_with_segments(folder / "a.jpg", self.JPEG_SHAPES[name][0])
                before = img.read_bytes()
                result, output = self.apply_without(img, check)
                self.assertFalse(result)
                self.assertIn("thrown away", output)
                self.assertIn("IPTC:Keywords does not read back", output)
                self.assertEqual(img.read_bytes(), before, "the image must not be replaced")
                self.assertFalse(fmi.backup_path_for(img, self.backups).exists())
                self.assertEqual([p.name for p in folder.iterdir()], ["a.jpg"], "no side file left")

    def test_iptc_rules(self) -> None:
        version = bytes([0x1C, 2, 0]) + struct.pack(">H", 2) + b"\0\0"  # ApplicationRecordVersion 0: ends in zeros
        self.assertIsNone(fmi.iptc_damage(b""))
        self.assertIsNone(fmi.iptc_damage(version))
        self.assertIsNone(fmi.iptc_damage(version + b"\0\0\0"))  # NUL padding after the last dataset
        self.assertIsNone(fmi.iptc_damage(self.KW + b"\0"))
        extended = bytes([0x1C, 2, 120]) + struct.pack(">H", 0x8002) + struct.pack(">H", 3) + b"abc"
        self.assertIsNone(fmi.iptc_damage(extended))
        self.assertIn("runs past", fmi.iptc_damage(DAMAGED_IPTC))
        self.assertIn("no IPTC dataset", fmi.iptc_damage(self.KW + b"\x01"))
        self.assertIn("no IPTC dataset", fmi.iptc_damage(self.KW + b"\0\x1c"))
        self.assertIn("no IPTC dataset", fmi.iptc_damage(b"zz" + self.KW))
        with self.assertRaises(fmi.LayoutRefused):
            fmi._irb_resources(irb_record(0x0404, self.CITY, b"MeSa") + irb_record(0x0404, self.KW))
        with self.assertRaises(fmi.LayoutRefused):
            fmi._irb_resources(irb_record(0x0404, DAMAGED_IPTC))
        # A record of an unknown type still ends the block (ExifTool refuses to write it).
        self.assertEqual(fmi._irb_resources(irb_record(0x0404, self.KW) + irb_record(0x0404, self.CITY, b"8BIX")),
                         [(0x0404, self.KW)])
        # The read-back rule: exactly what the run meant to write, in every tag it writes.
        long_kw, japanese = "F" * 80, "業務用 100"
        intended = {"IPTC:Keywords": ["Kodak Gold 200", long_kw, japanese], "IFD0:Make": "Olympus", "ExifIFD:ISO": None}
        good = {"IPTC:Keywords": ["Kodak Gold 200", long_kw, japanese], "IFD0:Make": "Olympus", "IFD0:Model": "x"}
        self.assertIsNone(fmi.read_back_problem(intended, good))
        for change in ({"IPTC:Keywords": None}, {"IPTC:Keywords": ["Kodak Gold 200", long_kw]},
                       {"IPTC:Keywords": ["Kodak Gold 200", "F" * 64, japanese]},
                       {"IPTC:Keywords": ["Kodak Gold 200", long_kw, "??? 100"]},
                       {"IPTC:Keywords": [long_kw, "Kodak Gold 200", japanese]},
                       {"IFD0:Make": "Olympu"}, {"ExifIFD:ISO": "200"}):
            self.assertIn("does not read back", fmi.read_back_problem(intended, {**good, **change}))


class TestFixPass5SideFileImageData(RestoreTestCase):
    """Fix-check 4, m1: the side file's image data was not checked before it
    replaced the image. If ExifTool said "ok" with a cut or damaged side
    file (something it did not see), the image was replaced by it and its
    pixels were lost. Its ImageDataHash (and a TIFF's page-1 pixels) must
    now be the image's, in the apply and in the restore."""

    def damaging_writes(self, original: Path):
        real = fmi.run_exiftool_with_args_file

        def run(args: List[str], timeout: int = 60) -> Any:
            result = real(args, timeout=timeout)
            if "-o" in args:
                damage_image_data(Path(args[-1] + fmi.WRITE_TMP_SUFFIX), original)
            return result

        fmi.run_exiftool_with_args_file = run
        return lambda: setattr(fmi, "run_exiftool_with_args_file", real)

    def images(self) -> List[Path]:
        jpeg = self.make_image(self.tmp / "jpg" / "a.jpg")
        self.set_tags(jpeg, **{"EXIF:Make": "NORITSU KOKI"})
        out = [jpeg]
        if HAS_TIFFFILE:
            out.append(self.tiff_roll(self.tmp / "tif"))
        return out

    def test_apply_throws_away_a_side_file_with_other_image_data(self) -> None:
        commands = [("-EXIF:Make", "", "Olympus", "camera_make"),
                    ("-IPTC:Keywords=", "", "Kodak Gold 200", "film")]
        for img in self.images():
            with self.subTest(img.suffix):
                before = img.read_bytes()
                undo = self.damaging_writes(img)
                try:
                    with self.assertLogs("film_metadata_injector", "ERROR") as logs:
                        result = fmi.backup_and_apply(img, commands, self.backups)
                finally:
                    undo()
                self.assertFalse(result)
                self.assertIn("its image data differs from the image's", "\n".join(logs.output))
                self.assertEqual(img.read_bytes(), before, "the image must not be replaced")
                self.assertFalse(fmi.backup_path_for(img, self.backups).exists())
                self.assertFalse(fmi.write_tmp_path(img).exists(), "no side file left")
                self.assertEqual(fmi.backup_and_apply(img, commands, self.backups), fmi.APPLIED)

    def test_restore_throws_away_a_side_file_with_other_image_data(self) -> None:
        for img in self.images():
            with self.subTest(img.suffix):
                (img.parent / "film-metadata.ini").write_text(INI, encoding="utf-8")
                dump = self.dump(img)
                self.assertEqual(self.inject(img.parent).returncode, 0)
                injected = img.read_bytes()
                backup = fmi.backup_path_for(img, self.backups)
                undo = self.damaging_writes(img)
                try:
                    with self.assertLogs("film_metadata_injector", "ERROR") as logs:
                        self.assertEqual(fmi.restore_image(img, backup, None), "failed")
                finally:
                    undo()
                self.assertIn("its image data differs from the image's", "\n".join(logs.output))
                self.assertEqual(img.read_bytes(), injected, "the image must not be replaced")
                self.assertFalse(fmi.write_tmp_path(img).exists(), "no side file left")
                self.assertEqual(fmi.restore_image(img, backup, None), "restored")
                self.assert_same_file(dump, img, "restored after the thrown-away try")


class TestFixPass5LegacyLock(RestoreTestCase):
    """Fix-check 4, m3: an image with only a v1.0.0 backup was locked by
    --restore under the temp folder and by --apply under the backup root,
    so the two did not keep each other out (and they share the side file).
    Both take the lock under the backup root now."""

    def test_restore_of_an_old_backup_takes_the_lock_apply_takes(self) -> None:
        folder = self.tmp / "roll"
        img = self.make_image(folder / "a.jpg")
        self.set_tags(img, **{"EXIF:Make": "NORITSU KOKI"})
        legacy_dir = folder / fmi.BACKUP_DIR_NAME
        legacy_dir.mkdir()
        dump = fmi.run_exiftool_with_args_file(["-j", "-G", "-b", "-a", str(img)])
        (legacy_dir / f"{img.name}.exif-backup.json").write_text(dump.stdout, encoding="utf-8")
        self.set_tags(img, **{"EXIF:Make": "Olympus"})  # what the v1.0.0 run wrote
        injected = img.read_bytes()
        with fmi._image_lock(fmi.backup_path_for(img, self.backups)):  # an --apply of this image
            result = self.restore(folder)
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("another run is working on this image", output)
        self.assertEqual(img.read_bytes(), injected, "untouched while the apply holds it")
        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.read_tags(img).get("EXIF:Make"), "NORITSU KOKI")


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
