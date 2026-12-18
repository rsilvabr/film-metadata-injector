# Film Metadata Injector

CLI tool that injects analog film metadata—read from `film-metadata.yaml` or `film-metadata.ini` files—directly into the EXIF/IPTC/XMP of scanned photos (JPEG/TIFF).

> **Note on restore:** `--restore` puts back only the tags this script writes, as they were before its first run, each in the page/group it was in. Nothing else in the file is touched — not the page structure of a multi-page TIFF, not tags another program wrote. A managed tag that another program changed after the run is left as it is, and the restore says so. The backup holds those tags only (no pixels), so for full archival safety keep separate full-file backups.

## The Problem

Film scanners (Nikon Coolscan, Epson, Plustek, etc.) often write nonsensical dates into the `DateTimeOriginal` field of scanned images. A photo shot in 2022 may appear in Lightroom as `2001:01:01` because the scanner's internal clock was never set.

This script fixes that intelligently:

- **Detects scanner garbage dates** (default: before 2015)
- **Overwrites with the real exposure date** (from the film roll)
- **Moves the garbage date to `DateTimeDigitized`**, preserving history
- **Injects camera, film stock, ISO, lens, development process, and notes** into EXIF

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
notes: "Test shoot at the park"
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
notes=Test shoot at the park
```

In INI files, ` ;` starts an inline comment, so wrap a value in quotes if it needs a semicolon: `notes="roll #3 ; half frame"`. A `#` never starts a comment mid-value, because film notes use it constantly (`roll #3`). The menu's metadata wizard quotes automatically when needed.

See the `examples/` folder for ready-to-use templates.

### YAML vs INI — Which to use?

| Feature | YAML | INI |
|---------|------|-----|
| Readability | Better for complex data | Simple `key=value` |
| Comments | `# comment` | `; comment` |
| Speed to write | Slower (indentation) | Faster (any text editor) |
| Use case | When you need structure | Quick edits in Notepad |

**INI is recommended** for quick edits — just open Notepad and type `key=value`.  
**YAML** is better if you need advanced features (lists, nested data) in the future.

## Field Mapping

| YAML/INI Field | EXIF/IPTC Destination | Behavior |
|----------------|-----------------------|----------|
| `camera_make` | `EXIF:Make` | Overwrite if different. Old scanner Make/Model saved in `UserComment`. |
| `camera_model` | `EXIF:Model` | Overwrite if different. Old scanner Make/Model saved in `UserComment`. |
| `film` | `EXIF:UserComment` + `IPTC:Keywords` + `XMP-dc:Subject` | Part of comprehensive `UserComment` string; also added as a keyword. Deduplication mode selectable via `--dedup-mode`. |
| `date` | `EXIF:DateTimeOriginal` | **Special scanner logic** (see below) |
| `scan_date` | `EXIF:CreateDate` + `XMP-exif:DateTimeDigitized` | Overwrite if different; kept in sync between EXIF and XMP |
| `lens` | `EXIF:LensModel` | Overwrite if different |
| `iso` | `EXIF:ISO` | Overwrite if different |
| `dev`, `notes` | `EXIF:UserComment` | Part of comprehensive `UserComment` string |
| `date_precision` | **Not written** | Logged only for reference |

### Scanner Date Logic

This is the most important behavior of the script:

1. If the image already has a `DateTimeOriginal` and it is **before the threshold** (default: `2015-01-01`), we treat it as **scanner garbage**.
2. In that case:
   - Overwrite `DateTimeOriginal` with the date from the YAML file.
   - Move the old (garbage) date to `EXIF:CreateDate` (the ExifTool name for `DateTimeDigitized`) and `XMP-exif:DateTimeDigitized` **only if** both are empty or also garbage, and the old date is not all zeros (`0000:00:00`).
   - If `CreateDate`/`DateTimeDigitized` already exists and is `>= threshold` (a real scan date), **we preserve it** and do not touch it.
