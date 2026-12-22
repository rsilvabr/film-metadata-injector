# Film Metadata Injector

CLI tool that injects analog film metadata—read from `film-metadata.yaml` or `film-metadata.ini` files—directly into the EXIF/IPTC/XMP of scanned photos (JPEG/TIFF).

> **Note on restore:** `--restore` puts back only the tags this script writes, as they were before its first run, each in the page/group it was in. Nothing else in the file is touched — not the page structure of a multi-page TIFF, not tags another program wrote. A managed tag that another program changed after the run is left as it is, and the restore says so. The backup holds those tags only (no pixels), so for full archival safety keep separate full-file backups.

## The Problem

A scan does not know when the photo was taken. Film scanners (Noritsu, Frontier, Nikon Coolscan, Epson, Plustek, etc.) leave `DateTimeOriginal` blank, or put the date of the scan there, or `2001:01:01` because the internal clock was never set. A photo shot in 2022 then sorts in Lightroom by the day it was scanned.

This script fixes that:

- **Writes the roll's date** into `DateTimeOriginal`, whatever the scanner left there, one second apart per frame so the roll keeps its order
- **Moves a real scanner date to `DateTimeDigitized`** if that is empty, preserving history
- **Injects camera, film stock, ISO, lens, development process, roll number, headline, and notes** into EXIF, IPTC and XMP
- **Adds your name and copyright**, if you give them

## Expected Folder Structure

```
📁 Session_2023-05-15/
   ├── film-metadata.yaml
   ├── photo_001.jpg
   ├── photo_002.tif
   └── ...
```

One folder = one film roll. The `film-metadata.yaml` (or `.ini`) inside the folder describes metadata shared by every photo in that folder.

## Metadata File Format

### YAML (`film-metadata.yaml`)

```yaml
camera_make: Nikon
camera_model: F3
film: Kodak Portra 400
iso: 400
date: 2022-08-15          # Exposure date (the roll)
date_precision: roll      # roll | exact | unknown
lens: 50mm f/1.4
dev: C-41
scan_date: 2024-03-10     # Optional: when scanned
roll: 23                  # Optional: your number for the roll
lab_no: 1005              # Optional: the lab's number
headline: "Test shoot"    # Optional: what the roll shows
notes: "At the park, half frame"
```

### INI (`film-metadata.ini`) — simple fallback

```ini
camera_make=Nikon
camera_model=F3
film=Kodak Portra 400
iso=400
date=2022-08-15
date_precision=roll
lens=50mm f/1.4
dev=C-41
scan_date=2024-03-10
roll=23
lab_no=1005
headline=Test shoot
notes=At the park, half frame
```

In INI files, ` ;` starts an inline comment, so wrap a value in quotes if it needs a semicolon: `notes="roll #3 ; half frame"`. Quotes count only around the whole value: `notes="Summer" trip` keeps them. A `#` never starts a comment mid-value, because film notes use it constantly (`roll #3`). The menu's metadata wizard quotes automatically when needed.

### A mistake in the file stops that folder

Nothing is written in a folder whose metadata file has a mistake; the run names every mistake it finds there, does the other folders and ends with exit code 1. A roll written in part would only have to be written again after the correction. A mistake is:

- a key that does not exist (`rol=23`, `camera-make=`), a key given twice, a line without `=`. Letter case does not matter: `Film=` is `film=`;
- a `date` or `scan_date` that is not a date, an `iso` that is not a whole number from 1 to 65535, a `date_precision` other than `roll`, `exact`, `unknown`;
- a value too long for its IPTC field, a `|` in `film`, `dev`, `roll` or `lab_no` (it separates the fields of the `UserComment`), a control character;
- `camera_model` without `camera_make`;
- a file that is not UTF-8 (with or without BOM), or a `.yaml` file when PyYAML is not installed.

An empty field, or an empty file, is no mistake: it asks for no change.

See the `examples/` folder for ready-to-use templates.

### YAML vs INI — Which to use?

| Feature | YAML | INI |
|---------|------|-----|
| Readability | Better for complex data | Simple `key=value` |
| Comments | `# comment` | `; comment` |
| Speed to write | Slower (indentation) | Faster (any text editor) |
| Use case | When you need structure | Quick edits in Notepad |

**INI is recommended**: just open Notepad and type `key=value`. YAML needs PyYAML and does nothing more here.

## Field Mapping

