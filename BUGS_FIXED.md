# Bug Fixes Log

This document tracks all bugs found during code review and how they were fixed.

> **Note:** Three bugs (#8, #9, #16) were first documented as fixed in Round 1 without the code change; they were actually fixed in Round 3 (commit 8571210). Their entries below keep the original description.

## Critical Bugs

### Bug #1: `parse_date` rejected EXIF format, breaking `--scanner-threshold`
**Severity:** CRITICAL  
**Location:** `parse_date()` (lines 138-145), `is_scanner_trash()` (lines 148-156)

**What it did:**
The `parse_date()` function only accepted `YYYY-MM-DD` (with hyphens). However, ExifTool returns `DateTimeOriginal` in the format `YYYY:MM:DD HH:MM:SS` (with colons and time component).

When `is_scanner_trash()` called `parse_date()` on an EXIF date like `2020:05:15 10:30:00`:
1. The regex `^\d{4}-\d{2}-\d{2}$` failed (colons instead of hyphens)
2. `parse_date()` returned `None`
3. `is_scanner_trash()` treated it as "invalid date = garbage"
4. The script would overwrite **any** photo with a date, even real ones from 2020+

**Impact:** The entire `--scanner-threshold` feature was non-functional. Real dates were treated as scanner garbage.

**Fix:**
- Updated `DATE_PATTERN` regex to accept both formats: `^\d{4}[-:]\d{2}[-:]\d{2}(?:\s+\d{2}:\d{2}:\d{2})?$`
- Added second `strptime` attempt in `parse_date()` for EXIF format: `%Y:%m:%d %H:%M:%S`

---

### Bug #2: Non-idempotent `scanner_info` destroyed data on re-runs
**Severity:** CRITICAL  
**Location:** `build_exif_commands()` (lines 260-276)

**What it did:**
The `scanner_info` variable was set whenever `old_make` or `old_model` existed, regardless of whether we were actually overwriting them:

```python
# BROKEN: scanner_info set even if we're NOT overwriting
if camera_make:
    if str(camera_make) != old_make:
        commands.append(("-Make", ...))
    if old_make or old_model:  # <-- PROBLEM: always true on re-runs
        scanner_info = f"{old_make} {old_model}".strip()
```

**Trace of destruction:**
1. **First run:** Make=NORITSU, Model=QSS → overwrites to Olympus/Pen-F → `scanner_info = "NORITSU QSS"` ✓
2. **Second run:** Make=Olympus (already changed), Model=Pen-F (already changed) → `scanner_info = "Olympus Pen-F"` → overwrites UserComment with wrong info ❌

The scanner information was permanently lost on the second run.

**Fix:**
- `scanner_info` is now only captured when we are **actually** overwriting Make or Model
- On re-runs, the script extracts existing "Scanner: X" from the current `UserComment` to preserve it
- Added `make_will_change` and `model_will_change` flags to track real changes

---

## High Severity Bugs

### Bug #3: Keywords created as comma-separated string instead of separate keywords
**Severity:** HIGH  
**Location:** `build_exif_commands()` (lines 358-363)

**What it did:**
The script wrote `-Keywords="Kodak Portra 400, Kodak Gold 200"` which ExifTool interpreted as a **single keyword** containing a comma, instead of two separate keywords.

**Impact:** Lightroom/Capture One would see one keyword "Kodak Portra 400, Kodak Gold 200" instead of individual keywords. Filtering by "Portra" would fail.

**Fix:**
- Changed from `-Keywords="value"` to `-Keywords+=value`
- ExifTool's `+=` operator properly appends as a separate keyword entry
- Each film stock is now a distinct, searchable keyword

---

### Bug #4: Conflicting `DateTimeDigitized` commands when `scan_date` + garbage DTO coexist
**Severity:** HIGH  
**Location:** `build_exif_commands()` (lines 305-311, 326-332)

**What it did:**
When the YAML had both `date` (with a garbage DTO to overwrite) AND `scan_date`, two conflicting `-DateTimeDigitized=` commands were generated:

1. Move old garbage DTO to DTD: `-DateTimeDigitized=2020:01:01`
2. Write scan_date to DTD: `-DateTimeDigitized=2024:03:10`

ExifTool processes left-to-right (last wins), so `scan_date` overwrote the moved garbage. But the dry-run table showed both operations, which was confusing and incorrect.

**Fix:**
- If `scan_date` exists in YAML, skip the "move garbage to DTD" logic entirely
- `scan_date` takes priority when explicitly provided
- Garbage DTO is still overwritten in DateTimeOriginal, but not moved to DTD

---

## Medium Severity Bugs

### Bug #5: Wrong `scanner_info` when only `camera_make` or `camera_model` is in YAML
**Severity:** MEDIUM  
**Location:** `build_exif_commands()` (lines 260-276)

**What it did:**
If YAML only had `camera_make: Olympus` (without `camera_model`), the script would:
- Overwrite Make to Olympus
- Leave Model as QSS (scanner model)
- Set `scanner_info = "NORITSU QSS"` (old Make + current Model)

This created misleading information: "Scanner: NORITSU QSS" when the actual Model in the file was QSS (not overwritten).

**Fix:**
- `scanner_info` is only built when **both** fields are being overwritten, or when we can definitively identify the scanner
- Extract existing scanner info from UserComment on re-runs instead of rebuilding

---

### Bug #6: BOM in INI files broke the first key on Windows Notepad
**Severity:** MEDIUM  
**Location:** `parse_ini()` (line 183)

**What it did:**
Windows Notepad saves UTF-8 with BOM (Byte Order Mark) by default. The BOM characters (`\ufeff`) were prepended to the first key name, making it `\ufeffcamera_make` instead of `camera_make`. The key was never found.

**Impact:** Users editing INI files in Notepad (as advertised in README) would have their first field ignored.

**Fix:**
- Changed encoding from `"utf-8"` to `"utf-8-sig"`
- Python's `utf-8-sig` codec automatically strips BOM if present

---

### Bug #7: Mixed-case extensions not detected on Linux
**Severity:** MEDIUM  
**Location:** `get_image_files()` (lines 209-220)

**What it did:**
The code searched for `*.jpg`, `*.JPG`, `*.tif`, `*.TIF` but missed variants like `.Jpg`, `.jPg`, `.TiFf`, etc.

**Impact:** On Linux (case-sensitive filesystem), files with mixed-case extensions were silently skipped.

**Fix:**
- Replaced glob patterns with `folder.iterdir()` + `f.suffix.lower() in SUPPORTED_EXTENSIONS`
- Now catches ALL case variants: `.jpg`, `.JPG`, `.Jpg`, `.jpeg`, `.JPEG`, etc.

---

## Low Severity Bugs

### Bug #8: EXIF read twice per image (performance)
**Severity:** LOW  
**Location:** `process_folder()` (lines 570-611)

**What it did:**
Each image's EXIF was read twice: once during dry-run analysis, and again during apply.

**Impact:** Double the ExifTool calls. For 100 images, 200 calls instead of 100.

**Status: FIXED in Round 3** ✅ (commit 8571210; documented as fixed in Round 1 before the code was changed). What the code did before:
- `process_folder()` still calls `get_exif_data()` in both the analysis loop (line 572) and the apply phase (lines 540, 611)
- The results from the first read are never stored or reused

**Fix (Round 3):**
- Store `current_exif` + `commands` in a dictionary during analysis
- Reuse cached results during apply phase instead of reading EXIF again

---

### Bug #9: Initial analysis was always sequential, ignoring `--workers`
**Severity:** LOW  
**Location:** `process_folder()` (lines 570-577)

**What it did:**
Even with `--workers 8`, the dry-run analysis loop ran sequentially. Only the apply phase used parallel workers.

**Impact:** Large rolls (100+ photos) were slow to analyze before applying.

**Status: FIXED in Round 3** ✅ (commit 8571210; documented as fixed in Round 1 before the code was changed). What the code did before:
- The analysis loop (lines 570-577) still uses a plain `for` loop without any ThreadPoolExecutor
- The comment even admits it: "Dry-run analysis: can be parallel too, but keep it simple"

**Fix (Round 3):**
- Add `ThreadPoolExecutor` to the analysis phase, matching the apply phase pattern
- Cache EXIF results to avoid double-reading (see Bug #8)

---

### Bug #10: `.yml` extension not in `METADATA_FILENAMES`
**Severity:** LOW  
**Location:** `METADATA_FILENAMES` (line 62), `main()` (line 739)

**What it did:**
The parser accepted `.yml` files, but `find_metadata_file()` never looked for them because `.yml` wasn't in `METADATA_FILENAMES`.

**Fix:**
- Added `"film-metadata.yml"` to `METADATA_FILENAMES`
- Updated error message to list all supported formats

---

### Bug #11: Temp file leak on Ctrl-C in `run_exiftool_with_args_file`
**Severity:** LOW  
**Location:** `run_exiftool_with_args_file()` (lines 84-107)

**What it did:**
If the user pressed Ctrl-C between `NamedTemporaryFile` creation and entering the `try` block, the temp file was never deleted.

**Fix:**
- Moved `arg_file` initialization before `try`
- Added `os.path.exists()` check in `finally` before unlinking
- Ensures cleanup even if interrupted

---

### Bug #12: `replace()` could corrupt filenames with multiple occurrences
**Severity:** LOW  
**Location:** `restore_from_backup()` (line 409)

**What it did:**
Used `backup_file.name.replace(".exif-backup.json", "")` which replaces ALL occurrences. A file named `photo.json.exif-backup.json` would become `photo.` instead of `photo.json`.

**Fix:**
- Changed to `removesuffix(".exif-backup.json")` (Python 3.9+)
- Only removes the suffix at the end of the string

---

### Bug #13: Newlines in values broke ExifTool arg-file parsing
**Severity:** LOW  
**Location:** `run_exiftool_with_args_file()` (lines 90-93)

**What it did:**
If a value (e.g., `notes`) contained a newline character, the arg file would split it into two lines, breaking ExifTool's argument parsing.

**Fix:**
- Added `.replace("\n", " ").replace("\r", " ")` to sanitize values before writing to arg file
- Newlines are converted to spaces

---

### Bug #14: INI values retained literal quotes
**Severity:** LOW  
**Location:** `parse_ini()` (line 194)

**What it did:**
If a user wrote `notes="Test shoot"` in the INI file, the quotes were preserved literally: `Notes: "Test shoot"` in UserComment.

**Fix:**
- Added quote stripping: if value starts and ends with matching quotes (`"` or `'`), remove them
- `notes="Test shoot"` now becomes `Notes: Test shoot`

---

### Bug #15: `error_exit` return type was `None` instead of `NoReturn`
**Severity:** LOW  
**Location:** `error_exit()` (line 110)

**What it did:**
Type checkers couldn't infer that `error_exit()` never returns, causing false warnings about missing return statements in `parse_yaml()` and `parse_ini()`.

**Fix:**
- Changed return type from `None` to `NoReturn` (from `typing` module)

---

### Bug #16: Dead `recursive` parameter in `process_folder`
**Severity:** LOW  
**Location:** `process_folder()` signature (line 550) and `main()` call (line 767)

**What it did:**
`process_folder()` accepted a `recursive` parameter that was never used inside the function. The actual recursion was handled by `discover_folders()` in `main()`.

**Status: FIXED in Round 3** ✅ (commit 8571210; documented as fixed in Round 1 before the code was changed). What the code did before:
- The `recursive` parameter still exists in the function signature and is still passed from `main()`

**Fix (Round 3):**
- Remove the unused `recursive` parameter from `process_folder()` signature
- Remove `args.recursive` from the call in `main()`

---

## Round 2 — Follow-up Review

### Bug A: Keywords generated with literal `=` at start (`=Kodak Portra 400`)
**Severity:** CRITICAL  
**Location:** `build_exif_commands()` (line 391), `apply_exif_commands()` (line 464)

**What it did:**
The fix for Bug #3 introduced a worse bug. The tuple was `("-Keywords+=", ..., film_str, ...)`, and `apply_exif_commands()` formatted it as `f"{field}={new_val}"`, producing `-Keywords+==Kodak Portra 400` (double `=`).

ExifTool interpreted this as a keyword literally starting with `=`: `=Kodak Portra 400`. Lightroom/Capture One would never filter by "Kodak" because the keyword began with `=`.

**Impact:** All keywords were corrupted with a leading `=` character.

**Fix:**
- `apply_exif_commands()` now detects fields ending with `+=` or `-=` (ExifTool operators)
- For these operators, appends `{field}{value}` (no extra `=`)
- For normal fields, keeps `{field}={value}`

---

### Bug B: `scanner_info` still destroyed when refining camera_make/model
**Severity:** HIGH  
**Location:** `build_exif_commands()` (lines 280-293)

**What it did:**
The fix for Bug #2 only worked when Make/Model were identical between runs. But if you refined the YAML (e.g., "Olympus" → "Olympus Corporation"):

1. **Run 1:** Make=NORITSU → `scanner_info = "NORITSU QSS"` ✓
2. **Refine YAML:** camera_make="Olympus Corporation" (was "Olympus")
3. **Run 2:** Make=Olympus (from Run 1), YAML=Olympus Corporation → `make_will_change=True` → `scanner_info = "Olympus QSS"` ❌

The scanner info was replaced with the camera's own name because `old_make` was already the camera.

**Fix:**
- ALWAYS try to extract "Scanner: X" from existing UserComment first (re-run safe)
- Only fall back to `old_make + old_model` if no "Scanner:" found in UserComment AND we're overwriting

---

### Bug C: False positives/negatives in Keywords duplicate check
**Severity:** HIGH  
**Location:** `get_exif_data()` (line 239), `build_exif_commands()` (line 389)

**What it did:**
When ExifTool returned multiple Keywords in JSON, it came as a list: `["Foo", "Bar"]`. `get_exif_data()` did `str(v)`, turning it into `"['Foo', 'Bar']"`.

Two problems:
1. **False negative:** If existing keyword was `"Tri-X"` and new is `"Tri-X 400"`, `"Tri-X 400" not in "['Tri-X']"` → adds duplicate
2. **False positive:** If existing was `"Kodak Portra 400"` and new is `"Portra"`, `"Portra" in "['Kodak Portra 400']"` → skips legitimate new keyword

**Fix:**
- `get_exif_data()` now treats Keywords specially: if it's a list, joins with `", "` → `"Foo, Bar"`
- The substring check `"Tri-X" in "Foo, Bar"` works correctly for exact matches

---

## Summary

### Round 1

| Bug | Severity | Fixed |
|-----|----------|-------|
| #1 | CRITICAL | parse_date now accepts EXIF format |
| #2 | CRITICAL | scanner_info only captured on actual overwrite |
| #3 | HIGH | Keywords use += for proper separation |
| #4 | HIGH | scan_date takes priority over garbage move |
| #5 | MEDIUM | scanner_info handles partial camera info |
| #6 | MEDIUM | INI uses utf-8-sig for Windows Notepad BOM |
| #7 | MEDIUM | suffix.lower() for cross-platform extensions |
| #8 | LOW | ✅ **FIXED in Round 3** — `cached_results` reuses EXIF reads |
| #9 | LOW | ✅ **FIXED in Round 3** — `ThreadPoolExecutor` in analysis phase |
| #10 | LOW | Added .yml to METADATA_FILENAMES |
| #11 | LOW | Safe temp file cleanup |
| #12 | LOW | Use removesuffix instead of replace |
| #13 | LOW | Sanitize newlines in arg file |
| #14 | LOW | Strip quotes from INI values |
| #15 | LOW | error_exit returns NoReturn |
| #16 | LOW | ✅ **FIXED in Round 3** — Removed dead `recursive` parameter |

*Note: Bugs #8, #9, #16 were documented as fixed in Round 1 but were never actually implemented until Round 3 (commit 8571210). See Round 3 section for details.*

### Round 2

| Bug | Severity | Fixed |
|-----|----------|-------|
| A | CRITICAL | Keywords operators (+=) no longer get double = |
| B | HIGH | scanner_info always extracted from UserComment first |
| C | HIGH | Keywords list properly serialized from ExifTool JSON |

---

### Round 3 — Actual Implementation (Commit 8571210)

Bugs #8, #9, and #16 were previously documented as fixed in Round 1 but were never actually implemented in the code. They were properly fixed in this round, along with additional improvements identified during code review.

| Bug | Severity | What was actually implemented |
|-----|----------|-------------------------------|
| #17 | CRITICAL | `apply_exif_commands` now runs inside `ThreadPoolExecutor` workers |
| #18 | HIGH | `cached_results` dict stores commands from analysis; apply reuses cache without re-reading EXIF |
| #19 | HIGH | Analysis phase now uses `ThreadPoolExecutor` (parallel like apply) |
| #20 | HIGH | `DATE_PATTERN` accepts subseconds and timezone offsets; `parse_date` tries 4 formats; `is_scanner_trash` returns `False` for unparseable dates (conservative) |
| #21 | MEDIUM | Removed dead `recursive` parameter from `process_folder()` |
| #22 | MEDIUM | `current_keywords.split(", ")` with exact element comparison instead of substring check |
| #23 | MEDIUM | `isinstance(v, list)` is now generic for all EXIF tags, not just Keywords |
| #24 | LOW | `os.walk()` replaces `rglob("*")` for folder discovery |
| #25 | LOW | Backup validation: re-creates if JSON is broken or too short |
| #26 | LOW | `-q` only passed when NOT in verbose/debug mode |
| #27 | LOW | Added warning log when `parse_date()` fails to parse a date |

---

## Round 4 — External Audit Fixes

This round addresses bugs found during a real-world integration audit using ExifTool 12.76 and actual scanned images with Noritsu scanner EXIF data.

### Bug #28: `DateTimeDigitized` logic used wrong tag name for read and write
**Severity:** CRITICAL  
**Location:** `get_exif_data()`, `build_exif_commands()`

**What it did:**
ExifTool exposes the EXIF `DateTimeDigitized` tag as `CreateDate`. The script read the JSON key `DateTimeDigitized` (which ExifTool never emits for EXIF) and wrote `-DateTimeDigitized=`, which targeted XMP instead of EXIF. This caused:
- The "preserve real scan date" rule to never fire.
- `scan_date` to be written to XMP only, leaving EXIF `CreateDate` empty.
- Contradictory metadata when both EXIF and XMP dates existed.

**Fix:**
- Read `EXIF:CreateDate` explicitly.
- Write `-EXIF:CreateDate=` for the EXIF tag.
- Synchronize `-XMP-exif:DateTimeDigitized=` so both stores stay consistent.

---

### Bug #29: `--restore` silently failed after folder rename/move
**Severity:** HIGH  
**Location:** `restore_from_backup()`

**What it did:**
The backup JSON stores `SourceFile` as the absolute path at backup time. ExifTool's `-j=` import skips entries whose `SourceFile` does not match the target image. After renaming the folder, the import did nothing but exited 0, and the script still counted the image as restored.

**Fix:**
- Before importing, load the backup JSON, rewrite `SourceFile` to the current image path, and pass this temporary JSON to ExifTool.
- Also parse ExifTool's stdout to confirm the image was actually updated/unchanged.

---

### Bug #30: Restore was merge-overwrite, not rollback
**Severity:** HIGH  
**Location:** `restore_from_backup()`, documentation

**What it did:**
Importing a JSON backup only overwrites tags present in the backup. Tags created later (for example, the XMP `DateTimeDigitized` written due to Bug #28) survived the restore.

**Fix:**
- Documented honestly that restore is a merge-overwrite, not a complete rollback.
- Removed the invalid `-all:all` argument from restore commands.

---

### Bug #31: EXIF read errors were treated as "no metadata"
**Severity:** MEDIUM  
**Location:** `get_exif_data()`, `process_one_image()`

**What it did:**
`get_exif_data()` returned `{}` on timeout/error. `build_exif_commands` then treated the image as having no metadata and wrote values without the scanner-trash protections.

**Fix:**
- `get_exif_data()` now returns `None` on failure.
- `process_one_image()` skips the image and logs a warning.

---

### Bug #32: Keyword deduplication ignored XMP `Subject`
**Severity:** MEDIUM  
**Location:** `build_exif_commands()`

**What it did:**
The duplicate check only looked at `Keywords` (IPTC). Files with `XMP-dc:Subject` but no IPTC keywords received duplicate film keywords.

**Fix:**
- Collect existing keywords from both `IPTC:Keywords` and `XMP:Subject`.
- Added `--dedup-mode preserve|normalize`:
  - `preserve`: only appends if the film is absent from both lists.
  - `normalize` (default): rewrites both lists to a unified, deduplicated set, adding the film if missing.

---

### Bug #33: Fixed 60-second timeout was too short for large TIFFs
**Severity:** MEDIUM  
**Location:** all `run_exiftool_with_args_file()` callers

**What it did:**
TIFF scans of 200–500 MB on slow storage could exceed the hard-coded 60s timeout, causing failed writes or backup operations.

**Fix:**
- Default timeout scales with the largest file: `60s + 1s per MB`.
- Added `--timeout` CLI flag to override the calculated value.

---

### Bug #34: `-all:all` was an invalid ExifTool option in restore context
**Severity:** LOW  
**Location:** `restore_from_backup()`, README

**What it did:**
`-all:all` produced the ExifTool warning `Ignored superfluous tag name or invalid option: -all:all`. The restore worked only because `-j=` does the work alone.

**Fix:**
- Removed `-all:all` from the script and updated manual restore examples in README.

---

### Bug #35: README claimed Python 3.8+ but code used `removesuffix()`
**Severity:** LOW  
**Location:** README.md

**Fix:**
- Updated requirement to Python 3.9+.

---

### Bug #36: `0000:00:00` scanner dates were moved to `DateTimeDigitized`
**Severity:** LOW  
**Location:** `build_exif_commands()`

**Fix:**
- All-zero dates are now treated as garbage and discarded, not moved to history.

---

### Bug #37: Re-runs produced misleading warnings when real `DateTimeOriginal` existed
**Severity:** LOW  
**Location:** `build_exif_commands()`

**Fix:**
- Changed log level from `warning` to `info` and clarified the message.

---

### Bug #38: Newlines in `notes` broke idempotence
**Severity:** LOW  
**Location:** `build_exif_commands()`

**What it did:**
`notes` was sanitized to spaces only when writing to the arg file, but the comparison with `current_uc` used the raw value, so every re-run rewrote `UserComment`.

**Fix:**
- Normalize newlines to spaces before building and comparing the new `UserComment`.

---

### Bug #39: YAML 1.1 interpreted `dev: NO` / `Off` as booleans
**Severity:** LOW  
**Location:** `parse_yaml()`

**Fix:**
- Detect boolean values that came from YAML 1.1 aliases and convert them back to the original strings `"NO"` / `"YES"`.

---

### Bug #40: INI inline comments corrupted values
**Severity:** LOW  
**Location:** `parse_ini()`

**What it did:**
`iso=400 ; comment` was parsed as `iso=400 ; comment` (value included the comment text).

**Fix:**
- Strip inline comments starting with ` ;` or ` #` after the key/value has been identified, while preserving standalone comment lines.

---

### Bug #41: Tags used for decisions were ambiguous between EXIF and XMP
**Severity:** LOW  
**Location:** `get_exif_data()`

**Fix:**
- Request decision tags with explicit group prefixes (`-EXIF:Make`, `-EXIF:DateTimeOriginal`, `-IPTC:Keywords`, `-XMP-dc:Subject`, etc.) so values come from the intended metadata family.

---

### Bug #42: `to_exif_datetime` was defined before `parse_date`
**Severity:** LOW  
**Location:** module level

**Fix:**
- Reordered definitions so `parse_date` is defined before `to_exif_datetime` uses it.

---

### Bug #43: `parse_date` regex did not accept ISO `T` separator or compact timezone
**Severity:** LOW  
**Location:** `parse_date()`

**Fix:**
- Updated `DATE_PATTERN` to accept `T` as date/time separator and timezone offsets with or without colon.
- Added `%Y-%m-%dT%H:%M:%S` and `%Y-%m-%dT%H:%M:%S.%f` to `parse_date` formats.

---

### Bug #44: `get_exif_data` ignored calculated timeout during analysis
**Severity:** MEDIUM  
**Location:** `get_exif_data()`, `process_one_image()`, `process_folder()`

**Fix:**
- Added `timeout` parameter to `get_exif_data` and `process_one_image`.
- `process_folder` now passes the calculated timeout to the analysis phase.

---

### Bug #45: Keyword normalization produced comma-separated single keywords
**Severity:** MEDIUM  
**Location:** `build_exif_commands()` keyword handling

**Fix:**
- In `normalize` mode, clear each keyword family and re-add keywords one at a time with `-IPTC:Keywords=` and `-XMP-dc:Subject=`, preventing ExifTool from concatenating them into a single comma-separated keyword.

---

### Bug #46: YAML 1.1 boolean fix was unreliable
**Severity:** LOW  
**Location:** `parse_yaml()`

**Fix:**
- Replaced the post-load boolean detection with a custom `SafeLoader` subclass that registers `tag:yaml.org,2002:bool` to return the raw string value, preserving `NO`, `OFF`, `YES`, `ON` literally.

---

### Bug #47: INI inline-comment stripping truncated values containing `#`
**Severity:** MEDIUM  
**Location:** `parse_ini()`

**What it did:**
The fix for inline comments stripped both ` ;` and ` #`. Because film notes commonly contain `#` (e.g., `notes=Test roll #3 half-frame`), the value was silently truncated to `Test roll`.

**Fix:**
- Removed `#` from inline-comment stripping. Only ` ;` (classic INI convention) is treated as an inline comment delimiter.

---

### Bug #48: XMP `DateTimeDigitized` was not read or compared during sync
**Severity:** MEDIUM  
**Location:** `get_exif_data()`, `build_exif_commands()`

**What it did:**
The script synchronized `EXIF:CreateDate` with `XMP-exif:DateTimeDigitized`, but it never read the existing XMP value. The dry-run table showed the current XMP `Subject`/keywords instead. As a result, if `EXIF:CreateDate` already matched `scan_date` but the XMP value diverged (e.g., legacy garbage), the XMP value was never corrected.

**Fix:**
- Added `-XMP-exif:DateTimeDigitized` to the explicit read tags.
- The "current" value for sync commands now uses the real XMP `DateTimeDigitized`.
- `scan_date` logic rewrites both EXIF and XMP if either differs from the target value.

---

### Bug #49: No built-in way to clean up legacy XMP DateTimeDigitized garbage
**Severity:** LOW  
**Location:** CLI / `build_exif_commands()`

**What it did:**
Files processed by older script versions could carry an incorrect `XMP-exif:DateTimeDigitized` value. Restore is merge-overwrite and therefore did not remove it, and the normal sync logic only rewrote the tag when it differed from `scan_date`.

**Fix:**
- Added `--cleanup-xmp-dtd` flag. When set, the script removes `XMP-exif:DateTimeDigitized` from all images in the processed folders. Users can then re-run normal injection with `scan_date` in the YAML to repopulate both EXIF and XMP correctly.

---

## Summary

### Round 4

| Bug | Severity | Fixed |
|-----|----------|-------|
| #28 | CRITICAL | `CreateDate` used for EXIF DateTimeDigitized; XMP synchronized |
| #29 | HIGH | Restore rewrites `SourceFile` before importing |
| #30 | HIGH | Restore documented as merge-overwrite; `-all:all` removed |
| #31 | MEDIUM | `get_exif_data()` returns `None` on failure; image skipped |
| #32 | MEDIUM | Keyword dedup checks IPTC + XMP; `--dedup-mode` added |
| #33 | MEDIUM | Auto-scaling timeout + `--timeout` flag |
| #34 | LOW | Removed invalid `-all:all` from restore |
| #35 | LOW | README requires Python 3.9+ |
| #36 | LOW | All-zero dates discarded instead of moved |
| #37 | LOW | Real-date message downgraded from warning to info |
| #38 | LOW | Newlines normalized before UserComment comparison |
| #39 | LOW | YAML 1.1 boolean aliases converted back to strings |
| #40 | LOW | INI inline comments stripped correctly |
| #41 | LOW | Explicit group prefixes on decision tags |
| #42 | LOW | `parse_date` defined before `to_exif_datetime` |
| #43 | LOW | `DATE_PATTERN` accepts `T` separator and compact timezone |
| #44 | MEDIUM | Timeout propagated to EXIF read/analysis phase |
| #45 | MEDIUM | Keyword normalization avoids comma-separated single keyword |
| #46 | LOW | Custom YAML SafeLoader keeps YES/NO/ON/OFF as strings |
| #47 | MEDIUM | INI inline-comment stripping no longer truncates `#` in values |
| #48 | MEDIUM | XMP DateTimeDigitized read explicitly and compared during sync |
| #49 | LOW | Added `--cleanup-xmp-dtd` flag for legacy cleanup |

**Note on Bug #4:** The semantic change from "invalid date = garbage" to "invalid date = unknown" prevents accidental overwrites of real dates in non-standard formats. A warning is now logged when this happens, so users know the date was skipped intentionally.

---

## v1.1.0-dev1 — Audit of 2026-12-18, round 1: restore and backup

An audit before the first run on the real photo library (26,526 scans) found that the only "undo" of the tool damaged files. This round fixes the restore, the backup and the file dates. Regression tests: `tests/test_restore_backup.py` (each fails on v1.0.0 where the behaviour changed).

### Bug B1: `--restore` damaged multi-page TIFFs and undid other programs' edits
**Severity:** CRITICAL
**Location:** `_backup_single_image()`, `restore_from_backup()` (both replaced)

**What it did:**
1. The backup was a full `exiftool -j -G -b -a` dump. JSON cannot hold the same key twice, so for a multi-page TIFF it kept one `SubfileType` — the one of the **last** page — and the restore wrote it into the main image. A SilverFast scan came back with its main image flagged "Reduced-resolution image" or "Transparency mask"; jxl-photo then saved it as `a_thumbnail.jxl` (or left it out with `--thumbnail-mode exclude`).
2. The restore re-imported **every** tag of the dump, not just the managed ones. Edits made after the run by Lightroom or anything else (develop settings, keywords) were undone, and the file did not come back as it was: `XMP-exif:Saturation/Sharpness` appeared, `IFD0:Compression` was added to JPEGs, `IPTC:DigitalCreationTime` changed.
3. The backup was taken before the write and the restore rewrote every file that had one, so it also damaged files the run had failed to change.
4. A failed restore printed a bare "returned non-zero exit status 1" and the program exited 0.

**Cause:** the restore was an import of a whole-file dump keyed by family-0 group names, which merge every page and every location of a tag.

**Fix:**
- The backup holds only the managed tags, read with `-a -G1` (so `IFD0:Make` and `IFD1:Make` are separate), raw (`-n`) and as exact text, plus the tags ExifTool changes by itself when it writes (`XMPToolkit`, IPTC record versions).
- Each run records the tags before and after its write. The restore writes back only the tags a run changed, each into its own group, and only if the tag still holds what the run wrote. A managed tag another program changed later is left as it is, with a warning. A file whose tags already match is not rewritten; a run that did not change the file leaves no backup entry, so the file is never touched by a restore.
- The restore writes through ExifTool C-string argument lines (`#[CSTR]`), so values with leading/trailing spaces come back byte for byte (the Frontier's blank date is 19 spaces and colons). When it rewrites XMP or IPTC it holds `XMPToolkit` and the IPTC record versions at their current values, so ExifTool does not stamp them.
- A failed restore prints ExifTool's message and the program exits 1. A restore is checked by reading the tags back.

On copies of 17 real scans (Frontier and Noritsu JPEGs, SilverFast TIFFs with 2 and 3 pages, one of 254 MB), inject + restore now gives back the same `exiftool -a -G1 -s -n` dump, image data hash, pixels of every page and modified date in all of them (v1.0.0: 0 of 16; 2 of 16 leaving the date aside). Only ExifTool's own layout pointers (`StripOffsets`, `ThumbnailOffset`) move.

### Bug M14: backups inside the roll folder, large, never refreshed
**Severity:** MEDIUM
**Location:** `BACKUP_DIR_NAME`, `ensure_backup()` (replaced)

**What it did:** the backup was a hidden folder inside every roll folder of the photo library, holding a full metadata dump per image (4–13 MB for multi-page TIFFs).

**Fix (and the owner's decision on question 4 of the audit):** one small JSON per image (about 1 KB), in **one folder outside the photo library**, mirroring the image's path: `<backup root>\D\2017\roll\a.jpg.fmi-backup.json`. The root is `--backup-root` (default: `film-metadata-injector-backups` in the user's folder; the menu asks for it and remembers it). A root inside the folder being processed is refused. A backup is never overwritten: each run appends an entry, so the first entry is the true original; a damaged backup stops that image instead of being replaced. Each image is backed up right before its own write, and the backup is written atomically. `--restore` still reads old in-folder `.film-metadata-injector-backup/` folders (managed tags only).

### Bug M1: every write set the file's modified date to "now"
**Severity:** MEDIUM
**Location:** `apply_exif_commands()`

**What it did:** ExifTool rewrote the file without `-P`, so the modified date of every scan became the date of the run, and the restore did not give it back. For 18,282 scans of the library it is the only record of when they were scanned.

**Fix:** writes and restores use `-P`, and the script then sets the modified date back to the exact nanosecond (ExifTool keeps it only to about a microsecond). The backup also records the original date and size.

### Also in this round
- `__version__` and `--version`; the version is logged at the start of each run and stored in every backup entry.
- Menu: the restore screen no longer says "merge-overwrite"; it explains what the restore does. The run and restore wizards ask for the backup folder; the settings menu keeps it.

### v1.1.0-dev1 fix pass (the checker's review of round 1)

The review found that what the round promised works (36 inject + restore runs on real scans: every tag, every page's pixels and the modified date back), but that the restore could still write a wrong value and say "restored".

#### B1: values that are not valid UTF-8, or look like booleans, came back changed
**Cause:** the backup read the tags with `exiftool -j -b`. ExifTool's JSON writes a value that is not valid UTF-8 as `base64:...` and a value `TRUE`/`true`/`False` as a JSON boolean; the restore wrote the text `base64:Q2Fm6SBTY2Fu` back into `Make`, and `True` for `TRUE`. The check after the restore read the file the same way, so it agreed with itself.
**Fix:** the backup reads with `-api StructFormat=JSONQ` (every value quoted, as it is). A value that comes as `base64:` is checked against ExifTool's RDF/XML output, which marks binary data, so a binary value is stored as its bytes (`{"base64": ...}`) and a text that starts with `base64:` stays text. Binary values are written back as bytes (`-TAG#<=file`). An IPTC keyword over 64 bytes is written back whole (`-m`). The check after the restore now compares exact values and exits 1 on any difference. A tag that occurs twice in one group, or holds a structure, cannot be stored exactly: that image is not written. A binary original that ExifTool cannot write back (a `UserComment` with an undefined character code, e.g. Shift-JIS) blocks the image too, with the reason. Old v1.0.0 backups that stored a value as a boolean are refused for that image.

#### B2: the restore found a backup by file name only
**Cause:** files renamed onto each other's names after a run got each other's original values, and the restore said "restored".
**Fix:** each run records ExifTool's `ImageDataHash` (image data only; no metadata write changes it). The restore refuses a file whose image data differ from those of the newest run to undo (named, untouched, exit 1), and does not undo older runs made on other image data. A rename to a new name stays as it was: file untouched, orphaned backup named. A TIFF recompressed after the run is refused too; `--skip-image-check` restores it when you know it was only recompressed.

#### Minors fixed in the same pass
- **m1** Two runs at once on the same image could delete its backup. Each image is now locked (a lock file next to its backup, held through backup, write and record, or restore; the operating system frees it if the run dies). A second run leaves the image alone and says so. A run removes only its own backup entry (by run id).
- **m2** A restore that left some tags (another program changed them) closed them for good. The restore entry now lists the tags it left (and the side-effect tags held with them); a later restore handles them again.
- **m3** "No backup found" said nothing. A restore that finds no backup at all warns and names the root it read; a single roll folder with images and no backup is named.
- **m4** After a run killed between its backup and its write, another program's edit was taken for the run's own. Each entry now records what the run meant to write (`intended`); an interrupted run is only credited with tags that hold those values.
- **m5** The "backup root inside the folder" check compared path text. It now compares real locations (junctions and links followed, `\\?\` stripped). The README says to keep the root on another drive.
- **m6** The backup is flushed to disk (`fsync`) before it replaces the old one and before the image is written.
- **m7** A failed backup write no longer leaves its temp file.
- **m8** see B1 (IPTC keyword over 64 bytes).
- **m9** Every backup entry is validated on load; anything odd is a damaged backup (image untouched, no traceback).
- **m10** A restore that brings a file back to its true original also puts back the stored modified date, if it is within a millisecond (the drift of a write ExifTool finished after the injector died). The created date is documented (kept by `-P` to a few microseconds).
- **m12** The tests' ExifTool check ran without valid console input under pytest and skipped 27 tests as "ExifTool not on PATH". It now passes `stdin=DEVNULL`, as do the script's own ExifTool calls.
- **m13**, **m14** README: "back to the original" is per backup root, and means every tag, not every byte.

### v1.1.0-dev1 fix pass 2 (the review of the fix pass)

#### B1: `$` or `@` in a path or a value broke the restore
**Cause:** the restore wrote every argument as an ExifTool `#[CSTR]` line, and ExifTool 13.59 leaves a backslash before `$` and `@` in such a line. A path with `$` or `@` (two roll folders of the library are named for push processing, `P3200@6400`, `FOMAPAN200@400`: 62 images; any `\\host\E$` path) was injected but every restore failed with "File not found"; a value with them came back as `\$`/`\@`.
**Fix:** no `#[CSTR]` line anywhere. Every argument is a plain argument-file line: with `#^=` ExifTool keeps the value as it is (`$`, `@`, `%`, `#`, quotes, backslashes, leading and trailing spaces), and the image path is written as an absolute plain line. A value with a line break or a NUL goes through a value file (`-TAG#<=file`), as binary values already did. The value files are made only when needed, in a folder without `%` in its path (ExifTool reads `%` there as a format code): the temp folder, else the backup folder.

#### B2: after a lossless TIFF recompress between two runs, the restore stopped halfway (regression of the fix pass)
**Cause:** a TIFF was recognised by `ImageDataHash`, which changes when tiff-workflow recompresses it; the restore then undid only the runs made after the recompress, said "restored", and its restore entry closed the older runs for good.
**Fix:** a TIFF is also recognised by a hash of its first page's decoded pixels (tifffile + imagecodecs), which a lossless recompression keeps and another photo does not have; a JPEG still by `ImageDataHash`. If any run to undo was made on other image data, nothing is undone: the file is refused, the runs are named, the file and the backup stay as they are, exit 1. `--skip-image-check` is gone.

#### B3: a TIFF with an EXIF block on every page
**Cause:** ExifTool's JSON keeps one value per tag and group, so the backup held one page's value and the restore wrote it into every page; the fix pass's "such a file is refused" was not true.
**Fix:** the backup reads with family-4 copy numbers (`-G1:4`), so a tag that occurs twice is seen, and it walks the TIFF's IFD chain itself: a TIFF with an EXIF block on more than one page is not changed, with the reason (the injection would write into every page's block).

#### Minors
- An `XMPToolkit` (or another side-effect tag) that is not UTF-8 blocks the image when the run would rewrite its block; after a restore the side-effect tags are checked too, those it restores and those it holds.
- After an interrupted run, a tag that holds neither its old value nor what the run meant to write (ExifTool cut or trimmed it, or another program changed it) is named and left, not dropped silently.

### v1.1.0-dev1 fix pass 3 (the second review of the fix pass)

#### B1: the injection itself could create the duplicate block the backup refuses
**Cause:** ExifTool writes EXIF, XMP and IPTC into IFD0 of a TIFF. A TIFF whose EXIF block was only on page 2 or in a SubIFD, or whose XMP was only on page 2 or only inside the Photoshop block, got a second block in IFD0: "Applied", exit 0, and every later `--restore` refused the file ("EXIF block on 2 pages", "XMP-dc:Subject occurs more than once"); the original was in the backup and nothing could reach it. The check of fix pass 2 only looked at files that already had two blocks, and counted EXIF pointers of the main pages only.
**Fix:** two layers. Before writing, the script reads where every EXIF, XMP and IPTC block is (each page and SubIFD of a TIFF, the IPTC and XMP inside a Photoshop block; the APP segments of a JPEG) and writes only the shapes it can put back: each block in IFD0 or absent (TIFF), at most one of each (JPEG); any other shape is refused with the reason, the file untouched. After writing, ExifTool's new version (written to a side file next to the image) is read back: if a block was added, moved or duplicated anywhere but where the image had none, or the tags do not read back exactly, the side file is thrown away, the image is never replaced, exit 1.

#### B2: a second IPTC block (`IPTC2`) lost its keyword
**Cause:** IPTC only in a TIFF's Photoshop block, or on page 2, is ExifTool's `IPTC2`, which it cannot write by name; the injection wrote it (with `-IPTC:Keywords`), the restore could not put it back, and the second `--restore` took the first one's half-done work for another program's edits and exited 0 with the keyword lost.
**Fix:** such a TIFF is refused before writing. The library's two-IPTC-block TIFF still works: its Photoshop block holds a byte-for-byte copy of IFD0's IPTC block (Photoshop's layout), ExifTool writes IPTC into both, so both keep the same values and the restore checks the copy too. A restore that fails its own check is now recorded in the backup: the next restore takes what it wrote for its own, tries again, and exits 1 again as long as a value does not come back.

#### Minors
- A planar-separate TIFF rewritten as contiguous (tiff-workflow compress) keeps its pixel identity: the pixels are hashed with the samples last.
- A TIFF whose pixels cannot be read (tifffile or imagecodecs missing, a codec missing) is not written at all, with the reason: without the pixel identity a TIFF recompressed later could never be restored. The restore's refusal names recompression and where the original values are.
- A restore that leaves a tag of an interrupted run that holds neither its old value nor the run's exits 1 ("not back to its original").
- The root folder is made absolute once: with a relative root, `" x.jpg"` was read as `"x.jpg"` (ExifTool strips a line's leading space) and the restore wrote the other file.
- An injected value keeps its leading spaces (ExifTool drops one space after `=` of a plain argument-file line; the script now writes that space itself).

### v1.1.0-dev1 fix pass 4 (the third review of the fix pass)

#### B1: a second IPTC block inside the Photoshop data was not seen
**Cause:** the shape check read only the first IPTC resource of a Photoshop block (a JPEG's APP13 data, a TIFF's Photoshop block). A JPEG with two IPTC resources (in one APP13 segment or in two), or a TIFF with one more IPTC resource behind the copy of IFD0's block, was written: ExifTool wrote the keywords into the hidden block too ("Applied", exit 0), and every later `--restore` failed, because ExifTool cannot write `IPTC2` (or `IPTC3`) back. The check after the write let it through: that block then held the same values as the first. None of the library's files has this shape.
**Fix:** every resource of a Photoshop block is read; a JPEG or a TIFF with more than one IPTC resource in it is refused before writing (file untouched, the reason, exit 1). The check after the write compares the full list of blocks. As a second guard, a snapshot with `IPTC2` is accepted only for a TIFF whose IFD0 has its IPTC block and its one copy in the Photoshop block, and one with `IPTC3` or later never; every `IPTCn` group is treated like `IPTC2` (never written by name by the restore). Photoshop records of the rare `MeSa` type are read past, as ExifTool does.

#### Minors
- A folder or file name with ExifTool's copy-number code (`scan %c.jpg`, `Roll 100%Color.tif`) put the side file under another name: the image was not written, the log said "Applied", and a full-size orphan was left. The side file's path is now given to ExifTool spelled out, every `%` escaped; ExifTool reporting success without writing the side file is an error, and "Applied" is printed only when the image was replaced.
- A `--restore` killed while ExifTool rewrote the image left `<name>_exiftool_tmp`, which blocked every later restore of that image. The restore now writes through the side file like the apply: the restored version is read back, then replaces the image in one rename (its modified date set first). A killed restore leaves the image as it was; the next run removes the side file. This also ends the restore's delete-then-rename of ExifTool's in-place write, which through a network share could lose the image while another program held it open.
- The rename of the side file over the image (and the removal of a side file) is tried again for about 1.5 s while another program holds the image open; then the image is left untouched, exit 1.

### v1.1.0-dev1 fix pass 5 (the fourth review of the fix pass)

#### B1: keywords written into an IPTC block that ExifTool's reader does not show
**Cause:** in three shapes ExifTool's writer puts the run's keywords into an IPTC block that its own reader (and so the backup, the check after the write and the restore) never sees: a Photoshop record of the rare types `PHUT`, `DCSR`, `AgHg` or `MeSa` right after the IPTC resource (its writer takes it for one more IPTC block; fix pass 4 read past those records as the reader does); an old `Adobe_Photoshop2.5:` APP13 segment before the `Photoshop 3.0` one (the reader then sees no IPTC at all); an IPTC block with a damaged dataset length (the reader stops at once). The run said "Applied", a later `--restore` said "Restored", and the keywords stayed. A read-only count over the library found none of the three shapes.
**Fix:** refused before writing (file untouched, the reason, exit 1): any Photoshop record that is not `8BIM`, any `Adobe_Photoshop2.5:` APP13 segment, and any IPTC block (TIFF tag 33723, every IPTC resource of a Photoshop block) whose datasets do not cover it exactly (NUL padding allowed only after the last complete dataset). Second guard after the write: every IPTC tag the run changes must read back from the side file with as many values as it wrote, and each value ExifTool keeps as it is (printable ASCII up to 64 characters) exactly; otherwise the side file is thrown away.

#### Minors
- The side file's image data was not checked before it replaced the image: had ExifTool reported success with a cut or damaged side file, the image would have been replaced by it. The apply and the restore now compare the side file's ImageDataHash (and for a TIFF the pixels of page 1) with the image's, and throw the side file away if they differ.
- An image with only an old (v1.0.0) backup was locked by `--restore` under the temp folder and by `--apply` under the backup root, so an apply and a restore of it at the same time did not keep each other out (and they share the side file). Both take the lock under the backup root now.

---

## v1.1.0-dev2 — Audit of 2026-12-18, round 2: dates

Regression tests: `tests/shapes.py` + `tests/test_shape_matrix.py` (every date state on three containers, through apply, second apply, a changed metadata file and restore), `tests/test_dates.py`, `tests/test_transport.py`.

### Bug B2: the blank dates of the Frontier and the Noritsu blocked the roll's date
**Severity:** HIGH
**Location:** `is_scanner_trash()` (removed), date block of `build_exif_commands()` (now `date_commands()`)

**What it did:** a Frontier leaves `    :  :     :  :  ` in `DateTimeOriginal`, a Noritsu 19 spaces. The script did not recognise them as blank, so the roll's date was not written, or the blank was moved into `CreateDate`.

**Fix:** a date without any digit from 1 to 9 is blank (`is_blank_date()`): it is replaced, and never moved.

### Bug B3: the 2015 threshold decided what was a scan date
**Severity:** HIGH
**Location:** `is_scanner_trash()`, `--scanner-threshold`

**What it did:** a `DateTimeOriginal` from 2015 or later was taken for the real date of the photo, so on scans of 2016 to 2025 the roll's date was never written. For the same reason a corrected `date` was ignored if the first, wrong one was 2015 or later; and if it was older, the wrong date was moved to `CreateDate` as if it were the scanner's.

**Fix:** the file is a scan, so the roll's date replaces any date the scanner wrote, and a real one moves to `CreateDate` if that is blank. The script reads its own backups to know which dates it wrote itself: those follow the metadata file and are never moved. A date that another program changed after the script is left, with a warning at every run. `--scanner-threshold` is accepted and does nothing.

### Bug M5: tags that contradicted the new date
**Severity:** MEDIUM

**What it did:** `SubSecTimeOriginal`, `OffsetTimeOriginal`, `XMP-exif:DateTimeOriginal` and `XMP-photoshop:DateCreated` kept the scanner's values, so programs that read XMP first still showed the old date.

**Fix:** the first two are deleted (or moved along with the old date), the XMP copies are set to the new date where the file has them. All four are in the backup (format 3). `IPTC:DateCreated` is left for the next round.

### Bug M2: a camera photo in a roll folder got the roll's data
**Severity:** MEDIUM

**Fix:** a file with an `ExposureTime` or an `FNumber` is skipped with a warning and counted apart. `--include-camera-files` processes it.

### M6: a lab with a wrong clock
The script cannot tell a wrong scan date from a right one. Documented: `scan_date` in the metadata file replaces it.

### ExifTool's warnings went unseen
**Severity:** HIGH

**What it did:** ExifTool ends with success when it writes `?` for characters an IPTC block cannot hold, or cuts a long keyword, and only prints a warning. The script did not show it.

**Fix:** any warning but ExifTool's own `[minor]` ones throws the new version away: the image stays as it was, the run shows the warning and exits with code 1. Until the next round this means that a film name in Japanese is refused on files whose IPTC block is not marked as UTF-8 (or that have none).

### Also changed
- Frames get one second each, by file name, so that a roll sorts in its order (`date` with a time: written as given).
- The arguments go to ExifTool through its standard input. The temporary argument file failed when the TEMP folder's path had characters outside the system's code page.
- An image whose tags another program changes between the analysis and the write is left alone ("Run again").
- An XMP date that ExifTool could not write back exactly, a `DateTimeOriginal` that is neither a date nor blank, an EXIF date outside the ExifIFD, and a BigTIFF are refused with the reason, in the dry run too.
- The dry run counts the files the run would refuse as failures (exit code 1).

---

## v1.1.0-dev3 — Audit of 2026-12-18, round 3: keywords, IPTC, UserComment

Regression tests: `tests/test_keywords_iptc.py`, new rows in `tests/shapes.py` + `tests/test_shape_matrix.py`, `tests/test_dates.py`.

### Bug B4: film names in Japanese became `?` in the IPTC keywords
**Severity:** HIGH

**What it did:** ExifTool writes `?` for characters that an IPTC block not marked as UTF-8 cannot hold. dev2 refused such files.

**Fix:** a new block is marked as UTF-8, and so is an unmarked block that holds only ASCII. A block with other text in it (or another mark) gets ASCII text only; anything else refuses the file, in the dry run too. A `film` over 64 bytes, or with a `|`, stops the folder before any image is opened.

### Bug B3 (film): a corrected film stayed next to the old one
**Severity:** MEDIUM

**Fix:** the old name is taken out of each list where the backups say that this script added it.

### Bug M12: other programs' keywords were rewritten
**Severity:** MEDIUM

**What it did:** both keyword lists were read print-converted, merged and written again: `1.50` became `1.5`, `1e5` became `100000.0`, duplicates went, and each list got the other's words.

**Fix:** only the film is added. Nothing else in a list is written. `--dedup-mode` is accepted and does nothing.

### Bug M7, M17: UserComment
**Severity:** MEDIUM

**What it did:** another program's `UserComment` was replaced without a word. `Scanner:` in the notes was taken for the scanner. A camera corrected in the metadata file could be written as the scanner.

**Fix:** another program's text is left, with a warning (`--replace-usercomment` replaces it). The fields are read in their fixed order. The scanner's `Make` and `Model` come from the backup.

### Bug M19: the IPTC digest was stale after a run
**Severity:** LOW

**Fix:** a digest that was right before the run is made right again (in a TIFF in a second pass). An absent or stale one is left.

### Bug M5 (IPTC): `IPTC:DateCreated` kept the day of the scan
**Severity:** LOW

**Fix:** it follows the date where the file has it. A real day of the scan moves to `CreateDate` if there is none.

### SilverFast TIFFs could not be written with a Canon, Nikon or Minolta camera
**Severity:** HIGH

**What it did:** ExifTool takes SilverFast's own maker note for the camera's and refuses the file ("Maker notes could not be parsed").

**Fix:** the `Make` of these files is written alone, in a step of its own with ExifTool's `-m`; the step may change nothing else, and the note must keep its bytes.

### A camera's maker notes could be broken by the new Make
**Severity:** MEDIUM (only with `--include-camera-files`)

**Fix:** they are compared before and after on the new version; if they do not read the same, the file is refused.

### Dates: the minors of the round 2 check
- A roll date that the backup does not know (written by v1.0.0, or the folder moved) went to `CreateDate` as if it were the date of the scan.
- A date corrected by hand was replaced after a restore, if another run had come in between.
- A date corrected only in the XMP, or a time zone added by hand, was set back without a word.
- A new `CreateDate` kept the fraction and the time zone of the old one.
- A real `XMP-exif:DateTimeDigitized` was overwritten when `CreateDate` was blank.
- `date=2023-03-01 14:30:00.5` was ignored whole; a blank `SubSecTimeOriginal` refused the file.

### Also changed
- Every value a run writes must read back exactly, or the new version is thrown away (before: only the IPTC keywords, and loosely).
- White space at the end of a value of the metadata file is dropped.
- Backup format 4 (`IPTC:CodedCharacterSet`, `IPTC:DateCreated`, `Photoshop:IPTCDigest`).

---

## v1.1.0-dev4 — Audit of 2026-12-18, round 4: the metadata file, the report, the menu

### Bug M11 / A8: a metadata file that is not UTF-8 stopped the whole batch
**Severity:** HIGH

**What it did:** a cp1252, Shift-JIS or UTF-16 file ended the run with a traceback; the folders after it were not processed. A file that could not be parsed was skipped with exit code 0.

**Fix:** the folder is left out, with the reason and the line; the other folders are done; the exit code is 1.

### Bug M8, M9, M10: mistakes in the metadata file were ignored
**Severity:** MEDIUM

**What it did:** an unknown key (`rol=23`), a key in capitals, a line without `=` and an impossible date or ISO were dropped, some without a word, and the rest of the file was written. Text after a closing quote was lost (`notes="Summer" trip`). `camera_make` without a model left `Canon QSS-32_33` in the file.

**Fix:** one table says what each key may hold. A mistake stops that folder and is named; letter case does not matter; quotes count only around the whole value. `camera_make` alone deletes the scanner's `Model` (it is in the `UserComment`; the restore brings it back), and `camera_model` alone is a mistake.

### The dry run said "would change" for files that `--apply` refused
**Severity:** MEDIUM

**Fix:** what ExifTool will not write and reading can tell is refused in the dry run too: a file that is not what its name says, damaged EXIF directories, IPTC records out of order, two maker notes, maker notes that ExifTool cannot read with the new `Make`. For a camera's own notes it says that only the write shows it.

### Bug M15: the dry run of a library was thousands of lines long
**Severity:** LOW

**Fix:** one line per folder and the refusals; `--details`, `--report FILE.csv`, `--log FILE`.

### Bug M13, M18
**Severity:** LOW

- `*_exiftool_tmp` files that another program's ExifTool left in a roll folder are named (and not touched).
- The menu asked for a date threshold and a keyword mode that do nothing, offered YAML first although PyYAML may be missing, and ended when the dry run refused a single image. Two workers by default.

### The minors of the round 3 check
- After the film was corrected to one the file already had, the restore left ExifTool's own IPTC record version or XMP toolkit name behind, and with a Photoshop copy of the IPTC block it failed.
- A real date 0 to 10 minutes after midnight on the roll's day was taken for the script's own even with a fraction or a time zone, which the script never writes. A fraction, a time zone or a date that a run drops for good is named now.
- On a roll of v1.0.0, a camera corrected later could end up as "Scanner:" in the `UserComment`.

### Known limits
- An XMP packet that holds nothing but its toolkit name goes away when ExifTool writes the file; `--restore` then says that it could not give it back.
- An `IPTC:DateCreated` that is only a year, or a keyword that is not valid UTF-8 in a block marked as UTF-8, refuses the file.
- Trailing spaces of `Model` (VueScan) and bytes after a NUL in a keyword do not come back with a restore: ExifTool does not read them.

---

## v1.1.0-dev5 — Audit of 2026-12-18, round 5: new fields

### New
- `roll`, `lab_no`, `headline`, `author`, `copyright` in the metadata file; `--author`, `--copyright` and `--copyright-from PHOTO` for all folders. Another program's text is never replaced; if one tag of a field has it, the whole field is left, with a warning.
- Backup format 5 (the ten tags of these fields). Records of dev1 to dev4 are continued and restored.

### Bug A5: tags that ExifTool invents were written into scans without EXIF
**Severity:** LOW

**What it did:** the first EXIF tag of a run also brought `ExifVersion 0232`, `ColorSpace Uncalibrated`, `ComponentsConfiguration Y, Cb, Cr` (false for a TIFF) and, in a JPEG, `YCbCrPositioning`.

**Fix:** they are left out where the file has no EXIF directory of its own. Files written by an earlier version keep them until a restore.

### Known limits
- A `©` cannot go into an IPTC block that is not marked as UTF-8 and holds other text: the file is refused. `(c)` can.
- A file whose IPTC block has two headlines, copyright notices or job identifiers is refused (the backup cannot put both back).
- Without the backups the script does not know its own earlier author, copyright, headline or roll: a correction is not written then, with a warning.

---

## v1.1.0-dev6 — The minors of the round 5 check

### A file with damaged maker notes could be written and never restored
**Severity:** MEDIUM (no scan that has it is known)

**What it did:** ExifTool chooses by the `Make` how to read a maker note. With `Make=Canon` it copied the damaged note of a Frontier JPEG without a look; when the restore gave the Frontier's `Make` back, it found the damage and refused the file ("Bad MakerNotes offset"). The same happened to a TIFF with a note that ExifTool cannot read with the file's old `Make` (a Frontier's or an unknown note under Canon or Nikon). With other cameras the write itself was refused, which the dry run did not say.

**Fix:** before the write ExifTool is asked whether it would write the file with its original `Make` and `Model`, and once more for the new version. If not, the file is refused, in the dry run too. On a file that an earlier version wrote, nothing more is written, and the failed restore says how to get the original values back.

### The dry run did not name read-only files
**Severity:** LOW

**What it did:** the dry run said "would change"; the apply refused the file with "another program may be holding it open".

**Fix:** the dry run, the apply and the restore say that the file is marked read-only.

### Also changed
- The message for a TIFF with an EXIF block on several pages says whether the blocks are equal, and if they are, names the ExifTool line that writes a copy with one block.
- The menu dropped a quote at the start or the end of an answer (`"Summer" trip` became `Summer" trip`). Only quotes around the whole answer are dropped now.

### Known limits
- Listed in the README under the restore: `Artist` and `Copyright` made of spaces only, an empty `dc:rights` list, the place of the IPTC digest in the Photoshop block, a failed restore that names only `XMPToolkit`.