3. If the scanner's `DateTimeOriginal` is `>= threshold`, or if there is no `date` in the YAML: **keep the original** and log an informational message.
4. If `date` is missing or `date_precision: unknown`: **do not touch** `DateTimeOriginal`.
5. If `DateTimeOriginal` **already equals** the date in the metadata file, the image is left alone — checked *before* the garbage test. This matters for genuinely old rolls: a roll shot in 1998 is older than the 2015 threshold, so without this rule the date the script itself wrote would be re-classified as scanner garbage on the next run, the roll would never converge, and the real scanner date parked in `CreateDate` would be overwritten.

### Comprehensive UserComment Format

`Make` and `Model` are overwritten with camera info from the YAML because Lightroom/Capture One filter by these fields—you want to search for "Olympus", not "Noritsu". But nothing is lost:

The old scanner info is preserved in `UserComment` as part of a single comprehensive string:

```
Film: Kodak Gold 200 | Scanner: NORITSU KOKI QSS-32_33 | Dev: C-41 | Notes: Cycling trip - half frame
```

This makes it easy to read all metadata at a glance while keeping Make/Model clean for software filters.

> **Warning:** `UserComment` is rebuilt from scratch on every run. If you remove a field (e.g., `notes`) from the YAML and re-run, it will be deleted from the EXIF. The YAML is the single source of truth for UserComment. Any existing UserComment content not related to Film/Scanner/Dev/Notes will be lost.

### Special Characters in Paths

The script handles paths with brackets `[ ]`, Japanese characters, spaces, and other special characters correctly by passing all arguments to ExifTool via a temporary argument file (`-@` flag). This prevents ExifTool from interpreting brackets as wildcards and ensures Unicode paths work on Windows.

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
- **Create metadata file** — field-by-field assistant with common-value hints (cameras, film stocks, dev processes); validates dates/ISO and writes a ready `film-metadata.yaml`/`.ini`. Empty fields are omitted
- **Repeat last run / Presets** — settings are stored in `.film_metadata_injector_config.json` in your home folder; save recurring jobs under a name
- **Restore** — guided restore from the backup folder
- **Backup folder** — asked in the run and restore wizards and kept in the settings (menu 5), so you can keep the backups on another drive

The menu is just a wrapper: it builds and runs the same `film_metadata_injector.py` command line shown below, so both can be used interchangeably.

### Command Line

### Dry-run (default) — always run this first

```bash
python film_metadata_injector.py /path/to/folder
```

Shows a table of every change that **would** be made without modifying any files.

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
  --scanner-threshold 2015-01-01 \
  --timeout 300 \
  --verbose
