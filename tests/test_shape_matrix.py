#!/usr/bin/env python3
"""
Every row of the shape table (tests/shapes.py) through dry run, apply, second
apply, a changed metadata file, restore, second restore and a new apply.

Set FMI_REAL_FIXTURES to one or more folders of real scans (separated as in
PATH) to run the same steps on copies of every JPEG and TIFF in them; without
it those tests are skipped.

Run:  python -m unittest discover -s tests -v
"""

import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shapes  # noqa: E402
from test_injector import TINY_JPEG  # noqa: E402
from test_restore_backup import HAS_TIFFFILE, RestoreTestCase, read_tiff_pages  # noqa: E402

import film_metadata_injector as fmi  # noqa: E402

# Tags a run may change: the managed ones, and what ExifTool adds with a new
# EXIF, XMP or IPTC block (removed again by the restore).
MANAGED = {
    "IFD0:Make", "IFD0:Model", "ExifIFD:ISO", "ExifIFD:LensModel", "ExifIFD:UserComment", "IPTC:Keywords",
    "XMP-dc:Subject", shapes.DTO, shapes.CREATE, shapes.SUB_O, shapes.OFF_O, shapes.SUB_D, shapes.OFF_D,
    shapes.XMP_DTD, shapes.XMP_DTO, shapes.XMP_CREATED, *fmi.SIDE_EFFECT_TAGS,
    "IPTC:CodedCharacterSet", shapes.IPTC_DATE, "Photoshop:IPTCDigest", *(t for tags in shapes.FIELDS.values() for t in tags),
}
MANAGED |= {t.replace("IPTC:", "IPTC2:") for t in MANAGED}  # a TIFF's copy of its IPTC block
# The resolution comes from the JFIF header. What ExifTool invents (ExifVersion, ColorSpace...) is kept out (round 5).
CREATED_WITH_A_BLOCK = {"IFD0:XResolution", "IFD0:YResolution", "IFD0:ResolutionUnit"}


