#!/usr/bin/env python3
"""
Tests of the metadata file (v1.1.0-dev4): the INI rows N1 to N9 of the plan.
Each bad file stands in a --recursive run next to a good roll, which must be
done all the same. Also what the run prints and reports (--details,
--report, --log), and the metadata menu.

Run:  python -m unittest discover -s tests -v
"""

import csv
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shapes  # noqa: E402
from shapes import exif_dates  # noqa: E402
from test_keywords_iptc import TextCase  # noqa: E402

import film_metadata_injector as fmi  # noqa: E402

GOOD = "camera_make=Olympus\ncamera_model=Pen-F\nfilm=Kodak Gold 200\n"


class IniCase(TextCase):
    def batch(self, data: Any, name: str = "film-metadata.ini", *options: str) -> Any:
        """A run over a/ (this metadata file), b/ (a good one): the result, and a's image and its bytes."""
        root = self.tmp / f"batch{len(list(self.tmp.iterdir()))}"
        bad = shapes.build(root / "a" / "x.jpg", exif=exif_dates(shapes.OLD))
        good = shapes.build(root / "b" / "x.jpg", exif=exif_dates())
        (bad.parent / name).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        (good.parent / "film-metadata.ini").write_text(GOOD, encoding="utf-8")
        raw = bad.read_bytes()
        result = self.run_injector(str(root), "--recursive", "--apply", *options)
        result.out = result.stdout + result.stderr
        self.assertNotIn("Traceback", result.out)
        self.assertEqual(self.tags(good, "IFD0:Make"), ["Olympus"], "the good folder is done")
        return result, bad, raw

    def stops(self, data: Any, *says: str, name: str = "film-metadata.ini") -> None:
        result, img, raw = self.batch(data, name)
        self.assertEqual(result.returncode, 1, result.out)
        line = next(line for line in result.out.splitlines() if "Nothing written in" in line)
        for text in (str(img.parent), name, *says):
            self.assertIn(text, line)
        self.assertIn("Folders left out, their metadata file cannot be used: 1", result.out)
        self.assertEqual(img.read_bytes(), raw)


