#!/usr/bin/env python3
"""
Tests of the date rules (v1.1.0-dev2): the file is a scan, so the roll's date
goes into DateTimeOriginal. The states of the file itself are in the shape
table (tests/shapes.py); here are the rules seen from the run: the metadata
file corrected, frames in order, other programs, the camera guard, the backup.

Run:  python -m unittest discover -s tests -v
"""

import json
import shutil
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shapes  # noqa: E402
from shapes import CREATE, DTO, OLD, SCANNED, XMP_CREATED, XMP_DTD, XMP_DTO, exif_dates  # noqa: E402
from test_restore_backup import HAS_TIFFFILE, RestoreTestCase, raw_value  # noqa: E402

import film_metadata_injector as fmi  # noqa: E402


class DatesCase(RestoreTestCase):
    def roll(self, name: str = "a.jpg", folder: str = "roll", **blocks: Any) -> Path:
        return shapes.build(self.tmp / folder / name, **{"exif": exif_dates(), **blocks})

    def apply(self, folder: Path, ini: str, *options: str, rc: int = 0) -> str:
        (folder / "film-metadata.ini").write_text(ini, encoding="utf-8")
        result = self.inject(folder, *options)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, rc, output)
        return output

    def tags(self, img: Path, *names: str) -> List[Optional[str]]:
        dump = self.dump(img)
        return [dump.get(n) for n in names]

    def commands(self, snapshot: Dict[str, Any], metadata: Dict[str, Any], own: Dict[str, Any] = {},
                 since: Dict[str, Any] = {}, index: int = 0, cleanup: bool = False) -> Dict[str, str]:
        out = fmi.date_commands(snapshot, own, since, metadata, index, cleanup, "x.jpg")
        self.assertEqual(len({c[0].rstrip("=") for c in out}), len(out), "each tag is written once")
        fmi.intended_values(snapshot, out)  # every command is a managed tag
        return {field: new for field, _, new, _ in out}


class TestBlankDates(DatesCase):
    def test_what_is_blank(self) -> None:
        for value in (None, "", " ", " " * 19, "\t", ":", "    :  :     :  :  ", "0000:00:00 00:00:00", "0000-00-00"):
            self.assertTrue(fmi.is_blank_date(value), repr(value))
        for value in ("2019:08:15 15:02:12", "2019:00:00 00:00:00", "0000:00:00 00:00:01", "x1", {"base64": "AAAA"},
                      ["a", "b"]):
            self.assertFalse(fmi.is_blank_date(value), repr(value))

    def test_a_blank_is_replaced_and_never_moved(self) -> None:
        for blank in (shapes.FRONTIER_BLANK, shapes.NORITSU_BLANK, "", "0000:00:00 00:00:00", "\t \t"):
            for created in (None, blank, SCANNED):
                snapshot = {DTO: blank, **({} if created is None else {CREATE: created})}
                self.assertEqual(self.commands(snapshot, {"date": "2023-03-01"}),
                                 {"-EXIF:DateTimeOriginal": shapes.V}, (blank, created))