class MatrixCase(RestoreTestCase):
    def tree(self) -> Dict[str, bytes]:
        """Every backup file (locks aside), to see whether a run touched them."""
        if not self.backups.exists():
            return {}
        return {str(p): p.read_bytes() for p in self.backups.rglob("*") if p.is_file()}

    def check_tags(self, img: Path, expected: Dict[str, Any], step: str) -> None:
        tags = self.dump(img)
        self.assertEqual({t: tags.get(t) for t in expected}, expected, step)

    def check_unmanaged(self, before: Dict[str, Any], img: Path, step: str) -> None:
        after = self.dump(img)
        changed = {t: (before.get(t), after.get(t)) for t in set(before) | set(after)
                   if before.get(t) != after.get(t) and t not in MANAGED
                   and not (t in CREATED_WITH_A_BLOCK and t not in before)}
        if (fmi.maker_note(img) or b"").startswith(fmi.SILVERFAST_NOTE):
            # With the camera's Make ExifTool no longer shows the note; walk compares its bytes.
            changed.pop("ExifIFD:MakerNoteUnknownBinary", None)
        self.assertEqual(changed, {}, f"{step}: tags the script does not manage changed")

    def refuse(self, folder: Path, img: Path, reason: str, *options: str) -> None:
        """The dry run and the apply name the file and leave it alone; the restore finds nothing."""
        raw, stat_before = img.read_bytes(), img.stat().st_mtime_ns
        for result in (self.dry_run(folder, *options), self.inject(folder, *options)):
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 1, output)
            self.assertIn(reason, output)
            self.assertIn("Total images with failures: 1", output)
            self.assertNotIn("Traceback", output)
            self.assertEqual((img.read_bytes(), img.stat().st_mtime_ns), (raw, stat_before))
            self.assertEqual(self.tree(), {}, "nothing changed, nothing recorded")
        self.assertEqual(self.restore(folder).returncode, 0)
        self.assertEqual(img.read_bytes(), raw)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), sorted([img.name, "film-metadata.ini"]))

    def dry_run(self, folder: Path, *options: str) -> Any:
        return self.run_injector(str(folder), "--backup-root", str(self.backups), *options)

    def no_change(self, folder: Path, img: Path, step: str, *options: str) -> str:
        raw, stat_before, backups = img.read_bytes(), img.stat().st_mtime_ns, self.tree()
        result = self.inject(folder, *options)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("No changes needed", output, step)
        self.assertEqual((img.read_bytes(), img.stat().st_mtime_ns, self.tree()), (raw, stat_before, backups), step)
        return output

    def walk(self, img: Path, row: shapes.Row, *options: str) -> None:
        """The standard row: every step, and the original back at the end."""
        folder, ini = img.parent, img.parent / "film-metadata.ini"
        ini.write_text(row.ini, encoding="utf-8")
        os.utime(img, ns=(1_488_000_000_123_456_700,) * 2)
        raw, mtime, before = img.read_bytes(), img.stat().st_mtime_ns, self.dump(img)
        is_tiff = img.suffix == ".tif"
        pages = read_tiff_pages(img) if is_tiff else None
        note = fmi.maker_note(img)
        digest = row.blocks.get("digest")

        def check_digest(step: str) -> None:
            """Current where it was, else as it was; the same at the end as at the start (the dump has it)."""
            tags = fmi.read_tag_snapshot(img, extra=(fmi.CURRENT_DIGEST_TAG,))
            found = tags.get(fmi.DIGEST_TAG)
            if digest == shapes.CURRENT:
                self.assertEqual(found, tags.get("@" + fmi.CURRENT_DIGEST_TAG, fmi.NO_IPTC_DIGEST), step)
            else:
                self.assertEqual(found, digest and digest.hex(), step)

        def same_image(step: str) -> None:
            self.assertEqual(img.stat().st_mtime_ns, mtime, f"{step}: modified date")
            self.assertEqual(fmi.maker_note(img), note, f"{step}: maker note")
            if is_tiff:
                self.assertEqual(read_tiff_pages(img), pages, f"{step}: pages, their pixels and SubfileType")
            self.assertEqual(sorted(p.name for p in folder.iterdir()), sorted([img.name, ini.name]), step)

        result = self.dry_run(folder, *options)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(img.read_bytes(), raw, "the dry run writes nothing")
        self.assertFalse(self.backups.exists(), "the dry run does not create the backup folder")

        first: List[Dict[str, Any]] = []
        for step in ("first apply", "apply after a restore"):
            result = self.inject(folder, *options)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertIn("Applied: ", output)
            self.assertIn(row.says, output)
            self.check_tags(img, row.after, step)
            check_digest(step)
            self.check_unmanaged(before, img, step)
            same_image(step)
            first.append(self.dump(img))
            if step == "first apply":
                self.no_change(folder, img, "second apply", *options)

                ini.write_text(row.edited, encoding="utf-8")
                result = self.inject(folder, *options)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.check_tags(img, row.after_edit, "apply after an edit of the metadata file")
                check_digest("apply after an edit of the metadata file")
                self.check_unmanaged(before, img, "apply after an edit of the metadata file")
                same_image("apply after an edit of the metadata file")
                self.no_change(folder, img, "second apply after the edit", *options)
                ini.write_text(row.ini, encoding="utf-8")

            result = self.restore(folder)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertIn("Total images restored: 1", output)
            self.assertNotIn("changed after this tool wrote it", output)
            self.assert_same_file(before, img, f"restore ({step})")
            check_digest("restore")
            same_image("restore")
            if not is_tiff and row.blocks.get("exif") is None:
                self.assertEqual(img.read_bytes(), raw, "a JPEG without EXIF comes back byte for byte")
            restored = img.read_bytes()
            result = self.restore(folder)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Total images restored: 0", result.stdout + result.stderr)
            self.assertEqual(img.read_bytes(), restored, "a second restore touches nothing")
        self.assertEqual(first[0], first[1], "an apply after a restore is a first apply")