| YAML/INI Field | EXIF/IPTC Destination | Behavior |
|----------------|-----------------------|----------|
| `camera_make` | `EXIF:Make` | Overwrite if different. Old scanner Make/Model saved in `UserComment`. Without a `camera_model` (a compact whose model you do not know) the scanner's `Model` is deleted, or the file would say "Canon QSS-32_33". |
| `camera_model` | `EXIF:Model` | Overwrite if different. Old scanner Make/Model saved in `UserComment`. Needs a `camera_make`. |
| `film` | `EXIF:UserComment` + `IPTC:Keywords` + `XMP-dc:Subject` | Part of the `UserComment` text; also added as a keyword. See "Keywords and IPTC" below. At most 64 bytes (a Japanese character takes 3), no `\|`. |
| `date` | `EXIF:DateTimeOriginal`, and the XMP and IPTC copies of the date the file has | See "Dates" below |
| `scan_date` | `EXIF:CreateDate` + `XMP-exif:DateTimeDigitized` | Overwrite if different; the same value in EXIF and XMP |
| `lens` | `EXIF:LensModel` | Overwrite if different |
| `iso` | `EXIF:ISO` | Overwrite if different |
| `dev`, `notes` | `EXIF:UserComment` | Part of comprehensive `UserComment` string |
| `roll` | `EXIF:UserComment` + `XMP-photoshop:TransmissionReference` + `IPTC:OriginalTransmissionReference` | As given in the `UserComment`; in the other two (the "Job Identifier" of Lightroom and Capture One) as `Roll 0023`, so that rolls sort: `125-126` becomes `Roll 0125-0126`, other text stays. At most 32 bytes with the word `Roll`. |
| `lab_no` | `EXIF:UserComment` | Part of comprehensive `UserComment` string, as `Lab: 1005` |
| `headline` | `XMP-photoshop:Headline` + `IPTC:Headline` | See "Author, copyright, headline, roll" below. At most 256 bytes. |
| `author` | `EXIF:Artist` + `XMP-dc:Creator` + `IPTC:By-line` | The same; or `--author` for all folders. At most 32 bytes. |
| `copyright` | `EXIF:Copyright` + `XMP-dc:Rights` + `IPTC:CopyrightNotice` | The same; or `--copyright` for all folders. At most 128 bytes. |
| `date_precision` | **Not written** | Logged only for reference |

### Dates