class TestScanRule(DatesCase):
    def test_corrected_date_after_2015(self) -> None:  # B3a: it was never applied
        img = self.roll()
        self.apply(img.parent, "date=2019-06-01\n")
        self.apply(img.parent, "date=2019-06-08\n")
        self.assertEqual(self.tags(img, DTO, CREATE, XMP_DTD), ["2019:06:08 00:00:00", None, None])

    def test_corrected_date_before_2015(self) -> None:  # B3b: the wrong date was moved to CreateDate
        img = self.roll()
        self.apply(img.parent, "date=1998-05-01\n")
        self.apply(img.parent, "date=1998-05-09\n")
        self.assertEqual(self.tags(img, DTO, CREATE, XMP_DTD), ["1998:05:09 00:00:00", None, None])

    def test_moved_date_stays_through_corrections(self) -> None:
        img = self.roll(exif=exif_dates(OLD))
        for day in ("01", "08", "15"):
            self.apply(img.parent, f"date=2023-03-{day}\n")
            self.assertEqual(self.tags(img, DTO, CREATE), [f"2023:03:{day} 00:00:00", OLD])

    def test_date_back_to_the_scanners_own(self) -> None:
        """The roll date set to exactly the scanner's date, then changed again."""
        img = self.roll(exif=exif_dates(OLD))
        before = self.dump(img)
        self.apply(img.parent, "date=2023-03-01\n")
        self.apply(img.parent, "date=2019-08-15 15:02:12\n")
        self.assertEqual(self.tags(img, DTO, CREATE), [OLD, OLD])
        self.apply(img.parent, "date=2023-03-08\n")
        self.assertEqual(self.tags(img, DTO, CREATE), ["2023:03:08 00:00:00", OLD])
        self.assertIn("No changes needed", self.apply(img.parent, "date=2023-03-08\n"))
        self.assertEqual(self.restore(img.parent).returncode, 0)
        self.assert_same_file(before, img, "restore")

    def test_scan_date_added_later_replaces_the_moved_date(self) -> None:
        img = self.roll(exif=exif_dates(OLD))
        self.apply(img.parent, "date=2023-03-01\n")
        self.apply(img.parent, "date=2023-03-01\nscan_date=2024-03-10\n")
        self.assertEqual(self.tags(img, DTO, CREATE, XMP_DTD), [shapes.V, shapes.SCAN_INI, shapes.SCAN_INI])
        self.assertIn("No changes needed", self.apply(img.parent, "date=2023-03-01\nscan_date=2024-03-10\n"))

    def test_date_another_program_changed_is_left(self) -> None:  # D6
        img = self.roll()
        before = self.dump(img)
        self.apply(img.parent, "film=Kodak Gold 200\niso=200\ndate=2023-03-01\n")
        fmi.run_exiftool_with_args_file(["-overwrite_original", f"-ExifIFD:DateTimeOriginal={OLD}",
                                         "-ExifIFD:SubSecTimeOriginal=65", str(img)])
        for iso, date in (("200", "2023-03-01"), ("400", "2023-03-01"), ("400", "2023-03-08")):
            output = self.apply(img.parent, f"film=Kodak Gold 200\niso={iso}\ndate={date}\n")
            self.assertIn("a.jpg: DateTimeOriginal was changed by another program", output)
            self.assertEqual(self.tags(img, DTO, CREATE, shapes.SUB_O, "ExifIFD:ISO"), [OLD, None, "65", iso])
        # The restore leaves the date too. (It names it only when no later run
        # wrote other tags in between, as here; see TestRestoreRespectsOtherPrograms.)
        self.assertEqual(self.restore(img.parent).returncode, 0)
        after = self.dump(img)
        self.assertEqual((after.pop(DTO), after.pop(shapes.SUB_O)), (OLD, "65"))
        self.assertEqual({k: v for k, v in after.items() if k.startswith(("IFD0", "XMP", "IPTC"))},
                         {k: v for k, v in before.items() if k.startswith(("IFD0", "XMP", "IPTC"))})
        self.assertNotIn("ExifIFD:ISO", after)

    def test_a_restore_does_not_forget_a_date_corrected_by_hand(self) -> None:
        """Round 2 check, minor 2: with a run between the correction and the restore, it was replaced."""
        for between in (True, False):
            for blank in (None, shapes.NORITSU_BLANK):
                with self.subTest(between=between, blank=blank):
                    img = self.roll(folder=f"r{between}{blank is None}", exif=exif_dates(None, blank))
                    self.apply(img.parent, "date=2023-03-01\niso=200\n")
                    fmi.run_exiftool_with_args_file(["-overwrite_original", f"-ExifIFD:DateTimeOriginal={OLD}", str(img)])
                    if between:
                        self.apply(img.parent, "date=2023-03-01\niso=400\n")
                    self.assertEqual(self.restore(img.parent).returncode, 0)
                    self.assertEqual(self.tags(img, DTO, CREATE, "ExifIFD:ISO"), [OLD, blank, None])
                    for _ in range(2):
                        output = self.apply(img.parent, "date=2023-03-01\niso=200\n")
                        self.assertIn("DateTimeOriginal was changed by another program", output)
                        self.assertEqual(self.tags(img, DTO, CREATE, "ExifIFD:ISO"), [OLD, blank, "200"])

    def test_scan_date_another_program_changed_is_left(self) -> None:  # invariant 8
        img = self.roll()
        ini = "date=2023-03-01\nscan_date=2024-03-10\n"
        self.apply(img.parent, ini)
        fmi.run_exiftool_with_args_file(["-overwrite_original", f"-ExifIFD:CreateDate={SCANNED}", str(img)])
        output = self.apply(img.parent, ini)
        self.assertIn("ExifIFD:CreateDate was changed by another program", output)
        self.assertEqual(self.tags(img, DTO, CREATE), [shapes.V, SCANNED])

    def test_text_that_is_not_a_date_refuses_the_file(self) -> None:  # D7
        for text in ("unknown 1", "2019:02:30 10:00:00", "2019:08", "2019:08:15 10:20", "2019:08:15 10:20:30Z",
                     "2019:08:15 10:20:30 ", {"base64": "/zE="}):
            with self.assertRaises(fmi.DateRefused, msg=repr(text)):
                self.commands({DTO: text}, {"date": "2023-03-01"})
            self.assertEqual(self.commands({DTO: text}, {}), {}, "no date in the metadata file: not looked at")

    def test_forms_of_an_old_date(self) -> None:
        for text, exif, xmp in (
            ("2019:08:15", "2019:08:15 00:00:00", "2019:08:15 00:00:00"),
            ("2019-08-15T10:20:30", "2019:08:15 10:20:30", "2019:08:15 10:20:30"),
            ("2019:08:15 10:20:30.65-0330", "2019:08:15 10:20:30", "2019:08:15 10:20:30.65-03:30"),
        ):
            commands = self.commands({DTO: text}, {"date": "2023-03-01"})
            self.assertEqual((commands["-EXIF:CreateDate"], commands["-XMP-exif:DateTimeDigitized"]), (exif, xmp))

    def test_old_date_without_a_time_is_written(self) -> None:
        img = self.roll(exif=exif_dates("2019:08:15"))
        before = self.dump(img)
        self.apply(img.parent, "date=2023-03-01\n")
        self.assertEqual(self.tags(img, DTO, CREATE), [shapes.V, "2019:08:15 00:00:00"])
        self.assertEqual(self.restore(img.parent).returncode, 0)
        self.assert_same_file(before, img, "restore")

    def test_exif_date_outside_the_exif_ifd_refuses_the_file(self) -> None:
        for tag in ("IFD0:DateTimeOriginal", "IFD1:CreateDate"):
            with self.assertRaises(fmi.DateRefused):
                self.commands({tag: OLD}, {"date": "2023-03-01"})
            self.assertEqual(self.commands({tag: OLD}, {}), {})

    def test_cleanup_flag_and_a_moved_date_settle_in_one_run(self) -> None:
        img = self.roll(exif=exif_dates(OLD), xmp=shapes.xmp_dates(
            exif_DateTimeDigitized="2001-01-01T00:00:00", photoshop_DateCreated="2019-08-15"))
        self.apply(img.parent, "date=2023-03-01\n", "--cleanup-xmp-dtd")
        self.assertEqual(self.tags(img, DTO, CREATE, XMP_DTD), [shapes.V, OLD, None])
        self.assertIn("No changes needed", self.apply(img.parent, "date=2023-03-01\n", "--cleanup-xmp-dtd"))

    def test_scanner_threshold_is_accepted_and_does_nothing(self) -> None:
        img = self.roll(exif=exif_dates(OLD))
        output = self.apply(img.parent, "date=2023-03-01\n", "--scanner-threshold", "2015-01-01")
        self.assertEqual(output.count("--scanner-threshold is no longer used"), 1)
        self.assertEqual(self.tags(img, DTO), [shapes.V])