```

| Flag | Description |
|------|-------------|
| `--apply` | **Required** to write EXIF. Without it, dry-run only. |
| `--recursive` | Recursively process subfolders; each folder with its own metadata file. |
| `--workers` | Number of parallel workers for EXIF writing. Default: `1` (sequential). Use `4-8` for faster processing on SSDs. |
| `--scanner-threshold` | Date threshold for treating scanner dates as garbage. Default: `2015-01-01`. |
| `--timeout` | ExifTool timeout in seconds. Default scales with file size (60s + 1s/MB). |
| `--dedup-mode` | Keyword handling: `preserve` only appends if absent; `normalize` (default) rewrites IPTC/XMP keyword lists to remove duplicates and keep both in sync. |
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

Before the script writes a file, it saves that file's **managed tags** — the ones it may write: `Make`, `Model`, `ISO`, `LensModel`, `DateTimeOriginal`, `CreateDate`, `UserComment`, IPTC `Keywords`, `XMP-dc:Subject`, `XMP-exif:DateTimeDigitized`, plus `XMPToolkit` and the IPTC record versions that ExifTool changes by itself. Each tag is saved with the page/group it is in (`IFD0:Make`, `ExifIFD:ISO`...) and exactly as ExifTool reads it: `TRUE` stays `TRUE`, `1.50` stays `1.50`, `$`, `@`, `%`, quotes and line breaks stay as they are, and a value that is not valid UTF-8 (Latin-1 from an old scanner program) is kept as its bytes. (What ExifTool's own read leaves out — trailing spaces of `Make`/`Model`, bytes after a NUL, the storage type of `ISO`, the character-code header of `UserComment` — is not kept.) Nothing else is saved: no pixels, no page structure, no tags of other programs — only an identity of the image (see the restore). A backup is 1–4 KB.

If a value the run would change cannot be written back exactly (for example a `UserComment` in Shift-JIS with an undefined character code, which ExifTool cannot write, or an `XMPToolkit` that is not UTF-8), the script does not touch that image and says why.

**Metadata shapes it writes.** ExifTool writes EXIF, XMP and IPTC into one place (IFD0, page 1, of a TIFF; APP1/APP13 of a JPEG); a block found anywhere else stays where it is, and the file ends up with two. So the script reads where the blocks are (from the file's own structure) and writes only these shapes:

- **TIFF:** the EXIF block, the XMP packet and the IPTC block each in IFD0 or absent; no EXIF, XMP or IPTC on a later page or in a SubIFD; no XMP inside the Photoshop block. IPTC inside the Photoshop block only as one byte-for-byte copy of IFD0's IPTC block (Photoshop saves TIFFs so; ExifTool writes IPTC into both, so they stay equal, and the restore checks the copy too).
- **JPEG:** at most one EXIF segment, one XMP packet and one IPTC block (one IPTC resource in all its Photoshop data).

Any other shape — EXIF only on page 2 or in a SubIFD, XMP only on page 2 or only in the Photoshop block, IPTC only in the Photoshop block or on page 2 (ExifTool's `IPTC2`, which it cannot write back), two blocks of a kind (also a second or third IPTC block inside the Photoshop data: `IPTC2`, `IPTC3`) — is refused before anything is written, with the reason, and the file is not touched. So are three shapes in which ExifTool would write the keywords into an IPTC block that its own reader does not show (so the backup would never see them and the restore could never take them out): a Photoshop record of the rare types `PHUT`, `DCSR`, `AgHg` or `MeSa`; an old `Adobe_Photoshop2.5:` APP13 segment; an IPTC block whose datasets are damaged (they must cover the block, NUL padding allowed only after the last one).

**Checked after the write too.** ExifTool writes the new version to a side file next to the image (`<name>.fmi-write-tmp`). The script reads that file's blocks back: if ExifTool added, moved or duplicated a block anywhere but where the image had none, or its tags do not read back exactly, or the run's IPTC values do not read back from it, or its image data (ImageDataHash; for a TIFF also the pixels of page 1) is not the image's, the side file is thrown away, the image is never replaced (same bytes, same pixels), and the run says why and exits with code 1. Otherwise the side file replaces the image in one rename. A side file left by a killed run is removed by the next run of that image. The restore writes the same way: the restored version goes to the side file, is read back (its image data checked too), and replaces the image in one rename, so a killed restore leaves the image as it was. The side file's name is given to ExifTool with every `%` escaped, so folder and file names with ExifTool's format codes (`%c`, `%d`, `50%`) work. If another program holds the image open (a viewer, Explorer's preview, an indexer), the rename is tried again for about 1.5 s; if it still fails, the image is not changed and the run exits with code 1.

**TIFFs need their pixel identity.** Before it writes a TIFF, the script hashes the pixels of its first page (tifffile + imagecodecs, see the restore). If they cannot be read (the modules are missing, or a codec is), the TIFF is not written: without that hash, a TIFF recompressed later (tiff-workflow compress) could never be restored.

**Where.** In one folder **outside the photo library**, never inside a roll folder. Each image's path is mirrored under it:

```
D:\2017\170401_Film4_Portra160\05000001.jpg
  -> <backup root>\D\2017\170401_Film4_Portra160\05000001.jpg.fmi-backup.json