class TestShapeMatrix(MatrixCase):
    """One test per row and container: test_<row>__<container>."""


class TestShapeMatrixWithNewFields(MatrixCase):
    """The same rows, with the roll, lab number, headline, author and copyright in the metadata file too (round 5)."""


def _with_new_fields(row: shapes.Row) -> shapes.Row:
    # Text that is not ASCII refuses a file whose IPTC block cannot hold it; test_new_fields.py has that case.
    ascii_only = fmi.iptc_text_state(row.blocks.get("iptc")) == fmi.IPTC_OTHER
    (ini, after), (edited, after_edit) = (shapes.new_fields(ascii_only, e) for e in (False, True))
    expected = [{tag: value.replace("Film: ", f"Roll: {roll} | Film: ").replace(" | Notes:", " | Lab: 1005 | Notes:")
                 if tag == shapes.COMMENT and value.startswith("Film: ") else value for tag, value in step.items()}
                for step, roll in ((row.after, "23"), (row.after_edit, "125-126"))]
    return row._replace(ini=row.ini + ini, edited=row.edited + edited, after={**expected[0], **after},
                        after_edit={**expected[1], **after_edit})


def _row_test(name: str, container: str, new_fields: bool = False) -> Callable[[MatrixCase], None]:
    def test(self: MatrixCase) -> None:
        row = shapes.ROWS[name]
        row = _with_new_fields(row) if new_fields else row
        file_name, pages = shapes.CONTAINERS[container]
        if file_name.endswith(".tif") and not HAS_TIFFFILE:
            self.skipTest("tifffile not installed (a TIFF is written only with its pixel identity)")
        img = shapes.build(self.tmp / "roll" / file_name, pages=pages, **row.blocks)
        if row.refused:
            (img.parent / "film-metadata.ini").write_text(row.ini, encoding="utf-8")
            self.refuse(img.parent, img, row.refused)
        elif name.startswith("D8"):
            (img.parent / "film-metadata.ini").write_text(row.ini, encoding="utf-8")
            for _ in range(2):
                output = self.no_change(img.parent, img, "a camera photo is skipped")
                self.assertIn("a.", output)
                self.assertIn("made by a camera", output)
                self.assertIn("Total images skipped (made by a camera): 1", output)
            shutil.rmtree(self.backups, ignore_errors=True)
            self.walk(img, row, "--include-camera-files")
        else:
            self.walk(img, row)
    return test


def _refused_test(name: str) -> Callable[[MatrixCase], None]:
    def test(self: MatrixCase) -> None:
        file_name, blocks, reason = shapes.REFUSED_SHAPES[name]
        if file_name.endswith(".tif") and not HAS_TIFFFILE:
            self.skipTest("tifffile not installed")
        img = shapes.build_refused(self.tmp / "roll" / file_name, blocks)
        (img.parent / "film-metadata.ini").write_text(shapes.INI, encoding="utf-8")
        self.refuse(img.parent, img, reason)
    return test


for _name, _row in shapes.ROWS.items():
    for _container in _row.containers:
        setattr(TestShapeMatrix, f"test_{_name}__{_container}", _row_test(_name, _container))
        if not _name.startswith("A1") and not _row.refused:
            setattr(TestShapeMatrixWithNewFields, f"test_new_{_name}__{_container}", _row_test(_name, _container, True))
for _name in shapes.REFUSED_SHAPES:
    setattr(TestShapeMatrix, f"test_{_name}", _refused_test(_name))