class TestDateTheBackupDoesNotKnow(DatesCase):
    """Round 2 check, minor 1: such a date went to CreateDate as if it were the scan date."""

    def test_moved_folder_with_a_frame_deleted_and_one_added(self) -> None:
        for name in ("b.jpg", "c.jpg", "d.jpg", "e.jpg"):
            self.roll(name)
        self.apply(self.tmp / "roll", "date=2023-03-01\n")
        (self.tmp / "roll").rename(self.tmp / "moved")
        folder = self.tmp / "moved"
        (folder / "c.jpg").unlink()
        self.assertIn("No changes needed", self.apply(folder, "date=2023-03-01\n"))
        self.roll("a.jpg", "moved")
        self.apply(folder, "date=2023-03-01\nfilm=Kodak Gold 200\n")
        self.assertEqual({p.name: self.tags(p, DTO, CREATE, XMP_DTD) for p in fmi.get_image_files(folder)},
                         {f"{n}.jpg": [f"2023:03:01 00:00:0{s}", None, None] for n, s in
                          (("a", 0), ("b", 0), ("d", 2), ("e", 3))})

    def test_roll_of_v100(self) -> None:
        """v1.0.0 wrote midnight in every frame."""
        for name in ("a.jpg", "b.jpg"):
            self.roll(name, exif=exif_dates(shapes.V, shapes.NORITSU_BLANK))
        output = self.apply(self.tmp / "roll", "date=2023-03-01\n")
        self.assertIn("No changes needed", output)

    def test_what_counts_as_a_frames_date(self) -> None:
        wanted = "2023:03:01 00:00:05"
        for value, count, expected in (
            ("2023:03:01 00:00:00", 1, True), ("2023:03:01 00:09:59", 1, True), ("2023:03:01 00:10:00", 1, False),
            ("2023:03:01 00:10:00", 601, True), ("2023:03:01 00:10:00", 600, False),
            ("2023:03:02 00:00:01", 40, False), ("2023:03:01", 40, False), ("2023:03:01 00:00:01.5", 40, False),
            (None, 40, False), ({"base64": "AA=="}, 40, False),
        ):
            self.assertIs(fmi.is_frame_date(value, wanted, count), expected, value)

    def test_a_time_added_to_the_metadata_file_replaces_it(self) -> None:
        with self.assertLogs("film_metadata_injector", "INFO") as logs:
            self.assertEqual(self.commands({DTO: "2023:03:01 00:00:07"}, {"date": "2023-03-01 14:30:00"}),
                             {"-EXIF:DateTimeOriginal": "2023:03:01 14:30:00"})
        self.assertIn("2023:03:01 00:00:07", logs.output[0])
        self.assertIn("only in the backup", logs.output[0])

    def test_a_fraction_or_a_zone_makes_it_a_real_date(self) -> None:
        """Round 3 check, minor 2: this tool writes neither, so it is a scan just after midnight on the roll's day."""
        real = "2023:03:01 00:03:12"
        for more, moved in (({shapes.SUB_O: "65"}, {"-EXIF:SubSecTimeDigitized": "65"}),
                            ({shapes.OFF_O: "+09:00"}, {"-EXIF:OffsetTimeDigitized": "+09:00"})):
            out = self.commands({DTO: real, **more}, {"date": "2023-03-01"})
            self.assertEqual(out["-EXIF:DateTimeOriginal"], shapes.V)
            self.assertEqual(out["-EXIF:CreateDate"], real)
            self.assertEqual({k: v for k, v in out.items() if "Digitized" in k and k.startswith("-EXIF")}, moved)
        self.assertEqual(self.commands({DTO: real, shapes.SUB_O: "  "}, {"date": "2023-03-01"}), {}, "a blank one says nothing")
        self.assertEqual(self.commands({DTO: real, shapes.SUB_O: "65"}, {"date": "2023-03-01"}, own={DTO: None}),
                         {"-EXIF:SubSecTimeOriginal=": ""}, "the backup knows the date")

    def test_nothing_is_dropped_without_a_word(self) -> None:
        real = "2019:08:15 15:02:12"
        for snapshot, metadata, said in (
            ({DTO: real, CREATE: SCANNED, shapes.SUB_O: "65", shapes.OFF_O: "+09:00"}, {"date": "2023-03-01"},
             (real, "SubSecTimeOriginal (65) and OffsetTimeOriginal (+09:00)")),
            ({shapes.OFF_O: "+09:00"}, {"date": "2023-03-01"}, ("OffsetTimeOriginal (+09:00)",)),
            ({DTO: real}, {"date": "2023-03-01", "scan_date": "2024-03-10"}, (real, "scan_date 2024:03:10")),
        ):
            with self.assertLogs("film_metadata_injector", "INFO") as logs:
                self.commands(snapshot, metadata)
            for text in said:
                self.assertIn(text, "\n".join(logs.output))

    def test_a_date_another_program_set_to_midnight_is_still_its_own(self) -> None:
        snapshot = {DTO: "2023:03:01 00:00:02"}
        with self.assertLogs("film_metadata_injector", "WARNING"):
            self.assertEqual(self.commands(snapshot, {"date": "2023-03-01"}, since={DTO: "2023:03:01 00:00:09"}), {})