```

The backup root is `film-metadata-injector-backups` in your user folder, or the folder given with `--backup-root` (the menu asks for it and remembers it). Use the same folder for `--apply` and `--restore`. The script refuses a backup root inside the folder it is processing (also when it is reached through a junction, a link or a `\\?\` path). It cannot know where your whole library ends, so keep the backup root **on another drive**. If you move or rename a roll folder, or the drive letter changes, its backups stay at the old path: move them the same way, or restore before moving. The restore says so when it finds no backup.

**Never overwritten.** Each JSON is plain text. Every run that changes the file appends an entry with the managed tags before the run (`before`), what it means to write (`intended`) and how it left them (`after`); a run that does not change the file (nothing to do, or the write failed) leaves no entry. The first entry's `before` is always the true original. The backup is flushed to disk before the image is written. A damaged backup file is never replaced: the script stops for that image and says so.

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

"Back to the original" means every tag is equal, not every byte: ExifTool lays out the EXIF and XMP blocks again when it writes (and fixes small things such as a wrong XMP namespace URI), so a restored file is usually not byte-identical to the original. Bytes that no reader reads are not kept either: junk after the last Photoshop record, an empty IPTC resource, an IPTC resource split over two APP13 segments (joined into one), an XMP segment that is not XML, and stale extended-XMP parts (`HasExtendedXMP` is recomputed).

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

End-to-end regression suite: it writes real JPEG/TIFF files, runs the script as a subprocess, and reads the result back with ExifTool. It covers re-run convergence on pre-threshold rolls, `--cleanup-xmp-dtd` vs. `scan_date`, CJK filenames on a cp1252 console, paths and values with `$`, `@`, `%`, `#`, quotes and Japanese, lossless TIFF recompression between runs, TIFFs with an EXIF block on every page, planar-separate TIFFs, keyword deduplication, INI parsing, and (`tests/test_restore_backup.py`) the restore and the backup: multi-page TIFFs (main image + thumbnail + mask) keep their page structure and pixels, other programs' edits survive, unchanged files are not touched, file dates are kept, old backups still restore, long paths and names with `[ ]`, `%` and Japanese, values that are not UTF-8 or look like booleans, files swapped after the run, two runs at once, interrupted runs and damaged backups. TIFFs refused for their metadata shape (EXIF, XMP or IPTC outside IFD0, IPTC2), the check after the write, failed and interrupted restores that exit 1, a second or third IPTC block in the Photoshop data, names with ExifTool's `%c` code, a killed restore, an image held open by another program, Photoshop data and IPTC blocks that ExifTool writes but does not read back, a side file whose image data is not the image's, the lock of an image with only an old backup. Tests that need ExifTool skip themselves when it is not on PATH; those that write TIFFs need tifffile and skip without it. `tests/test_injector.py` uses YAML metadata files, so it needs PyYAML.

The tests create their files in the system temp folder; set `TEMP`/`TMP` to point it at another drive.

## Example Dry-run Output

```
### Dry-run: Detected changes

| File        | Field            | Current    | New            | Description                   |
|-------------|------------------|------------|----------------|-------------------------------|
| photo_01.jpg| DateTimeOriginal | 2001:01:01 | 2022:08:15     | date (overwriting scanner garbage) |
| photo_01.jpg| CreateDate       |            | 2001:01:01     | scan_date (moved from old garbage) |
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

**v1.1.0-dev1** (2026-12-18, development build) — restore and backup rewritten: the restore puts back only the managed tags, exactly, and no longer damages multi-page TIFFs or other programs' edits; it recognises each image by its image data; backups are small, locked while in use and live outside the photo library; file dates are kept. See [BUGS_FIXED.md](BUGS_FIXED.md). `python film_metadata_injector.py --version` prints the version.

**v1.0.0** (2026-11-08) — the first release, after seven review rounds; every fix along the way is in [BUGS_FIXED.md](BUGS_FIXED.md).

## License

MIT License — see [LICENSE](LICENSE).