class TestMetadataFile(IniCase):
    def test_N1_utf8_with_and_without_bom(self) -> None:
        for bom in (b"", b"\xef\xbb\xbf"):
            result, img, _ = self.batch(bom + "film=Fuji \u696d\u52d9\u7528400\r\nnotes=a\rcamera_make=Nikon".encode())
            self.assertEqual(result.returncode, 0, result.out)
            self.assertEqual(self.tags(img, "IPTC:Keywords", "IFD0:Make"), [shapes.FUJI, "Nikon"])

    def test_N2_other_encodings(self) -> None:
        text = "iso=200\nnotes=\u4ed9\u53f0\n"
        self.stops(text.encode("cp932"), "not UTF-8 text (line 2)")
        self.stops("notes=Bragan\u00e7a\n".encode("cp1252"), "not UTF-8 text (line 1)")
        for encoding in ("utf-16", "utf-16-le", "utf-16-be"):
            self.stops("film=Gold\n".encode(encoding), "it looks like UTF-16")

    def test_N3_unknown_keys(self) -> None:
        self.stops("rol=23\nfilm=x\nFILMS=y\n", "'rol', 'films'", "the keys are camera_make, camera_model, film")
        self.stops("camera-make=Nikon\n", "'camera-make'")

    def test_N3_letter_case_does_not_matter(self) -> None:
        result, img, _ = self.batch("Film=Kodak Gold 200\n ISO = 200\nCamera_Make=Nikon\n[roll]\n")
        self.assertEqual(result.returncode, 0, result.out)
        self.assertEqual(self.tags(img, "IPTC:Keywords", "ExifIFD:ISO", "IFD0:Make"), ["Kodak Gold 200", "200", "Nikon"])

    def test_lines_that_would_be_lost(self) -> None:
        self.stops("iso=200\nfilm Kodak Gold\n", "line 2 has no '='", "film Kodak Gold")
        self.stops("film=a\niso=200\nFilm=b\n", "film is in it twice")

    def test_N4_quotes(self) -> None:
        for text, value in (
            ('"roll #3 ; half frame"', "roll #3 ; half frame"), ('"a" ; comment', "a"), ("'a';b", "a"), ('""', ""),
            ('"Summer" trip', '"Summer" trip'), ('"a" and "b"', '"a" and "b"'), ("'60s lens", "'60s lens"),
            ("'60s lens' ; x", "60s lens"), ("C-41 ; at home", "C-41"), ("roll #3", "roll #3"), ('"', '"'),
            ("Tri-X 'old' ; x", "Tri-X 'old'"), ("a;b", "a;b"), ("", ""), ("=x", "=x"),
        ):
            self.assertEqual(fmi.ini_value(text), value, text)
        result, img, _ = self.batch('notes="Summer" trip\n')
        self.assertEqual(self.tags(img, "ExifIFD:UserComment"), ['Notes: "Summer" trip'])

    def test_N5_camera_make_alone(self) -> None:
        ini = "camera_make=Minolta\nfilm=Kodak Gold 200\n"
        img = self.roll(exif=exif_dates())
        self.edit(img, "-IFD0:Model=Perfection V700")
        before = self.dump(img)
        self.apply(img.parent, ini)
        self.assertEqual(self.tags(img, "IFD0:Make", "IFD0:Model"), ["Minolta", None])
        self.assertEqual(self.tags(img, "ExifIFD:UserComment"),
                         ["Film: Kodak Gold 200 | Scanner: EPSON Perfection V700"])
        self.assertIn("No changes needed", self.apply(img.parent, ini))
        self.apply(img.parent, ini + "camera_model=X-700\n")
        self.apply(img.parent, ini)  # the tool's own model goes too
        self.assertEqual(self.tags(img, "IFD0:Model"), [None])
        self.assertEqual(self.restore(img.parent).returncode, 0)
        self.assert_same_file(before, img, "restore")
        # A model another program wrote after the run is not the scanner's.
        self.apply(img.parent, ini)
        self.edit(img, "-IFD0:Model=Hi-Matic AF")
        for _ in range(2):
            self.assertIn("its Model ('Hi-Matic AF') was set by another program", self.apply(img.parent, ini))
        self.assertEqual(self.tags(img, "IFD0:Model"), ["Hi-Matic AF"])

    def test_N5_a_model_set_by_hand_before_the_camera_came_into_the_file(self) -> None:
        img = self.roll(exif=exif_dates())
        self.apply(img.parent, "film=x\n")
        self.edit(img, "-IFD0:Model=Hi-Matic AF")
        self.apply(img.parent, "film=y\n")
        self.assertIn("was set by another program", self.apply(img.parent, "film=y\ncamera_make=Minolta\n"))
        self.assertEqual(self.tags(img, "IFD0:Make", "IFD0:Model"), ["Minolta", "Hi-Matic AF"])
        # Set before the first run, it is the scanner's, also after a restore.
        img = self.roll(folder="r2", exif=exif_dates())
        self.edit(img, "-IFD0:Model=V700")
        self.apply(img.parent, "camera_make=Minolta\n")
        self.assertEqual(self.restore(img.parent).returncode, 0)
        self.apply(img.parent, "camera_make=Minolta\n")
        self.assertEqual(self.tags(img, "IFD0:Model"), [None])

    def test_N5_only_page_one_loses_its_model(self) -> None:
        import test_restore_backup as t
        if not t.HAS_TIFFFILE:
            self.skipTest("tifffile not installed")
        folder = self.tmp / "roll"
        pages = [{"ifd": [t.MAKE_EPSON, shapes.text_entry(0x0110, f"V{n}")]} for n in (1, 2)]
        t.tiff_with_blocks(folder / "a.tif", pages)
        before = self.dump(folder / "a.tif")
        self.apply(folder, "camera_make=Minolta\n")
        self.assertEqual(self.tags(folder / "a.tif", "IFD0:Model", "IFD1:Model"), [None, "V2"])
        self.assertEqual(self.restore(folder).returncode, 0)
        self.assert_same_file(before, folder / "a.tif", "restore")

    def test_N5_camera_model_alone(self) -> None:
        self.stops("camera_model=F3\nfilm=x\n", "camera_model without camera_make")
        self.stops("camera_make=\ncamera_model=F3\n", "camera_model without camera_make")

    def test_N6_dates_iso_and_precision(self) -> None:
        for text, *says in (
            ("date=2023-02-30", "date is not a date ('2023-02-30')"), ("scan_date=03/10/2024", "scan_date is not a date"),
            ("date=\uff12\uff10\uff12\uff13-03-01", "date is not a date"),
            ("iso=fast", "iso is not a whole number"), ("iso=400.5", "whole number"), ("iso=nan", "whole number"),
            ("iso=0", "from 1 to 65535"), ("iso=102400", "from 1 to 65535"), ("iso=-5", "whole number"),
            ("date_precision=unkown", "date_precision must be roll, exact or unknown"),
        ):
            with self.subTest(text):
                self.assertRaises(fmi.MetadataParseError, self.parse, text)
        self.stops("film=x\niso=fast\ndate=2023-02-30\n", "iso is not a whole number", "date is not a date ('2023-02-30')")
        self.assertEqual([fmi.iso_value(v) for v in ("400", 400, "0400", "400.0", "", None, " ")],
                         [400, 400, 400, 400, None, None, None])

    def parse(self, text: str) -> Dict[str, Any]:
        path = Path(tempfile.mkdtemp(dir=self.tmp)) / "film-metadata.ini"
        path.write_text(text, encoding="utf-8")
        return fmi.parse_ini(path)

    def test_N7_limits_and_bars(self) -> None:
        self.stops(f"film={'x' * 65}\n", "film is 65 bytes long", "holds 64")
        self.stops(f"film={chr(0x4f0a) * 22}\n", "film is 66 bytes long")
        for key in ("film", "dev"):
            self.stops(f"{key}=a | b\n", f"{key} has a '|'")
        self.parse(f"film={'x' * 64}\nnotes=a | b\nlens=a|b\n")
        self.stops("notes=a\x07b\n", "notes has a control character")

    def test_N8_empty_files(self) -> None:
        for text in ("", "\n; nothing here\n# nor here\n", "film=\niso=\ndate=\ncamera_model=\n", b"\xef\xbb\xbf"):
            result, img, raw = self.batch(text)
            self.assertEqual(result.returncode, 0, result.out)
            self.assertIn("is empty (every field blank): it asks for no change", result.out)
            self.assertEqual(img.read_bytes(), raw)

    def test_N9_yaml_without_pyyaml(self) -> None:
        shim = self.tmp / "shim"
        shim.mkdir()
        (shim / "yaml.py").write_text("raise ImportError('blocked')\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(shim)}):
            self.stops("film: x\n", "PyYAML is not installed", name="film-metadata.yaml")

    @unittest.skipUnless(fmi.YAML_AVAILABLE, "PyYAML not installed")
    def test_yaml_goes_through_the_same_checks(self) -> None:
        self.stops("rol: 23\n", "'rol'", name="film-metadata.yaml")
        self.stops("film: Bragan\u00e7a\n".encode("cp1252"), "not UTF-8", name="film-metadata.yaml")
        self.stops("iso: fast\n", "iso is not", name="film-metadata.yml")
        self.assertRaises(fmi.MetadataParseError, fmi.validate_metadata, [("film", ["a", "b"])])

    def test_the_example_files_are_valid(self) -> None:
        for path in sorted((Path(fmi.__file__).parent / "examples").glob("*.ini")):
            self.assertTrue(set(fmi.parse_ini(path)) <= set(fmi.INI_KEYS), path.name)


class TestOutput(IniCase):
    """What a run prints, and --details, --report and --log (M13, M15)."""

    def rolls(self) -> Path:
        root = self.tmp / "rolls"
        shapes.build(root / "a" / "1.jpg", exif=exif_dates(shapes.OLD, shapes.SCANNED))
        shapes.build(root / "a" / "2.jpg", exif=exif_dates("yesterday at 15h"))
        shapes.build(root / "a" / "3.jpg", exif=sorted(exif_dates(shapes.OLD) + shapes.CAMERA))
        shapes.build(root / "a" / "4.jpg", exif=[(0x9286, 7, b"ASCII\0\0\0Bought at the market")])
        shapes.build(root / "b" / "1.jpg", exif=exif_dates())
        (root / "a" / "film-metadata.ini").write_text(
            "camera_make=Olympus\nfilm=Fuji \u696d\u52d9\u7528400\ndate=2023-03-01\n", encoding="utf-8")
        (root / "b" / "film-metadata.ini").write_text("rol=1\n", encoding="utf-8")
        return root

    def rows(self, path: Path) -> List[Dict[str, str]]:
        with open(path, encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))

    def test_one_line_per_folder(self) -> None:
        root = self.rolls()
        result = self.run_injector(str(root), "--recursive")
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, out)
        line = next(line for line in out.splitlines() if "would change (" in line)
        for text in (str(root / "a"), "2 of 4 image(s) would change (", "Make 2", "DateTimeOriginal 2", "IPTC:Keywords 2",
                     "UserComment 1", "1 refused (see above)", "1 skipped (made by a camera)"):
            self.assertIn(text, line)
        self.assertNotIn("Detected changes", out)
        self.assertIn("Dry-run mode: nothing was written.", out)
        self.assertIn("Detected changes", self.run_injector(str(root), "--recursive", "--details").stdout)

    def test_brackets_are_shown_in_the_table(self) -> None:
        img = self.roll("scan [x].jpg", exif=exif_dates())
        (img.parent / "film-metadata.ini").write_text("lens=50 [a] mm\n", encoding="utf-8")
        table = self.run_injector(str(img.parent), "--details").stdout  # the log goes to stderr
        self.assertIn("scan [x].jpg", table)
        self.assertIn("50 [a] mm", table)

    def test_report(self) -> None:
        root = self.rolls()
        images = {p: p.read_bytes() for p in root.rglob("*.jpg")}
        path = self.tmp / "report.csv"
        self.run_injector(str(root), "--recursive", "--report", str(path))
        self.assertEqual({p: p.read_bytes() for p in root.rglob("*.jpg")}, images)
        rows = self.rows(path)
        got = {(Path(r["folder"]).name, r["file"], r["result"]) for r in rows}
        self.assertEqual(got, {("a", "1.jpg", "would change"), ("a", "2.jpg", "refused"), ("a", "3.jpg", "skipped"),
                               ("a", "4.jpg", "would change"), ("b", "", "folder left out")})
        reason = {(Path(r["folder"]).name, r["file"]): r["reason"] for r in rows}
        for key, text in ((("a", "1.jpg"), "only in the backup"), (("a", "2.jpg"), "neither a date nor blank"),
                          (("a", "3.jpg"), "made by a camera"), (("a", "4.jpg"), "is not from this tool"),
                          (("b", ""), "no such key: 'rol'")):
            self.assertIn(text, reason[key])
        self.assertIn({"folder": str(root / "a"), "file": "1.jpg", "tag": "ExifIFD:DateTimeOriginal", "action": "set",
                       "old": shapes.OLD, "new": shapes.V, "result": "would change", "reason": reason["a", "1.jpg"]}, rows)
        self.assertIn(("IPTC:Keywords", "add", shapes.FUJI), {(r["tag"], r["action"], r["new"]) for r in rows})

        # The same file again, by the run that writes; what it says is what was done.
        planned = {(r["file"], r["tag"], r["action"], r["old"], r["new"]) for r in rows}
        for workers in ("1", "4"):
            self.run_injector(str(root), "--recursive", "--apply", "--workers", workers, "--report", str(path))
            rows = self.rows(path)
            if workers == "1":
                self.assertEqual({(r["file"], r["tag"], r["action"], r["old"], r["new"]) for r in rows}, planned)
                self.assertEqual({r["result"] for r in rows if r["file"] == "1.jpg"}, {"changed"})
            else:
                self.assertEqual({r["file"]: r["result"] for r in rows},
                                 {"1.jpg": "no change", "2.jpg": "refused", "3.jpg": "skipped", "4.jpg": "no change",
                                  "": "folder left out"})

    def test_a_refusal_at_the_write_is_in_the_report(self) -> None:
        img = self.roll(exif=exif_dates())
        report = fmi.Report(self.tmp / "r.csv")
        real = fmi.run_exiftool_with_args_file

        def cut(args: Any, timeout: int = 60) -> Any:
            result = real(args, timeout=timeout)
            if "-o" in args:
                result.stderr = "Warning: something was cut\n"
            return result

        with mock.patch.object(fmi, "run_exiftool_with_args_file", cut), mock.patch("sys.stdout"):
            counts = fmi.process_folder(img.parent, {"film": "x"}, True, backup_root=self.backups, report=report)
        report.close()
        self.assertEqual(counts, (0, 1, 0))
        for row in self.rows(self.tmp / "r.csv"):
            self.assertEqual(row["result"], "refused")
            self.assertIn("something was cut", row["reason"])

    def test_report_and_log_never_take_another_file(self) -> None:
        root = self.rolls()
        other = self.tmp / "other.csv"
        other.write_text("folder,mine\n", encoding="utf-8")
        for option, target in (("--report", root / "a" / "1.jpg"), ("--report", root / "b" / "film-metadata.ini"),
                               ("--report", other), ("--log", other), ("--log", root / "a" / "1.jpg"),
                               ("--report", self.tmp / "none" / "r.csv"), ("--log", root)):
            before = target.read_bytes() if target.is_file() else None
            result = self.run_injector(str(root), option, str(target))
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(f"{option}: ", result.stderr)
            self.assertEqual(target.read_bytes() if target.is_file() else None, before)
        self.assertEqual(self.run_injector(str(root), "--restore", "--report", str(self.tmp / "r.csv")).returncode, 2)

    def test_log(self) -> None:
        root, log = self.rolls(), self.tmp / "run.log"
        for _ in range(2):
            self.run_injector(str(root), "--recursive", "--log", str(log))
        text = log.read_text(encoding="utf-8")
        self.assertEqual(text.count("Nothing written in"), 2, "added at the end")
        self.assertRegex(text, r"\A\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \| INFO \| ")

    def test_files_another_exiftool_left(self) -> None:
        img = self.roll(exif=exif_dates())
        for name in ("a.jpg_exiftool_tmp", "gone.jpg_exiftool_tmp"):
            (img.parent / name).write_bytes(b"x")
        out = self.apply(img.parent, "film=x\n")
        self.assertRegex(out, r"a\.jpg_exiftool_tmp' was left there .*safe to delete")
        self.assertRegex(out, r"gone\.jpg_exiftool_tmp' was left there .*may be the only copy")
        self.assertEqual(len(list(img.parent.glob("*_exiftool_tmp"))), 2)