class TestFrameSeconds(DatesCase):
    NAMES = ["B2.jpg", "a.jpg", "a10.jpg", "a9.jpg", "c.JPG"]

    def dates(self, folder: Path) -> Dict[str, Optional[str]]:
        return {p.name: self.tags(p, DTO)[0] for p in fmi.get_image_files(folder)}

    def test_frames_follow_the_names_with_any_number_of_workers(self) -> None:
        found = []
        for folder, options in (("one", ()), ("four", ("--workers", "4"))):
            for name in self.NAMES:
                self.roll(name, folder)
            (self.tmp / folder / "a10.jpg").write_bytes(b"not an image")  # keeps its second
            self.apply(self.tmp / folder, "date=2023-03-01\n", *options, rc=1)
            (self.tmp / folder / "a10.jpg").unlink()
            found.append(self.dates(self.tmp / folder))
        self.assertEqual(found[0], found[1])
        order = [p.name for p in fmi.get_image_files(self.tmp / "one")]
        self.assertEqual(sorted(found[0].values()), [found[0][n] for n in order])
        self.assertEqual({v[-2:] for v in found[0].values()}, {"00", "01", "02", "03", "04"} - {
            f"{sorted(order + ['a10.jpg'], key=str.casefold).index('a10.jpg'):02d}"})

    def test_a_frame_added_later_does_not_rewrite_the_others(self) -> None:
        for name in ("b.jpg", "c.jpg"):
            self.roll(name)
        folder = self.tmp / "roll"
        self.apply(folder, "date=2023-03-01\n")
        raw = {n: (folder / n).read_bytes() for n in ("b.jpg", "c.jpg")}
        self.roll("a.jpg")
        self.apply(folder, "date=2023-03-01\n")
        self.assertEqual({n: (folder / n).read_bytes() for n in raw}, raw)
        self.assertEqual(self.dates(folder)["a.jpg"], "2023:03:01 00:00:00")
        # A corrected day counts all the frames again.
        self.apply(folder, "date=2023-03-08\n")
        self.assertEqual(self.dates(folder), {f"{n}.jpg": f"2023:03:08 00:00:0{i}" for i, n in enumerate("abc")})

    def test_a_time_in_the_metadata_file_is_written_as_given(self) -> None:
        for name in ("a.jpg", "b.jpg"):
            self.roll(name)
        folder = self.tmp / "roll"
        for given, written in (("2023-03-01 10:30:00", "2023:03:01 10:30:00"),
                               ("2023-03-01T11:30:00.25+09:00", "2023:03:01 11:30:00"),
                               ("2023:03:01 00:00:00", "2023:03:01 00:00:00")):
            self.apply(folder, f"date={given}\n")
            self.assertEqual(self.dates(folder), {"a.jpg": written, "b.jpg": written})
            self.assertIn("No changes needed", self.apply(folder, f"date={given}\n"))

    def test_many_frames(self) -> None:
        self.assertEqual(fmi.frame_datetime("2023-03-01", 1000), "2023:03:01 00:16:40")
        self.assertEqual(fmi.frame_datetime("1960-12-31", 0), "1960:12:31 00:00:00")