class TestOtherStates(MatrixCase):
    """Rows that are a state of the file system or of the run, not a block layout."""

    def roll(self, name: str = "a.jpg", folder: str = "roll", **blocks: Any) -> Path:
        blocks.setdefault("exif", shapes.exif_dates(shapes.OLD))
        img = shapes.build(self.tmp / folder / name, **blocks)
        (img.parent / "film-metadata.ini").write_text(shapes.INI, encoding="utf-8")
        return img

    @unittest.skipUnless(HAS_TIFFFILE, "tifffile not installed")
    def test_C6_bigtiff(self) -> None:
        import numpy
        import tifffile
        img = self.roll("a.tif")
        tifffile.imwrite(str(img), numpy.zeros((8, 8), "uint8"), bigtiff=True)
        self.refuse(img.parent, img, "BigTIFF")

    @unittest.skipUnless(HAS_TIFFFILE, "tifffile not installed")
    def test_C6_tiff_without_pixel_identity(self) -> None:
        img = self.roll("a.tif")
        raw = img.read_bytes()
        shim = self.tmp / "shim"
        shim.mkdir()
        (shim / "tifffile.py").write_text("raise ImportError('blocked', name='tifffile')\n", encoding="utf-8")
        for action in ((), ("--apply",)):
            result = subprocess.run(
                [sys.executable, str(fmi.__file__), str(img.parent), *action, "--backup-root", str(self.backups)],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
                env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(shim)}, timeout=300, check=False)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("pixels of its first page cannot be read", result.stdout + result.stderr)
            self.assertEqual(img.read_bytes(), raw)

    def test_C9_damaged_files_do_not_stop_the_folder(self) -> None:
        """Files that are not images (or are cut) fail and stay as they are; the good one is done."""
        good = self.roll("b.jpg")
        exif = shapes.build(self.tmp / "x" / "x.jpg", exif=shapes.exif_dates(shapes.OLD)).read_bytes()
        at = exif.index(b"Exif\0\0") + 6
        ifd0_count = struct.unpack_from("<H", exif, at + 8)[0]
        pointer = at + 8 + 2 + 12 * (ifd0_count - 1) + 8
        bad = {
            "a_empty.jpg": b"", "a_text.jpg": b"this is not an image", "c_cut.jpg": TINY_JPEG[:300],
            "c_png.jpg": b"\x89PNG\r\n\x1a\n" + b"\0" * 40, "c_empty.tif": b"",
            "c_cut.tif": b"II*\0" + struct.pack("<I", 5000),
            "c_bad_offset.jpg": exif[:pointer] + struct.pack("<I", 0x00FFFFF0) + exif[pointer + 4:],
        }
        for name, data in bad.items():
            (good.parent / name).write_bytes(data)
        result = self.inject(good.parent)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertNotIn("Traceback", output)
        self.assertEqual(re.findall(r"Applied: (.*)", output), ["b.jpg"], output)
        self.assertIn(f"Total images with failures: {len(bad)}", output)
        for name, data in bad.items():
            self.assertEqual((good.parent / name).read_bytes(), data, name)
        # The frame's second is its place among all the images, the bad ones too.
        self.assertEqual(self.dump(good)[shapes.DTO], "2023:03:01 00:00:02")

    @unittest.skipUnless(os.name == "nt", "Windows read-only attribute")
    def test_C10_read_only_file(self) -> None:
        """Named by the dry run, the apply and the restore, with the reason; nothing to change is no failure."""
        img = self.roll()
        os.chmod(img, 0o444)
        try:
            self.refuse(img.parent, img, "it is marked read-only")
            os.chmod(img, 0o666)
            self.assertEqual(self.inject(img.parent).returncode, 0)
            raw = img.read_bytes()
            os.chmod(img, 0o444)
            self.no_change(img.parent, img, "read-only, and nothing to change")
            result = self.restore(img.parent)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("it is marked read-only", result.stdout + result.stderr)
            self.assertEqual(img.read_bytes(), raw)
        finally:
            os.chmod(img, 0o666)

    @unittest.skipUnless(HAS_TIFFFILE, "tifffile not installed")
    def test_C6_equal_exif_on_every_page(self) -> None:
        """What jxl-photo made of its older multi-page masters: the message names the ExifTool line that cures a copy."""
        exif = sorted([(0x9000, 7, b"0232"), (0x9101, 7, b"\1\2\3\0"), (0xA000, 7, b"0100"), (0xA001, 3, b"\xff\xff"),
                       *shapes.exif_dates(shapes.OLD, shapes.SCANNED), shapes.SILVERFAST_NOTE])
        other = sorted([*exif[1:], (0x9000, 7, b"0231")])
        cases = {  # pages -> what the message says, and whether it names the line
            "equal": ([{"exif": exif, "ifd": [shapes.text_entry(0x010F, "EPSON")]}, {"exif": exif}, {"exif": exif}],
                      "The blocks are equal", True),
            "not equal": ([{"exif": exif}, {"exif": exif}, {"exif": other}], "The blocks are not the same", False),
            "a tag that ExifTool would not copy": ([{"exif": [*exif, (0xF123, 2, b"x\0")]}] * 2, "The blocks are equal", False),
            "another reason to refuse": ([{"exif": exif}, {"exif": exif, "xmp": shapes.xmp_packet("two")}],
                                         "The blocks are equal", False),
        }
        for name, (pages, says, line) in cases.items():
            with self.subTest(name):
                folder = self.tmp / name
                folder.mkdir()
                img = folder / "a b.tif"
                shapes.tiff_with_blocks(img, pages)
                (folder / "film-metadata.ini").write_text(shapes.INI, encoding="utf-8")
                self.refuse(folder, img, f"EXIF block on {len(pages)} pages")
                output = self.dry_run(folder).stderr
                self.assertIn(says, output)
                self.assertEqual("exiftool -P" in output, line, output)
        folder, img = self.tmp / "equal", self.tmp / "equal" / "a b.tif"
        output = self.dry_run(folder).stderr
        args = shlex.split(output[output.index("exiftool -P"):output.index(" (in its folder)")])
        raw = img.read_bytes()
        subprocess.run(args, cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, check=True)
        self.assertEqual(img.read_bytes(), raw)
        new = folder / "NEW.tif"
        with open(img, "rb") as f, open(new, "rb") as g:
            old_tags, new_tags = fmi.tiff_entries(f), fmi.tiff_entries(g)
        first = {key: value for key, value in old_tags.items() if key[0] == "IFD0.Exif"}
        self.assertEqual({key: value for key, value in new_tags.items() if ".Exif" in key[0]}, first)
        self.assertEqual(read_tiff_pages(new), read_tiff_pages(img))
        img.unlink()
        self.backups = self.tmp / "backups of the new file"
        self.walk(new, shapes.Row({"exif": exif}, {shapes.DTO: shapes.V}, {shapes.DTO: shapes.V2}))

    def test_P1_hostile_names(self) -> None:
        folder = "190815_Film_\u4f0a\u8c46\u6cbc [FINAL] 50%d #3 $5 @home " + "o" * 60
        for name in ("-a [1] 50%c \u5199\u771f $1 @x #2.jpg", " " + "n" * 150 + ".jpg"):
            with self.subTest(name):
                img = self.roll(name, folder + "/" + str(len(name)))
                self.backups = self.tmp / f"b{len(name)}"
                self.walk(img, shapes.ROWS["D4a_real_date_no_createdate"])

    @unittest.skipUnless(HAS_TIFFFILE, "tifffile not installed")
    def test_P1_hostile_names_tiff(self) -> None:
        folder = "190815_Film_\u4f0a\u8c46\u6cbc [FINAL] 50%d " + "o" * 110 + "/" + "p" * 80
        img = self.roll("-a [1] 50%c \u5199\u771f.tif", folder, pages=3)
        self.assertGreater(len(str(img)), 260)
        self.walk(img, shapes.ROWS["D4a_real_date_no_createdate"])

    def test_S3_run_killed_before_and_after_the_write(self) -> None:
        """A pending entry over the old and over the new file: the next run settles it."""
        for written in (False, True):
            with self.subTest(written=written):
                img = self.roll(folder=f"roll{written}")
                before, raw = self.dump(img), img.read_bytes()
                self.assertEqual(self.inject(img.parent).returncode, 0)
                after = self.dump(img)
                backup = fmi.backup_path_for(img, self.backups)
                data = json.loads(backup.read_text(encoding="utf-8"))
                data["entries"][-1]["status"] = "pending"
                del data["entries"][-1]["after"]
                backup.write_text(json.dumps(data), encoding="utf-8")
                if not written:
                    img.write_bytes(raw)
                fmi.write_tmp_path(img).write_bytes(b"half a file")
                (img.parent / "film-metadata.ini").write_text(shapes.EDITED, encoding="utf-8")
                result = self.inject(img.parent)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.check_tags(img, {shapes.DTO: shapes.V2, shapes.CREATE: shapes.OLD}, "next run")
                self.assertEqual(sorted(p.name for p in img.parent.iterdir()), ["a.jpg", "film-metadata.ini"])
                self.assertEqual(after[shapes.CREATE], shapes.OLD)
                self.assertEqual(self.restore(img.parent).returncode, 0)
                self.assert_same_file(before, img, "restore")


