#!/usr/bin/env python3
"""
Film Metadata Injector
Injects analog film metadata (read from text files) into EXIF/IPTC/XMP
of scanned photos (JPEG/TIFF).

Architecture:
    - One folder = one film roll
    - film-metadata.yaml (or .ini) inside the folder defines shared metadata
    - Only JPEG and TIFF are processed; others are skipped silently
    - Each folder with metadata is treated as an independent roll
    - No inheritance between parent/child folders
"""

import argparse
import base64
import contextlib
import datetime
import hashlib
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, List, NoReturn, Optional, Tuple


def _configure_stdio_encoding() -> None:
    """
    Force UTF-8 on stdout/stderr.

    Without this, printing a filename or a metadata value containing characters
    outside the console code page (CJK on a cp1252 Windows console, or any
    redirected/piped output) raises UnicodeEncodeError from deep inside Rich and
    kills the whole run - including the remaining folders of a --recursive batch.
    Done at import time because the module-level Console() below and the logging
    handlers both bind to these streams.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, OSError, ValueError):
            pass  # Not a reconfigurable text stream; nothing we can do.


_configure_stdio_encoding()

try:
    from rich.console import Console
    from rich.table import Table
    RICH_AVAILABLE = True
except ImportError:
    RICH_AVAILABLE = False

try:
    import yaml
    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False


# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("film_metadata_injector")

if RICH_AVAILABLE:
    console = Console()
else:
    console = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
__version__ = "1.1.0-dev1"

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".tif", ".tiff"}
METADATA_FILENAMES = ["film-metadata.yaml", "film-metadata.yml", "film-metadata.ini"]
DEFAULT_SCANNER_THRESHOLD = "2015-01-01"

# Backups (format 2, since 1.1.0): one small JSON per image, holding only the
# tags this script manages, stored OUTSIDE the photo library under a single
# root that mirrors the image's path:
#   <backup root>\D\2017\170401_Film4\05000001.jpg.fmi-backup.json
BACKUP_SUFFIX = ".fmi-backup.json"
BACKUP_FORMAT = "film-metadata-injector-backup"
BACKUP_FORMAT_VERSION = 2
DEFAULT_BACKUP_ROOT = Path.home() / "film-metadata-injector-backups"

# Format 1 (v1.0.0): a full metadata dump per image inside the roll folder.
# No longer written; --restore still reads it.
BACKUP_DIR_NAME = ".film-metadata-injector-backup"

# Every tag this script is allowed to write ("managed tags"), by family-0 name
# (the key it has in `exiftool -j -G` output), with the ExifTool argument that
# deletes it. The backup and the restore work on these tags only.
MANAGED_TAGS: Dict[str, str] = {
    "EXIF:Make": "-EXIF:Make=",
    "EXIF:Model": "-EXIF:Model=",
    "EXIF:ISO": "-EXIF:ISO=",
    "EXIF:LensModel": "-EXIF:LensModel=",
    "EXIF:DateTimeOriginal": "-EXIF:DateTimeOriginal=",
    "EXIF:CreateDate": "-EXIF:CreateDate=",
    "EXIF:UserComment": "-EXIF:UserComment=",
    "IPTC:Keywords": "-IPTC:Keywords=",
    "XMP:Subject": "-XMP-dc:Subject=",
    "XMP:DateTimeDigitized": "-XMP-exif:DateTimeDigitized=",
}

# What the backup and the restore read: the managed tags in every group they
# occur in (`-a -G1`, so IFD0:Make and IFD1:Make are separate entries), plus
# the tags ExifTool changes on its own when it writes XMP or IPTC.
SNAPSHOT_READ_ARGS: List[str] = [
    "-EXIF:Make",
    "-EXIF:Model",
    "-EXIF:ISO",
    "-EXIF:LensModel",
    "-EXIF:DateTimeOriginal",
    "-EXIF:CreateDate",
    "-EXIF:UserComment",
    "-IPTC:Keywords",
    "-XMP-dc:Subject",
    "-XMP-exif:DateTimeDigitized",
    "-XMP-x:XMPToolkit",
    "-IPTC:ApplicationRecordVersion",
    "-IPTC:EnvelopeRecordVersion",
]

# The side-effect tags above (family-1 name -> the block they belong to).
# ExifTool sets them by itself when it rewrites XMP or IPTC: XMPToolkit gets
# its own name, and the IPTC record versions are added when missing. They are
# put back together with a managed tag of their block, are held at their
# current value when the restore rewrites that block, and a later change to
# them is not worth a warning.
SIDE_EFFECT_TAGS: Dict[str, str] = {
    "XMP-x:XMPToolkit": "XMP-",
    "IPTC:ApplicationRecordVersion": "IPTC:",
    "IPTC:EnvelopeRecordVersion": "IPTC:",
}

# Where the v1.0.0 injection wrote each managed tag (family-0 key in the old
# backup -> family-1 tag in the file). Used only to read old backups.
LEGACY_TO_FAMILY1: Dict[str, str] = {
    "EXIF:Make": "IFD0:Make",
    "EXIF:Model": "IFD0:Model",
    "EXIF:ISO": "ExifIFD:ISO",
    "EXIF:LensModel": "ExifIFD:LensModel",
    "EXIF:DateTimeOriginal": "ExifIFD:DateTimeOriginal",
    "EXIF:CreateDate": "ExifIFD:CreateDate",
    "EXIF:UserComment": "ExifIFD:UserComment",
    "IPTC:Keywords": "IPTC:Keywords",
    "XMP:Subject": "XMP-dc:Subject",
    "XMP:DateTimeDigitized": "XMP-exif:DateTimeDigitized",
}
LEGACY_SIDE_EFFECTS: Dict[str, str] = {
    "XMP:XMPToolkit": "XMP-x:XMPToolkit",
    "IPTC:ApplicationRecordVersion": "IPTC:ApplicationRecordVersion",
    "IPTC:EnvelopeRecordVersion": "IPTC:EnvelopeRecordVersion",
}

# Accepts YAML (YYYY-MM-DD) and EXIF formats with optional time/subsec/timezone
DATE_PATTERN = re.compile(
    r"^\d{4}[-:]\d{2}[-:]\d{2}"
    r"(?:[T\s]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:?\d{2})?)?$"
)


def parse_date(date_str: str) -> Optional[datetime.date]:
    """Validate and convert a date string (YYYY-MM-DD or EXIF variants)."""
    if not date_str or not DATE_PATTERN.match(date_str):
        return None
    # Strip optional timezone offset for strptime (Python < 3.7 doesn't support %z with colons)
    clean_str = date_str
    tz_match = re.search(r"([+-]\d{2}):?(\d{2})$", date_str)
    if tz_match:
        clean_str = date_str[:tz_match.start()]
    # Try formats from simplest to most specific
    formats = [
        "%Y-%m-%d",              # YAML: 2023-05-15
        "%Y:%m:%d",              # EXIF date only: 2023:05:15
        "%Y:%m:%d %H:%M:%S",     # EXIF with time: 2023:05:15 10:30:00
        "%Y:%m:%d %H:%M:%S.%f",  # EXIF with subseconds: 2023:05:15 10:30:00.123
        "%Y-%m-%d %H:%M:%S",     # YAML with time: 2023-05-15 10:30:00
        "%Y-%m-%dT%H:%M:%S",     # ISO with T: 2023-05-15T10:30:00
        "%Y-%m-%dT%H:%M:%S.%f",  # ISO with T and subseconds
    ]
    for fmt in formats:
        try:
            return datetime.datetime.strptime(clean_str, fmt).date()
        except ValueError:
            continue
    return None


def to_exif_datetime(date_str: str) -> str:
    """
    Convert YYYY-MM-DD to EXIF datetime format YYYY:MM:DD 00:00:00.
    Preserves time component if present in the input.
    ExifTool accepts many date formats, but DateTimeOriginal requires
    the standard EXIF format for reliable writing.
    """
    # Strip optional timezone offset. EXIF DateTimeOriginal has no timezone
    # field, so the offset cannot be carried over - say so instead of dropping
    # it silently (YAML parses `2023-05-15T10:30:00+09:00` into a tz-aware
    # datetime, so this is easy to hit by accident).
    tz_match = re.search(r"([+-]\d{2}):?(\d{2})$", date_str)
    if tz_match:
        logger.warning(
            f"Timezone offset '{date_str[tz_match.start():]}' in '{date_str}' is not "
            "written to EXIF (DateTimeOriginal has no timezone field); "
            "the local time is used as-is."
        )
        date_str = date_str[:tz_match.start()]
    # Normalize ISO T separator to a space so the branches below match
    date_str = re.sub(r"^(\d{4}[-:]\d{2}[-:]\d{2})T", r"\1 ", date_str)
    # Already in EXIF format (YYYY:MM:DD or YYYY:MM:DD HH:MM:SS or with subseconds)
    if re.match(r"^\d{4}:\d{2}:\d{2}( \d{2}:\d{2}:\d{2}(\.\d+)?)?$", date_str):
        if len(date_str) == 10:
            return date_str + " 00:00:00"
        return date_str
    # YAML date only (YYYY-MM-DD) -> convert to EXIF
    if re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
        return date_str.replace("-", ":") + " 00:00:00"
    # YAML with time (YYYY-MM-DD HH:MM:SS or with subseconds) -> convert separators only
    time_match = re.match(r"^(\d{4})-(\d{2})-(\d{2})( \d{2}:\d{2}:\d{2}(\.\d+)?)$", date_str)
    if time_match:
        return date_str.replace("-", ":", 2)
    # Fallback: try parse_date (will lose time, but at least won't crash)
    parsed = parse_date(date_str)
    if parsed is None:
        return date_str
    return parsed.strftime("%Y:%m:%d %H:%M:%S")


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------
def run_exiftool_with_args_file(args: List[str], timeout: int = 60) -> subprocess.CompletedProcess:
    """
    Run ExifTool with arguments passed via -@ file to avoid wildcard issues
    with special characters (brackets, Japanese chars, etc.) in paths.
    Based on jxl-photo bug #5 fix.

    Every argument is one plain line. ExifTool strips a line's leading white
    space and its line end, and one space after "=" in `-TAG=value` (not after
    `#^=`, which the restore uses), and keeps everything else as it is.
    `#[CSTR]` lines are not used: ExifTool 13.59 leaves a backslash before
    every $ and @ in them.
    """
    arg_file = ""
    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False, encoding="utf-8") as f:
            for arg in args:
                # Sanitize newlines to prevent breaking ExifTool arg-file parsing
                safe_arg = str(arg).replace("\n", " ").replace("\r", " ")
                f.write(safe_arg + "\n")
            arg_file = f.name
        
        result = subprocess.run(
            ["exiftool", "-@", arg_file],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=True,
        )
        return result
    finally:
        if arg_file and os.path.exists(arg_file):
            os.unlink(arg_file)


def error_exit(message: str) -> NoReturn:
    """Log a fatal error and exit."""
    logger.error(message)
    sys.exit(1)


def check_exiftool() -> None:
    """Check that ExifTool is installed and accessible."""
    try:
        result = subprocess.run(
            ["exiftool", "-ver"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=True,
        )
        logger.info(f"ExifTool found: version {result.stdout.strip()}")
    except FileNotFoundError:
        error_exit(
            "ExifTool not found. "
            "Install it from https://exiftool.org/ and make sure it is on PATH."
        )
    except subprocess.CalledProcessError as exc:
        error_exit(f"Error running ExifTool: {exc}")
    except subprocess.TimeoutExpired:
        error_exit("ExifTool did not respond in time.")


# Module-level cache for is_scanner_trash results within a single run.
# Read and written from worker threads, hence the lock.
_scanner_trash_cache: Dict[Tuple[str, str], bool] = {}
_scanner_trash_lock = threading.Lock()


def is_scanner_trash(date_str: str, threshold: datetime.date) -> bool:
    """
    Determine whether a scanner date is garbage (too old to be real).
    Returns True if the date is earlier than the threshold.
    Returns False for unparseable dates (conservative: don't touch what we don't understand).
    Results are cached per (date_str, threshold) to avoid duplicate logging.
    """
    cache_key = (date_str, threshold.isoformat())
    with _scanner_trash_lock:
        if cache_key in _scanner_trash_cache:
            return _scanner_trash_cache[cache_key]

        # Explicitly treat all-zero dates (common scanner sentinel) as garbage
        if re.match(r"^0000[-:]00[-:]00", date_str):
            logger.debug(f"All-zero date '{date_str}' treated as scanner garbage.")
            _scanner_trash_cache[cache_key] = True
            return True

        parsed = parse_date(date_str)
        if parsed is None:
            logger.warning(
                f"Unparseable date '{date_str}', treating as unknown (not garbage). "
                "If this is a scanner date that should be overwritten, check the format."
            )
            _scanner_trash_cache[cache_key] = False
            return False

        result = parsed < threshold
        _scanner_trash_cache[cache_key] = result
        return result


class MetadataParseError(Exception):
    """Raised when a metadata file cannot be parsed."""
    pass


def parse_yaml(path: Path) -> Dict[str, Any]:
    """Read a YAML file and return a dictionary."""
    if not YAML_AVAILABLE:
        raise MetadataParseError("PyYAML is not installed. Install it with: pip install pyyaml")
    try:
        # Keep scalar booleans (YES/NO/ON/OFF/TRUE/FALSE) as strings.
        class _StringBoolSafeLoader(yaml.SafeLoader):
            pass

        def _bool_as_string(loader, node):
            return node.value

        _StringBoolSafeLoader.add_constructor(
            "tag:yaml.org,2002:bool", _bool_as_string
        )

        with open(path, "r", encoding="utf-8") as f:
            data = yaml.load(f, Loader=_StringBoolSafeLoader)
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise MetadataParseError(f"Invalid YAML file (not a dict): {path}")
        return data
    except yaml.YAMLError as exc:
        raise MetadataParseError(f"Error reading YAML '{path}': {exc}")
    except OSError as exc:
        raise MetadataParseError(f"I/O error reading '{path}': {exc}")


def parse_ini(path: Path) -> Dict[str, str]:
    """
    Read a simple INI file (key=value, no sections) and return a dictionary.

    A quoted value is taken literally up to its closing quote, so a note such as
    notes="roll #3 ; half frame" keeps its semicolon. Unquoted values still get
    the classic " ;" inline-comment treatment.
    """
    data: Dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for line_no, line in enumerate(f, start=1):
                # A semicolon or hash at the very beginning is a comment line.
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or stripped.startswith(";"):
                    continue
                if "=" not in stripped:
                    logger.warning(
                        f"Line {line_no} skipped in '{path}' (no '='): {line.strip()}"
                    )
                    continue
                key, value = stripped.split("=", 1)
                key = key.strip()
                value = value.strip()

                quote = value[0] if value[:1] in ('"', "'") else ""
                closing = value.find(quote, 1) if quote else -1
                if closing > 0:
                    # Quoted: the value ends at the closing quote; anything after
                    # it (typically a comment) is discarded without touching the
                    # quoted text itself.
                    value = value[1:closing]
                else:
                    # Unquoted: remove an inline comment starting with " ;".
                    # We deliberately do NOT strip " #" because film notes commonly
                    # contain "#" (e.g., "roll #3 half-frame").
                    if " ;" in value:
                        value = value.split(" ;", 1)[0].rstrip()
                data[key] = value
        return data
    except OSError as exc:
        raise MetadataParseError(f"I/O error reading '{path}': {exc}")


def find_metadata_file(folder: Path) -> Optional[Path]:
    """Look for film-metadata.yaml or film-metadata.ini in a folder."""
    found = []
    for filename in METADATA_FILENAMES:
        candidate = folder / filename
        if candidate.exists():
            found.append(candidate)
    
    if len(found) > 1:
        logger.warning(
            f"Multiple metadata files found in {folder}: "
            f"{', '.join(f.name for f in found)}. "
            f"Using {found[0].name}."
        )
    
    return found[0] if found else None


def get_image_files(folder: Path) -> List[Path]:
    """List supported image files (JPEG/TIFF) in a folder."""
    files: set[Path] = set()
    for f in folder.iterdir():
        if f.is_file() and f.suffix.lower() in SUPPORTED_EXTENSIONS:
            files.add(f)
    return sorted(files)


def get_exif_data(image_path: Path, timeout: int = 60) -> Optional[Dict[str, str]]:
    """
    Read EXIF metadata from an image using ExifTool (JSON output).
    Returns None if reading failed (distinguishes from empty EXIF).
    Tags that can exist in both EXIF and XMP are read from EXIF explicitly
    so the decision logic is deterministic.
    """
    # Read EXIF-specific tags explicitly to avoid ambiguity between EXIF/XMP.
    # Note: ExifTool uses "CreateDate" for the EXIF DateTimeDigitized tag.
    explicit_tags = [
        "-EXIF:Make",
        "-EXIF:Model",
        "-EXIF:ISO",
        "-EXIF:LensModel",
        "-EXIF:DateTimeOriginal",
        "-EXIF:CreateDate",
        "-EXIF:UserComment",
        "-IPTC:Keywords",
        "-XMP-dc:Subject",
        "-XMP-exif:DateTimeDigitized",
    ]
    try:
        result = run_exiftool_with_args_file(
            ["-j", "-a", "-G"] + explicit_tags + [str(image_path)],
            timeout=timeout,
        )
        data = json.loads(result.stdout)
        if data and isinstance(data, list):
            exif = {}
            for k, v in data[0].items():
                if v is None:
                    exif[k] = ""
                elif isinstance(v, list):
                    # Preserve list semantics for keywords by joining only
                    # non-empty items with a separator that is unlikely in values.
                    exif[k] = "\x00".join(str(item) for item in v if str(item))
                else:
                    exif[k] = str(v)
            return exif
        return {}
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as exc:
        logger.warning(f"Could not read EXIF from '{image_path}': {exc}")
        return None


# ---------------------------------------------------------------------------
# Metadata mapping
# ---------------------------------------------------------------------------
def build_exif_commands(
    metadata: Dict[str, Any],
    current_exif: Optional[Dict[str, str]],
    threshold: datetime.date,
    dedup_mode: str = "normalize",
    cleanup_xmp_dtd: bool = False,
) -> List[Tuple[str, str, str, str]]:
    """
    Build a list of ExifTool commands from the metadata file.
    Returns list of tuples: (exif_field, current_value, new_value, description)
    
    Logic:
    - Make/Model: overwritten with camera info from YAML (searchable in Lightroom)
    - Scanner info: preserved in UserComment (extracted from existing UserComment if re-run)
    - UserComment: comprehensive single string with Film, Scanner, Dev, Notes
    """
    commands: List[Tuple[str, str, str, str]] = []

    # If EXIF read failed, skip all logic that depends on it.
    if current_exif is None:
        return commands
    
    # Capture old Make/Model before we potentially overwrite them
    old_make = current_exif.get("EXIF:Make", "")
    old_model = current_exif.get("EXIF:Model", "")
    
    # Determine if we are ACTUALLY overwriting Make/Model this run
    camera_make = metadata.get("camera_make")
    camera_model = metadata.get("camera_model")
    make_will_change = bool(camera_make and str(camera_make) != old_make)
    model_will_change = bool(camera_model and str(camera_model) != old_model)
    
    # --- scanner_info: ALWAYS extract from existing UserComment first ---
    # This preserves scanner info even when refining camera_make/model in YAML
    scanner_info = ""
    current_uc = current_exif.get("EXIF:UserComment", "")
    
    # Try to extract existing "Scanner: X" from UserComment (re-run safe)
    scanner_match = re.search(r"Scanner:\s*([^|]+)", current_uc)
    if scanner_match:
        scanner_info = scanner_match.group(1).strip()
    
    # Fallback: if no Scanner: in UserComment AND we're overwriting Make/Model,
    # capture old Make/Model as scanner info (first run only)
    if not scanner_info and (make_will_change or model_will_change):
        if old_make or old_model:
            scanner_info = f"{old_make} {old_model}".strip()
    
    # --- camera_make -> EXIF:Make ---
    if camera_make and make_will_change:
        commands.append(("-EXIF:Make", old_make, str(camera_make), "camera_make"))
    
    # --- camera_model -> EXIF:Model ---
    if camera_model and model_will_change:
        commands.append(("-EXIF:Model", old_model, str(camera_model), "camera_model"))

    # --- iso -> EXIF:ISO ---
    iso = metadata.get("iso")
    if iso is not None and str(iso).strip() != "":
        try:
            iso_val = float(str(iso))
            if iso_val <= 0:
                logger.warning(f"ISO must be positive, got '{iso}'. Ignoring.")
            elif iso_val > 65535:
                # EXIF:ISO is a 16-bit unsigned integer; larger values cannot be
                # stored and ExifTool would either error or silently mangle them.
                logger.warning(f"ISO {iso} exceeds the EXIF maximum of 65535. Ignoring.")
            else:
                iso_int = int(iso_val)
                if iso_val != iso_int:
                    logger.warning(
                        f"ISO '{iso}' is not an integer; using {iso_int} (EXIF:ISO has no decimals)."
                    )
                current_iso = current_exif.get("EXIF:ISO", "")
                if str(iso_int) != current_iso:
                    commands.append(("-EXIF:ISO", current_iso, str(iso_int), "iso"))
        except ValueError:
            logger.warning(f"Invalid ISO value '{iso}', must be numeric. Ignoring.")

    # --- lens -> EXIF:LensModel ---
    lens = metadata.get("lens")
    if lens:
        current_lens = current_exif.get("EXIF:LensModel", "")
        if not current_lens or str(lens) != current_lens:
            commands.append(("-EXIF:LensModel", current_lens, str(lens), "lens"))

    # --- date -> EXIF:DateTimeOriginal (with scanner logic) ---
    date_raw = metadata.get("date")
    date_precision = metadata.get("date_precision", "")
    has_scan_date = bool(metadata.get("scan_date"))
    
    if date_raw and str(date_precision).lower() != "unknown":
        new_date = to_exif_datetime(str(date_raw))
        current_dto = current_exif.get("EXIF:DateTimeOriginal", "")

        if current_dto == new_date:
            # Already exactly what the metadata file asks for - nothing to do.
            #
            # This check MUST come before the scanner-garbage test. Analog rolls
            # are routinely older than the threshold (a roll shot in 1998 with a
            # 2015 threshold), so on the second run the date we ourselves wrote
            # would otherwise be re-classified as garbage: the run would never
            # converge, and the real scanner date parked in CreateDate would be
            # overwritten with the exposure date.
            logger.debug("DateTimeOriginal already matches the metadata value.")
        elif current_dto and is_scanner_trash(current_dto, threshold):
            # Overwrite DateTimeOriginal
            commands.append(
                ("-EXIF:DateTimeOriginal", current_dto, new_date, "date (overwriting scanner garbage)")
            )

            # Move old date to EXIF:CreateDate / XMP:DateTimeDigitized ONLY if no scan_date in YAML
            # If scan_date exists, it takes priority (Bug #4 fix)
            if not has_scan_date:
                current_dtd = current_exif.get("EXIF:CreateDate", "")
                if not current_dtd or is_scanner_trash(current_dtd, threshold):
                    if current_dto != current_dtd and not re.match(r"^0000[-:]00[-:]00", current_dto):
                        commands.append(
                            ("-EXIF:CreateDate", current_dtd, current_dto, "scan_date (moved from old garbage)")
                        )
                        current_xmp_dtd = current_exif.get("XMP:DateTimeDigitized", "")
                        commands.append(
                            ("-XMP-exif:DateTimeDigitized", current_xmp_dtd, current_dto, "scan_date (XMP sync)")
                        )
                else:
                    logger.info(
                        f"Real DateTimeDigitized preserved ({current_dtd}); not overwriting."
                    )
        elif current_dto:
            # Scanner date looks real; keep it and warn
            logger.info(
                f"DateTimeOriginal ({current_dto}) looks real (>= threshold); keeping original. "
                f"YAML date ({new_date}) not applied."
            )
        else:
            # No existing DateTimeOriginal; write directly
            commands.append(("-EXIF:DateTimeOriginal", "", new_date, "date"))

    # --- scan_date -> EXIF:CreateDate + XMP:DateTimeDigitized ---
    scan_date = metadata.get("scan_date")
    if scan_date:
        scan_date_exif = to_exif_datetime(str(scan_date))
        current_dtd = current_exif.get("EXIF:CreateDate", "")
        current_xmp_dtd = current_exif.get("XMP:DateTimeDigitized", "")
        # Checked per tag: a mismatch in one is no reason to rewrite the other
        # with the value it already has (a no-op write that still showed up in
        # the dry-run table as "2024:03:10 -> 2024:03:10").
        if scan_date_exif != current_dtd:
            commands.append(("-EXIF:CreateDate", current_dtd, scan_date_exif, "scan_date"))
        if scan_date_exif != current_xmp_dtd:
            commands.append(("-XMP-exif:DateTimeDigitized", current_xmp_dtd, scan_date_exif, "scan_date (XMP sync)"))

    # --- Optional cleanup of legacy XMP DateTimeDigitized ---
    # NOTE: this is a destructive CLI-only flag; it is never read from the
    # metadata file, so a YAML/INI value like "cleanup_xmp_dtd: false"
    # (parsed as a truthy string) cannot trigger accidental deletion.
    if cleanup_xmp_dtd:
        # ExifTool applies arguments in order, so a deletion appended after a
        # write to the same tag wins. Emitting both would delete the value the
        # scan_date logic just set - the exact EXIF/XMP desync this script
        # exists to prevent - and the two would fight on every re-run.
        already_written = any(
            field.startswith("-XMP-exif:DateTimeDigitized") for field, _, _, _ in commands
        )
        current_xmp_dtd = current_exif.get("XMP:DateTimeDigitized", "")
        if scan_date:
            # scan_date owns this tag. Checking only `already_written` was not
            # enough: once the value matches, no write is queued, the cleanup
            # fires, and the next run puts it back - flapping forever.
            logger.debug(
                "Skipping XMP DateTimeDigitized cleanup: scan_date owns that tag."
            )
        elif already_written:
            logger.debug(
                "Skipping XMP DateTimeDigitized cleanup: this run already writes that tag."
            )
        elif current_xmp_dtd:
            commands.append(("-XMP-exif:DateTimeDigitized=", current_xmp_dtd, "", "cleanup legacy XMP DateTimeDigitized"))

    # --- Build comprehensive UserComment ---
    # NOTE: UserComment is rebuilt from scratch on every run. If you remove a
    # field (e.g., 'notes') from the YAML and re-run, it will be deleted from
    # the EXIF. The YAML is the single source of truth for UserComment.
    film = metadata.get("film")
    dev = metadata.get("dev")
    notes = metadata.get("notes")
    if notes is not None:
        notes = str(notes).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    
    # Build UserComment parts
    uc_parts: List[str] = []
    if film:
        uc_parts.append(f"Film: {film}")
    if scanner_info:
        uc_parts.append(f"Scanner: {scanner_info}")
    if dev:
        uc_parts.append(f"Dev: {dev}")
    if notes:
        uc_parts.append(f"Notes: {notes}")
    
    if uc_parts:
        new_uc = " | ".join(uc_parts)
        # Only update if the new comprehensive string is different
        if new_uc != current_uc:
            commands.append(("-EXIF:UserComment", current_uc, new_uc, "comprehensive metadata"))

    # --- film -> IPTC:Keywords + XMP-dc:Subject ---
    if film:
        film_str = str(film)
        # Read raw keyword lists from each metadata family.
        iptc_raw = [kw.strip() for kw in current_exif.get("IPTC:Keywords", "").split("\x00") if kw.strip()]
        xmp_raw = [kw.strip() for kw in current_exif.get("XMP:Subject", "").split("\x00") if kw.strip()]
        # Build unified deduplicated list preserving first-seen order.
        # Matching is case-insensitive so a roll re-tagged as "kodak portra 400"
        # does not pile up next to an existing "Kodak Portra 400"; the casing
        # already in the file wins, since that is what the user's catalog shows.
        existing_keywords: list[str] = []
        seen: set[str] = set()
        for kw in iptc_raw + xmp_raw:
            if kw.casefold() not in seen:
                existing_keywords.append(kw)
                seen.add(kw.casefold())
        film_present = film_str.casefold() in seen

        needs_rewrite = False
        if not film_present:
            needs_rewrite = True
            final_keywords = existing_keywords + [film_str]
        else:
            final_keywords = existing_keywords
            # Rewrite if either family differs from the desired final list.
            if iptc_raw != final_keywords or xmp_raw != final_keywords:
                needs_rewrite = True

        if dedup_mode == "normalize" and needs_rewrite:
            commands.append(("-IPTC:Keywords=", current_exif.get("IPTC:Keywords", ""), "", "film (clear Keywords)"))
            for kw in final_keywords:
                commands.append(("-IPTC:Keywords=", "", kw, "film (Keywords)"))
            commands.append(("-XMP-dc:Subject=", current_exif.get("XMP:Subject", ""), "", "film (clear XMP Subject)"))
            for kw in final_keywords:
                commands.append(("-XMP-dc:Subject=", "", kw, "film (XMP Subject)"))
        elif not film_present:
            # Preserve mode (or normalize with no changes needed): only append if absent.
            commands.append(("-Keywords+=", current_exif.get("IPTC:Keywords", ""), film_str, "film (Keywords)"))
            commands.append(("-XMP-dc:Subject+=", current_exif.get("XMP:Subject", ""), film_str, "film (XMP Subject)"))

    return commands


# ---------------------------------------------------------------------------
# Backup and application
# ---------------------------------------------------------------------------
def _compute_timeout(image_paths: List[Path], override: Optional[int] = None) -> int:
    """
    Compute ExifTool timeout. A user override always wins.
    Otherwise scale by the largest file: base 60s + 1s per MB.
    """
    if override is not None:
        return override
    max_bytes = 0
    for p in image_paths:
        try:
            size = p.stat().st_size
            if size > max_bytes:
                max_bytes = size
        except OSError:
            continue
    return 60 + max(0, max_bytes // (1024 * 1024))


class BackupError(Exception):
    """A backup could not be read or written; the image it belongs to must not be touched."""


class BackupBusy(Exception):
    """Another run is working on the same image right now."""


class SnapshotError(Exception):
    """The managed tags of a file cannot be read in a form that can be put back exactly."""


# Key under which read_tag_snapshot(with_hash=True) returns ExifTool's
# ImageDataHash (a hash of the image data only, which no metadata write changes).
IMAGE_HASH_KEY = "@ImageDataHash"

# Managed tags whose original value may be binary (bytes that are not valid
# UTF-8, e.g. Latin-1 from an old scanner program) and still be written back
# byte for byte (`-TAG#<=file`). Any other managed tag holding such a value is
# not changed at all: ExifTool cannot write it back as it was (a UserComment in
# Shift-JIS with an undefined character code, for one).
BINARY_RESTORABLE = {
    "IFD0:Make", "IFD0:Model", "ExifIFD:LensModel",
    "ExifIFD:DateTimeOriginal", "ExifIFD:CreateDate",
}

# The longest IPTC keyword ExifTool writes without -m.
IPTC_KEYWORD_LIMIT = 64


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def backup_path_for(image_path: Path, backup_root: Path) -> Path:
    """
    Where the backup of one image lives: the image's absolute path mirrored
    under the backup root. The drive letter becomes a folder (D:\\2017\\a.jpg ->
    <root>\\D\\2017\\a.jpg.fmi-backup.json); a UNC path goes under UNC\\server\\share.
    """
    absolute = _strip_long_prefix(os.path.abspath(str(image_path)))
    drive, rest = os.path.splitdrive(absolute)
    head: List[str] = []
    if drive.startswith(("\\\\", "//")):
        head = ["UNC"] + [p for p in re.split(r"[\\/]+", drive) if p]
    elif drive:
        head = [drive.rstrip(":").upper()]
    parts = [p for p in Path(rest).parts if p not in ("\\", "/")]
    if not parts:
        raise BackupError(f"Not a file path: {image_path}")
    return backup_root.joinpath(*head, *parts[:-1], parts[-1] + BACKUP_SUFFIX)


def _strip_long_prefix(path: str) -> str:
    """D:\\x for \\\\?\\D:\\x, \\\\server\\share for \\\\?\\UNC\\server\\share."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def _real(path: Path) -> str:
    """The real location of a path (junctions and links followed), for comparing."""
    text = _strip_long_prefix(str(path))
    try:
        text = os.path.realpath(text)
    except (OSError, ValueError):
        text = os.path.abspath(text)
    return os.path.normcase(_strip_long_prefix(text))