class TestIptcDate(DatesCase):  # D11
    def test_the_day_follows_and_the_time_is_never_written(self) -> None:
        for time in ("", "150212", "150212+0100"):
            with self.subTest(time):
                block = b"".join([shapes.dataset(55, "20190508"), shapes.dataset(60, time) if time else b"",
                                  shapes.dataset(90, "Sendai")])
                img = self.roll(folder=f"r{len(time)}", iptc=block)
                before = self.dump(img)
                for day, moved in (("01", True), ("08", True)):
                    self.apply(img.parent, f"date=2023-03-{day}\n")
                    self.assertEqual(self.tags(img, DTO, CREATE, XMP_DTD),
                                     [f"2023:03:{day} 00:00:00", shapes.IPTC_DAY, shapes.IPTC_DAY])
                    # ExifTool adds the record version; the time keeps its bytes.
                    self.assertEqual(raw_value(img, "IPTC").replace(shapes.dataset(0, "\0\x04"), b""),
                                     block.replace(b"20190508", f"202303{day}".encode()))
                    self.assertIn("No changes needed", self.apply(img.parent, f"date=2023-03-{day}\n"))
                self.assertEqual(self.restore(img.parent).returncode, 0)
                self.assert_same_file(before, img, "restore")
                self.assertEqual(raw_value(img, "IPTC"), block)

    @unittest.skipUnless(HAS_TIFFFILE, "tifffile not installed")
    def test_silverfasts_own_block(self) -> None:  # F19: one date, padded with NULs
        block = shapes.dataset(55, "20190508") + b"\0" * 3
        img = self.roll("a.tif", iptc=block, pages=3)
        before = self.dump(img)
        for ini in ("date=2023-03-01\nfilm=Kodak Gold 200\n", "date=2023-03-08\nfilm=\u696d\u52d9\u7528400\n"):
            self.apply(img.parent, ini)
            self.assertIn("No changes needed", self.apply(img.parent, ini))
        self.assertEqual(self.tags(img, DTO, CREATE, shapes.IPTC_DATE, "IPTC:Keywords"),
                         [shapes.V2, shapes.IPTC_DAY, "2023:03:08", "\u696d\u52d9\u7528400"])
        self.assertEqual(self.restore(img.parent).returncode, 0)
        self.assert_same_file(before, img, "restore")
        self.assertEqual(raw_value(img, "IPTC"), block)

    def test_when_the_day_of_the_scan_moves(self) -> None:
        day, moved = {shapes.IPTC_DATE: "2019:05:08"}, shapes.IPTC_DAY
        set_day = {"-IPTC:DateCreated": "2023:03:01"}
        to = {**set_day, "-EXIF:CreateDate": moved, "-XMP-exif:DateTimeDigitized": moved}
        date = {"-EXIF:DateTimeOriginal": shapes.V}
        for snapshot, metadata, own, expected in (
            ({}, {}, {}, {**date, **to}),
            ({CREATE: shapes.NORITSU_BLANK}, {}, {}, {**date, **to}),
            ({DTO: shapes.V}, {}, {DTO: None}, to),  # a file of 1.1.0-dev2
            ({CREATE: SCANNED}, {}, {}, {**date, **set_day}),
            ({XMP_DTD: SCANNED}, {}, {}, {**date, **set_day}),
            ({}, {}, {shapes.IPTC_DATE: "2019:05:08"}, {**date, **set_day}),
            ({}, {"scan_date": "2024-03-10"}, {}, {**date, **set_day, "-EXIF:CreateDate": shapes.SCAN_INI,
                                                   "-XMP-exif:DateTimeDigitized": shapes.SCAN_INI}),
            ({DTO: OLD}, {}, {}, {**date, **set_day, "-EXIF:CreateDate": OLD, "-XMP-exif:DateTimeDigitized": OLD}),
        ):
            self.assertEqual(self.commands({**day, **snapshot}, {"date": "2023-03-01", **metadata}, own), expected)
        self.assertEqual(self.commands(dict(day), {}), {})
        for odd in ("0000:00:00", ""):
            self.assertEqual(self.commands({shapes.IPTC_DATE: odd}, {"date": "2023-03-01"}), {**date, **set_day})

    def test_a_day_corrected_by_another_program_is_kept(self) -> None:
        img = self.roll(iptc=shapes.dataset(55, "20190508"))
        self.apply(img.parent, "date=2023-03-01\n")
        fmi.run_exiftool_with_args_file(["-overwrite_original", "-IPTC:DateCreated=2022:12:24", str(img)])
        for day in ("01", "08"):
            self.assertIn("IPTC:DateCreated ('2022:12:24') was set by another program",
                          self.apply(img.parent, f"date=2023-03-{day}\n"))
            self.assertEqual(self.tags(img, DTO, shapes.IPTC_DATE), [f"2023:03:{day} 00:00:00", "2022:12:24"])

    def test_a_copy_of_the_roll_date_another_program_adds_is_no_scan_date(self) -> None:
        """Lightroom writes the date into the IPTC too: the wrong roll date must not become the day of the scan."""
        img = self.roll()
        self.apply(img.parent, "date=2023-03-01\n")
        fmi.run_exiftool_with_args_file(["-overwrite_original", "-IPTC:DateCreated=2023:03:01",
                                         "-IPTC:TimeCreated=00:00:00+09:00", str(img)])
        self.assertIn("No changes needed", self.apply(img.parent, "date=2023-03-01\n"))
        self.apply(img.parent, "date=2023-03-08\n")
        self.assertEqual(self.tags(img, DTO, CREATE, XMP_DTD, shapes.IPTC_DATE), [shapes.V2, None, None, "2023:03:08"])
        self.assertEqual(self.restore(img.parent).returncode, 0)

    def test_a_day_that_cannot_be_put_back_refuses_the_file(self) -> None:
        img = self.roll(iptc=shapes.dataset(55, "May 2019"))
        raw = img.read_bytes()
        self.assertIn("could not write it back exactly", self.apply(img.parent, "date=2023-03-01\n", rc=1))
        self.assertEqual(img.read_bytes(), raw)