@unittest.skipUnless(importlib.util.find_spec("rich"), "rich not installed")
class TestMetadataMenu(IniCase):  # M18
    def test_every_value_reads_back(self) -> None:
        import film_metadata_menu as menu
        for value in ("trip", "a ; b", '"Summer"', '"Summer" trip', "'60s lens' test", "x 'y' ; \"z\"", "'a' ; b", "#3", ";x"):
            with self.subTest(value):
                line = menu.ini_line("notes", value)
                wanted = value if "\"z\"" not in value else "x 'y' ; 'z'"  # both quotes and a semicolon
                self.assertEqual(fmi.ini_value(line.partition("=")[2]), wanted)

    def test_typed_quotes(self) -> None:
        """Quotes around the whole answer are dropped (a path pasted with them); others belong to the value."""
        import film_metadata_menu as menu
        for typed, wanted in (('"Summer" trip', '"Summer" trip'), ('the "Summer"', 'the "Summer"'), ("'60s lens", "'60s lens"),
                              ("dogs'", "dogs'"), ('"a" and "b"', '"a" and "b"'), ('"C:\\my scans"', "C:\\my scans"),
                              ("'C:\\my scans'", "C:\\my scans"), ('"', '"'), ('""', "old"), ("", "old")):
            with self.subTest(typed), mock.patch.object(menu.console, "input", return_value=f" {typed} "):
                self.assertEqual(menu.ask("Notes", "old"), wanted)

    def test_settings_of_an_older_menu(self) -> None:
        """Threshold and dedup mode are gone from the menu; an old settings file with them still loads."""
        import film_metadata_menu as menu
        path = self.tmp / menu.CONFIG_NAME
        old = {"default_workers": 3, "default_threshold": "2015-01-01", "default_dedup": "normalize",
               "last_threshold": "2015-01-01", "last_dedup": "preserve", "last_path": "x",
               "presets": {"p": {"last_path": "y", "last_dedup": "normalize"}}}
        path.write_text(json.dumps(old), encoding="utf-8")
        with mock.patch.object(menu.ConfigManager, "_get_config_path", lambda self: path):
            cfg = menu.ConfigManager()
            self.assertEqual((cfg.config.default_workers, cfg.config.last_path), (3, "x"))
            cfg.apply_session(cfg.config.presets["p"])
            self.assertEqual(cfg.config.last_path, "y")
        self.assertEqual(menu.MenuConfig().default_workers, 2)
        args = menu.build_args({"path": "y", "workers": 2, "threshold": "2015-01-01", "dedup": "preserve"}, True)
        self.assertEqual(args, ["y", "--apply", "--workers", "2"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