def is_within(child: Path, parent: Path) -> bool:
    """
    True if child is parent or lies inside it. Compares real locations, so a
    \\\\?\\ prefix, a junction or a symbolic link does not hide it (and it is
    case-insensitive on Windows).
    """
    c, p = _real(child), _real(parent)
    try:
        return os.path.commonpath([c, p]) == p
    except ValueError:  # different drives
        return False


def _pairs_no_duplicates(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise SnapshotError(f"{key} occurs more than once in the file")
        out[key] = value
    return out


def _binary_flags(image_path: Path, tags: List[str], timeout: int) -> Dict[str, List[bool]]:
    """
    For each tag, which of its values ExifTool reads as binary. ExifTool's JSON
    writes binary values as "base64:..." but also writes a text value that
    happens to start with "base64:" that way; its RDF/XML output (-X) marks
    the binary ones with a datatype, so it tells them apart.
    """
    import xml.etree.ElementTree as ET

    result = run_exiftool_with_args_file(
        ["-X", "-a", "-G1", "-n", "-b", *[f"-{t}" for t in tags], str(image_path)],
        timeout=timeout,
    )
    prefixes = {uri: prefix for prefix, uri in re.findall(r"xmlns:([^=\s]+)='([^']+)'", result.stdout)}
    rdf = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
    root = ET.fromstring(result.stdout)
    flags: Dict[str, List[bool]] = {}
    for description in root:
        for element in description:
            uri, _, name = element.tag[1:].partition("}")
            key = f"{prefixes.get(uri, '?')}:{name}"
            containers = [c for c in element if c.tag in (rdf + "Bag", rdf + "Seq", rdf + "Alt")]
            items = list(containers[0]) if containers else [element]
            flags[key] = [
                (item.get(rdf + "datatype") or "").endswith("base64Binary") for item in items
            ]
    return flags


def _check_value(key: str, value: Any) -> Any:
    """A tag value must be text, or a list of texts (ExifTool's JSON with JSONQ)."""
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
        return value
    raise SnapshotError(f"{key} has a value that is not plain text ({type(value).__name__})")


def tiff_exif_block_count(path: Path) -> int:
    """
    How many IFDs of a TIFF's main chain point to an EXIF block (tag 34665).
    Read from the file's own structure: ExifTool's JSON shows only one value
    per tag and group, so it cannot tell. 0 for anything that is not a TIFF.
    """
    with open(path, "rb") as f:
        head = f.read(16)
        if head[:2] not in (b"II", b"MM"):
            return 0
        e = "<" if head[:2] == b"II" else ">"
        magic = struct.unpack(e + "H", head[2:4])[0]
        if magic == 42:
            offset = struct.unpack(e + "I", head[4:8])[0]
            count_fmt, entry_size, next_fmt, value_fmt = "H", 12, "I", "I"
        elif magic == 43:  # BigTIFF
            offset = struct.unpack(e + "Q", head[8:16])[0]
            count_fmt, entry_size, next_fmt, value_fmt = "Q", 20, "Q", "Q"
        else:
            return 0
        count_size = struct.calcsize(count_fmt)
        seen, blocks = set(), 0
        while offset and offset not in seen and len(seen) < 10000:
            seen.add(offset)
            f.seek(offset)
            raw = f.read(count_size)
            if len(raw) < count_size:
                break
            n = struct.unpack(e + count_fmt, raw)[0]
            table = f.read(n * entry_size)
            for i in range(min(n, len(table) // entry_size)):
                tag = struct.unpack(e + "H", table[i * entry_size:i * entry_size + 2])[0]
                if tag == 34665:
                    blocks += 1
                    break
            raw = f.read(struct.calcsize(next_fmt))
            if len(raw) < struct.calcsize(next_fmt):
                break
            offset = struct.unpack(e + next_fmt, raw)[0]
        return blocks


_pixel_hash_warned = False


def tiff_pixel_hash(path: Path) -> str:
    """
    A hash of the decoded pixels of a TIFF's first page (with its shape and
    sample type, little-endian), or "" if it cannot be computed. Unlike
    ExifTool's ImageDataHash it survives a lossless recompression (e.g.
    tiff-workflow compress: uncompressed/LZW -> Deflate), and it still tells
    one photo from another. Needs tifffile and imagecodecs.
    """
    global _pixel_hash_warned
    try:
        import numpy
        import tifffile
    except ImportError:
        if not _pixel_hash_warned:
            logger.warning(
                "tifffile/imagecodecs are not installed: a TIFF is recognised by ExifTool's "
                "ImageDataHash only, so a TIFF recompressed after a run cannot be restored "
                "(pip install tifffile imagecodecs)."
            )
            _pixel_hash_warned = True
        return ""
    try:
        with tifffile.TiffFile(str(path)) as tif:
            pixels = tif.pages[0].asarray()
        pixels = numpy.ascontiguousarray(pixels.astype(pixels.dtype.newbyteorder("<"), copy=False))
        digest = hashlib.sha256(f"{pixels.dtype.str}|{pixels.shape}|".encode("ascii"))
        digest.update(memoryview(pixels).cast("B"))
        return digest.hexdigest()
    except Exception as exc:  # any decoder problem: no pixel identity for this file
        logger.debug(f"No pixel hash for '{path}': {exc}")
        return ""


def read_tag_snapshot(
    image_path: Path, timeout: int = 60, with_hash: bool = False
) -> Optional[Dict[str, Any]]:
    """
    The managed tags (and their side-effect tags) of one image, keyed by
    family-1 group (IFD0:Make, ExifIFD:ISO, XMP-dc:Subject...), exactly as
    they are in the file: raw values (-n), every value quoted as text
    (`-api StructFormat=JSONQ`, so `TRUE` stays `TRUE` and `1.50` stays
    `1.50`), and a value that is not valid UTF-8 as {"base64": <its bytes>}.
    A list tag with one item comes as that item. With with_hash=True the
    image-data hash is added under IMAGE_HASH_KEY.

    Returns None (and says why) if the file could not be read, or if a value
    cannot be represented exactly: the same tag twice in one group (ExifTool's
    JSON would keep only one of them, so it is read with family-4 copy
    numbers to see it), a TIFF with an EXIF block on more than one page (the
    injection would write into every one of them), a structure. Such a file
    must not be written.
    """
    if Path(image_path).suffix.lower() in (".tif", ".tiff"):
        try:
            blocks = tiff_exif_block_count(Path(image_path))
        except OSError as exc:
            logger.error(f"Could not read '{image_path}': {exc}")
            return None
        if blocks > 1:
            logger.error(
                f"'{image_path}': it has an EXIF block on {blocks} pages; its tags cannot be "
                "backed up and put back page by page, so it is not changed."
            )
            return None
    args = ["-j", "-a", "-G1:4", "-n", "-b", "-api", "StructFormat=JSONQ"]
    if with_hash:
        args += ["-api", "RequestTags=ImageDataHash", "-ImageDataHash"]
    try:
        result = run_exiftool_with_args_file(
            [*args, *SNAPSHOT_READ_ARGS, str(image_path)], timeout=timeout
        )
        data = json.loads(result.stdout, object_pairs_hook=_pairs_no_duplicates)
        if not data or not isinstance(data, list) or not isinstance(data[0], dict):
            return {}
        entry = dict(data[0])
        entry.pop("SourceFile", None)
        image_hash = ""
        for key in [k for k in entry if k.endswith(":ImageDataHash")]:
            image_hash = str(entry.pop(key))
        # Family 4 numbers every further copy of a tag name ("Copy1"...), across
        # groups: IPTC:X and IPTC2:Copy1:X are two blocks, ExifIFD:X and
        # ExifIFD:Copy1:X are the same tag twice in one group.
        plain: Dict[str, Any] = {}
        for key, value in entry.items():
            short = re.sub(r"^([^:]+):Copy\d+:", r"\1:", key)
            if short in plain:
                raise SnapshotError(f"{short} occurs more than once in the file (on more than one page?)")
            plain[short] = value
        snapshot = {k: _check_value(k, v) for k, v in plain.items() if v is not None}

        ambiguous = [
            k for k, v in snapshot.items()
            if any(item.startswith("base64:") for item in (v if isinstance(v, list) else [v]))
        ]
        if ambiguous:
            flags = _binary_flags(image_path, ambiguous, timeout)
            for key in ambiguous:
                value = snapshot[key]
                items = value if isinstance(value, list) else [value]
                item_flags = flags.get(key, [])
                if len(item_flags) != len(items):
                    raise SnapshotError(f"{key}: cannot tell binary from text values")
                converted = [
                    {"base64": item[len("base64:"):]} if is_binary else item
                    for item, is_binary in zip(items, item_flags)
                ]
                snapshot[key] = converted if isinstance(value, list) else converted[0]
        if with_hash:
            snapshot[IMAGE_HASH_KEY] = image_hash
        return snapshot
    except SnapshotError as exc:
        logger.error(f"'{image_path}': {exc}; its tags cannot be backed up and put back exactly.")
        return None
    except subprocess.CalledProcessError as exc:
        logger.error(f"Could not read tags of '{image_path}': {(exc.stderr or '').strip() or exc}")
        return None
    except (subprocess.TimeoutExpired, ValueError, OSError) as exc:
        logger.error(f"Could not read tags of '{image_path}': {exc}")
        return None


def _items(value: Any) -> List[Any]:
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def _single(items: List[Any]) -> Any:
    """ExifTool's shape: no value -> None, one value -> that value, more -> a list."""
    if not items:
        return None
    return items[0] if len(items) == 1 else list(items)


def _is_binary(value: Any) -> bool:
    return any(isinstance(item, dict) for item in _items(value))


def _valid_value(value: Any) -> bool:
    def item_ok(item: Any) -> bool:
        return isinstance(item, str) or (
            isinstance(item, dict) and set(item) == {"base64"} and isinstance(item["base64"], str)
        )
    if isinstance(value, list):
        return bool(value) and all(item_ok(v) for v in value)
    return item_ok(value)


def _valid_tags(tags: Any) -> bool:
    return isinstance(tags, dict) and all(
        isinstance(k, str) and (v is None or _valid_value(v)) for k, v in tags.items()
    )


def _load_backup(path: Path) -> Optional[Dict[str, Any]]:
    """Read a format-2 backup. None if there is none; BackupError if it is unusable."""
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BackupError(f"Cannot read backup '{path}': {exc}")
    damaged = BackupError(f"Damaged or unknown backup file: '{path}'")
    if not isinstance(data, dict) or data.get("format") != BACKUP_FORMAT:
        raise damaged
    version = data.get("format_version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 2:
        raise damaged
    if version > BACKUP_FORMAT_VERSION:
        raise BackupError(f"Backup '{path}' was written by a newer version of this tool")
    entries = data.get("entries")
    if not isinstance(entries, list) or not isinstance(data.get("original_file", {}), dict):
        raise damaged
    for entry in entries:
        if not isinstance(entry, dict):
            raise damaged
        action = entry.get("action")
        if action == "inject":
            if entry.get("status") not in ("pending", "done") or not _valid_tags(entry.get("before")):
                raise damaged
            if entry["status"] == "done" and not _valid_tags(entry.get("after")):
                raise damaged
            if "intended" in entry and not _valid_tags(entry["intended"]):
                raise damaged
            if not isinstance(entry.get("image_hash", ""), str) or not isinstance(entry.get("pixel_hash", ""), str):
                raise damaged
            unsure = entry.get("unsure", [])
            if not isinstance(unsure, list) or not all(isinstance(t, str) for t in unsure):
                raise damaged
        elif action == "restore":
            if not isinstance(entry.get("left", []), list):
                raise damaged
        else:
            raise damaged
    return data


def _save_backup(path: Path, data: Dict[str, Any]) -> None:
    """
    Write a backup atomically: a temp file, flushed to disk, then renamed over
    the old one. A crash never leaves half a file, and a failed write leaves
    no temp file behind.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


@contextlib.contextmanager
def _image_lock(backup_file: Path):
    """
    Hold the lock of one image (a lock file next to its backup) while it is
    backed up, written and recorded, or restored. A second run - another
    process, or another thread - that reaches the same image while it is
    held gets BackupBusy and leaves the image alone. The operating system
    drops the lock if the run dies, so a crash never leaves it stuck.
    """
    lock_path = backup_file.with_name(backup_file.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o666)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise BackupBusy(
                f"another run is working on this image right now (lock file '{lock_path}')"
            )
        try:
            # The previous holder deletes the lock file when it is done; make
            # sure ours is still the one at that path.
            if os.path.samestat(os.fstat(fd), os.stat(str(lock_path))):
                break
        except OSError:
            pass
        os.close(fd)
    try:
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, 0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)
        try:
            os.unlink(str(lock_path))
        except OSError:
            pass  # another run already holds it again


# Where each injection command lands (family-1), to predict what a run writes.
_COMMAND_TARGETS: Dict[str, str] = {
    "-EXIF:Make": "IFD0:Make",
    "-EXIF:Model": "IFD0:Model",
    "-EXIF:ISO": "ExifIFD:ISO",
    "-EXIF:LensModel": "ExifIFD:LensModel",
    "-EXIF:DateTimeOriginal": "ExifIFD:DateTimeOriginal",
    "-EXIF:CreateDate": "ExifIFD:CreateDate",
    "-EXIF:UserComment": "ExifIFD:UserComment",
    "-XMP-exif:DateTimeDigitized": "XMP-exif:DateTimeDigitized",
    "-XMP-exif:DateTimeDigitized=": "XMP-exif:DateTimeDigitized",
    "-IPTC:Keywords=": "IPTC:Keywords",
    "-XMP-dc:Subject=": "XMP-dc:Subject",
    "-Keywords+=": "IPTC:Keywords",
    "-XMP-dc:Subject+=": "XMP-dc:Subject",
}


def intended_values(
    before: Dict[str, Any], commands: List[Tuple[str, str, str, str]]
) -> Dict[str, Any]:
    """
    What a run means to leave in each tag it writes (None = deleted),
    worked out from the commands the way ExifTool applies them: in a list
    tag the first assignment replaces the list and the next ones add to it.
    """
    state: Dict[str, List[Any]] = {}
    replaced: set = set()
    for field, _, new_val, _ in commands:
        tag = _COMMAND_TARGETS.get(field)
        if tag is None:
            continue
        current = state.get(tag, _items(before.get(tag)))
        if field.endswith("+="):
            state[tag] = current + [new_val]
        elif tag in ("IPTC:Keywords", "XMP-dc:Subject"):
            if tag not in replaced:
                current = []
                replaced.add(tag)
            state[tag] = current + ([new_val] if new_val else [])
        else:
            state[tag] = [new_val] if new_val else []
    return {tag: _single(items) for tag, items in state.items()}


def _block(tag: str) -> str:
    return "XMP-" if tag.startswith("XMP-") else ("IPTC:" if tag.startswith("IPTC:") else "EXIF")


def _settle_pending(
    entry: Dict[str, Any], current: Dict[str, Any]
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """
    What an interrupted run (an entry still "pending") actually wrote, judged
    from the file now: a tag is the run's only if it holds the value the run
    meant to write. Returns (after, unsure): that run's "after" (None if
    nothing of the run shows), and the tags that hold neither their value
    before the run nor the one it meant to write - ExifTool may have cut or
    trimmed the run's value (an IPTC keyword over 64 bytes, trailing
    spaces), or another program may have changed it. Those are never taken
    for the run's, and the restore names them.
    """
    before = entry["before"]
    intended = entry.get("intended")
    if not isinstance(intended, dict):  # entries of the first 1.1.0-dev1 build
        return (None if current == before else dict(current)), []
    after = dict(before)
    landed_blocks = set()
    unsure: List[str] = []
    for tag, value in intended.items():
        if before.get(tag) == value:
            continue
        if current.get(tag) == value:
            if value is None:
                after.pop(tag, None)
            else:
                after[tag] = value
            landed_blocks.add(_block(tag))
        elif current.get(tag) != before.get(tag):
            unsure.append(tag)
    if not landed_blocks:
        return (dict(before) if unsure else None), unsure
    for side_tag, prefix in SIDE_EFFECT_TAGS.items():
        if prefix in landed_blocks:
            if current.get(side_tag) is None:
                after.pop(side_tag, None)
            else:
                after[side_tag] = current[side_tag]
    return after, unsure


def _warn_unsure(img_name: str, tags: List[str]) -> None:
    for tag in tags:
        logger.warning(
            f"{img_name}: after an interrupted run, {tag} holds neither its value from before "
            "that run nor the one the run meant to write (ExifTool may have cut or trimmed it, "
            "or another program changed it); left as it is."
        )


def _resolve_pending(record: Dict[str, Any], current: Dict[str, Any], img_name: str = "") -> None:
    """
    A run that was killed between writing its backup entry and recording its
    result leaves the entry "pending". ExifTool replaces a file in one step,
    so the file has either all of the run's values or none; see _settle_pending.
    """
    entries = record["entries"]
    if entries and entries[-1].get("action") == "inject" and entries[-1].get("status") == "pending":
        entry = entries[-1]
        after, unsure = _settle_pending(entry, current)
        if after is None:
            entries.pop()
        else:
            entry["after"] = after
            entry["status"] = "done"
            entry["note"] = "result recorded later: the run was interrupted before recording it"
            if unsure:
                entry["unsure"] = unsure
                _warn_unsure(img_name, unsure)


def check_backup_root(backup_root: Path, target: Path) -> Optional[str]:
    """Why this backup root cannot be used for this target (None if it can)."""
    if is_within(backup_root, target):
        return (
            f"The backup folder '{backup_root}' is inside the folder being processed "
            f"('{target}'). Backups must live outside the photo library: pick another "
            "--backup-root (best on another drive)."
        )
    try:
        backup_root.mkdir(parents=True, exist_ok=True)
        probe = backup_root / f".write-test-{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return f"Cannot write to the backup folder '{backup_root}': {exc}"
    return None


def backup_and_apply(
    img_path: Path,
    commands: List[Tuple[str, str, str, str]],
    backup_root: Path,
    timeout: int = 60,
) -> bool:
    """
    Back up the managed tags of one image, write the new values, and record
    what was written. Returns True on success.

    The backup is one small JSON per image outside the photo library. It is
    never overwritten: each run appends an entry with the managed tags as they
    were before ("before"), what it means to write ("intended") and how it
    left them ("after"), plus the image-data hash that identifies the image.
    The first entry always holds the true original. A run that did not change
    the file leaves no entry, so --restore never touches a file this tool did
    not change. The whole step holds the image's lock (see _image_lock).
    """
    bpath = backup_path_for(img_path, backup_root)
    try:
        with _image_lock(bpath):
            return _backup_and_apply_locked(img_path, commands, bpath, timeout)
    except BackupBusy as exc:
        logger.error(f"'{img_path.name}' was not changed: {exc}.")
        return False
    except OSError as exc:
        logger.error(f"'{img_path.name}' was not changed: cannot lock its backup: {exc}")
        return False


def _backup_and_apply_locked(
    img_path: Path,
    commands: List[Tuple[str, str, str, str]],
    bpath: Path,
    timeout: int,
) -> bool:
    try:
        record = _load_backup(bpath)
    except BackupError as exc:
        logger.error(f"{exc}. '{img_path.name}' was not changed; fix or move that file first.")
        return False

    before = read_tag_snapshot(img_path, timeout, with_hash=True)
    if before is None:
        logger.error(f"'{img_path.name}' was not changed: its tags could not be read for the backup.")
        return False
    image_hash = before.pop(IMAGE_HASH_KEY, "")

    intended = intended_values(before, commands)
    blocked = [
        tag for tag, value in intended.items()
        if value != before.get(tag) and _is_binary(before.get(tag)) and tag not in BINARY_RESTORABLE
    ]
    # A side-effect tag of a block the run rewrites changes with it, and must
    # come back exactly too (e.g. an XMPToolkit that is not UTF-8 cannot).
    changed_blocks = {_block(t) for t, v in intended.items() if v != before.get(t)}
    blocked += [
        side_tag for side_tag, prefix in SIDE_EFFECT_TAGS.items()
        if prefix in changed_blocks and _is_binary(before.get(side_tag))
    ]
    if blocked:
        logger.error(
            f"'{img_path.name}' was not changed: the original value of {', '.join(blocked)} is not "
            "text (bytes that are not UTF-8), and ExifTool could not write it back exactly."
        )
        return False

    if record is None:
        try:
            st = img_path.stat()
        except OSError as exc:
            logger.error(f"Cannot stat '{img_path}': {exc}")
            return False
        record = {
            "format": BACKUP_FORMAT,
            "format_version": BACKUP_FORMAT_VERSION,
            "image": os.path.abspath(str(img_path)),
            "created": _now(),
            "original_file": {
                "modified": datetime.datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(),
                "mtime_ns": st.st_mtime_ns,
                "size": st.st_size,
            },
            "entries": [],
        }
    else:
        _resolve_pending(record, before, img_path.name)

    entry: Dict[str, Any] = {
        "action": "inject",
        "status": "pending",
        "run_id": uuid.uuid4().hex,
        "time": _now(),
        "tool_version": __version__,
        "image_hash": image_hash,
        "pixel_hash": tiff_pixel_hash(img_path) if img_path.suffix.lower() in (".tif", ".tiff") else "",
        "before": before,
        "intended": intended,
    }
    record["entries"].append(entry)
    try:
        _save_backup(bpath, record)
    except OSError as exc:
        logger.error(f"Could not write backup '{bpath}': {exc}. '{img_path.name}' was not changed.")
        return False

    ok = apply_exif_commands(img_path, commands, timeout)

    after = read_tag_snapshot(img_path, timeout)
    if after is None:
        logger.warning(
            f"Could not read back '{img_path.name}' after writing; its backup keeps this run "
            "as pending and the next run or --restore settles it."
        )
        return ok

    try:
        if after == before:
            # The file was not changed (the write failed, or wrote what was
            # already there): drop this run's own entry - and only that one.
            record["entries"] = [e for e in record["entries"] if e.get("run_id") != entry["run_id"]]
            if not record["entries"]:
                bpath.unlink()  # holds nothing (any more): no change of this image is recorded
            else:
                _save_backup(bpath, record)
            return ok
        entry["after"] = after
        entry["status"] = "done"
        if not ok:
            entry["note"] = "ExifTool reported an error, but the file changed"
        _save_backup(bpath, record)
    except OSError as exc:
        logger.error(
            f"Could not update backup '{bpath}': {exc}. It keeps this run as pending; "
            "the next run or --restore settles it."
        )
    return ok


_MISSING = object()


def _plan_backup_restore(
    record: Dict[str, Any],
    current: Dict[str, Any],
    same_image: Callable[[Dict[str, Any]], Optional[bool]],
) -> Tuple[Dict[str, Any], List[str], List[str], List[str], Optional[str]]:
    """
    What to write to undo the runs recorded in a format-2 backup.

    Returns (targets, left, undone, unsure, refusal): targets maps a family-1
    tag to the value it must get back (None = delete it); left lists the tags
    left in place - another program changed them after this tool wrote them,
    or an interrupted run left them uncertain (those are also in unsure);
    undone lists the run ids being undone; refusal says why the file must not
    be touched at all (None if it may be).

    For each tag the runs are walked from the newest back: as long as the tag
    holds what a run wrote, it goes back to what that run found. A tag that no
    longer holds what the last run wrote was changed by someone else and
    stays. A tag a previous restore left in place is still handled.

    Every run to undo must have been made on this image (same_image: its
    image-data hash, or for a TIFF the hash of page 1's pixels, which a
    lossless recompression keeps). If any of them was not, nothing is undone
    at all: the file is refused, so the way back to the original stays open.
    """
    entries = record["entries"]
    injects = [(i, e) for i, e in enumerate(entries) if e.get("action") == "inject"]
    restores = [(i, e) for i, e in enumerate(entries) if e.get("action") == "restore"]
    if not injects:
        return {}, [], [], [], None

    settled: List[Tuple[int, Dict[str, Any]]] = []
    unsure_by_run: Dict[int, List[str]] = {}
    for i, e in injects:
        if e.get("status") == "pending" or not isinstance(e.get("after"), dict):
            after, unsure = _settle_pending(e, current)
            if after is None:
                continue  # nothing of that interrupted run shows
            e = dict(e, after=after, unsure=unsure)
        settled.append((i, e))
        if e.get("unsure"):
            unsure_by_run[i] = list(e["unsure"])

    tags = set()
    for i, e in settled:
        tags |= {t for t in set(e["before"]) | set(e["after"]) if e["before"].get(t) != e["after"].get(t)}
        tags |= set(unsure_by_run.get(i, []))

    def start_of(tag: str) -> int:
        start = 0
        for i, e in restores:
            if tag not in (e.get("left") or []):
                start = i + 1
        return start

    starts = {tag: start_of(tag) for tag in tags}
    needed = [(i, e) for i, e in settled if any(
        i >= starts[t] and (e["before"].get(t) != e["after"].get(t) or t in unsure_by_run.get(i, []))
        for t in tags)]
    if not needed:
        return {}, [], [], [], None

    others = [e for _, e in needed if same_image(e) is False]
    if others:
        when = ", ".join(e.get("time", "?") for e in others)
        return {}, [], [], [], (
            f"{len(others)} of the {len(needed)} run(s) to undo ({when}) were made on other "
            "image data (files renamed onto each other's names, or a file replaced?)"
        )

    targets: Dict[str, Any] = {}
    left: List[str] = []
    unsure_left: List[str] = []
    undone: List[str] = []
    for tag in sorted(tags):
        runs = [(i, e) for i, e in settled if i >= starts[tag]]
        uncertain = any(tag in unsure_by_run.get(i, []) for i, _ in runs)
        if not uncertain and not any(e["before"].get(tag) != e["after"].get(tag) for _, e in runs):
            continue
        value = current.get(tag)
        target: Any = _MISSING
        hit_unsure = False
        for i, e in reversed(runs):
            if tag in unsure_by_run.get(i, []):
                # An interrupted run left this tag uncertain: the way back
                # stops here (later runs are still undone).
                hit_unsure = True
                break
            if e["after"].get(tag) != value:
                break
            value = e["before"].get(tag)
            target = value
            undone.append(e.get("run_id") or e.get("time", ""))
        if hit_unsure:
            unsure_left.append(tag)
        if target is _MISSING:
            left.append(tag)
        elif target != current.get(tag):
            targets[tag] = target
    return targets, left, sorted(set(undone)), unsure_left, None


def _plan_legacy_restore(
    legacy: Dict[str, Any], state: Dict[str, Any], skip: set
) -> Dict[str, Any]:
    """
    What to write to put back the managed tags from a v1.0.0 backup (a full
    `exiftool -j -G -b` dump). Only the managed tags, in the group the old
    injection wrote them to; a managed tag absent from the dump did not exist
    before that run, so it is deleted. Every other tag in the dump is ignored.
    Binary values ("base64:...") are written back as bytes.
    """
    def convert(value: Any) -> Any:
        if any(isinstance(item, bool) for item in _items(value)):
            # The old dump printed TRUE/true/False as a JSON boolean: the
            # original letters are gone, so it cannot be put back exactly.
            raise BackupError(f"the old backup holds a value it stored as a boolean ({value!r})")
        items = [
            {"base64": item[len("base64:"):]} if isinstance(item, str) and item.startswith("base64:")
            else (item if isinstance(item, str) else str(item))
            for item in _items(value)
        ]
        return _single(items)

    def differs(want: Any, have: Any) -> bool:
        return want != have

    targets: Dict[str, Any] = {}
    for key0, tag1 in LEGACY_TO_FAMILY1.items():
        if tag1 in skip:
            continue
        want = convert(legacy.get(key0)) if legacy.get(key0) is not None else None
        if differs(want, state.get(tag1)):
            targets[tag1] = want
    if targets:
        for key0, tag1 in LEGACY_SIDE_EFFECTS.items():
            want = convert(legacy.get(key0)) if legacy.get(key0) is not None else None
            if differs(want, state.get(tag1)):
                targets[tag1] = want
    return targets


def _needs_value_file(text: str) -> bool:
    """A text that a plain argument-file line cannot carry (ExifTool strips line ends)."""
    return any(ch in text for ch in "\r\n\x00")


def _restore_args(
    img_path: Path,
    targets: Dict[str, Tuple[Any, bool]],
    current: Dict[str, Any],
    value_file: Callable[[bytes], Path],
) -> List[str]:
    """
    ExifTool arguments for a restore: only the target tags, in their own
    groups, -P. Every line is a plain argument-file line: with `#^=` ExifTool
    keeps the value as it is ($, @, %, #, quotes, backslashes, leading and
    trailing spaces). A `#[CSTR]` line is never used: ExifTool 13.59 leaves a
    backslash before every $ and @ there. A value with a line break or a NUL,
    and a binary value, go through a value file (`-TAG#<=file`, its bytes).
    """
    args = ["-P", "-overwrite_original"]

    def add(tag: str, item: Any, raw: bool) -> None:
        if isinstance(item, dict):
            args.append(f"-{tag}#<={value_file(base64.b64decode(item['base64']))}")
        elif _needs_value_file(item):
            args.append(f"-{tag}{'#' if raw else ''}<={value_file(item.encode('utf-8'))}")
        else:
            # "^=" writes an empty string instead of deleting; "#" skips print
            # conversion for values that were read raw (-n).
            args.append(f"-{tag}{'#^=' if raw else '^='}{item}")

    long_keyword = False
    for tag, (value, raw) in sorted(targets.items()):
        if value is None:
            args.append(f"-{tag}=")
            continue
        for item in _items(value):
            add(tag, item, raw)
            if tag == "IPTC:Keywords" and isinstance(item, str) and len(item.encode("utf-8")) > IPTC_KEYWORD_LIMIT:
                long_keyword = True
    # ExifTool changes the side-effect tags by itself whenever it rewrites
    # their block. Hold each one at its current value, so a restore does not
    # change a tag it is not restoring.
    for side_tag in _held_side_tags(targets):
        value = current.get(side_tag)
        if value is None:
            args.append(f"-{side_tag}=")
        else:
            for item in _items(value):
                add(side_tag, item, True)
    if long_keyword:
        # An IPTC keyword over 64 bytes (written by another program) is cut
        # without -m; with it, it goes back whole.
        args.insert(0, "-m")
    # A plain line keeps the path exactly; absolute, so a name starting with
    # "-" is not taken for an option.
    args.append(os.path.abspath(str(img_path)))
    return args


def _held_side_tags(targets: Dict[str, Any]) -> List[str]:
    """Side-effect tags of a block the restore rewrites, that it does not restore itself."""
    return [
        side_tag for side_tag, prefix in SIDE_EFFECT_TAGS.items()
        if side_tag not in targets and any(t.startswith(prefix) for t in targets)
    ]


def restore_image(
    img_path: Path,
    backup_file: Optional[Path],
    legacy_file: Optional[Path],
    timeout: int = 60,
) -> str:
    """
    Put back the managed tags of one image. Returns "restored", "unchanged"
    (nothing to undo) or "failed". Holds the image's lock.
    """
    lock_file = backup_file or backup_path_for(img_path, Path(tempfile.gettempdir()) / "fmi-locks")
    try:
        with _image_lock(lock_file):
            return _restore_image_locked(img_path, backup_file, legacy_file, timeout)
    except BackupBusy as exc:
        logger.error(f"'{img_path.name}' was not restored: {exc}.")
        return "failed"
    except OSError as exc:
        logger.error(f"'{img_path.name}' was not restored: cannot lock its backup: {exc}")
        return "failed"


def _restore_image_locked(
    img_path: Path,
    backup_file: Optional[Path],
    legacy_file: Optional[Path],
    timeout: int,
) -> str:
    record: Optional[Dict[str, Any]] = None
    if backup_file is not None:
        try:
            record = _load_backup(backup_file)
        except BackupError as exc:
            logger.error(f"{exc}. '{img_path.name}' was not restored.")
            return "failed"

    legacy: Optional[Dict[str, Any]] = None
    if legacy_file is not None:
        try:
            data = json.loads(legacy_file.read_text(encoding="utf-8"), parse_float=str, parse_int=str)
            if not isinstance(data, list) or not data or not isinstance(data[0], dict):
                raise ValueError("not an ExifTool JSON list")
            legacy = data[0]
        except (OSError, ValueError) as exc:
            logger.error(f"Cannot read old backup '{legacy_file}': {exc}. '{img_path.name}' was not restored.")
            return "failed"

    current = read_tag_snapshot(img_path, timeout, with_hash=record is not None)
    if current is None:
        return "failed"
    current_hash = current.pop(IMAGE_HASH_KEY, "")
    is_tiff = img_path.suffix.lower() in (".tif", ".tiff")
    pixel_cache: List[str] = []

    def same_image(entry: Dict[str, Any]) -> Optional[bool]:
        """Was this run made on this image? None if the backup cannot tell."""
        run_hash, run_pixels = entry.get("image_hash") or "", entry.get("pixel_hash") or ""
        if run_hash and current_hash and run_hash == current_hash:
            return True
        if run_pixels and is_tiff:
            if not pixel_cache:
                pixel_cache.append(tiff_pixel_hash(img_path))
            if pixel_cache[0]:
                return run_pixels == pixel_cache[0]
        if run_hash and current_hash:
            return False
        return None

    targets: Dict[str, Tuple[Any, bool]] = {}
    left: List[str] = []
    undone: List[str] = []
    if record is not None:
        planned, left, undone, unsure, refusal = _plan_backup_restore(record, current, same_image)
        if refusal:
            logger.error(
                f"'{img_path}' was not restored: {refusal}. The file and its backup are left "
                "as they are."
            )
            return "failed"
        targets.update({tag: (value, True) for tag, value in planned.items()})
        _warn_unsure(img_path.name, unsure)
        for tag in left:
            if tag in SIDE_EFFECT_TAGS or tag in unsure:
                continue
            wrote = next(
                (e.get("after", {}).get(tag) for e in reversed(record["entries"])
                 if e.get("action") == "inject" and isinstance(e.get("after"), dict)),
                None,
            )
            logger.warning(
                f"{img_path.name}: {tag} was changed after this tool wrote it "
                f"(now {current.get(tag)!r}, the tool wrote {wrote!r}); left as it is."
            )
    if legacy is not None:
        state = dict(current)
        for tag, (value, _) in targets.items():
            if value is None:
                state.pop(tag, None)
            else:
                state[tag] = value
        try:
            legacy_targets = _plan_legacy_restore(legacy, state, set(left))
        except BackupError as exc:
            logger.error(f"'{img_path.name}' was not restored: {exc}.")
            return "failed"
        for tag, value in legacy_targets.items():
            targets[tag] = (value, False)

    def record_restore(after: Dict[str, Any]) -> None:
        if record is None or backup_file is None or not undone:
            return
        record["entries"].append({
            "action": "restore",
            "time": _now(),
            "tool_version": __version__,
            "before": current,
            "after": after,
            "restored": sorted(t for t in targets if t not in SIDE_EFFECT_TAGS),
            # Tags left in place (another program changed them), and the
            # side-effect tags held with them: a later restore still handles them.
            "left": sorted(set(left) | set(held)),
        })
        try:
            _save_backup(backup_file, record)
        except OSError as exc:
            logger.warning(f"Could not record the restore in '{backup_file}': {exc}")

    # A side-effect tag goes back only together with a managed tag of its own
    # block, and only if no managed tag of that block is being left in place.
    held: List[str] = []
    for side_tag, prefix in SIDE_EFFECT_TAGS.items():
        if side_tag not in targets:
            continue
        restoring = any(t.startswith(prefix) and t not in SIDE_EFFECT_TAGS for t in targets)
        leaving = any(t.startswith(prefix) and t not in SIDE_EFFECT_TAGS for t in left)
        if not restoring or leaving:
            del targets[side_tag]
            held.append(side_tag)

    if not any(tag not in SIDE_EFFECT_TAGS for tag in targets):
        # Nothing managed to put back: do not rewrite the file at all.
        logger.debug(f"{img_path.name}: managed tags already match the backup.")
        record_restore(current)
        return "unchanged"

    workdir: List[Path] = []

    def value_file(data: bytes) -> Path:
        # ExifTool reads `-TAG<=file` names with %-codes, so the folder of the
        # value files must have no "%" in its path.
        if not workdir:
            bases = [Path(tempfile.gettempdir())] + ([backup_file.parent] if backup_file else [])
            base = next((b for b in bases if "%" not in str(b)), None)
            if base is None:
                raise OSError("no folder without '%' in its path for the value files "
                              "(the temp folder and the backup folder both have one)")
            workdir.append(Path(tempfile.mkdtemp(prefix="fmi-restore-", dir=str(base))))
        path = workdir[0] / f"v{len(list(workdir[0].iterdir())) + 1}.bin"
        path.write_bytes(data)
        return path

    held_now = {t: current.get(t) for t in _held_side_tags(targets)}
    try:
        args = _restore_args(img_path, targets, current, value_file)
        mtime_ns = img_path.stat().st_mtime_ns
        run_exiftool_with_args_file(args, timeout=timeout)
        keep_mtime(img_path, mtime_ns)
    except subprocess.CalledProcessError as exc:
        detail = ((exc.stderr or "") + (exc.stdout or "")).strip() or str(exc)
        logger.error(f"Restore failed for '{img_path}': {detail}")
        return "failed"
    except subprocess.TimeoutExpired:
        logger.error(f"Timeout restoring '{img_path}'")
        return "failed"
    except OSError as exc:
        logger.error(f"Restore failed for '{img_path}': {exc}")
        return "failed"
    finally:
        for folder in workdir:
            shutil.rmtree(folder, ignore_errors=True)

    after = read_tag_snapshot(img_path, timeout)
    if after is None:
        return "failed"
    # Every managed value must now be exactly the one asked for (the read is
    # exact: bytes, letter case, spaces). Old-format text values were stored
    # print-converted, so only their binary values are compared.
    wrong = [
        tag for tag, (value, raw) in targets.items()
        if (raw or _is_binary(value)) and after.get(tag) != value
    ]
    # The side-effect tags held at their value must not have moved either.
    wrong += [tag for tag, value in held_now.items() if after.get(tag) != value]
    targets.update({tag: (value, True) for tag, value in held_now.items() if tag not in targets})
    if wrong:
        logger.error(
            f"Restore of '{img_path.name}' did not give back the exact value of: {', '.join(wrong)} "
            f"(expected {[targets[t][0] for t in wrong]!r}, got {[after.get(t) for t in wrong]!r})"
        )
        return "failed"  # not recorded: the next --restore tries again
    record_restore(after)
    if record is not None and not left:
        _restore_original_mtime(img_path, record, after)
    logger.info(f"Restored: {img_path.name}")
    return "restored"


def _restore_original_mtime(img_path: Path, record: Dict[str, Any], after: Dict[str, Any]) -> None:
    """
    When the file is back to its true original (the first entry's "before"),
    and its modified date is within a millisecond of the one stored, put the
    stored date back to the nanosecond. This undoes the tiny drift of a write
    that ExifTool finished after the injector itself had died.
    """
    first = next((e for e in record["entries"] if e.get("action") == "inject"), None)
    original_ns = record.get("original_file", {}).get("mtime_ns")
    if first is None or not isinstance(original_ns, int):
        return
    tags = set()
    for e in record["entries"]:
        for key in ("before", "after"):
            if isinstance(e.get(key), dict):
                tags |= set(e[key])
    if any(first["before"].get(t) != after.get(t) for t in tags):
        return
    try:
        now_ns = img_path.stat().st_mtime_ns
        if now_ns != original_ns and abs(now_ns - original_ns) < 1_000_000:
            keep_mtime(img_path, original_ns)
    except OSError:
        pass


def restore_folder(
    folder: Path,
    backup_root: Path,
    timeout: int = 60,
    warn_missing: bool = True,
) -> Tuple[int, int, int]:
    """
    Restore every image of one folder that has a backup (format 2 under the
    backup root, or an old format-1 file in the folder's
    .film-metadata-injector-backup/). Returns (restored, failed, backups found).
    warn_missing: warn when the folder is a roll (has a metadata file) and no
    image of it has a backup (off in a recursive restore, which only counts).
    """
    try:
        images = get_image_files(folder)
    except OSError as exc:
        logger.error(f"Cannot list '{folder}': {exc}")
        return 0, 1, 0
    legacy_dir = folder / BACKUP_DIR_NAME
    mirrored_dir = backup_path_for(folder / "x", backup_root).parent
    restored = failed = unchanged = found = 0
    legacy_noted = False
    names = {p.name for p in images}

    for img in images:
        v2 = backup_path_for(img, backup_root)
        v1 = legacy_dir / f"{img.name}.exif-backup.json"
        has_v2, has_v1 = v2.exists(), v1.exists()
        if not (has_v2 or has_v1):
            continue
        found += 1
        if has_v1 and not legacy_noted:
            logger.info(
                f"Old (v1.0.0) backup folder in {folder}: it cannot tell a later edit by "
                "another program from this tool's own, nor check that a file is the same "
                "image, so the managed tags it holds are put back as they were before that run."
            )
            legacy_noted = True
        try:
            status = restore_image(img, v2 if has_v2 else None, v1 if has_v1 else None, timeout)
        except Exception as exc:  # one bad file must not stop the folder
            logger.exception(f"Unexpected error restoring {img}: {exc}")
            status = "failed"
        if status == "restored":
            restored += 1
        elif status == "failed":
            failed += 1
        else:
            unchanged += 1

    if unchanged:
        logger.info(f"{unchanged} image(s) in {folder} already match their backup; not touched.")
    if warn_missing and images and not found and find_metadata_file(folder) is not None:
        logger.warning(
            f"No backup for any image of {folder} under {mirrored_dir}. Moved or renamed "
            "folder, or backups under another --backup-root?"
        )

    # Backups whose image is gone (renamed, moved or deleted) - say so.
    for orphan_dir, suffix in ((mirrored_dir, BACKUP_SUFFIX), (legacy_dir, ".exif-backup.json")):
        if not orphan_dir.is_dir():
            continue
        for b in sorted(orphan_dir.glob(f"*{suffix}")):
            name = b.name[: -len(suffix)]
            if name not in names:
                logger.warning(f"Backup without its image (renamed, moved or deleted?): {b}")
    return restored, failed, found


def keep_mtime(image_path: Path, mtime_ns: int) -> None:
    """
    Put the modified date back to the exact nanosecond. ExifTool's -P keeps it
    only to about a microsecond (Perl stores it as a float), and the restore
    promises the date the file had.
    """
    try:
        st = image_path.stat()
        if st.st_mtime_ns != mtime_ns:
            os.utime(image_path, ns=(st.st_atime_ns, mtime_ns))
    except OSError as exc:
        logger.warning(f"Could not keep the modified date of '{image_path}': {exc}")


def apply_exif_commands(image_path: Path, commands: List[Tuple[str, str, str, str]], timeout: int = 60) -> bool:
    """Apply ExifTool commands to an image. Returns True on success."""
    if not commands:
        return True

    args: List[str] = []
    if not logger.isEnabledFor(logging.DEBUG):
        args.append("-q")
    # -P keeps the file's modified date: for most scans it is the only record
    # of when they were scanned.
    args.append("-P")
    args.append("-overwrite_original")
    for field, _, new_val, _ in commands:
        # Bug A fix: ExifTool operators like += already include = in the field name
        # Don't add another = or we get -Keywords+==value (keyword starts with =)
        if field.endswith("+=") or field.endswith("-=") or field.endswith("="):
            args.append(f"{field}{new_val}")
        else:
            args.append(f"{field}={new_val}")
    args.append(str(image_path))

    try:
        mtime_ns = image_path.stat().st_mtime_ns
        run_exiftool_with_args_file(args, timeout=timeout)
        keep_mtime(image_path, mtime_ns)
        logger.debug(f"ExifTool OK: {image_path}")
        return True
    except subprocess.CalledProcessError as exc:
        logger.error(f"Failed to write EXIF to '{image_path}': {exc.stderr.strip()}")
        return False
    except subprocess.TimeoutExpired:
        logger.error(f"Timeout writing EXIF to '{image_path}'")
        return False
    except OSError as exc:
        logger.error(f"Failed to write EXIF to '{image_path}': {exc}")
        return False


# ---------------------------------------------------------------------------
# Dry-run and table
# ---------------------------------------------------------------------------
def print_dry_run_table(changes: List[Tuple[Path, str, str, str, str]]) -> None:
    """Print a dry-run table (Rich or plain Markdown fallback)."""
    if not changes:
        logger.info("No changes detected.")
        return

    if RICH_AVAILABLE and console:
        table = Table(title="Dry-run: Detected changes", show_header=True, header_style="bold magenta")
        table.add_column("File", style="cyan", no_wrap=True)
        table.add_column("Field", style="green")
        table.add_column("Current", style="yellow")
        table.add_column("New", style="bright_green")
        table.add_column("Description", style="dim")

        for img_path, field, current, new_val, desc in changes:
            table.add_row(
                str(img_path.name),
                field.lstrip("-"),
                current or "(empty)",
                new_val,
                desc,
            )
        try:
            console.print(table)
            return
        except UnicodeEncodeError:
            # Belt and braces: stdout is normally reconfigured to UTF-8 at import,
            # but a console that still cannot encode a CJK filename must not take
            # the whole run down with it - fall through to the ASCII-safe table.
            logger.warning(
                "Console cannot render some characters; falling back to a plain table."
            )

    _print_plain_table(changes)


def _ascii_safe(text: str) -> str:
    """Best-effort rendering for consoles that cannot encode the real text."""
    encoding = getattr(sys.stdout, "encoding", None) or "ascii"
    return text.encode(encoding, errors="replace").decode(encoding, errors="replace")


def _print_plain_table(changes: List[Tuple[Path, str, str, str, str]]) -> None:
    """Markdown fallback table, safe on any console encoding."""
    print("\n### Dry-run: Detected changes\n")
    print("| File | Field | Current | New | Description |")
    print("|------|-------|---------|-----|-------------|")
    for img_path, field, current, new_val, desc in changes:
        row = (
            f"| {img_path.name} | {field.lstrip('-')} | "
            f"{current or '(empty)'} | {new_val} | {desc} |"
        )
        try:
            print(row)
        except UnicodeEncodeError:
            print(_ascii_safe(row))
    print()


# ---------------------------------------------------------------------------
# Folder processing
# ---------------------------------------------------------------------------
def process_one_image(
    img_path: Path,
    metadata: Dict[str, Any],
    threshold: datetime.date,
    dedup_mode: str = "normalize",
    timeout: int = 60,
    cleanup_xmp_dtd: bool = False,
) -> Tuple[Path, Optional[List[Tuple[str, str, str, str]]]]:
    """Process a single image and return its commands (None if EXIF read failed)."""
    current_exif = get_exif_data(img_path, timeout)
    if current_exif is None:
        logger.warning(f"Skipping '{img_path}' due to EXIF read failure.")
        return img_path, None
    commands = build_exif_commands(metadata, current_exif, threshold, dedup_mode, cleanup_xmp_dtd)
    return img_path, commands


def process_folder(
    folder: Path,
    metadata: Dict[str, Any],
    threshold: datetime.date,
    apply: bool,
    workers: int = 1,
    timeout_override: Optional[int] = None,
    dedup_mode: str = "normalize",
    cleanup_xmp_dtd: bool = False,
    backup_root: Path = DEFAULT_BACKUP_ROOT,
) -> Tuple[int, int]:
    """
    Process a single film-roll folder.
    Returns (modified, failed): images that were (or would be) modified,
    and images that failed at any stage (read, backup, or apply).
    """
    images = get_image_files(folder)
    if not images:
        logger.info(f"No images found in: {folder}")
        return 0, 0

    timeout = _compute_timeout(images, timeout_override)
    logger.debug(f"Using ExifTool timeout of {timeout}s for {folder.name}")

    # Log date_precision once per folder
    date_precision = metadata.get("date_precision")
    if date_precision:
        logger.info(f"date_precision: {date_precision} (not written to EXIF)")

    if cleanup_xmp_dtd and metadata.get("scan_date"):
        logger.info(
            "cleanup_xmp_dtd has no effect on this folder: scan_date is set, so "
            "XMP DateTimeDigitized is rewritten with the scan date instead of being "
            "deleted. This is expected when running --cleanup-xmp-dtd --recursive "
            "over mixed folders."
        )

    all_changes: List[Tuple[Path, str, str, str, str]] = []
    cached_results: Dict[Path, List[Tuple[str, str, str, str]]] = {}
    failed_count = 0

    # Phase 1: Analysis (parallel if workers > 1)
    if workers > 1 and len(images) > 1:
        logger.info(f"Analyzing with {workers} parallel workers...")
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {
                ex.submit(process_one_image, img, metadata, threshold, dedup_mode, timeout, cleanup_xmp_dtd): img
                for img in images
            }
            for fut in as_completed(futures):
                try:
                    img_path, commands = fut.result()
                    if commands is None:
                        failed_count += 1
                        continue
                    if commands:
                        cached_results[img_path] = commands
                        for field, current, new_val, desc in commands:
                            all_changes.append((img_path, field, current, new_val, desc))
                except Exception as exc:
                    img_path = futures[fut]
                    logger.error(f"Failed to analyze {img_path}: {exc}")
                    failed_count += 1
    else:
        for img_path in images:
            try:
                _, commands = process_one_image(img_path, metadata, threshold, dedup_mode, timeout, cleanup_xmp_dtd)
                if commands is None:
                    failed_count += 1
                    continue
                if commands:
                    cached_results[img_path] = commands
                    for field, current, new_val, desc in commands:
                        all_changes.append((img_path, field, current, new_val, desc))
            except Exception as exc:
                logger.error(f"Failed to analyze {img_path}: {exc}")
                failed_count += 1

    if not all_changes:
        logger.info(f"No changes needed in: {folder}")
        return 0, failed_count

    print_dry_run_table(all_changes)

    if not apply:
        logger.info("Dry-run mode. Use --apply to execute changes.")
        return len(cached_results), failed_count

    # Phase 2: back up each image's managed tags, write, record what was written.
    # Done per image, so no image is ever written without its own backup.
    images_to_apply = cached_results
    logger.info(f"Backups of the managed tags go to: {backup_root}")
    modified_count = 0
    if workers > 1 and len(images_to_apply) > 1:
        logger.info(f"Applying with {workers} parallel workers...")
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {
                ex.submit(backup_and_apply, img_path, commands, backup_root, timeout): img_path
                for img_path, commands in images_to_apply.items()
            }
            for fut in as_completed(futures):
                try:
                    img_path = futures[fut]
                    if fut.result():
                        modified_count += 1
                        logger.info(f"Applied: {img_path.name}")
                    else:
                        failed_count += 1
                except Exception as exc:
                    img_path = futures[fut]
                    logger.error(f"Failed to apply {img_path}: {exc}")
                    failed_count += 1
    else:
        for img_path, commands in images_to_apply.items():
            try:
                if backup_and_apply(img_path, commands, backup_root, timeout):
                    modified_count += 1
                    logger.info(f"Applied: {img_path.name}")
                else:
                    failed_count += 1
            except Exception as exc:
                logger.error(f"Failed to apply {img_path}: {exc}")
                failed_count += 1

    return modified_count, failed_count


# ---------------------------------------------------------------------------
# Recursive discovery
# ---------------------------------------------------------------------------
def discover_folders(root: Path, recursive: bool) -> Dict[Path, Path]:
    """
    Discover folders that contain film-metadata.yaml or film-metadata.ini.
    When recursive=True, also scans subfolders.
    Uses os.walk() for efficiency (avoids creating Path objects for every file).
    Returns a mapping of folder -> metadata file (avoids re-scanning in main).
    """
    folders: Dict[Path, Path] = {}
    if recursive:
        for dirpath, dirnames, _ in os.walk(root):
            # Skip hidden directories (e.g., .git, .film-metadata-injector-backup)
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            folder = Path(dirpath)
            meta_file = find_metadata_file(folder)
            if meta_file:
                folders[folder] = meta_file
    else:
        meta_file = find_metadata_file(root)
        if meta_file:
            folders[root] = meta_file
    return dict(sorted(folders.items()))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_cli_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Inject analog film metadata into EXIF of scanned photos.",
        epilog="Example: python film_metadata_injector.py ./Session_2023-05-15 --apply",
    )
    parser.add_argument("path", type=Path, help="Root folder to process")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply changes (default is dry-run)",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="Recursively process subfolders (each with its own metadata file)",
    )
    parser.add_argument(
        "--scanner-threshold",
        type=str,
        default=DEFAULT_SCANNER_THRESHOLD,
        help="Date threshold to treat as scanner garbage (YYYY-MM-DD). "
             f"Default: {DEFAULT_SCANNER_THRESHOLD}",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Number of parallel workers for EXIF writing. "
             "Default: 1 (sequential). Use 4-8 for faster processing on SSDs.",
    )
    parser.add_argument(
        "--restore",
        action="store_true",
        help="Put back the tags this tool changed, from the backups under --backup-root "
             "(also reads old .film-metadata-injector-backup/ folders). Tags changed "
             "later by other programs are left as they are.",
    )
    parser.add_argument(
        "--backup-root",
        type=Path,
        default=DEFAULT_BACKUP_ROOT,
        help="Folder that holds the backups, outside the photo library; each image's "
             "path is mirrored under it. Use the same folder for --apply and --restore. "
             f"Default: {DEFAULT_BACKUP_ROOT}",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=None,
        help="Override ExifTool timeout in seconds. Default scales by file size (60s + 1s/MB).",
    )
    parser.add_argument(
        "--dedup-mode",
        type=str,
        choices=["preserve", "normalize"],
        default="normalize",
        help="Keyword deduplication mode. 'preserve' only appends if absent; "
             "'normalize' rewrites keyword lists to remove duplicates. Default: normalize",
    )
    parser.add_argument(
        "--cleanup-xmp-dtd",
        action="store_true",
        help="Remove legacy XMP-exif:DateTimeDigitized values. "
             "Useful for cleaning up files processed by older script versions.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"film-metadata-injector {__version__}",
    )
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be >= 1")
    return args


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> None:
    args = parse_cli_args()

    if args.verbose:
        logger.setLevel(logging.DEBUG)

    # Validate path
    if not args.path.exists():
        error_exit(f"Path not found: {args.path}")
    if not args.path.is_dir():
        error_exit(f"Path is not a directory: {args.path}")

    # Validate threshold
    threshold = parse_date(args.scanner_threshold)
    if threshold is None:
        error_exit(
            f"Invalid --scanner-threshold: '{args.scanner_threshold}'. "
            "Use YYYY-MM-DD format."
        )

    # Check dependencies
    logger.info(f"film-metadata-injector {__version__}")
    check_exiftool()

    backup_root = Path(os.path.abspath(str(args.backup_root.expanduser())))
    if args.apply or args.restore:
        problem = check_backup_root(backup_root, args.path)
        if problem:
            error_exit(problem)

    # Handle restore mode
    if args.restore:
        target_folders = [args.path]
        if args.recursive:
            # Use os.walk for efficiency and skip hidden directories
            _folders = []
            for dirpath, dirnames, _ in os.walk(args.path):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                folder = Path(dirpath)
                _folders.append(folder)
            target_folders = sorted(_folders)

        logger.info(f"Restore mode: scanning {len(target_folders)} folder(s)")
        logger.info(f"Backups are read from: {backup_root}")
        total_restored = 0
        total_failed = 0
        total_found = 0
        rolls_without_backup = 0
        for folder in target_folders:
            try:
                images = get_image_files(folder)
            except OSError:
                images = []
            timeout = _compute_timeout(images, args.timeout)
            restored, failed, found = restore_folder(
                folder, backup_root, timeout, warn_missing=not args.recursive,
            )
            total_restored += restored
            total_failed += failed
            total_found += found
            if args.recursive and images and not found and find_metadata_file(folder) is not None:
                rolls_without_backup += 1

        if rolls_without_backup:
            logger.info(
                f"{rolls_without_backup} roll folder(s) with a metadata file have no backup under "
                f"{backup_root} (never changed by this tool, or backed up elsewhere)."
            )
        if not total_found:
            logger.warning(
                f"No backup found under {backup_root} for {args.path}. If the folder was moved "
                "or renamed, or the backups are under another --backup-root (or another drive "
                "letter), nothing can be restored from here."
            )
        logger.info(f"Total images restored: {total_restored}")
        if total_failed:
            logger.error(f"Total images that could not be restored: {total_failed}")
            sys.exit(1)
        return

    # Discover folders with metadata
    target_folders = discover_folders(args.path, args.recursive)
    if not target_folders:
        logger.warning(
            f"No metadata file found (looked for: {', '.join(METADATA_FILENAMES)})."
        )
        sys.exit(0)

    logger.info(f"Folders found for processing: {len(target_folders)}")
    total_modified = 0
    total_failed = 0

    for folder, meta_file in target_folders.items():
        logger.info(f"Processing: {folder} (metadata: {meta_file.name})")

        try:
            if meta_file.suffix.lower() in (".yaml", ".yml"):
                metadata = parse_yaml(meta_file)
            else:
                metadata = parse_ini(meta_file)
        except MetadataParseError as exc:
            logger.error(f"Skipping folder {folder}: {exc}")
            continue

        # Basic date validation inside metadata
        for date_field in ("date", "scan_date"):
            raw = metadata.get(date_field)
            if raw and parse_date(str(raw)) is None:
                logger.warning(
                    f"Field '{date_field}' has invalid format in '{meta_file}': '{raw}'. Ignoring."
                )
                metadata.pop(date_field, None)

        # One bad folder must not abort the remaining folders of a batch.
        try:
            modified, failed = process_folder(
                folder, metadata, threshold, args.apply, args.workers,
                args.timeout, args.dedup_mode, args.cleanup_xmp_dtd,
                backup_root,
            )
        except Exception as exc:
            logger.exception(f"Unexpected error processing {folder}: {exc}")
            total_failed += 1
            continue
        total_modified += modified
        total_failed += failed

    action = "applied" if args.apply else "detected (dry-run)"
    logger.info(f"Total images {action}: {total_modified}")
    if total_failed:
        logger.error(f"Total images with failures: {total_failed}")
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
        logger.error("Interrupted by user (Ctrl+C).")
        sys.exit(130)