class TestCompanions(DatesCase):
    def test_companions_of_a_date_that_needs_no_write(self) -> None:
        """A file written by 1.1.0-dev1: the date is right, its companions are not."""
        img = self.roll(exif=exif_dates(shapes.V, None, "65", "+09:00"),
                        xmp=shapes.xmp_dates(photoshop_DateCreated="2019-08-15"))
        self.apply(img.parent, "date=2023-03-01\n")
        self.assertEqual(self.tags(img, DTO, CREATE, shapes.SUB_O, shapes.OFF_O, shapes.SUB_D, XMP_DTO, XMP_CREATED),
                         [shapes.V, None, None, None, None, None, shapes.V])
        self.assertIn("No changes needed", self.apply(img.parent, "date=2023-03-01\n"))

    def edit(self, img: Path, *args: str) -> None:
        """Another program."""
        fmi.run_exiftool_with_args_file(["-overwrite_original", "-P", *args, str(img)])

    def test_a_date_corrected_only_in_the_xmp_is_kept(self) -> None:
        """Round 2 check, minor 3 (invariant 8 before rule 5): it was set back without a word."""
        for copies in ({}, {"photoshop_DateCreated": "2019-08-15"}):  # the file's own copy, or none
            with self.subTest(copies=copies):
                img = self.roll(folder=f"r{len(copies)}", xmp=shapes.xmp_dates(**copies) if copies else None)
                self.apply(img.parent, "date=2023-03-01\niso=200\n")
                self.edit(img, "-XMP-photoshop:DateCreated=2022:12:24 18:00:00", "-ExifIFD:OffsetTimeOriginal=+09:00")
                for ini, dto in (("date=2023-03-01\niso=200\n", shapes.V), ("date=2023-03-01\niso=400\n", shapes.V),
                                 ("date=2023-03-08\niso=400\n", shapes.V2)):
                    output = self.apply(img.parent, ini)
                    self.assertIn("XMP-photoshop:DateCreated ('2022:12:24 18:00:00') was set by another program",
                                  output.replace("ExifIFD:OffsetTimeOriginal ('+09:00'), ", ""))
                    self.assertIn("ExifIFD:OffsetTimeOriginal ('+09:00')", output)
                    self.assertEqual(self.tags(img, DTO, XMP_CREATED, shapes.OFF_O),
                                     [dto, "2022:12:24 18:00:00", "+09:00"])
                self.assertEqual(self.restore(img.parent).returncode, 0)
                after = self.dump(img)
                self.assertEqual([after.get(t) for t in (DTO, "ExifIFD:ISO", XMP_CREATED, shapes.OFF_O)],
                                 [None, None, "2022:12:24 18:00:00", "+09:00"])
                self.assertIn("was set by another program", self.apply(img.parent, "date=2023-03-01\niso=200\n"))
                self.assertEqual(self.tags(img, DTO, XMP_CREATED), [shapes.V, "2022:12:24 18:00:00"])

    def test_a_copy_of_the_date_another_program_adds_follows_it(self) -> None:
        """Lightroom writes the date it read into the XMP with every save: not a correction."""
        for i, copy in enumerate(("2023:03:01 00:00:00", "2023:03:01", "2023:03:01 00:00:00.00+09:00", "2023:03:01 00:00")):
            with self.subTest(copy):
                img = self.roll(folder=f"r{i}")
                self.apply(img.parent, "date=2023-03-01\n")
                self.edit(img, f"-XMP-photoshop:DateCreated={copy}", f"-XMP-exif:DateTimeOriginal={copy}")
                output = self.apply(img.parent, "date=2023-03-08\n")
                self.assertNotIn("another program", output)
                self.assertEqual(self.tags(img, DTO, XMP_DTO, XMP_CREATED), [shapes.V2] * 3)
                self.assertIn("No changes needed", self.apply(img.parent, "date=2023-03-08\n"))

    def test_xmp_date_that_cannot_be_put_back_refuses_the_file(self) -> None:
        for value in ("last summer", "2019-08-15T15:02:12+0900", ""):
            with self.subTest(value):
                img = self.roll(folder=f"r{len(value)}", xmp=shapes.xmp_dates(photoshop_DateCreated=value))
                raw = img.read_bytes()
                output = self.apply(img.parent, "date=2023-03-01\n", rc=1)
                self.assertIn("could not write it back exactly", output)
                self.assertEqual(img.read_bytes(), raw)

    def test_blank_or_odd_time_zones_are_not_moved(self) -> None:
        old = {DTO: OLD, shapes.OFF_O: "   :  "}
        self.assertNotIn("-EXIF:OffsetTimeDigitized", self.commands(old, {"date": "2023-03-01"}))
        with self.assertRaises(fmi.DateRefused):
            self.commands({DTO: OLD, shapes.OFF_O: "JST"}, {"date": "2023-03-01"})


