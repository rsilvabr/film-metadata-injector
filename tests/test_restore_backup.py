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

import json
import os
import stat
import struct
import sys
import unittest
from pathlib import Path
from typing import Dict, List, Optional, Tuple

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
def make_tiff(path: Path, pages: List[Tuple[int, int, int]], make: Optional[str] = None) -> List[bytes]:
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
        data = bytes((x * 7 + y * 13 + index * 51) % 256 for y in range(h) for x in range(w))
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

    def tiff_roll(self, folder: Path, name: str = "scan.tif", pages=((64, 48, 0), (16, 12, 1))) -> Path:
        img = folder / name
        make_tiff(img, list(pages), make="EPSON")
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
            exact=True,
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