FIXTURES = [p for p in os.environ.get("FMI_REAL_FIXTURES", "").split(os.pathsep) if p]


@unittest.skipUnless(FIXTURES, "FMI_REAL_FIXTURES not set")
class TestRealFixtures(MatrixCase):
    """The same steps on a copy of each real file. What a run may do to it:
    write it (then everything of the standard row holds), skip it, or refuse
    it (then it is untouched)."""


def _real_test(source: Path) -> Callable[[MatrixCase], None]:
    def test(self: MatrixCase) -> None:
        folder = self.tmp / "roll"
        folder.mkdir()
        img = folder / source.name
        shutil.copy2(source, img)
        os.chmod(img, 0o666)
        ini = folder / "film-metadata.ini"
        ini.write_text(shapes.INI, encoding="utf-8")
        raw, mtime = img.read_bytes(), img.stat().st_mtime_ns
        result = self.inject(folder)
        output = result.stdout + result.stderr
        self.assertNotIn("Traceback", output)
        self.assertEqual(img.stat().st_mtime_ns, mtime)
        if "Applied: " not in output:
            self.assertTrue("made by a camera" in output or result.returncode == 1, output)
            self.assertEqual(img.read_bytes(), raw)
            self.assertEqual(self.tree(), {})
            return
        self.assertEqual(result.returncode, 0, output)
        img.write_bytes(raw)
        before = self.dump(img)
        img.unlink()
        shutil.rmtree(self.backups)
        shutil.copy2(source, img)
        os.chmod(img, 0o666)
        self.assertEqual(self.inject(folder).returncode, 0)
        self.check_tags(img, {shapes.DTO: shapes.V}, "first apply")
        self.check_unmanaged(before, img, "first apply")
        self.no_change(folder, img, "second apply")
        ini.write_text(shapes.EDITED, encoding="utf-8")
        result = self.inject(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.check_tags(img, {shapes.DTO: shapes.V2}, "after the edit")
        self.no_change(folder, img, "second apply after the edit")
        result = self.restore(folder)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # ExifTool computes the extended XMP again (README).
        before.pop("XMP-xmpNote:HasExtendedXMP", None)
        after = self.dump(img)
        after.pop("XMP-xmpNote:HasExtendedXMP", None)
        self.assertEqual({t: (before.get(t), after.get(t)) for t in set(before) | set(after)
                          if before.get(t) != after.get(t)}, {}, "restore")
        self.assertEqual(img.stat().st_mtime_ns, mtime)
        restored = img.read_bytes()
        self.restore(folder)
        self.assertEqual(img.read_bytes(), restored)
    return test


_sources = sorted(p for f in FIXTURES for p in Path(f).rglob("*") if p.suffix.lower() in fmi.SUPPORTED_EXTENSIONS)
for _i, _source in enumerate(_sources):
    setattr(TestRealFixtures, f"test_real_{_i:03d}_" + re.sub(r"\W+", "_", _source.stem, flags=re.ASCII),
            _real_test(_source))


if __name__ == "__main__":
    unittest.main(verbosity=2)