class TestCameraGuard(DatesCase):
    def test_a_photo_in_the_roll_is_skipped_and_keeps_its_second(self) -> None:  # M2
        self.roll("a.jpg")
        photo = self.roll("b.jpg", exif=sorted(exif_dates(OLD) + shapes.CAMERA[:1]))
        last = self.roll("c.jpg")
        raw = photo.read_bytes()
        output = self.apply(photo.parent, shapes.INI)
        self.assertIn("b.jpg: skipped, it was made by a camera", output)
        self.assertIn("Total images skipped (made by a camera): 1", output)
        self.assertIn("Total images applied: 2", output)
        self.assertEqual(photo.read_bytes(), raw)
        self.assertEqual(self.tags(last, DTO), ["2023:03:01 00:00:02"])

    def test_include_camera_files(self) -> None:
        img = self.roll(exif=sorted(exif_dates(OLD) + shapes.CAMERA))
        self.apply(img.parent, shapes.INI, "--include-camera-files")
        self.assertEqual(self.tags(img, DTO, CREATE, "IFD0:Make"), [shapes.V, OLD, "Olympus"])


class TestStaleAnalysis(DatesCase):
    def test_a_file_changed_after_the_analysis_is_left_alone(self) -> None:  # S5
        img = self.roll(exif=exif_dates(OLD))
        options = fmi.AnalysisOptions()
        analysis = fmi.analyse_image(img, {"date": "2023-03-01"}, 0, self.backups, options)
        self.assertFalse(self.backups.exists())
        fmi.run_exiftool_with_args_file(["-overwrite_original", f"-ExifIFD:DateTimeOriginal={SCANNED}", str(img)])
        raw = img.read_bytes()
        with self.assertLogs("film_metadata_injector", "ERROR") as logs:
            result = fmi.backup_and_apply(img, analysis.commands, self.backups, analysed=analysis.snapshot)
        self.assertEqual(result, fmi.FAILED)
        self.assertIn("Run again", logs.output[0])
        self.assertEqual(img.read_bytes(), raw)
        self.assertFalse(fmi.backup_path_for(img, self.backups).exists())
        analysis = fmi.analyse_image(img, {"date": "2023-03-01"}, 0, self.backups, options)
        self.assertEqual(fmi.backup_and_apply(img, analysis.commands, self.backups, analysed=analysis.snapshot),
                         fmi.APPLIED)


