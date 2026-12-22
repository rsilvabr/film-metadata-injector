# Film Metadata Configuration Guide

Place a `film-metadata.yaml` (or `film-metadata.ini`) file inside each folder containing scanned photos. One folder = one film roll.

## Quick Start

1. Copy `film-metadata-template.yaml` (or `.ini`) into your photo folder and rename it to `film-metadata.yaml` / `film-metadata.ini`
2. Fill in the values for your film roll — **empty fields are ignored**, so leave blank what you don't know
3. Run the injector: `python film_metadata_injector.py /path/to/folder --apply`

The templates include a commented cheat sheet with common cameras, film stocks, and development processes. The files `film-metadata.yaml` / `film-metadata.ini` in this folder are filled examples for reference.

## Field Reference

### camera_make
**What it is:** Camera manufacturer (e.g., Nikon, Canon, Olympus)  
**Where it goes:** EXIF:Make  
**Why overwrite:** Lightroom/Capture One filter by Make/Model. You want to search for "Olympus", not "Noritsu" (the scanner).  
**Example:** `Olympus`

### camera_model
**What it is:** Camera model (e.g., F3, AE-1, Pen-F)  
**Where it goes:** EXIF:Model  
**Needs:** a `camera_make`. If you know only the make, leave the model empty: the scanner's Model is then deleted.  
**Example:** `Pen-F`

### film
**What it is:** Film stock name (e.g., Kodak Portra 400, Ilford HP5)  
**Where it goes:** 
- EXIF:UserComment (prefixed with "Film: ")
- IPTC:Keywords (flat, searchable in Lightroom)
- XMP-dc:Subject (Lightroom/Capture One compatibility)
**Other keywords:** never changed. The film is added where it is missing; a film you correct here replaces the old name.  
**Limits:** 64 bytes (a Japanese character takes 3), no `|`.  
**Example:** `Kodak Gold 200`

### iso
**What it is:** Film ISO speed  
**Where it goes:** EXIF:ISO  
**Example:** `200`

### date
**What it is:** Date the roll was shot (YYYY-MM-DD)  
**Where it goes:** EXIF:DateTimeOriginal  
**Special behavior:** It replaces whatever date the scanner left, one second later per frame so the roll keeps its order. A real old date moves to `EXIF:CreateDate` and `XMP-exif:DateTimeDigitized` if those are empty.  
**Example:** `2023-03-01`

### date_precision
**What it is:** How sure you are about the date  
**Values:**
- `roll` = all photos in this folder share the same date (most common)
- `exact` = you know the exact date of each photo
- `unknown` = skip DateTimeOriginal entirely (don't touch existing dates)
**Note:** This field is logged but NOT written to EXIF.

### scan_date
**What it is:** When the film was scanned (optional)  
**Where it goes:** `EXIF:CreateDate` (ExifTool's name for `DateTimeDigitized`) and `XMP-exif:DateTimeDigitized`, kept in sync  
**Example:** `2024-03-10`

### lens
**What it is:** Lens used (optional)  
**Where it goes:** EXIF:LensModel  
**Example:** `D.Zuiko 38mm f/1.8`

### dev
**What it is:** Development process (optional)  
**Where it goes:** Part of UserComment  
**Examples:** `C-41`, `E-6`, `BW`, `FX-39`

### roll, lab_no
**What they are:** Your number for the roll, and the lab's (optional)  
**Where they go:** Part of UserComment (`Roll: 23`, `Lab: 1005`). The roll also goes into the Job Identifier (XMP-photoshop:TransmissionReference, IPTC:OriginalTransmissionReference) as `Roll 0023`, so that rolls sort.  
**Example:** `23`, `125-126`

### headline
**What it is:** What the roll shows (optional)  
**Where it goes:** XMP-photoshop:Headline and IPTC:Headline  
**Example:** `Cycling trip`

### author, copyright
**What they are:** Your name and copyright text (optional). Give them once for all folders with `--author` and `--copyright`; here only for a folder that differs. `none` leaves the folder out.  
**Where they go:** EXIF, XMP and IPTC

### notes
**What it is:** Any additional notes (optional)  
**Where it goes:** Part of UserComment  
**Example:** `Cycling trip - half frame`

## UserComment Format

The script builds a comprehensive UserComment string:

```
Roll: 23 | Film: Kodak Gold 200 | Scanner: NORITSU KOKI QSS-32_33 | Dev: C-41 | Lab: 1005 | Notes: Cycling trip - half frame
```

This preserves scanner info while keeping Make/Model clean for software filters.

## YAML vs INI

Use **INI** if you want:
- Quick edits in Notepad (save as UTF-8)
- Simple `key=value` syntax, nothing to install

Use **YAML** if you already have PyYAML and prefer `key: value`.

Both files are included in this folder as examples.

## Example Folder Structure

```
📁 Session_2023-05-15/
   ├── film-metadata.yaml
   ├── photo_001.jpg
   ├── photo_002.tif
   └── ...
```

## Tips

- **Always run dry-run first:** `python film_metadata_injector.py /path/to/folder`
- **A mistake in the file** (an unknown key, an impossible date) stops that folder; the run says what is wrong
- **Backup is automatic:** EXIF metadata is saved as JSON before any changes
- **Restore if needed:** `python film_metadata_injector.py /path/to/folder --restore`
- **Parallel processing:** Use `--workers 4` for faster processing on SSDs
- **Special characters:** The script handles brackets `[ ]`, Japanese characters, and spaces in paths