The files are scans, so the date in the metadata file (the roll's) is the one that belongs in `DateTimeOriginal`. No date the scanner wrote is taken for the exposure date, whatever its year.

**What is written.** If `date` has no time, each frame gets that day at midnight plus one second per frame, counted by file name among all the images of the folder: `00:00:00`, `00:00:01`, `00:00:02`... Programs that sort by capture time then show the roll in order. If `date` has a time (`2022-08-15 14:30:00`), every frame gets exactly that. EXIF dates have no fraction of a second and no time zone here: those are left out of a `date` that has them.

**What happens to the date already in `DateTimeOriginal`:**

| In the file | What the script does |
|---|---|
| The date it would write | Nothing. |
| Blank: absent, empty, spaces, zeros, or the Frontier's `    :  :     :  :  ` | Replaced. A blank is never moved anywhere. |
| A date this script wrote (it knows from the backup) | Kept if it is the same day, so a frame added to the folder later does not rewrite the others. If you corrected the `date` in the metadata file, replaced. It is never moved to `CreateDate`. |
| A date this script wrote and another program changed since | Left as it is, with a warning at every run that names the file and both dates. |
| The day of the metadata file at a frame's time — midnight plus fewer seconds than the folder has images, or up to ten minutes past midnight, without a fraction of a second or a time zone — that the backup does not know (written by v1.0.0, or the folder was moved away from its backups) | Taken for the script's own: kept, and never moved to `CreateDate`. If `date` has a time, it is replaced, and the run says so. |
| Any other date (the scanner's) | Replaced. If neither `CreateDate` nor `XMP-exif:DateTimeDigitized` has a date and there is no `scan_date`, the old date moves to `EXIF:CreateDate` (ExifTool's name for `DateTimeDigitized`) and `XMP-exif:DateTimeDigitized`, with its fraction of a second and time zone. If one of them already has a date, that is kept and the old one stays in the backup only (the run says so). |
| Text that is not a date | The file is not touched and counts as failed. |

With the new date, the tags that would contradict it go too: `SubSecTimeOriginal` and `OffsetTimeOriginal` of the old date are deleted (the run says so if they do not move with the date), and `XMP-exif:DateTimeOriginal` and `XMP-photoshop:DateCreated` are set to the new date if the file has them (never created). One of these four that another program set after the script had written the file — a date corrected only in the XMP (the "Date Created" field of Bridge and Lightroom), a time zone added — is left as it is, with a warning at every run. A copy that only repeats the file's date, as Lightroom writes with every save, is not a correction and follows the date.

`IPTC:DateCreated` follows in the same way: its day is set to the new date's if the file has the tag. SilverFast leaves the day of the scan there; if neither `CreateDate` nor `XMP-exif:DateTimeDigitized` has a date, there is no `scan_date` and no old `DateTimeOriginal` moves there, that day moves to `CreateDate` first. `IPTC:TimeCreated` is never written: ExifTool cannot write a time without adding this computer's time zone.

If `date` is missing, or `date_precision` is `unknown`, none of these tags is touched.

**A lab with a wrong clock.** The script cannot tell that a scan date is wrong: a `CreateDate` of `2001:01:01` stays. If you know when the roll was scanned, put it in `scan_date`: it replaces `CreateDate` and `XMP-exif:DateTimeDigitized`, and the fraction and time zone of the old `CreateDate` are deleted.

**Camera photos in a roll folder.** A file with an `ExposureTime` or an `FNumber` was made by a camera and has its own real date, so it is skipped with a warning and counted apart (not as a failure). For film scanned with a camera, use `--include-camera-files`.

**Without the backups** (deleted, another `--backup-root`, the folder moved, or a roll written by v1.0.0) the script knows its own dates only by their form (see the table). Running again with the same `date` leaves them as they are; with a corrected `date`, the wrong one counts as the scanner's and moves to `CreateDate` if that is blank.

### Keywords and IPTC

**Keywords.** The film name is added to the IPTC keywords and to `XMP-dc:Subject`, each list on its own, if it is not there yet (letter case, spaces around it and the Unicode form are ignored). If you correct `film`, the old name is taken out again, but only where this script added it (it knows from the backup). Every other keyword stays as it is, in its place: nothing is deduplicated, and nothing is copied from one list to the other. A metadata file without `film` touches no keyword.

**Characters.** An IPTC block says in one field which character set it uses, and many do not say it at all. The script never lets ExifTool write a `?` or change how the text already there reads:

| IPTC block of the file | ASCII film name | Other film name (`Fuji 業務用400`) |
|---|---|---|
| None | New block, marked as UTF-8 | The same |
| Marked as UTF-8 | Added | Added |
| No mark, only ASCII in it | Added | The block is marked as UTF-8 (its text reads the same), then added |
| No mark and other bytes (Latin, Shift-JIS...), or another mark | Added; the other bytes stay | The file is refused, in the dry run too |

**Digest.** Photoshop, Lightroom and SilverFast store a digest of the IPTC block next to it (`IPTCDigest`), and take a wrong one as a sign that the IPTC was changed without the XMP. If the digest was right before the run, it is made right again. One that is absent or was already wrong is left as it is. In a TIFF this needs a second pass of ExifTool over the new version.

### Author, copyright, headline, roll

**Where the text comes from.** Usually author and copyright are the same for every roll, so give them once on the command line:

```bash
python film_metadata_injector.py /path/to/folder --author "Ana Exemplo" --copyright "(c) 2026 Ana Exemplo"
python film_metadata_injector.py /path/to/folder --copyright-from /path/to/one_of_my_photos.jpg
```

`--copyright-from` takes the text from the EXIF `Copyright` of a photo that already has it (one you exported from Capture One, say). A folder whose metadata file has its own `author` or `copyright` uses that; `author=none` or `copyright=none` leaves the folder out. If you give neither, nothing is written. The menu keeps both texts in its settings.

**What it never replaces.** Each of these fields goes with the same text into all of its tags, if each tag is blank, already has that text, or holds the one this script wrote earlier (it knows from the backup) — so a correction is applied. If any of them holds another program's text, or `XMP-dc:Rights` exists in another language, the whole field is left as it is, with a warning at every run: writing the other tags would make the file contradict itself. Taking a field out of the metadata file, or changing it to `none`, does not delete what was written; `--restore` does.

**The © sign** is not ASCII. In the few files whose IPTC block is not marked as UTF-8 and holds other text it cannot be written, and the file is refused (see the table above). `(c)` goes into every file.

### Tags that nobody measured

When a scan has no EXIF block, ExifTool creates one with `ExifVersion`, `ColorSpace: Uncalibrated`, `ComponentsConfiguration: Y, Cb, Cr` and `YCbCrPositioning` in it. The script leaves these out: they say nothing true about a scan. (In a JPEG the block also gets the resolution, which comes from the file's own header.)

### Maker notes

- **SilverFast** writes a small maker note of its own into its TIFFs. ExifTool refuses to write such a file when `camera_make` is Canon, Nikon, Minolta or another make whose own notes it would expect there. The script then writes everything else first, and the `Make` alone in a second step with ExifTool's `-m`, checks that this step changed nothing else and that the note's bytes are the same. As long as the file has such a `Make`:
  - a plain `exiftool` write to the TIFF, or to a JXL made from it, is refused ("Maker notes could not be parsed"), and so is any other program that uses ExifTool;
  - jxl-photo (v2.31.2) converts a one-page TIFF as usual, with a "Maker note as stored" warning, but turning that JXL back into a TIFF needs `--exiftool-ignore-minor`. A TIFF with two or three pages comes out as "Not a perfect JXL": the picture and all other data are in it, SilverFast's note is not, and the TIFF is kept;
  - tiff-workflow and IrfanView work as before.

  `--restore` puts the scanner's `Make` back and ends all of this. Not every make causes it: Canon, Nikon and Minolta do, Olympus does not.
- **The Frontier's** maker note (frame and order number) is kept, but programs no longer show it once `Make` is the camera's. It shows again after a restore.
- **Damaged maker notes** refuse the file, in the dry run too, if ExifTool will not write it with the `Make` it came with: with `Make=Canon` ExifTool copies a damaged Frontier note without a look, and then the restore could never put the Frontier's `Make` back. v1.1.0-dev5 and older wrote such a JPEG. `--restore` fails on it, leaves it as it is and says where the original values are; on a copy, ExifTool writes them back with `-m`.
- **A camera's** maker notes (`--include-camera-files`) must read the same after the write. If they do not, because of the new `Make` or `Model`, the file is refused.

### Comprehensive UserComment Format

`Make` and `Model` are overwritten with camera info from the YAML because Lightroom/Capture One filter by these fields—you want to search for "Olympus", not "Noritsu". But nothing is lost:

The old scanner info is preserved in `UserComment` as part of a single comprehensive string:

```
Roll: 23 | Film: Kodak Gold 200 | Scanner: NORITSU KOKI QSS-32_33 | Dev: C-41 | Lab: 1005 | Notes: Cycling trip - half frame
```

This makes it easy to read all metadata at a glance while keeping Make/Model clean for software filters.

> **Warning:** The script's own `UserComment` is rebuilt from scratch on every run. If you remove a field (e.g., `notes`) from the YAML and re-run, it will be deleted from the EXIF. The YAML is the single source of truth for it. A `UserComment` that another program wrote, or changed after the script did, is left as it is, with a warning at every run; `--replace-usercomment` replaces it.

### Special Characters in Paths

The script handles paths with brackets `[ ]`, Japanese characters, spaces, and other special characters correctly by passing all arguments to ExifTool through its standard input (`-@ -`), as UTF-8; no temporary file is used. This prevents ExifTool from interpreting brackets as wildcards and ensures Unicode paths work on Windows.

Tested with paths like:
```
E:\film\230309_FilmBW_fomapan100_fx39_梅
```

## Installation

### 1. Install ExifTool

The script depends on [ExifTool](https://exiftool.org/) by Phil Harvey.

- **Windows**: Download the installer from https://exiftool.org/
- **macOS**: `brew install exiftool`
- **Linux**: `sudo apt install libimage-exiftool-perl`

Verify it is on your PATH:

```bash
exiftool -ver
```

### 2. Install Python Dependencies

```bash
pip install -r requirements.txt
```

Or manually:

```bash
pip install pyyaml rich
```

## Usage

### Interactive Menu (easiest)

```bash
python film_metadata_menu.py
```

A guided wizard in the style of `jxl_photo.py`: numbered menus, step-by-step run configuration, persistent settings, and named presets — no command-line flags to memorize.

```
╭────────────── Film Metadata Injector - Environment ──────────────╮
│ [OK] exiftool 13.59 | [OK] pyyaml | [OK] rich                    │
╰──────────────────────────────────────────────────────────────────╯
╭───────────────────────────── Main Menu ──────────────────────────╮
│  1  New run (wizard)                                             │
│  2  Repeat last run (F:\Scans\Roll_01)                           │
│  3  Create metadata file for a folder                            │
│  4  Restore from backup                                          │
│  5  Edit default settings                                        │
│  6  Presets (2 saved)                                            │
│  7  Check dependencies again                                     │
│  0  Exit                                                         │
╰──────────────────────────────────────────────────────────────────╯
```

Highlights:

- **New run** — pick the folder (drag & drop works), options, then it runs a **dry-run first** and asks before applying (type `YES` to write EXIF)
- **Create metadata file** — field-by-field assistant with common-value hints (cameras, film stocks, dev processes); checks every value and writes a ready `film-metadata.ini`/`.yaml`. Empty fields are omitted
- **Repeat last run / Presets** — settings are stored in `.film_metadata_injector_config.json` in your home folder; save recurring jobs under a name
- **Restore** — guided restore from the backup folder
- **Backup folder** — asked in the run and restore wizards and kept in the settings (menu 5), so you can keep the backups on another drive

The menu is just a wrapper: it builds and runs the same `film_metadata_injector.py` command line shown below, so both can be used interchangeably.

### Command Line

### Dry-run (default) — always run this first

```bash
python film_metadata_injector.py /path/to/folder
```

Says, without modifying any file, what **would** be changed: one line per folder with the number of images and tags, and every image that would be refused or skipped, with the reason. `--details` prints a table of every change; `--report changes.csv` writes them to a file that Excel opens.

It reads the backups (to know which values the script itself wrote) but never creates the backup folder, so give it the same `--backup-root` as the `--apply`.

It names the images that `--apply` will refuse as far as reading tells: the metadata shapes below, a file that is not what its name says, a damaged EXIF directory, IPTC records out of order, maker notes that ExifTool cannot read with the new `Make` or cannot write back with the old one, a file marked read-only. What it cannot know: whether a camera's own maker notes survive the new `Make` and `Model` (`--include-camera-files`; it says so for each file), and damage that ExifTool meets only when it writes. Such an image is refused at the write, and stays as it is.

### Apply changes

```bash
python film_metadata_injector.py /path/to/folder --apply
```

### Additional Options

```bash
python film_metadata_injector.py /path/to/folder \
  --apply \
  --recursive \
  --workers 4 \
  --timeout 300 \
  --verbose
```

| Flag | Description |
|------|-------------|
| `--apply` | **Required** to write EXIF. Without it, dry-run only. |
| `--recursive` | Recursively process subfolders; each folder with its own metadata file. |
| `--workers` | Number of parallel workers for EXIF writing. Default: `1` (sequential). Use `4-8` for faster processing on SSDs. |
| `--include-camera-files` | Also process files made by a camera (with an `ExposureTime` or an `FNumber`), which are skipped by default. For film scanned with a camera. |
| `--author TEXT` | The author for every folder whose metadata file has none. |
| `--copyright TEXT` | The copyright text for every folder whose metadata file has none. |
| `--copyright-from PHOTO` | Take the copyright text from the EXIF `Copyright` of this photo. |
| `--scanner-threshold` | No longer has any effect (accepted so that old commands still run). |
| `--timeout` | ExifTool timeout in seconds. Default scales with file size (60s + 1s/MB). |
| `--replace-usercomment` | Replace a `UserComment` that another program wrote (left as it is by default). |
| `--dedup-mode` | No longer has any effect (accepted so that old commands still run). |
| `--details` | Print a table of every change of every image. |
| `--report FILE.csv` | Write one line per image and change: folder, file, tag, action, old value, new value, result, reason. Images (and folders) that are refused, skipped or left get a line too. An existing report is replaced; any other existing file is not touched. |
| `--log FILE` | Also write everything the run says to this file, at its end. |
| `--cleanup-xmp-dtd` | Remove legacy `XMP-exif:DateTimeDigitized` values. Useful for cleaning up files processed by older script versions. |
| `--backup-root` | Folder that holds the backups, outside the photo library (see below). Default: `film-metadata-injector-backups` in your user folder. Use the same folder for `--apply` and `--restore`. |
| `--restore` | Put back the tags this script changed (see below). |
| `--verbose` | Enable debug logging. |
| `--version` | Print the version. |

### Recursive Processing

With `--recursive`, the script scans every subfolder. Each folder that contains a `film-metadata.yaml` or `.ini` is treated as an **independent roll**.

```
📁 Projects/
   ├── 📁 Roll_01/
   │   ├── film-metadata.yaml   # Roll 01 metadata
   │   ├── photo_01.jpg
   │   └── photo_02.jpg
   └── 📁 Roll_02/
       ├── film-metadata.yaml   # Roll 02 metadata
       ├── photo_03.jpg
       └── photo_04.jpg
```

Folders **without** a metadata file are skipped.

A `*_exiftool_tmp` file in a roll folder was left by another program whose ExifTool was interrupted. The script names it and leaves it alone.

## Parallel Processing

By default, the script processes images sequentially (`--workers 1`). For large rolls (100+ photos), parallel processing significantly speeds up the EXIF writing:

```bash
# Process with 4 parallel workers (good for SSDs)
python film_metadata_injector.py /path/to/folder --apply --workers 4

# Process with 8 workers (fast NVMe SSDs)
python film_metadata_injector.py /path/to/folder --apply --workers 8
```

**Recommendations:**
- **HDD**: Use `--workers 1-2` (sequential access is faster)
- **SATA SSD**: Use `--workers 4`
- **NVMe SSD**: Use `--workers 8-16`

The script uses Python's `ThreadPoolExecutor` (same approach as `jxl-photo`), spawning multiple ExifTool processes in parallel. Each worker handles one image at a time.

## Automatic Backup

Before the script writes a file, it saves that file's **managed tags** — the ones it may write: `Make`, `Model`, `ISO`, `LensModel`, `DateTimeOriginal`, `CreateDate` and their `SubSecTime`/`OffsetTime` tags, `UserComment`, `Artist`, `Copyright`, IPTC `Keywords`, `DateCreated`, `CodedCharacterSet`, `By-line`, `CopyrightNotice`, `Headline` and `OriginalTransmissionReference`, `Photoshop:IPTCDigest`, `XMP-dc:Subject`, `XMP-dc:Creator`, `XMP-dc:Rights`, `XMP-photoshop:Headline`, `XMP-photoshop:TransmissionReference`, `XMP-exif:DateTimeDigitized`, `XMP-exif:DateTimeOriginal`, `XMP-photoshop:DateCreated`, plus `XMPToolkit` and the IPTC record versions that ExifTool changes by itself. Each tag is saved with the page/group it is in (`IFD0:Make`, `ExifIFD:ISO`...) and exactly as ExifTool reads it: `TRUE` stays `TRUE`, `1.50` stays `1.50`, `$`, `@`, `%`, quotes and line breaks stay as they are, and a value that is not valid UTF-8 (Latin-1 from an old scanner program) is kept as its bytes. (What ExifTool's own read leaves out — trailing spaces of `Make`/`Model`, bytes after a NUL, the storage type of `ISO`, the character-code header of `UserComment` — is not kept.) Nothing else is saved: no pixels, no page structure, no tags of other programs — only an identity of the image (see the restore). A backup is 1–4 KB.

If a value the run would change cannot be written back exactly (for example a `UserComment` in Shift-JIS with an undefined character code, which ExifTool cannot write, an `XMPToolkit` that is not UTF-8, or an XMP date that is not a date), the script does not touch that image and says why.

**Metadata shapes it writes.** ExifTool writes EXIF, XMP and IPTC into one place (IFD0, page 1, of a TIFF; APP1/APP13 of a JPEG); a block found anywhere else stays where it is, and the file ends up with two. So the script reads where the blocks are (from the file's own structure) and writes only these shapes:

- **TIFF:** the EXIF block, the XMP packet and the IPTC block each in IFD0 or absent; no EXIF, XMP or IPTC on a later page or in a SubIFD; no XMP inside the Photoshop block. IPTC inside the Photoshop block only as one byte-for-byte copy of IFD0's IPTC block (Photoshop saves TIFFs so; ExifTool writes IPTC into both, so they stay equal, and the restore checks the copy too).
- **JPEG:** at most one EXIF segment, one XMP packet and one IPTC block (one IPTC resource in all its Photoshop data).

Any other shape — EXIF only on page 2 or in a SubIFD, XMP only on page 2 or only in the Photoshop block, IPTC only in the Photoshop block or on page 2 (ExifTool's `IPTC2`, which it cannot write back), two blocks of a kind (also a second or third IPTC block inside the Photoshop data: `IPTC2`, `IPTC3`) — is refused before anything is written, with the reason, and the file is not touched. So are three shapes in which ExifTool would write the keywords into an IPTC block that its own reader does not show (so the backup would never see them and the restore could never take them out): a Photoshop record of the rare types `PHUT`, `DCSR`, `AgHg` or `MeSa`; an old `Adobe_Photoshop2.5:` APP13 segment; an IPTC block whose datasets are damaged (they must cover the block, NUL padding allowed only after the last one).

A TIFF with the same EXIF block on every page comes from an older multi-page JXL of jxl-photo. It is refused too, but if the blocks are equal and nothing else is in the way, the message names the ExifTool line that writes a copy with the block on page 1 only.

**Checked after the write too.** ExifTool writes the new version to a side file next to the image (`<name>.fmi-write-tmp`). The script reads that file's blocks back: if ExifTool added, moved or duplicated a block anywhere but where the image had none, or its tags cannot be read back, or any value the run wrote does not read back exactly as it was meant, or a maker note did not survive, or its image data (ImageDataHash; for a TIFF also the pixels of page 1) is not the image's, the side file is thrown away, the image is never replaced (same bytes, same pixels), and the run says why and exits with code 1. Otherwise the side file replaces the image in one rename. A side file left by a killed run is removed by the next run of that image. The restore writes the same way: the restored version goes to the side file, is read back (its image data checked too), and replaces the image in one rename, so a killed restore leaves the image as it was. The side file's name is given to ExifTool with every `%` escaped, so folder and file names with ExifTool's format codes (`%c`, `%d`, `50%`) work. If another program holds the image open (a viewer, Explorer's preview, an indexer), the rename is tried again for about 1.5 s; if it still fails, the image is not changed and the run exits with code 1.

**A warning from ExifTool is a failure.** ExifTool can write a file and warn that a value was cut or replaced. The script then throws the side file away, leaves the image as it was and shows the warning. Only ExifTool's own `[minor]` warnings are let through (shown with `--verbose`).

**Changed while the script ran.** If another program changes an image's managed tags between the analysis and the write, the image is left alone and counts as failed: run again.

**TIFFs need their pixel identity.** Before it writes a TIFF, the script hashes the pixels of its first page (tifffile + imagecodecs, see the restore). If they cannot be read (the modules are missing, or a codec is), the TIFF is not written: without that hash, a TIFF recompressed later (tiff-workflow compress) could never be restored.

**Where.** In one folder **outside the photo library**, never inside a roll folder. Each image's path is mirrored under it:

```
D:\2017\170401_Film4_Portra160\05000001.jpg
  -> <backup root>\D\2017\170401_Film4_Portra160\05000001.jpg.fmi-backup.json
```

The backup root is `film-metadata-injector-backups` in your user folder, or the folder given with `--backup-root` (the menu asks for it and remembers it). Use the same folder for `--apply` and `--restore`. The script refuses a backup root inside the folder it is processing (also when it is reached through a junction, a link or a `\\?\` path). It cannot know where your whole library ends, so keep the backup root **on another drive**. If you move or rename a roll folder, or the drive letter changes, its backups stay at the old path: move them the same way, or restore before moving. The restore says so when it finds no backup.

**Never overwritten.** Each JSON is plain text. Every run that changes the file appends an entry with the managed tags before the run (`before`), what it means to write (`intended`) and how it left them (`after`); a run that does not change the file (nothing to do, or the write failed) leaves no entry. The first entry's `before` is always the true original. Backups of v1.1.0-dev1 to -dev4 are read, continued and restored as they are; once this version adds an entry to one, the older versions refuse it. The backup is flushed to disk before the image is written. A damaged backup file is never replaced: the script stops for that image and says so.

**One run per image at a time.** While an image is backed up and written (or restored), the script holds a lock file next to its backup (also when the image has only an old v1.0.0 backup, so an `--apply` and a `--restore` of it keep each other out). A second run that reaches the same image at the same time leaves it alone and reports it. The lock disappears with the run, also when it crashes.

### File dates

Writes use ExifTool's `-P`, and the script then sets the modified date back to the exact nanosecond, so injecting and restoring **keep the file's modified date**. For most scans it is the only record of when they were scanned. (The size still changes, so a backup tool that compares size or content will see the file as changed.) The created date is kept by `-P` to within a few microseconds; nothing shows that difference.

### Restore from backup

```bash
# Restore a single folder
python film_metadata_injector.py /path/to/folder --restore --backup-root E:\fmi-backups

# Restore recursively
python film_metadata_injector.py /path/to/folder --restore --recursive --backup-root E:\fmi-backups
```

**What restore does, exactly.** For each image that has a backup:

1. Checks that the file is the image every run to undo was made on. A JPEG is recognised by ExifTool's `ImageDataHash` (the image data; no metadata edit changes it). A TIFF also by a hash of its first page's decoded pixels, so a lossless recompression (tiff-workflow compress: uncompressed or LZW to Deflate) still counts as the same image. A planar-separate TIFF rewritten as contiguous (what tiff-workflow compress does) keeps its hash: the pixels are hashed with the samples last. If files were renamed onto each other's names, a file was replaced, or the pixels changed, the restore **refuses** it, names the runs it cannot undo and where the original values are (the first entry's `before` in the backup), leaves the file and its backup untouched and exits with code 1. It never undoes only part of the runs. A file renamed to a new name is left as it is, and its orphaned backup is named.
2. Reads the managed tags as they are now.
3. For each managed tag that a run changed: if the tag still holds what the script wrote, it goes back to what it was before the script's first run recorded in that backup root, in the same page/group (a tag that did not exist is deleted). If it no longer holds what the script wrote, another program changed it: the restore **leaves it** and prints a warning naming the tag. A later restore looks at it again, so once the other change is undone it goes back too.
4. Writes only those tags, in one ExifTool call with `-P`, and reads them back: each must be exactly the original value as ExifTool reads it (letter case, spaces inside, `$`/`@`, the bytes of a non-UTF-8 value), the side-effect tags included, or the restore says which one is not and exits with code 1. Such a failed restore is recorded in the backup, so the next restore knows what it wrote half-way (and does not take it for another program's edit): it tries again, and exits with code 1 again as long as a value does not come back. Nothing else in the file is touched: the `SubfileType` of each TIFF page, other programs' tags and edits, the file date.

A file whose managed tags already match the backup is not rewritten at all, so restoring twice is safe, and a file the run never changed is never touched.

"Back to the original" means every tag is equal, not every byte: ExifTool lays out the EXIF and XMP blocks again when it writes (and fixes small things such as a wrong XMP namespace URI), so a restored file is usually not byte-identical to the original. Bytes that no reader reads are not kept either: junk after the last Photoshop record, an empty IPTC resource, an IPTC resource split over two APP13 segments (joined into one), an XMP segment that is not XML, and stale extended-XMP parts (`HasExtendedXMP` is recomputed). Empty XMP lists disappear when ExifTool writes the packet again. An IPTC block of a TIFF whose length is not a multiple of 4 gets padded, and an `IPTCDigest` made without the padding then no longer matches it. A digest that the script kept current moves to the end of the Photoshop block, with the same bytes; programs find these records by number. An `Artist` or `Copyright` made of spaces only (some cameras write them) comes back as an empty text, and an empty `dc:rights` list as one empty entry. If a scan had no XMP and another program later deleted one of the script's XMP fields, the restore can end with "did not give back the exact value of XMPToolkit" and exit code 1 although everything is back; the next restore is quiet.

**Keyword lists that another program rewrote.** If Lightroom or another program changed a keyword list after the script, the restore leaves that whole list as it is, the film name included, and says so. The UTF-8 mark the script gave an IPTC block also stays, as long as another program's text in the block may need it.

If each run used a different `--backup-root`, each root only knows its own runs: restore with the newest root first.

**Interrupted runs.** If a run was killed after its backup entry and before it recorded the result, the restore credits it only with the tags that hold what it meant to write. A tag that holds neither that nor its old value (ExifTool may have cut or trimmed it, or another program changed it) is left as it is and named, and the restore exits with code 1: that file is not back to its original.

**Old backups (v1.0.0).** `--restore` still reads the old `.film-metadata-injector-backup/` folders inside a roll folder, but takes only the managed tags from them. An old backup cannot tell a later edit by another program from the script's own, so those tags go back to their old values. New runs never write there; you can delete those folders after restoring.

### Cleaning up legacy XMP DateTimeDigitized

If you processed files with an older version of this script, they may contain an incorrect `XMP-exif:DateTimeDigitized` value (for example, scanner garbage that was written to XMP but not EXIF) on images you no longer have a backup for.

To clean it up:

```bash
# Dry-run first
python film_metadata_injector.py /path/to/folder --cleanup-xmp-dtd

# Apply cleanup
python film_metadata_injector.py /path/to/folder --cleanup-xmp-dtd --apply
```

This removes the legacy `XMP-exif:DateTimeDigitized` tag from all images in the folder. You usually want to re-run the normal metadata injection afterwards (with `scan_date` in your YAML) so both EXIF and XMP are populated correctly.

> **Note:** If a folder's metadata file contains `scan_date`, the cleanup is **skipped** for that folder: `scan_date` owns `XMP-exif:DateTimeDigitized` and writes the real scan date there. The script logs an informational line saying so, which is normal when running `--cleanup-xmp-dtd --recursive` across mixed folders.

## Supported Formats

- JPEG (`.jpg`, `.jpeg`)
- TIFF (`.tif`, `.tiff`)

Other formats are silently skipped.

## Requirements

- Python 3.9+
- ExifTool installed and on PATH
- `pyyaml` (to read `.yaml`)
- `rich` (optional, for colored dry-run tables)
- `tifffile` and `imagecodecs` (to recognise a TIFF by its pixels; without them the script does not write TIFFs)

## Tests

```bash
python -m unittest discover -s tests -v
```

End-to-end regression suite: it writes real JPEG/TIFF files, runs the script as a subprocess, and reads the result back with ExifTool. `tests/shapes.py` is the table of file shapes and `tests/test_shape_matrix.py` takes every row through dry run, apply, second apply, a changed metadata file, restore and a new apply, on a JPEG, a one-page TIFF and a three-page TIFF; set `FMI_REAL_FIXTURES` to a folder of real scans to run the same steps on copies of them. `tests/test_dates.py` has the date rules, the camera guard and the backup versions; `tests/test_transport.py` the way ExifTool is called and its warnings; `tests/test_ini.py` every kind of mistake in a metadata file, the report and the log; `tests/test_keywords_iptc.py` the keywords, every kind of IPTC block with an ASCII, a Latin and a Japanese film, the digest, `UserComment` and the maker notes; `tests/test_new_fields.py` the roll, headline, author and copyright (every row of the shape table also runs once more with all of them). The rest covers re-run convergence on old rolls, `--cleanup-xmp-dtd` vs. `scan_date`, CJK filenames on a cp1252 console, paths and values with `$`, `@`, `%`, `#`, quotes and Japanese, lossless TIFF recompression between runs, TIFFs with an EXIF block on every page, planar-separate TIFFs, keyword deduplication, INI parsing, and (`tests/test_restore_backup.py`) the restore and the backup: multi-page TIFFs (main image + thumbnail + mask) keep their page structure and pixels, other programs' edits survive, unchanged files are not touched, file dates are kept, old backups still restore, long paths and names with `[ ]`, `%` and Japanese, values that are not UTF-8 or look like booleans, files swapped after the run, two runs at once, interrupted runs and damaged backups. TIFFs refused for their metadata shape (EXIF, XMP or IPTC outside IFD0, IPTC2), the check after the write, failed and interrupted restores that exit 1, a second or third IPTC block in the Photoshop data, names with ExifTool's `%c` code, a killed restore, an image held open by another program, Photoshop data and IPTC blocks that ExifTool writes but does not read back, a side file whose image data is not the image's, the lock of an image with only an old backup. Tests that need ExifTool skip themselves when it is not on PATH; those that write TIFFs need tifffile and skip without it. `tests/test_injector.py` uses YAML metadata files, so it needs PyYAML.

The tests create their files in the system temp folder; set `TEMP`/`TMP` to point it at another drive.

## Example Dry-run Output

With `--details`:

```
### Dry-run: Detected changes

| File        | Field            | Current    | New            | Description                   |
|-------------|------------------|------------|----------------|-------------------------------|
| photo_01.jpg| DateTimeOriginal | 2019:06:03 | 2022:08:15     | date                          |
| photo_01.jpg| CreateDate       |            | 2019:06:03     | scan_date (moved from DateTimeOriginal) |
| photo_01.jpg| Make             |            | Nikon          | camera_make                   |
| photo_01.jpg| Model            |            | F3             | camera_model                  |
| photo_01.jpg| ISO              |            | 400            | iso                           |
| photo_01.jpg| Keywords         |            | Kodak Portra 400| film (Keywords)              |
| photo_01.jpg| UserComment      |            | Film: Kodak    | comprehensive metadata        |
|             |                  |            | Portra 400 |    |                               |
|             |                  |            | Scanner:       |                               |
|             |                  |            | NORITSU KOKI   |                               |
|             |                  |            | QSS-32_33 |    |                               |
|             |                  |            | Dev: C-41 |    |                               |
```

## Roadmap / Future Ideas

- [x] Interactive wizard (`film_metadata_menu.py`)
- [ ] Hierarchical keywords (`Film>Kodak>Portra 400`)
- [ ] Metadata inheritance between folders (child inherits from parent)
- [ ] Lightroom Classic integration (read `.lrcat` catalog)
- [ ] Support for DNG and other scanner RAW formats

## Version

**v1.1.0-dev6** (2026-12-23, development build) — a file whose damaged maker notes would stop the restore is not written; the dry run names read-only files; the message for a TIFF with the same EXIF block on every page says what to do; the menu keeps quotes inside a value. See [BUGS_FIXED.md](BUGS_FIXED.md).

**v1.1.0-dev5** (2026-12-22, development build) — new fields: `roll`, `lab_no`, `headline`, `author` and `copyright` (also `--author`, `--copyright`, `--copyright-from`); the tags that ExifTool invents for a scan without EXIF are left out. See [BUGS_FIXED.md](BUGS_FIXED.md).

**v1.1.0-dev4** (2026-12-22, development build) — the metadata file and what the run says: a mistake in a metadata file stops that folder, with the reason, and only that one; the dry run names the images that will be refused; one line per folder instead of a table, `--details`, `--report` and `--log`; `camera_make` alone. See [BUGS_FIXED.md](BUGS_FIXED.md).

**v1.1.0-dev3** (2026-12-22, development build) — keywords, IPTC and `UserComment`: film names in Japanese are written, or the file is refused, never as `?`; other programs' keywords and comments are left alone; a corrected `film` replaces the old one; `IPTC:DateCreated` follows the date and the IPTC digest stays right; SilverFast TIFFs with a Canon, Nikon or Minolta camera are written. See [BUGS_FIXED.md](BUGS_FIXED.md).

**v1.1.0-dev2** (2026-12-22, development build) — dates: the roll's date goes into every scan whatever the scanner left there (blank dates included), frames are one second apart, a corrected `date` is applied, camera photos in a roll folder are skipped; a warning from ExifTool no longer goes unseen. See [BUGS_FIXED.md](BUGS_FIXED.md).

**v1.1.0-dev1** (2026-12-18, development build) — restore and backup rewritten: the restore puts back only the managed tags, exactly, and no longer damages multi-page TIFFs or other programs' edits; it recognises each image by its image data; backups are small, locked while in use and live outside the photo library; file dates are kept. See [BUGS_FIXED.md](BUGS_FIXED.md). `python film_metadata_injector.py --version` prints the version.

**v1.0.0** (2026-11-08) — the first release, after seven review rounds; every fix along the way is in [BUGS_FIXED.md](BUGS_FIXED.md).

## License

MIT License — see [LICENSE](LICENSE).