class TestBackupVersion(DatesCase):  # S7
    def record(self, img: Path) -> Dict[str, Any]:
        return json.loads(fmi.backup_path_for(img, self.backups).read_text(encoding="utf-8"))

    def as_dev1(self, img: Path) -> None:
        """Turn the record into what 1.1.0-dev1 left: format 2, without the tags of the later ones."""
        self.as_old(img, 2)

    def as_old(self, img: Path, version: int) -> None:
        data = self.record(img)
        data["format_version"] = version
        for entry in data["entries"]:
            entry["tool_version"] = f"1.1.0-dev{version - 1}"
            for key in {"before", "after", "intended"} & set(entry):
                entry[key] = {t: v for t, v in entry[key].items() if fmi._first_format(t) <= version}
        fmi.backup_path_for(img, self.backups).write_text(json.dumps(data), encoding="utf-8")

    def test_a_dev1_record_gets_new_entries_and_restores_everything(self) -> None:
        img = self.roll(exif=exif_dates(None, SCANNED, "65", "+09:00"),
                        xmp=shapes.xmp_dates(exif_DateTimeOriginal="2019-08-15T15:02:12"))
        before = self.dump(img)
        # What dev1 wrote: the date alone.
        commands = [("-EXIF:DateTimeOriginal", "", shapes.V, "date"), ("-EXIF:ISO", "", "200", "iso")]
        self.assertEqual(fmi.backup_and_apply(img, commands, self.backups), fmi.APPLIED)
        self.as_dev1(img)
        self.apply(img.parent, "date=2023-03-08\n")
        self.assertEqual(self.tags(img, DTO, CREATE, shapes.SUB_O, XMP_DTO),
                         ["2023:03:08 00:00:00", SCANNED, None, "2023:03:08 00:00:00"])
        self.assertEqual(self.record(img)["format_version"], fmi.BACKUP_FORMAT_VERSION)
        self.assertEqual(self.restore(img.parent).returncode, 0)
        self.assert_same_file(before, img, "restore of a record begun by dev1")

    def test_a_dev1_record_alone_restores(self) -> None:
        img = self.roll(exif=exif_dates(OLD, SCANNED, "65"),
                        xmp=shapes.xmp_dates(photoshop_DateCreated="2019-08-15"))
        before = self.dump(img)
        for pending in (False, True):
            with self.subTest(pending=pending):
                self.assertEqual(fmi.backup_and_apply(img, [("-EXIF:ISO", "", "200", "iso")], self.backups),
                                 fmi.APPLIED)
                self.as_dev1(img)
                if pending:  # the first dev1 build recorded no "intended"
                    data = self.record(img)
                    data["entries"] = data["entries"][-1:]
                    data["entries"][0]["status"] = "pending"
                    del data["entries"][0]["after"], data["entries"][0]["intended"]
                    fmi.backup_path_for(img, self.backups).write_text(json.dumps(data), encoding="utf-8")
                (img.parent / "film-metadata.ini").write_text("iso=200\n", encoding="utf-8")
                self.assertEqual(self.restore(img.parent).returncode, 0)
                self.assert_same_file(before, img, "restore")

    def test_a_failed_write_leaves_a_dev1_record_as_it_was(self) -> None:
        img = self.roll()
        self.assertEqual(fmi.backup_and_apply(img, [("-EXIF:ISO", "", "200", "iso")], self.backups), fmi.APPLIED)
        self.as_dev1(img)
        record = self.record(img)
        with mock.patch.object(fmi, "read_back_problem", lambda *args: "of this test"):
            with self.assertLogs("film_metadata_injector", "ERROR") as logs:
                result = fmi.backup_and_apply(img, [("-EXIF:ISO", "", "400", "iso")], self.backups)
        self.assertEqual(result, fmi.FAILED)
        self.assertIn("of this test", logs.output[0])
        self.assertEqual(self.record(img), record)

    def test_a_newer_format_is_refused(self) -> None:
        img = self.roll()
        self.apply(img.parent, "date=2023-03-01\n")
        path, raw = fmi.backup_path_for(img, self.backups), img.read_bytes()
        path.write_text(json.dumps({**self.record(img), "format_version": fmi.BACKUP_FORMAT_VERSION + 1}),
                        encoding="utf-8")
        self.assertIn("newer version", self.apply(img.parent, "date=2023-03-08\n", rc=1))
        self.assertEqual(self.restore(img.parent).returncode, 1)
        self.assertEqual(img.read_bytes(), raw)


class TestNoMemory(DatesCase):
    def test_without_the_backups_the_tools_date_is_any_other_date(self) -> None:  # S6
        """Worst case of a lost backup, documented: a wrong roll date is moved to an empty CreateDate."""
        img = self.roll()
        self.apply(img.parent, "date=2023-03-01\n")
        self.assertIn("No changes needed", self.apply(img.parent, "date=2023-03-01\n"))
        shutil.rmtree(self.backups)
        self.assertIn("No changes needed", self.apply(img.parent, "date=2023-03-01\n"))
        self.apply(img.parent, "date=2023-03-08\n")
        self.assertEqual(self.tags(img, DTO, CREATE), ["2023:03:08 00:00:00", shapes.V])


class TestCommands(DatesCase):
    def test_every_command_is_a_managed_tag(self) -> None:
        with self.assertRaises(ValueError):
            fmi.intended_values({}, [("-EXIF:Software", "", "x", "software")])
        img = self.roll()
        with self.assertRaises(ValueError):
            fmi.backup_and_apply(img, [("-EXIF:Software", "", "x", "software")], self.backups)
        self.assertFalse(fmi.backup_path_for(img, self.backups).exists())
        in_ifd0 = ("EXIF:Make", "EXIF:Model", "EXIF:Artist", "EXIF:Copyright")
        read = {a[1:].rstrip("*").replace("EXIF:", "IFD0:" if a[1:] in in_ifd0 else "ExifIFD:")
                for a in fmi.SNAPSHOT_READ_ARGS}
        self.assertLessEqual(set(fmi._COMMAND_TARGETS.values()), read, "the backup reads every tag a run writes")


if __name__ == "__main__":
    unittest.main(verbosity=2)
