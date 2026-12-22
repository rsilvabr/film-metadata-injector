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
import csv
import datetime
import hashlib
import io
import json
import logging
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, NoReturn, Optional, Sequence, Tuple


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
    from rich.markup import escape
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


class _Listener(logging.Handler):
    """Keeps what this thread logs while it works on one image: the reasons in the report."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self._local = threading.local()

    def emit(self, record: logging.LogRecord) -> None:
        lines = getattr(self._local, "lines", None)
        if lines is not None:
            lines.append((record.levelno, record.getMessage()))

    @contextlib.contextmanager
    def listen(self):
        """Yields the list of (level, message) that fills while the block runs."""
        self._local.lines = lines = []
        try:
            yield lines
        finally:
            self._local.lines = None


_listener = _Listener()
logger.addHandler(_listener)

if RICH_AVAILABLE:
    console = Console()
else:
    console = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
__version__ = "1.1.0-dev5"

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".tif", ".tiff"}
METADATA_FILENAMES = ["film-metadata.yaml", "film-metadata.yml", "film-metadata.ini"]

# Backups (format 2 to 5, since 1.1.0): one small JSON per image, holding only
# the tags this script manages, stored OUTSIDE the photo library under a single
# root that mirrors the image's path:
#   <backup root>\D\2017\170401_Film4\05000001.jpg.fmi-backup.json
BACKUP_SUFFIX = ".fmi-backup.json"
BACKUP_FORMAT = "film-metadata-injector-backup"
# 2: 1.1.0-dev1. 3: 1.1.0-dev2, which manages more date tags. 4: 1.1.0-dev3,
# which manages more IPTC tags. 5: 1.1.0-dev5, with the author, the copyright,
# the headline and the roll number (see _first_format). An older file is read
# as it is, and saved as 5 when it gets a new entry.
BACKUP_FORMAT_VERSION = 5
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
    "EXIF:SubSecTimeOriginal": "-EXIF:SubSecTimeOriginal=",
    "EXIF:OffsetTimeOriginal": "-EXIF:OffsetTimeOriginal=",
    "EXIF:SubSecTimeDigitized": "-EXIF:SubSecTimeDigitized=",
    "EXIF:OffsetTimeDigitized": "-EXIF:OffsetTimeDigitized=",
    "EXIF:UserComment": "-EXIF:UserComment=",
    "EXIF:Artist": "-EXIF:Artist=",
    "EXIF:Copyright": "-EXIF:Copyright=",
    "IPTC:By-line": "-IPTC:By-line=",
    "IPTC:CopyrightNotice": "-IPTC:CopyrightNotice=",
    "IPTC:Headline": "-IPTC:Headline=",
    "IPTC:OriginalTransmissionReference": "-IPTC:OriginalTransmissionReference=",
    "IPTC:CodedCharacterSet": "-IPTC:CodedCharacterSet=",
    "IPTC:DateCreated": "-IPTC:DateCreated=",
    "IPTC:Keywords": "-IPTC:Keywords=",
    "Photoshop:IPTCDigest": "-Photoshop:IPTCDigest=",
    "XMP:Subject": "-XMP-dc:Subject=",
    "XMP:DateTimeDigitized": "-XMP-exif:DateTimeDigitized=",
    "XMP:DateTimeOriginal": "-XMP-exif:DateTimeOriginal=",
    "XMP:DateCreated": "-XMP-photoshop:DateCreated=",
    "XMP:Creator": "-XMP-dc:Creator=",
    "XMP:Rights": "-XMP-dc:Rights-x-default=",
    "XMP:Headline": "-XMP-photoshop:Headline=",
    "XMP:TransmissionReference": "-XMP-photoshop:TransmissionReference=",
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
    "-EXIF:SubSecTimeOriginal",
    "-EXIF:OffsetTimeOriginal",
    "-EXIF:SubSecTimeDigitized",
    "-EXIF:OffsetTimeDigitized",
    "-EXIF:UserComment",
    "-IPTC:CodedCharacterSet",
    "-IPTC:DateCreated",
    "-IPTC:Keywords",
    "-XMP-dc:Subject",
    "-XMP-exif:DateTimeDigitized",
    "-XMP-exif:DateTimeOriginal",
    "-XMP-photoshop:DateCreated",
    "-XMP-x:XMPToolkit",
    "-IPTC:ApplicationRecordVersion",
    "-IPTC:EnvelopeRecordVersion",
    "-Photoshop:IPTCDigest",
    "-EXIF:Artist",
    "-EXIF:Copyright",
    "-IPTC:By-line",
    "-IPTC:CopyrightNotice",
    "-IPTC:Headline",
    "-IPTC:OriginalTransmissionReference",
    "-XMP-dc:Creator",
    "-XMP-dc:Rights*",  # with its other languages (Rights-pt-BR...)
    "-XMP-photoshop:Headline",
    "-XMP-photoshop:TransmissionReference",
]

_TAGS_SINCE_FORMAT_3 = re.compile(
    r"^(?!XMP-|IPTC).*:(SubSecTime|OffsetTime)(Original|Digitized)$"
    r"|^XMP-exif:DateTimeOriginal$|^XMP-photoshop:DateCreated$"
)
_TAGS_SINCE_FORMAT_4 = re.compile(r"^IPTC\d*:(CodedCharacterSet|DateCreated)$|^Photoshop:IPTCDigest$")
_TAGS_SINCE_FORMAT_5 = re.compile(
    r"^(?!XMP-|IPTC).*:(Artist|Copyright)$"
    r"|^IPTC\d*:(By-line|CopyrightNotice|Headline|OriginalTransmissionReference)$"
    r"|^XMP-dc:(Creator|Rights(-.+)?)$|^XMP-photoshop:(Headline|TransmissionReference)$"
)


def _first_format(tag: str) -> int:
    """
    The backup format that first reads this tag of the list above. An older
    backup never holds it: not finding it there says nothing about the file.
    """
    for version, tags in ((5, _TAGS_SINCE_FORMAT_5), (4, _TAGS_SINCE_FORMAT_4), (3, _TAGS_SINCE_FORMAT_3)):
        if tags.match(tag):
            return version
    return 2


# Read together with the snapshot but never written nor stored: a file that
# has one of these was made by a camera, not by a scanner.
CAMERA_TAGS: List[str] = ["ExifIFD:ExposureTime", "ExifIFD:FNumber"]

# Photoshop and Lightroom store the MD5 of the IPTC block next to it. A
# program that finds another one there knows that the IPTC was changed after
# the XMP. CURRENT_DIGEST_TAG is what ExifTool computes for the block as it is
# (read like the tags above).
DIGEST_TAG, CURRENT_DIGEST_TAG = "Photoshop:IPTCDigest", "File:CurrentIPTCDigest"
NO_IPTC_DIGEST = hashlib.md5(b"").hexdigest()

# dc:rights: the text in the default language, and the ExifTool name that
# writes or deletes it without the other languages.
_RIGHTS, _RIGHTS_FIELD = "XMP-dc:Rights", "-XMP-dc:Rights-x-default"

# The side-effect tags above (family-1 name -> the block they belong to).
# ExifTool sets them by itself when it rewrites XMP or IPTC: XMPToolkit gets
# its own name, and the IPTC record versions are added when missing. They are
# put back unless a managed tag of their block is left in place, are held at
# their current value when the restore rewrites that block, and a later change
# to them is not worth a warning.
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
    r"(?:[T\s]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:?\d{2})?)?$", re.ASCII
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
        "%Y-%m-%d %H:%M:%S.%f",  # YAML with subseconds: 2023-05-15 10:30:00.123
        "%Y-%m-%dT%H:%M:%S",     # ISO with T: 2023-05-15T10:30:00
        "%Y-%m-%dT%H:%M:%S.%f",  # ISO with T and subseconds
        "%Y:%m:%dT%H:%M:%S",     # EXIF date with T
        "%Y:%m:%dT%H:%M:%S.%f",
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


def is_blank_date(value: Any) -> bool:
    """
    No date at all: absent, empty, spaces, zeros, or the Frontier's
    "    :  :     :  :  " - a value without any digit from 1 to 9.
    """
    return value is None or (isinstance(value, str) and re.search(r"[1-9]", value) is None)


def exif_datetime_of(date_raw: str) -> str:
    """A date of the metadata file as EXIF holds it: YYYY:MM:DD HH:MM:SS, nothing after the seconds."""
    text = to_exif_datetime(date_raw)
    if len(text) > 19:
        logger.warning(f"The fraction of a second in '{date_raw}' is not written (EXIF dates have none).")
    return text[:19]


def has_time(date_raw: str) -> bool:
    return re.search(r"\d[T\s]\d{2}:\d{2}", date_raw) is not None


def frame_datetime(date_raw: str, index: int) -> str:
    """
    The date of one frame: the metadata file's date as it is if it has a
    time, else midnight plus one second per frame (index: the image's place
    in the folder by name, from 0), so that programs that sort by capture
    time show the roll in its order.
    """
    text = exif_datetime_of(date_raw)
    if has_time(date_raw):
        return text
    start = datetime.datetime.strptime(text, "%Y:%m:%d %H:%M:%S")
    return (start + datetime.timedelta(seconds=index)).strftime("%Y:%m:%d %H:%M:%S")


# The seconds after midnight that count as a frame's (see is_frame_date), if
# the folder has fewer images than this.
FRAME_SECONDS = 600


def is_frame_date(value: Any, wanted: str, count: int) -> bool:
    """
    Whether a date has the form frame_datetime gives to a frame of the day of
    wanted: midnight plus fewer seconds than the folder has images. The
    folder may have had more images when it was written (frames deleted
    since), so the first ten minutes of the day count in any case.
    """
    if not isinstance(value, str) or not re.match(r"^\d{4}:\d{2}:\d{2} \d{2}:\d{2}:\d{2}$", value):
        return False
    hours, minutes, seconds = (int(part) for part in value[11:].split(":"))
    return value[:10] == wanted[:10] and hours * 3600 + minutes * 60 + seconds < max(count, FRAME_SECONDS)


def _old_date(value: Any) -> Optional[Tuple[str, str]]:
    """
    A date found in the file, as (what EXIF CreateDate holds, what XMP holds:
    with the fraction and the time zone, if the text has them). None if it is
    not a date.
    """
    if not isinstance(value, str) or parse_date(value) is None:
        return None
    text = (value[:10].replace("-", ":") + value[10:]).replace("T", " ")
    if len(text) == 10:
        text += " 00:00:00"
    return text[:19], re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text)


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------
def run_exiftool_with_args_file(
    args: List[str], timeout: int = 60, drop_output: bool = False
) -> subprocess.CompletedProcess:
    """
    Run ExifTool with its arguments as an argument file on standard input
    (`-@ -`, UTF-8, one argument per line), so special characters in paths and
    values (brackets, Japanese...) reach it as they are and nothing is written
    to the temp folder (whose own name could hold characters that ExifTool
    cannot open). `-charset filename=utf8` says that the paths are UTF-8.
    Based on jxl-photo bug #5 fix.

    Every argument is one plain line. ExifTool strips a line's leading white
    space and its line end, and one space after "=" in `-TAG=value` (not after
    `#^=`, which the restore uses), and keeps everything else as it is.
    `#[CSTR]` lines are not used: ExifTool 13.59 leaves a backslash before
    every $ and @ in them. drop_output: its standard output (a whole image,
    with `-o -`) is not kept.
    """
    lines = ["-charset", "filename=utf8"]
    # A line break would split one argument into two.
    lines += [str(arg).replace("\n", " ").replace("\r", " ") for arg in args]
    command = ["exiftool", "-@", "-"]
    raw = subprocess.run(
        command,
        input=("\n".join(lines) + "\n").encode("utf-8"),
        stdout=subprocess.DEVNULL if drop_output else subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )
    stdout, stderr = (
        (out or b"").decode("utf-8", errors="replace").replace("\r\n", "\n") for out in (raw.stdout, raw.stderr)
    )
    if raw.returncode != 0:
        raise subprocess.CalledProcessError(raw.returncode, command, stdout, stderr)
    return subprocess.CompletedProcess(command, raw.returncode, stdout, stderr)


def exiftool_warnings(stderr: str) -> Tuple[List[str], List[str]]:
    """
    What ExifTool said on stderr during a successful write, as (minor, other).
    Minor: the lines that start with "Warning: [minor] " (small things it
    fixed or passed over, such as a directory whose entries were out of
    order). "[Minor]" with a capital is not one of them: ExifTool uses it when
    it changed what was written ("exceeds length limit (truncated)").
    """
    minor: List[str] = []
    other: List[str] = []
    for line in stderr.splitlines():
        if line.strip():
            (minor if line.startswith("Warning: [minor] ") else other).append(line.strip())
    return minor, other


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


class MetadataParseError(Exception):
    """A metadata file cannot be used: nothing is written in its folder."""
    pass


class Key(NamedTuple):
    """One key of the metadata file: what its value must be."""

    kind: str = "text"  # "text", "date", "iso" or "precision"
    limit: int = 0  # the most bytes (UTF-8) its IPTC field holds; 0: it goes into none
    no_bar: bool = False  # no "|", which separates the fields of the UserComment


# The longest IPTC keyword ExifTool writes without -m.
IPTC_KEYWORD_LIMIT = 64

# Every key a metadata file may have. A key that is not here is a typo.
INI_KEYS: Dict[str, Key] = {
    "camera_make": Key(),
    "camera_model": Key(),
    "film": Key(limit=IPTC_KEYWORD_LIMIT, no_bar=True),
    "iso": Key("iso"),
    "date": Key("date"),
    "date_precision": Key("precision"),
    "lens": Key(),
    "dev": Key(no_bar=True),
    "scan_date": Key("date"),
    "notes": Key(),
    "roll": Key(limit=32, no_bar=True),
    "lab_no": Key(no_bar=True),
    "headline": Key(limit=256),
    "author": Key(limit=32),
    "copyright": Key(limit=128),
}
DATE_PRECISIONS = ("roll", "exact", "unknown")


def iso_value(raw: Any) -> Optional[int]:
    """The ISO of a metadata file, None if it is blank. ValueError (saying why) if EXIF:ISO cannot hold it."""
    text = _text(raw).strip()
    if not text:
        return None
    if not re.match(r"^\d+(\.0*)?$", text, re.ASCII):
        raise ValueError(f"iso is not a whole number ({text!r})")
    value = int(text.partition(".")[0])
    if not 1 <= value <= 65535:
        raise ValueError(f"iso must be from 1 to 65535 ({text!r})")
    return value


def metadata_problem(metadata: Dict[str, Any]) -> Optional[str]:
    """
    Why this metadata file must not be applied to its folder (None if it
    may), every reason at once. A value that cannot be written stops the
    whole folder: a roll written in part would only be written a second time
    once the file is right.
    """
    problems: List[str] = []
    unknown = [str(key) for key in metadata if key not in INI_KEYS]
    if unknown:
        problems.append(f"it has no such key: {', '.join(repr(k) for k in unknown)} (the keys are {', '.join(INI_KEYS)})")
    for name, key in INI_KEYS.items():
        raw = metadata.get(name)
        if isinstance(raw, (list, dict, tuple, set)):
            problems.append(f"{name} must be one value, not a list")
            continue
        text = _text(raw)
        if not text.strip():
            continue
        if any(unicodedata.category(ch) == "Cc" and ch != "\t" for ch in text):
            problems.append(f"{name} has a control character ({text!r})")
        written = roll_reference(text) if name == "roll" else text
        size = len(written.encode("utf-8", "replace"))
        if key.limit and size > key.limit:
            shown = "" if name == "copyright" else f" ({written!r})"
            problems.append(f"{name} is {size} bytes long{shown}; its IPTC field holds {key.limit} "
                            "(a Japanese character takes 3)")
        if key.no_bar and "|" in text:
            problems.append(f"{name} has a '|' ({text!r}), which separates the fields of the UserComment")
        if key.kind == "date" and parse_date(str(raw)) is None:
            problems.append(f"{name} is not a date ({text!r}); write it as 2023-05-15, or 2023-05-15 14:30:00")
        elif key.kind == "precision" and text.strip().lower() not in DATE_PRECISIONS:
            problems.append(f"{name} must be {', '.join(DATE_PRECISIONS[:-1])} or {DATE_PRECISIONS[-1]} ({text!r})")
        elif key.kind == "iso":
            try:
                iso_value(raw)
            except ValueError as exc:
                problems.append(str(exc))
    if _text(metadata.get("camera_model")).strip() and not _text(metadata.get("camera_make")).strip():
        problems.append("camera_model without camera_make: the scanner's Make would stay next to the camera's Model")
    return "; ".join(problems) or None


def validate_metadata(pairs: List[Tuple[Any, Any]]) -> Dict[str, Any]:
    """
    The keys (letter case does not matter) and values of a metadata file as a
    dictionary. Raises MetadataParseError if the file must not be applied.
    """
    data: Dict[str, Any] = {}
    for key, value in pairs:
        name = str(key).strip().lower()
        if name in data:
            raise MetadataParseError(f"{name} is in it twice")
        data[name] = value
    problem = metadata_problem(data)
    if problem:
        raise MetadataParseError(problem)
    return data


def _read_metadata_text(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise MetadataParseError(f"it cannot be read ({exc})")
    where = "it looks like UTF-16"
    if raw[:2] not in (b"\xff\xfe", b"\xfe\xff") and b"\0" not in raw:
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            where = f"line {raw[:exc.start].count(10) + 1}"
    raise MetadataParseError(f"it is not UTF-8 text ({where}); save it as UTF-8 (Notepad: Save as, Encoding: UTF-8)")


def read_metadata(path: Path) -> Dict[str, Any]:
    """The metadata file of a folder, .ini or .yaml. Raises MetadataParseError if it cannot be used."""
    return parse_yaml(path) if path.suffix.lower() in (".yaml", ".yml") else parse_ini(path)


def parse_yaml(path: Path) -> Dict[str, Any]:
    """Read a YAML metadata file (see validate_metadata)."""
    if not YAML_AVAILABLE:
        raise MetadataParseError("PyYAML is not installed. Install it with: pip install pyyaml (or use an .ini file)")

    # Every plain value but a date is taken as it is written: YES stays YES,
    # 0050 and 1.50 are not numbers to be written another way.
    class _AsWrittenLoader(yaml.SafeLoader):
        pass

    for kind in ("bool", "int", "float"):
        _AsWrittenLoader.add_constructor(f"tag:yaml.org,2002:{kind}", lambda loader, node: node.value)

    text = _read_metadata_text(path)
    try:
        data = yaml.load(text, Loader=_AsWrittenLoader)
    except (yaml.YAMLError, ValueError) as exc:  # ValueError: a date such as 2023-02-30
        raise MetadataParseError(f"it is not valid YAML ({exc})")
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise MetadataParseError("it is not a list of `key: value` lines")
    return validate_metadata(list(data.items()))


def read_copyright(photo: Path, timeout: int = 60) -> str:
    """The text of the EXIF Copyright of a photo (--copyright-from). Raises ValueError (saying why) if it has none."""
    try:
        result = run_exiftool_with_args_file(["-j", "-n", "-b", "-G1", "-IFD0:Copyright", _abs(photo)], timeout=timeout)
        value = str(json.loads(result.stdout)[0].get("IFD0:Copyright") or "")
    except (OSError, ValueError, LookupError, subprocess.SubprocessError) as exc:
        detail = (getattr(exc, "stderr", None) or "").strip()
        raise ValueError(f"'{photo}' cannot be read ({detail or exc})")
    if not value.strip():
        raise ValueError(f"'{photo}' has no EXIF Copyright")
    if value.startswith("base64:"):
        raise ValueError(f"the EXIF Copyright of '{photo}' is not UTF-8 text")
    return value


def with_defaults(metadata: Dict[str, Any], defaults: Dict[str, str]) -> Dict[str, Any]:
    """The metadata of a folder, with the author and copyright of the command line where the file has none."""
    return {**metadata, **{key: value for key, value in defaults.items() if value and not _text(metadata.get(key)).strip()}}


def ini_value(text: str) -> str:
    """
    The value after the "=" of an INI line. In quotes it is taken as it is,
    so notes="roll #3 ; half frame" keeps its semicolon; the quotes count
    only if nothing but a comment (";...") follows the closing one. Else a
    " ;" starts a comment. " #" does not: film notes use it ("roll #3").
    """
    value = text.strip()
    if value[:1] in ('"', "'"):
        closing = value.find(value[0], 1)
        if closing > 0 and re.match(r"^\s*(;.*)?$", value[closing + 1:]):
            return value[1:closing]
    return value.split(" ;", 1)[0].rstrip()


def parse_ini(path: Path) -> Dict[str, Any]:
    """Read an INI metadata file: one key=value a line (see ini_value, validate_metadata)."""
    pairs: List[Tuple[str, str]] = []
    for line_no, line in enumerate(re.split(r"\r\n|\r|\n", _read_metadata_text(path)), start=1):
        line = line.strip()
        # A comment, or a [section] header, which says nothing here.
        if not line or line[0] in "#;" or re.match(r"^\[[^\]=]*\]$", line):
            continue
        key, equals, value = line.partition("=")
        if not equals:
            raise MetadataParseError(f"line {line_no} has no '=' ({line!r})")
        pairs.append((key, ini_value(value)))
    return validate_metadata(pairs)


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


# ---------------------------------------------------------------------------
# Metadata mapping
# ---------------------------------------------------------------------------
def _text(value: Any) -> str:
    """
    A value of the metadata file as it is written: one line, without white
    space at its end, which ExifTool leaves out when it reads Make, Model or
    UserComment (the value would never read back as it was written).
    """
    if value is None:
        return ""
    return str(value).replace("\r\n", " ").replace("\r", " ").replace("\n", " ").rstrip()


def _shown(value: Any) -> str:
    """A tag's value as text, for people. Bytes that are not UTF-8 are taken for Latin."""
    return ", ".join(item if isinstance(item, str) else base64.b64decode(item["base64"]).decode("cp1252", "replace")
                     for item in _items(value))


def _keyword_key(text: str) -> str:
    """What makes two keywords the same one: letter case, spaces around it and the Unicode form do not count."""
    return unicodedata.normalize("NFC", text).strip().casefold()


def keyword_commands(
    snapshot: Dict[str, Any], film: str, tool_added: Dict[str, List[str]]
) -> List[Tuple[str, str, str, str]]:
    """
    The keyword commands of one image: the film is added to the IPTC keywords
    and to XMP-dc:Subject, each list on its own, if it is not there yet, and
    an earlier film name that this tool added to that list (tool_added: see
    tool_added_items) is taken out. Nothing else in a list is written, and
    nothing is copied from one list to the other.
    """
    commands: List[Tuple[str, str, str, str]] = []
    if not film:
        return commands
    for tag, field, name in (("XMP-dc:Subject", "-XMP-dc:Subject", "XMP Subject"),
                             ("IPTC:Keywords", "-IPTC:Keywords", "Keywords")):
        items = _items(snapshot.get(tag))
        shown = _shown(snapshot.get(tag))
        old = [item for item in tool_added.get(tag, []) if item != film and item in items]
        commands += [(field + "-=", shown, item, f"film (old name out of {name})") for item in old]
        if not any(isinstance(item, str) and item not in old and _keyword_key(item) == _keyword_key(film)
                   for item in items):
            commands.append((field + "+=", shown, film, f"film ({name})"))
    return commands


# The fields of the UserComment, in their order, and the keys they come from
# (the scanner comes from the file). Roll and Lab are new in 1.1.0-dev5.
_COMMENT_FIELDS = ("Roll", "Film", "Scanner", "Dev", "Lab", "Notes")
_COMMENT_KEYS = {"Roll": "roll", "Film": "film", "Dev": "dev", "Lab": "lab_no", "Notes": "notes"}


def parse_own_usercomment(text: str) -> Optional[Dict[str, str]]:
    """
    The fields of a UserComment that this tool wrote, or None if the text is
    not in its form: "Name: value" for some of _COMMENT_FIELDS, in this order,
    joined by " | ". Notes takes everything after it, so "Scanner:" or " | "
    in the notes is only text. "Roll: 12" alone could be anybody's note: a
    text with none of the other fields is not taken for this tool's (its own
    are still known from the backup).
    """
    fields: Dict[str, str] = {}
    names = _COMMENT_FIELDS
    rest: Optional[str] = text
    while rest is not None:
        name = next((n for n in names if rest.startswith(f"{n}: ")), None)
        if name is None:
            return None
        names = names[names.index(name) + 1:]
        rest = rest[len(name) + 2:]
        cut = min((rest.index(f" | {n}: ") for n in names if f" | {n}: " in rest), default=None)
        fields[name], rest = (rest, None) if cut is None else (rest[:cut], rest[cut + 3:])
    if "|" in fields.get("Film", "") or not set(fields) - {"Roll", "Lab"}:
        return None
    return fields


def usercomment_commands(
    metadata: Dict[str, Any],
    snapshot: Dict[str, Any],
    own: Dict[str, Any],
    changed_since: Dict[str, Any],
    camera_changes: bool,
    replace_foreign: bool,
    name: str,
    v100: Optional[Dict[str, Any]] = None,
) -> List[Tuple[str, str, str, str]]:
    """
    The UserComment of one image: roll, film, scanner, development, lab
    number and notes in one text (see parse_own_usercomment), built again at every run from the
    metadata file. The scanner is the one the comment already names, else the
    Make and Model that the camera of the metadata file replaces
    (camera_changes: in this run) or replaced. v100: the Make and Model from
    before the runs of v1.0.0 (v100_camera); a comment of this tool without a
    scanner then stays without one, if the scanner had left none. The text of
    another program is left, with a warning, unless replace_foreign.
    """
    tag = "ExifIFD:UserComment"
    present = snapshot.get(tag)
    fields = parse_own_usercomment(present) if isinstance(present, str) else None
    scanner = (fields or {}).get("Scanner", "")
    if not scanner and (camera_changes or "IFD0:Make" in own or "IFD0:Model" in own):
        first = v100 if v100 is not None and fields is not None else {**snapshot, **own}
        scanner = " ".join(_shown(first.get(t)) for t in ("IFD0:Make", "IFD0:Model")).strip()
    values = {field: _text(metadata.get(key)) for field, key in _COMMENT_KEYS.items()}
    values["Scanner"] = scanner
    wanted = " | ".join(f"{field}: {values[field]}" for field in _COMMENT_FIELDS if values[field])
    if not wanted or wanted == present:
        return []
    blank = present is None or (isinstance(present, str) and not present.strip(" \0\t\r\n"))
    if not (blank or tag in own or (fields is not None and tag not in changed_since) or replace_foreign):
        logger.warning(
            f"{name}: its UserComment {'was changed by another program after this tool wrote it' if tag in changed_since else 'is not from this tool'} "
            f"({_shown(present)[:80]!r}); left as it is. Use --replace-usercomment to replace it."
        )
        return []
    return [("-EXIF:UserComment", _shown(present), wanted, "comprehensive metadata")]


def roll_reference(roll: Any) -> str:
    """
    A roll number as the job identifier holds it: "Roll 0023" for 23,
    "Roll 0125-0126" for 125-126 (so that they sort), any other text as it is.
    """
    text = _text(roll).strip()
    if re.match(r"^\d+(-\d+)*$", text, re.ASCII):
        text = "-".join(part.zfill(4) for part in text.split("-"))
    return f"Roll {text}" if text else ""


# The keys that go into tags of their own: key -> (tag, the command that
# writes it). dc:rights has one text per language; only the default is ours.
TEXT_FIELDS: Dict[str, Tuple[Tuple[str, str], ...]] = {
    "roll": (("XMP-photoshop:TransmissionReference", "-XMP-photoshop:TransmissionReference"),
             ("IPTC:OriginalTransmissionReference", "-IPTC:OriginalTransmissionReference")),
    "headline": (("XMP-photoshop:Headline", "-XMP-photoshop:Headline"), ("IPTC:Headline", "-IPTC:Headline")),
    "author": (("IFD0:Artist", "-IFD0:Artist"), ("XMP-dc:Creator", "-XMP-dc:Creator"),
               ("IPTC:By-line", "-IPTC:By-line")),
    "copyright": (("IFD0:Copyright", "-IFD0:Copyright"), (_RIGHTS, _RIGHTS_FIELD),
                  ("IPTC:CopyrightNotice", "-IPTC:CopyrightNotice")),
}


def is_none(value: Any) -> bool:
    """author=none, copyright=none: this folder is left out of the one on the command line."""
    return _text(value).strip().lower() == "none"


def _is_blank_text(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip(" \0\t\r\n"))


def text_field_commands(
    metadata: Dict[str, Any], snapshot: Dict[str, Any], own: Dict[str, Any], name: str
) -> List[Tuple[str, str, str, str]]:
    """
    The commands for the roll, headline, author and copyright of one image.
    A field goes into all of its tags (EXIF, XMP, IPTC) with the same text,
    if each of them is blank, already has that text, or has one this tool
    wrote (own). If one of them has another program's text, the whole field
    is left, with a warning: half of it would make the file contradict itself.
    """
    commands: List[Tuple[str, str, str, str]] = []
    for key, places in TEXT_FIELDS.items():
        text = roll_reference(metadata.get(key)) if key == "roll" else _text(metadata.get(key))
        if key in ("author", "copyright") and is_none(text):
            if any(tag in own for tag, _ in places):
                logger.info(f"{name}: {key}=none, but an earlier run wrote one; it stays (--restore takes it out).")
            continue
        if not text.strip() or all(snapshot.get(tag) == text for tag, _ in places):
            continue
        foreign = [tag for tag, _ in places
                   if not _is_blank_text(snapshot.get(tag)) and snapshot[tag] != text and tag not in own]
        if key == "copyright":
            foreign += [tag for tag in snapshot if tag.startswith(_RIGHTS + "-")]
        if foreign:
            logger.warning(
                f"{name}: its {key} is not from this tool, or was changed since ("
                + ", ".join(f"{tag} {_shown(snapshot[tag])[:80]!r}" for tag in foreign)
                + "); left as it is, the one of the metadata file or the command line is not written."
            )
            continue
        commands += [(field, _shown(snapshot.get(tag)), text, key) for tag, field in places if snapshot.get(tag) != text]
    return commands


def v100_camera(img_path: Path) -> Optional[Dict[str, Any]]:
    """
    The Make and Model an image had before the runs of v1.0.0, from the
    backup that version kept in the roll folder (of the first run only).
    None if there is none, or it cannot be read.
    """
    try:
        data = json.loads((img_path.parent / BACKUP_DIR_NAME / f"{img_path.name}.exif-backup.json")
                          .read_text(encoding="utf-8"), parse_int=str, parse_float=str)
        tags = {tag: data[0].get("EXIF:" + tag.partition(":")[2]) for tag in ("IFD0:Make", "IFD0:Model")}
    except (OSError, ValueError, LookupError, AttributeError, TypeError):
        return None
    return {tag: {"base64": value[len("base64:"):]} if str(value).startswith("base64:") else value
            for tag, value in tags.items()}


def build_exif_commands(
    metadata: Dict[str, Any],
    snapshot: Dict[str, Any],
    tool_added: Optional[Dict[str, List[str]]] = None,
    own: Optional[Dict[str, Any]] = None,
    changed_since: Optional[Dict[str, Any]] = None,
    replace_usercomment: bool = False,
    name: str = "",
    v100: Optional[Dict[str, Any]] = None,
) -> List[Tuple[str, str, str, str]]:
    """
    Build a list of ExifTool commands from the metadata file: every field but
    the dates (see date_commands). snapshot: the file's tags, exactly as they
    are in it (read_tag_snapshot). tool_added: see keyword_commands. own,
    changed_since: see own_tags. v100: see usercomment_commands.
    Returns list of tuples: (exif_field, current_value, new_value, description)
    
    Logic:
    - Make/Model: overwritten with camera info from YAML (searchable in Lightroom);
      with a camera_make alone the scanner's Model is deleted ("Canon QSS-32_33"
      is no camera), unless another program set it after a run
    - UserComment, with the scanner info: see usercomment_commands
    """
    commands: List[Tuple[str, str, str, str]] = []

    # Capture old Make/Model before we potentially overwrite them
    old_make = _shown(snapshot.get("IFD0:Make"))
    old_model = _shown(snapshot.get("IFD0:Model"))
    
    # Determine if we are ACTUALLY overwriting Make/Model this run
    camera_make = _text(metadata.get("camera_make"))
    camera_model = _text(metadata.get("camera_model"))
    make_will_change = bool(camera_make and camera_make != snapshot.get("IFD0:Make"))
    model_will_change = bool(camera_model and camera_model != snapshot.get("IFD0:Model"))
    model_goes = bool(camera_make and not camera_model and snapshot.get("IFD0:Model") is not None)
    if model_goes and "IFD0:Model" in (changed_since or {}):
        logger.warning(f"{name}: its Model ({old_model!r}) was set by another program after this tool wrote the "
                       "file; left as it is, though the metadata file has a camera_make and no camera_model.")
        model_goes = False
    
    # --- camera_make -> EXIF:Make ---
    if make_will_change:
        commands.append(("-EXIF:Make", old_make, camera_make, "camera_make"))
    
    # --- camera_model -> EXIF:Model ---
    if model_will_change:
        commands.append(("-EXIF:Model", old_model, camera_model, "camera_model"))
    elif model_goes:
        # Only IFD0's: the pages of a TIFF may have their own.
        commands.append(("-IFD0:Model=", old_model, "", "camera_make without a model (the scanner's goes)"))

    # --- iso -> EXIF:ISO ---
    iso = iso_value(metadata.get("iso"))
    current_iso = _shown(snapshot.get("ExifIFD:ISO"))
    if iso is not None and str(iso) != current_iso:
        commands.append(("-EXIF:ISO", current_iso, str(iso), "iso"))

    # --- lens -> EXIF:LensModel ---
    lens = _text(metadata.get("lens"))
    if lens and lens != snapshot.get("ExifIFD:LensModel"):
        commands.append(("-EXIF:LensModel", _shown(snapshot.get("ExifIFD:LensModel")), lens, "lens"))

    commands += usercomment_commands(metadata, snapshot, own or {}, changed_since or {},
                                     make_will_change or model_will_change or model_goes, replace_usercomment, name,
                                     v100)
    commands += keyword_commands(snapshot, _text(metadata.get("film")), tool_added or {})
    commands += text_field_commands(metadata, snapshot, own or {}, name)
    return commands


class DateRefused(Exception):
    """The dates of a file are in a state the date rules do not cover; it must not be written."""


# The date tags, by the name they have in the snapshot.
_DTO, _CREATE = "ExifIFD:DateTimeOriginal", "ExifIFD:CreateDate"
_SUBSEC_O, _OFFSET_O = "ExifIFD:SubSecTimeOriginal", "ExifIFD:OffsetTimeOriginal"
_SUBSEC_D, _OFFSET_D = "ExifIFD:SubSecTimeDigitized", "ExifIFD:OffsetTimeDigitized"
_XMP_DTD = "XMP-exif:DateTimeDigitized"
_XMP_DATE_COPIES = ("XMP-exif:DateTimeOriginal", "XMP-photoshop:DateCreated")
_IPTC_DATE = "IPTC:DateCreated"  # a day; its time is another tag, never written (ExifTool adds a time zone to it)
_EXIF_DATE_NAMES = {t.partition(":")[2] for t in (_DTO, _CREATE, _SUBSEC_O, _OFFSET_O, _SUBSEC_D, _OFFSET_D)}


def date_commands(
    snapshot: Dict[str, Any],
    own: Dict[str, Any],
    changed_since: Dict[str, Any],
    metadata: Dict[str, Any],
    index: int,
    cleanup_xmp_dtd: bool = False,
    name: str = "",
    count: int = 1,
    edited: Sequence[str] = (),
) -> List[Tuple[str, str, str, str]]:
    """
    The date commands of one image (tuples as in build_exif_commands).

    The file is a scan, so the roll's date goes into DateTimeOriginal
    whatever the scanner left there; index gives the frame its second (see
    frame_datetime), count is the number of images in the folder. own /
    changed_since say which values this tool wrote (own_tags). In this order:

    - the metadata file has no date (or date_precision: unknown): no date tag
      is touched (scan_date apart);
    - the date is already there: nothing to write;
    - a blank date (is_blank_date): replaced, and never moved anywhere;
    - a date this tool wrote: kept if it is the same day and the metadata
      file gives no time (a frame added to the roll later must not rewrite
      the others), else replaced;
    - a date this tool wrote and another program changed: left, with a warning;
    - a date in the form this tool gives to a frame of this very day, which
      the backup does not know (is_frame_date: a roll written by v1.0.0, a
      folder moved away from its backups): taken for the tool's own. With a
      fraction of a second or a time zone it is not: this tool writes none;
    - any other date: replaced, and moved to CreateDate and
      XMP-exif:DateTimeDigitized if neither has a date and there is no
      scan_date;
    - any other text: DateRefused.

    Whenever DateTimeOriginal then holds the tool's date, what would
    contradict it goes too: its fraction of a second and time zone are
    deleted (moved, if the date is moved), and the XMP copies of the date are
    set to it where the file has them, and so is the day in IPTC:DateCreated.
    A real day there that this tool did not write (SilverFast's day of the
    scan) moves to CreateDate as well, if that has no date yet and nothing
    else moves there. In the same way a new CreateDate does
    not keep the fraction and the time zone of the old one. Those that
    another program changed after a run (edited: see edited_companions) are
    left, with a warning. A blank fraction or time zone says nothing and is
    left alone (ExifTool could not put a blank fraction back).
    """
    commands: List[Tuple[str, str, str, str]] = []
    kept: List[str] = []  # the edited ones this run would have changed

    def put(tag: str, value: Optional[str], description: str) -> None:
        """Write a tag, or delete it (None), unless it already is so."""
        current = snapshot.get(tag)
        if current != value and tag in edited:
            kept.append(tag)
        elif current != value:
            field = "-" + tag.replace("ExifIFD:", "EXIF:") + ("=" if value is None else "")
            commands.append((field, "" if current is None else str(current), value or "", description))

    def filled(tag: str) -> str:
        """A fraction or a time zone, "" if it is blank."""
        text = str(snapshot.get(tag) or "")
        return text if re.search(r"[0-9A-Za-z]", text) else ""

    def drop(tag: str, description: str) -> None:
        if filled(tag):
            put(tag, None, description)

    date_raw = str(metadata.get("date") or "")
    if str(metadata.get("date_precision") or "").strip().lower() == "unknown":
        date_raw = ""
    scan_date = str(metadata.get("scan_date") or "")
    scan_wanted = exif_datetime_of(scan_date) if scan_date else ""
    if date_raw or scan_date:
        elsewhere = sorted(
            t for t in snapshot
            if t.partition(":")[2] in _EXIF_DATE_NAMES and not t.startswith(("ExifIFD:", "XMP-", "IPTC"))
        )
        if elsewhere:
            raise DateRefused(f"it has {', '.join(elsewhere)}: an EXIF date outside the ExifIFD, where this "
                              "tool does not look for the file's own date")

    present = snapshot.get(_DTO)
    result: Optional[str] = None  # the tool's date, if DateTimeOriginal holds it after this run
    moved: Optional[Tuple[str, str]] = None  # the date to move to CreateDate
    moved_from = _DTO

    def replaced(value: Any, tag: str) -> Optional[Tuple[str, str]]:
        """
        A real date in tag that the roll's date replaces: what moves to
        CreateDate, or None if the file already has a date of the scan (in
        CreateDate, else in its XMP copy) or gets one from the metadata file.
        """
        old = _old_date(value)
        holder = _XMP_DTD if is_blank_date(snapshot.get(_CREATE)) and not cleanup_xmp_dtd else _CREATE
        scanned = scan_wanted if scan_date else snapshot.get(holder)
        if old is None:
            return None
        if scan_date:
            if not (_says_date(value, scanned) or _says_date(scanned, old[0])):
                logger.info(f"{name}: {tag.replace('ExifIFD:', '')} ({value}) is replaced; the metadata file gives "
                            f"the scan_date {scanned}, so the old date is only in the backup.")
            return None
        if is_blank_date(scanned) or (holder == _XMP_DTD and _says_date(scanned, old[0])):
            return old
        if not (_says_date(value, scanned) or _says_date(scanned, old[0])):
            logger.info(
                f"{name}: {tag.replace('ExifIFD:', '')} ({value}) is replaced; {holder.replace('ExifIFD:', '')} "
                f"already holds {scanned} and is kept, so the old date is only in the backup."
            )
        return None

    if date_raw:
        wanted = frame_datetime(date_raw, index)
        if present == wanted or is_blank_date(present):
            result = wanted
        elif _DTO in own or (_DTO not in changed_since and is_frame_date(present, wanted, count)
                             and not filled(_SUBSEC_O) and not filled(_OFFSET_O)):
            result = present if present[:10] == wanted[:10] and not has_time(date_raw) else wanted
            if _DTO not in own and result != present:
                logger.info(f"{name}: DateTimeOriginal ({present}) is taken for the date an earlier run gave this "
                            f"frame, though the backup does not know it; replaced by {result}, so it is only in the "
                            "backup.")
        elif _DTO in changed_since:
            logger.warning(
                f"{name}: DateTimeOriginal was changed by another program after this tool wrote it "
                f"(now {present!r}, the tool wrote {changed_since[_DTO]!r}); left as it is, "
                f"{wanted} is not written."
            )
        else:
            if _old_date(present) is None:
                raise DateRefused(f"its DateTimeOriginal is neither a date nor blank ({present!r})")
            result = wanted
            moved = replaced(present, _DTO)
        day = snapshot.get(_IPTC_DATE)
        if (result is not None and moved is None and _IPTC_DATE not in own and _IPTC_DATE not in edited
                and day != result[:10] and not _says_date(day, present)):  # a copy of the file's date is no scan date
            moved, moved_from = replaced(day, _IPTC_DATE), _IPTC_DATE
        put(_DTO, result if result is not None else present, "date")
        if result is not None:
            gone = [f"{t.partition(':')[2]} ({snapshot[t]})" for t in (_SUBSEC_O, _OFFSET_O)
                    if filled(t) and t not in edited]
            if gone and not (moved and moved_from == _DTO):
                logger.info(f"{name}: {' and '.join(gone)} belonged to the old date and is deleted; only in the backup.")
            drop(_SUBSEC_O, "date (fraction of the old date)")
            drop(_OFFSET_O, "date (time zone of the old date)")

    if scan_date:
        wanted = scan_wanted
        later = [t for t in (_CREATE, _XMP_DTD)
                 if t in changed_since and not is_blank_date(snapshot.get(t)) and snapshot.get(t) != wanted]
        if later:
            logger.warning(
                f"{name}: {', '.join(later)} was changed by another program after this tool wrote it "
                f"(now {', '.join(repr(snapshot.get(t)) for t in later)}); left as it is, the scan_date "
                f"{wanted} is not written."
            )
        else:
            put(_CREATE, wanted, "scan_date")
            put(_XMP_DTD, wanted, "scan_date (XMP sync)")
            drop(_SUBSEC_D, "scan_date (fraction of the old one)")
            drop(_OFFSET_D, "scan_date (time zone of the old one)")
    elif moved:
        put(_CREATE, moved[0], f"scan_date (moved from {moved_from.replace('ExifIFD:', '')})")
        subsec, offset = (filled(_SUBSEC_O), filled(_OFFSET_O)) if moved_from == _DTO else ("", "")
        if subsec:
            put(_SUBSEC_D, subsec, "scan_date (its fraction)")
        else:
            drop(_SUBSEC_D, "scan_date (fraction of the old one)")
        if offset:
            if not re.match(r"^[+-]\d{2}:\d{2}$", offset):
                raise DateRefused(f"its OffsetTimeOriginal is not a time zone ({offset!r})")
            put(_OFFSET_D, offset, "scan_date (its time zone)")
        else:
            drop(_OFFSET_D, "scan_date (time zone of the old one)")
        if not cleanup_xmp_dtd and is_blank_date(snapshot.get(_XMP_DTD)):
            put(_XMP_DTD, moved[1], "scan_date (XMP sync)")
    # A destructive command-line flag; never read from the metadata file. With
    # a scan_date the tag is the scan_date's.
    if cleanup_xmp_dtd and not scan_date and snapshot.get(_XMP_DTD):
        put(_XMP_DTD, None, "cleanup legacy XMP DateTimeDigitized")

    if result is not None:
        for tag in _XMP_DATE_COPIES:
            if tag in snapshot:
                put(tag, result, "date (XMP copy)")
        if _IPTC_DATE in snapshot:
            put(_IPTC_DATE, result[:10], "date (IPTC copy)")
    if kept:
        logger.warning(
            f"{name}: {', '.join(f'{t} ({snapshot[t]!r})' for t in kept)} was set by another program after "
            f"this tool dated the file; left as it is{f', {result} is not written there' if result else ''}."
        )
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
        ["-X", "-a", "-G1", "-n", "-b", *[f"-{t}" for t in tags], _abs(image_path)],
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


class LayoutError(Exception):
    """The structure of a file's metadata blocks cannot be read."""


class LayoutRefused(LayoutError):
    """
    The structure can be read, but ExifTool would write into a block that
    its own reader (and so the backup and the check after the write) does
    not see. The message says which, in full.
    """


def layout_error_text(exc: LayoutError) -> str:
    """Why a file is not written, from a LayoutError of metadata_layout."""
    if isinstance(exc, LayoutRefused):
        return str(exc)
    return f"the structure of its metadata blocks cannot be read ({exc})"


# TIFF tags that hold (or point to) a metadata block.
_TIFF_EXIF, _TIFF_XMP, _TIFF_IPTC, _TIFF_IRB, _TIFF_SUBIFDS = 34665, 700, 33723, 34377, 330
_TIFF_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8,
                    13: 4, 16: 8, 17: 8, 18: 8}
_XMP_SIGNATURE = b"http://ns.adobe.com/xap/1.0/\x00"
_XMP_EXT_SIGNATURE = b"http://ns.adobe.com/xmp/extension/\x00"
_PHOTOSHOP_SIGNATURE = b"Photoshop 3.0\x00"
_PHOTOSHOP_OLD_SIGNATURE = b"Adobe_Photoshop2.5:"


def iptc_damage(data: bytes) -> Optional[str]:
    """
    Why an IPTC block's datasets do not cover it exactly (None if they do):
    each is 0x1C, record, dataset, a 2-byte length (or its extended form:
    0x8000 + the number of length bytes that follow) and that many bytes.
    NUL padding is allowed only after the last complete dataset. ExifTool's
    reader stops at the first damaged dataset and shows nothing after it
    (often no IPTC tag at all), while its writer still adds the run's
    keywords: they would land where the backup never saw them.
    """
    q = 0
    while q < len(data):
        if not data[q:].strip(b"\x00"):
            return None  # padding after the last dataset
        if data[q] != 0x1C or q + 5 > len(data):
            return f"no IPTC dataset at byte {q}"
        n = struct.unpack(">H", data[q + 3:q + 5])[0]
        q += 5
        if n & 0x8000:
            k = n & 0x7FFF
            if k > 4 or q + k > len(data):
                return f"a damaged extended dataset length at byte {q - 5}"
            n, q = int.from_bytes(data[q:q + k], "big"), q + k
        if q + n > len(data):
            return f"a dataset at byte {q - 5} runs past the end of the block"
        q += n
    return None


def iptc_datasets(data: bytes) -> List[Tuple[int, int, bytes]]:
    """(record, dataset number, value) of every dataset of an undamaged IPTC block (iptc_damage)."""
    out = []
    q = 0
    while q + 5 <= len(data) and data[q] == 0x1C:
        record, number, n = data[q + 1], data[q + 2], struct.unpack(">H", data[q + 3:q + 5])[0]
        q += 5
        if n & 0x8000:
            k = n & 0x7FFF
            n, q = int.from_bytes(data[q:q + k], "big"), q + k
        out.append((record, number, data[q:q + n]))
        q += n
    return out


# What an IPTC block says about its text (iptc_text_state).
IPTC_NONE, IPTC_UTF8, IPTC_ASCII, IPTC_OTHER = "none", "utf8", "ascii-unmarked", "other"


def iptc_text_state(block: Optional[bytes]) -> str:
    """
    How a file's IPTC block holds text: IPTC_NONE (no block, or an empty
    one), IPTC_UTF8 (marked as UTF-8 before its first text), IPTC_ASCII (no
    mark, and every byte is ASCII, so it reads the same with or without one),
    IPTC_OTHER (another mark, or none and bytes that are not ASCII: ExifTool
    takes them for Latin, whatever they are).
    """
    datasets = iptc_datasets(block or b"")
    if not datasets:
        return IPTC_NONE
    marks = [i for i, (record, number, _) in enumerate(datasets) if (record, number) == (1, 90)]
    if marks:
        first_text = next((i for i, (record, _, _) in enumerate(datasets) if record != 1), len(datasets))
        utf8 = all(datasets[i][2] == b"\x1b%G" and i < first_text for i in marks)
        return IPTC_UTF8 if utf8 else IPTC_OTHER
    return IPTC_ASCII if all(value.isascii() for _, _, value in datasets) else IPTC_OTHER


_IPTC_MARK = "-IPTC:CodedCharacterSet"
IPTC_MARK_TAG, IPTC_KEYWORDS_TAG = "IPTC:CodedCharacterSet", "IPTC:Keywords"


def iptc_mark_commands(state: str, commands: List[Tuple[str, str, str, str]]) -> List[Tuple[str, str, str, str]]:
    """
    The command that marks the IPTC block as UTF-8, if these commands need
    it: for a new block, and for text that is not ASCII in a block that is
    all ASCII and has no mark. A mark on any other block would change how
    the text already in it reads.
    """
    text = [value for field, _, value, _ in commands if _writes_iptc_text(field)]
    if text and (state == IPTC_NONE or (state == IPTC_ASCII and not all(value.isascii() for value in text))):
        return [(_IPTC_MARK, "", "UTF8", "IPTC text is UTF-8")]
    return []


# The IPTC tags that hold this tool's text, with their record and number in the block.
_IPTC_TEXT = {
    IPTC_KEYWORDS_TAG: (2, 25), "IPTC:By-line": (2, 80), "IPTC:OriginalTransmissionReference": (2, 103),
    "IPTC:Headline": (2, 105), "IPTC:CopyrightNotice": (2, 116),
}


def _writes_iptc_text(field: str) -> bool:
    return field[1:].rstrip("+=") in _IPTC_TEXT and not field.endswith("-=")


def iptc_text_problem(state: str, commands: List[Tuple[str, str, str, str]]) -> Optional[str]:
    """
    Why these commands must not be written into an IPTC block in this state
    (None if they may): text that is not ASCII needs a block that is, or can
    be, marked as UTF-8 (ExifTool would write "?" or Latin bytes), and only
    a new or an all-ASCII block can get the mark.
    """
    marked = any(field == _IPTC_MARK for field, _, _, _ in commands)
    if marked and state not in (IPTC_NONE, IPTC_ASCII):
        return "another program changed its IPTC block after this run analysed it; run again"
    if state == IPTC_UTF8 or marked:
        return None
    fields = [description for field, _, value, description in commands if _writes_iptc_text(field) and not value.isascii()]
    if not fields:
        return None
    return ("its IPTC block is not marked as UTF-8 and holds other text (Latin, Shift-JIS...), so what is not plain "
            f"ASCII in the {', '.join(fields)} cannot be written into it without garbling one of them")


def _check_iptc(data: bytes, where: str) -> None:
    damage = iptc_damage(data)
    if damage:
        raise LayoutRefused(
            f"its IPTC block {where} is damaged ({damage}): ExifTool does not read all of it, but "
            "would write the keywords into it, where the backup never saw them"
        )


# Photoshop record types other than '8BIM'. ExifTool's reader reads past
# them, but its writer takes one that follows an '8BIM' record for the same
# kind of block as that record (an IPTC block after the IPTC resource) and
# writes the run's keywords into it, where no reader sees them.
_RARE_IRB_TYPES = (b"PHUT", b"AgHg", b"DCSR", b"MeSa")


def _irb_resources(data: bytes, where: str = "") -> List[Tuple[int, bytes]]:
    """
    Every resource of a Photoshop block, in order: (id, data). Every one of
    them, not the first of each id: a second IPTC resource (0x0404) is a
    second IPTC block (ExifTool's IPTC2, IPTC3...). Only an '8BIM' record
    holds IPTC or XMP; any other type ends the block (ExifTool's writer
    refuses the file then), but the rare 'PHUT', 'DCSR', 'AgHg' and 'MeSa'
    records are refused (LayoutRefused, see _RARE_IRB_TYPES). Every IPTC
    resource's datasets must cover it (iptc_damage).
    """
    out: List[Tuple[int, bytes]] = []
    q = 0
    while q + 12 <= len(data) and data[q:q + 4] in (b"8BIM", *_RARE_IRB_TYPES):
        if data[q:q + 4] != b"8BIM":
            raise LayoutRefused(
                f"its Photoshop block{where} has a '{data[q:q + 4].decode('ascii')}' record (ExifTool "
                "would write IPTC into it, where no reader sees it)"
            )
        rid = struct.unpack(">H", data[q + 4:q + 6])[0]
        name_len = data[q + 6]
        q2 = q + 6 + ((name_len + 2) & ~1)
        if q2 + 4 > len(data):
            raise LayoutError("damaged Photoshop block")
        size = struct.unpack(">I", data[q2:q2 + 4])[0]
        if q2 + 4 + size > len(data):
            raise LayoutError("damaged Photoshop block")
        body = data[q2 + 4:q2 + 4 + size]
        if rid == 0x0404:
            _check_iptc(body, f"in the Photoshop block{where}")
        out.append((rid, body))
        q = q2 + 4 + size + (size & 1)
    return out


def _tiff_layout(f: Any, head: bytes, iptc: List[bytes]) -> List[Tuple[str, str]]:
    """
    (where, block) of every metadata block of a TIFF: IFD0, IFD1... (the
    pages) and their SubIFDs. The bytes of every IPTC block of an IFD are
    added to iptc.
    """
    e = "<" if head[:2] == b"II" else ">"
    magic = struct.unpack(e + "H", head[2:4])[0]
    if magic == 42:
        first = struct.unpack(e + "I", head[4:8])[0]
        count_fmt, entry_size, off_fmt = "H", 12, "I"
    elif magic == 43:  # BigTIFF
        first = struct.unpack(e + "Q", head[8:16])[0]
        count_fmt, entry_size, off_fmt = "Q", 20, "Q"
    else:
        raise LayoutError("not a TIFF")
    count_size, off_size = struct.calcsize(count_fmt), struct.calcsize(off_fmt)
    blocks: List[Tuple[str, str]] = []
    seen: set = set()

    def value_of(entry: bytes) -> Tuple[int, int, bytes]:
        typ = struct.unpack(e + "H", entry[2:4])[0]
        count = struct.unpack(e + off_fmt, entry[4:4 + off_size])[0]
        size = _TIFF_TYPE_SIZES.get(typ, 1) * count
        field = entry[4 + off_size:]
        if size <= len(field):
            return typ, count, field[:size]
        if size > 64 * 1024 * 1024:
            raise LayoutError("implausible tag size")
        offset = struct.unpack(e + off_fmt, field)[0]
        here = f.tell()
        f.seek(offset)
        data = f.read(size)
        f.seek(here)
        if len(data) < size:
            raise LayoutError("tag value past the end of the file")
        return typ, count, data

    def read_ifd(offset: int, where: str, depth: int) -> int:
        if offset in seen or len(seen) > 10000:
            raise LayoutError("IFD loop")
        seen.add(offset)
        f.seek(offset)
        raw = f.read(count_size)
        if len(raw) < count_size:
            raise LayoutError("IFD past the end of the file")
        n = struct.unpack(e + count_fmt, raw)[0]
        table = f.read(n * entry_size)
        nxt = f.read(off_size)
        if len(table) < n * entry_size or len(nxt) < off_size:
            raise LayoutError("IFD past the end of the file")
        tags: Dict[int, Tuple[int, int, bytes]] = {}
        for i in range(n):
            entry = table[i * entry_size:(i + 1) * entry_size]
            tag = struct.unpack(e + "H", entry[:2])[0]
            if tag in (_TIFF_EXIF, _TIFF_XMP) and tag not in tags:
                tags[tag] = (0, 0, b"")  # only where it is matters
            elif tag in (_TIFF_IPTC, _TIFF_IRB, _TIFF_SUBIFDS) and tag not in tags:
                tags[tag] = value_of(entry)
        if _TIFF_EXIF in tags:
            blocks.append((where, "EXIF"))
        if _TIFF_XMP in tags:
            blocks.append((where, "XMP"))
        if _TIFF_IPTC in tags:
            _check_iptc(tags[_TIFF_IPTC][2], f"in {where}")
            blocks.append((where, "IPTC"))
            iptc.append(tags[_TIFF_IPTC][2])
        if _TIFF_IRB in tags:
            resources = _irb_resources(tags[_TIFF_IRB][2], f" of {where}")
            for rid, data in resources:
                if rid == 0x0424:
                    blocks.append((where, "IRB-XMP"))
            ifd_iptc = tags.get(_TIFF_IPTC, (0, 0, b""))[2].rstrip(b"\x00")
            for rid, data in resources:
                if rid == 0x0404:
                    # The same IPTC block twice: in the IFD (tag 33723) and in
                    # the Photoshop block (Photoshop writes TIFFs so). ExifTool
                    # writes IPTC into both, so the copy keeps following the
                    # IFD's block. Every IPTC resource is one entry: a second
                    # one is refused (layout_problem).
                    same = bool(ifd_iptc) and data.rstrip(b"\x00") == ifd_iptc
                    blocks.append((where, "IRB-IPTC-copy" if same else "IRB-IPTC"))
        if _TIFF_SUBIFDS in tags and depth < 4:
            typ, count, data = tags[_TIFF_SUBIFDS]
            fmt = e + ("Q" if typ in (16, 18) else "I") * count
            if typ in (4, 13, 16, 18) and struct.calcsize(fmt) == len(data):
                for k, sub in enumerate(struct.unpack(fmt, data)):
                    if sub:
                        read_ifd(sub, f"{where}.SubIFD{k}", depth + 1)
        return struct.unpack(e + off_fmt, nxt)[0]

    offset, page = first, 0
    while offset:
        offset = read_ifd(offset, f"IFD{page}", 0)
        page += 1
    return blocks


def _jpeg_layout(f: Any, iptc: List[bytes], exif: Optional[List[bytes]] = None) -> List[Tuple[str, str]]:
    """
    (where, block) of every metadata block of a JPEG, up to the image data.
    The bytes of every IPTC block are added to iptc, those of every EXIF
    segment (from its TIFF header on) to exif.
    """
    blocks: List[Tuple[str, str]] = []
    photoshop = b""
    f.seek(2)
    while True:
        byte = f.read(1)
        while byte and byte != b"\xff":
            byte = f.read(1)  # bytes between segments: skipped, as ExifTool does
        if not byte:
            break
        marker = f.read(1)
        while marker == b"\xff":
            marker = f.read(1)
        if not marker:
            break
        m = marker[0]
        if m in (0x01, *range(0xD0, 0xD8)):
            continue
        if m in (0xD9, 0xDA):  # end of image, start of scan
            break
        raw = f.read(2)
        if len(raw) < 2:
            raise LayoutError("damaged JPEG segment list")
        length = struct.unpack(">H", raw)[0]
        data = f.read(length - 2)
        if len(data) < length - 2:
            raise LayoutError("JPEG segment past the end of the file")
        if m == 0xE1 and data.startswith(b"Exif\x00"):
            blocks.append(("APP1", "EXIF"))
            if exif is not None:
                exif.append(data[6:])
        elif m == 0xE1 and data.startswith(_XMP_SIGNATURE):
            blocks.append(("APP1", "XMP"))
        elif m == 0xE1 and data.startswith(_XMP_EXT_SIGNATURE):
            blocks.append(("APP1", "XMP-extension"))
        elif m == 0xED and data.startswith(_PHOTOSHOP_SIGNATURE):
            photoshop += data[len(_PHOTOSHOP_SIGNATURE):]  # ExifTool joins APP13 segments too
        elif m == 0xED and data.startswith(_PHOTOSHOP_OLD_SIGNATURE):
            # ExifTool's reader joins it with a "Photoshop 3.0" segment after
            # it and then reads no IPTC at all; its writer still writes the
            # keywords into that segment's IPTC block.
            raise LayoutRefused(
                "it has an old 'Adobe_Photoshop2.5' (APP13) segment (ExifTool does not read the IPTC "
                "next to it, but would write the keywords there, where the backup never saw them)"
            )
    if photoshop:
        # One entry per resource: two IPTC resources (in one APP13 segment or
        # in two) are two IPTC blocks, which layout_problem refuses.
        for rid, body in _irb_resources(photoshop, " (APP13)"):
            if rid == 0x0404:
                blocks.append(("APP13", "IPTC"))
                iptc.append(body)
            elif rid == 0x0424:
                blocks.append(("APP13", "IRB-XMP"))
    return blocks


def metadata_layout(path: Path, iptc: Optional[List[bytes]] = None) -> Tuple[str, List[Tuple[str, str]]]:
    """
    Where a file's EXIF, XMP and IPTC blocks are, read from its own structure
    (ExifTool's JSON cannot tell): ("tiff" | "jpeg" | "", [(where, block)...]).
    A TIFF: every IFD of the main chain (IFD0 = page 1, IFD1...) and their
    SubIFDs, with EXIF (tag 34665), XMP (700), IPTC (33723) and the IPTC and
    XMP inside a Photoshop block (34377). A JPEG: its APP1 and APP13 segments.
    The bytes of the IPTC blocks are added to iptc, if given: a file in a
    shape that layout_problem accepts has at most one. Raises LayoutError if the structure cannot be read, LayoutRefused (a
    LayoutError) if it holds a block ExifTool would write but not read back,
    OSError if the file cannot be read.
    """
    iptc = [] if iptc is None else iptc
    with open(path, "rb") as f:
        head = f.read(16)
        if head[:4] in (b"II+\0", b"MM\0+"):
            raise LayoutRefused("it is a BigTIFF, which ExifTool cannot write")
        if head[:2] in (b"II", b"MM") and len(head) >= 8:
            try:
                return "tiff", _tiff_layout(f, head, iptc)
            except struct.error as exc:
                raise LayoutError(str(exc))
        if head[:2] == b"\xff\xd8":
            try:
                return "jpeg", _jpeg_layout(f, iptc)
            except struct.error as exc:
                raise LayoutError(str(exc))
        return "", []


# Where an IFD points to another one, or to data: these change whenever the
# file is laid out again.
_SUB_IFDS = {34665: "Exif", 34853: "GPS", 40965: "Interop", _TIFF_SUBIFDS: "SubIFD"}
_OFFSET_TAGS = {*_SUB_IFDS, 273, 288, 324, 513}  # StripOffsets, FreeOffsets, TileOffsets, a thumbnail's


def tiff_entries(f: Any) -> Dict[Tuple[str, int], Tuple[int, int, bytes]]:
    """
    Every tag of every IFD of a TIFF (or of a JPEG's EXIF segment), read from
    its own structure: (IFD, tag number) -> (type, count, the bytes of its
    value). Raises LayoutError or struct.error if it cannot be read.
    """
    f.seek(0)
    head = f.read(8)
    if head[:4] not in (b"II*\0", b"MM\0*"):
        raise LayoutError("not a TIFF")
    e = "<" if head[:2] == b"II" else ">"
    out: Dict[Tuple[str, int], Tuple[int, int, bytes]] = {}
    seen: set = set()

    def read_ifd(offset: int, where: str) -> int:
        if offset in seen:
            raise LayoutError("IFD loop")
        seen.add(offset)
        f.seek(offset)
        n = struct.unpack(e + "H", f.read(2))[0]
        table, after = f.read(12 * n), f.read(4)
        for i in range(n):
            tag, typ, count = struct.unpack(e + "HHI", table[12 * i:12 * i + 8])
            field, size = table[12 * i + 8:12 * i + 12], _TIFF_TYPE_SIZES.get(typ, 1) * count
            if size > 64 * 1024 * 1024:
                raise LayoutError("implausible tag size")
            if size > 4:
                f.seek(struct.unpack(e + "I", field)[0])
            value = f.read(size) if size > 4 else field[:size]
            out[(where, tag)] = (typ, count, value)
            if tag in _SUB_IFDS and typ in (4, 13):
                for k, sub in enumerate(struct.unpack(f"{e}{count}I", value)):
                    read_ifd(sub, f"{where}.{_SUB_IFDS[tag]}{k if tag == _TIFF_SUBIFDS else ''}")
        return struct.unpack(e + "I", after)[0]

    offset, page = struct.unpack(e + "I", head[4:])[0], 0
    while offset:
        offset, page = read_ifd(offset, f"IFD{page}"), page + 1
    return out


@contextlib.contextmanager
def _exif_source(path: Path):
    """The open file that holds the EXIF directories of an image, from their TIFF header on; None without any."""
    with open(path, "rb") as f:
        if f.read(2) != b"\xff\xd8":
            yield f
            return
        exif: List[bytes] = []
        _jpeg_layout(f, [], exif)
        yield io.BytesIO(exif[0]) if exif else None


def maker_note(path: Path, where: str = "IFD0.Exif") -> Optional[bytes]:
    """The bytes of a file's maker note, None if it has none (or its EXIF cannot be read)."""
    try:
        with _exif_source(path) as source:
            return None if source is None else tiff_entries(source).get((where, 0x927C), (0, 0, None))[2]
    except (LayoutError, struct.error, OSError):
        return None


# ---------------------------------------------------------------------------
# What ExifTool will refuse to write, as far as reading tells
# ---------------------------------------------------------------------------
def name_problem(path: Path) -> Optional[str]:
    """Why ExifTool will not write this file for what its name says it is (None if it is that)."""
    with open(path, "rb") as f:
        head = f.read(12)
    starts = ((b"\xff\xd8", "a JPEG"), (b"II*\0", "a TIFF"), (b"MM\0*", "a TIFF"), (b"\x89PNG", "a PNG"),
              (b"GIF8", "a GIF"), (b"RIFF", "a WebP"))
    found = next((kind for start, kind in starts if head.startswith(start)), "something else")
    named = "a TIFF" if path.suffix.lower() in (".tif", ".tiff") else "a JPEG"
    return None if found == named else f"it is not {named}, as its name says, but {found}"


def exif_damage(f: Any) -> Optional[str]:
    """
    What in the directories of a TIFF (or of a JPEG's EXIF segment) makes
    ExifTool refuse to write the file, None if nothing here does. The rules
    are those of its writer (WriteExif.pl): a directory or a value outside
    the file, a value over its own directory, an unknown type, two entries
    for one tag. Its reader passes over all of them.
    """
    size = f.seek(0, os.SEEK_END)
    f.seek(0)
    head = f.read(8)
    if head[:4] not in (b"II*\0", b"MM\0*"):
        return None
    e = "<" if head[:2] == b"II" else ">"
    todo: List[Tuple[str, int, bool]] = [("IFD0", struct.unpack(e + "I", head[4:])[0], True)]
    seen: set = set()
    while todo:
        where, offset, chain = todo.pop()
        if offset in seen:
            continue
        seen.add(offset)
        f.seek(offset)
        count = f.read(2)
        n = struct.unpack(e + "H", count)[0] if len(count) == 2 else 0
        table = f.read(12 * n)
        if len(count) < 2 or len(table) < 12 * n:
            return f"its {where} runs past the end"
        after, end, tags = f.read(4), offset + 2 + 12 * n, set()
        for i in range(n):
            tag, typ, items = struct.unpack(e + "HHI", table[12 * i:12 * i + 8])
            if typ == 0 and items == 0 and i:
                continue  # an empty entry, which ExifTool drops
            name = f"tag 0x{tag:04x} of its {where}"
            if typ not in range(1, 14) and typ != 129:
                return f"{name} has an unknown type ({typ})"
            if tag in tags:
                return f"it has two entries for {name}"
            tags.add(tag)
            length, field = items * _TIFF_TYPE_SIZES.get(typ, 1), table[12 * i + 8:12 * i + 12]
            at = struct.unpack(e + "I", field)[0]
            if length > 4 and tag != 0xC519:  # a Hasselblad's own, whose size ExifTool knows to be wrong
                if at + length > size:
                    return f"the value of {name} runs past the end"
                if at < 8 or (at < end and at + length > offset):
                    return f"the value of {name} lies over the directory itself"
            if tag in _SUB_IFDS:
                if typ not in (1, 3, 4, 6, 8, 9, 13):
                    return f"{name} is no pointer"
                if typ in (4, 13):
                    subs = [at]
                    if length > 4:
                        here = f.tell()
                        f.seek(at)
                        subs = list(struct.unpack(f"{e}{items}I", f.read(length)))
                        f.seek(here)
                    todo += [(f"{where}.{_SUB_IFDS[tag]}{k if len(subs) > 1 else ''}", sub, False)
                             for k, sub in enumerate(subs) if items]
        following = struct.unpack(e + "I", after)[0] if len(after) == 4 else 0
        if chain and following:
            todo.append((f"IFD{int(where[3:]) + 1}", following, True))
    return None


def _tiny_tiff(make: Any, exif: List[Tuple[int, int, bytes]], endian: str) -> bytes:
    """A TIFF that holds nothing but a Make and these entries (tag, type, bytes) in its ExifIFD."""
    def ifd(entries: List[Tuple[int, int, bytes]], at: int) -> bytes:
        table, values, start = b"", b"", at + 2 + 12 * len(entries) + 4
        for tag, typ, raw in entries:
            field = raw.ljust(4, b"\0")
            if len(raw) > 4:
                field = struct.pack(endian + "I", start + len(values))
                values += raw + b"\0" * (len(raw) % 2)
            table += struct.pack(endian + "HHI", tag, typ, len(raw) // _TIFF_TYPE_SIZES[typ]) + field
        return struct.pack(endian + "H", len(entries)) + table + b"\0" * 4 + values

    old = (_shown(make) or "?").encode("utf-8") + b"\0"
    first = ifd([(271, 2, old), (34665, 4, b"\0" * 4)], 8)
    first = ifd([(271, 2, old), (34665, 4, struct.pack(endian + "I", 8 + len(first)))], 8)
    return ((b"II*\0" if endian == "<" else b"MM\0*") + struct.pack(endian + "I", 8) + first
            + ifd(sorted(exif), 8 + len(first)))


def _note_cannot_be_written(note: bytes, make: Any, new_make: Any, new_model: Any, endian: str, timeout: int) -> bool:
    """
    Whether ExifTool refuses to write a TIFF with this maker note once the
    file has the new Make and Model. It decides that by the note's first
    bytes and the Make, so it is asked with a tiny TIFF that holds nothing
    else, in the temp folder.
    """
    file = Path(tempfile.mkdtemp(prefix="fmi-note-")) / "note.tif"
    try:
        file.write_bytes(_tiny_tiff(make, [(0x927C, 7, note)], endian))
        run_exiftool_with_args_file(
            ["-q", "-overwrite_original", f"-IFD0:Make= {_shown(new_make)}", f"-IFD0:Model= {_shown(new_model)}",
             "-ExifIFD:ISO=1", str(file)], timeout=timeout)
    except subprocess.CalledProcessError as exc:
        return _NOTE_ERROR in (exc.stderr or "")
    finally:
        shutil.rmtree(file.parent, ignore_errors=True)
    return False


def writes_exif(is_tiff: bool, commands: List[Tuple[str, str, str, str]]) -> bool:
    """Whether ExifTool goes through the EXIF directories for these commands; a JPEG's segment is else copied as it is."""
    return is_tiff or not all(field.startswith(("-IPTC:", "-XMP", "-Photoshop:")) for field, _, _, _ in commands)


def first_camera(img_path: Path, snapshot: Dict[str, Any], own: Dict[str, Any]) -> Tuple[Any, Any]:
    """The Make and Model a restore gives an image. snapshot: its tags now; own: see own_tags."""
    tags = {**snapshot, **own, **(v100_camera(img_path) or {})}
    return tags.get("IFD0:Make"), tags.get("IFD0:Model")


def way_back_problem(path: Path, camera: Tuple[Any, Any], timeout: int) -> Optional[str]:
    """
    Why ExifTool would refuse to write this file with the Make and Model
    that a restore gives it (camera: see first_camera). None: it would, or
    the file has no maker note that could stop it. ExifTool chooses by the
    Make how to read a maker note. With "Canon" it copies the damaged note of a Fuji Frontier
    without a look; with the Frontier's own Make it finds the damage and
    refuses the whole file, so such an image could be written and never
    restored. ExifTool itself is asked, with the whole file (a pointer in a
    note can count from the start of the file); what it writes is dropped.
    SilverFast's note is left out: the restore writes past it (see
    write_side_file).
    """
    note = maker_note(path)
    if note is None:
        note = maker_note(path, "IFD0")
    if note is None or note.startswith(SILVERFAST_NOTE):
        return None
    try:
        run_exiftool_with_args_file(
            ["-q", "-o", "-", *(f"-IFD0:{tag}=" + ("" if value is None else f" {_shown(value)}")
                                for tag, value in zip(("Make", "Model"), camera)),
             "-ExifIFD:ISO=1", _abs(path)], timeout=timeout, drop_output=True)
    except subprocess.CalledProcessError as exc:
        said = " ".join((exc.stderr or "").split()).partition(" - ")[0] or f"exit code {exc.returncode}"
        return (f"its maker notes are damaged, or of a kind that ExifTool does not write: with the file's own Make "
                f"({_shown(camera[0]) or 'none'}) it refuses the file ({said}), so a restore could never put that Make back")
    return None


def write_problem(
    img_path: Path, iptc: Optional[bytes], commands: List[Tuple[str, str, str, str]], snapshot: Dict[str, Any],
    timeout: int = 60, own: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """
    Why ExifTool would refuse to write these commands into this file, or
    would write them where its own reader does not see them: what can be
    told by reading, so that the dry run says it too (None: nothing found;
    ExifTool may still find something when it writes). Also why it could not
    be restored after them (see way_back_problem). own: see own_tags.
    """
    fields = [field for field, _, _, _ in commands]
    records = [record for record, _, _ in iptc_datasets(iptc or b"")]
    if records != sorted(records) and any(field.startswith("-IPTC:") for field in fields):
        return "the records of its IPTC block are not in order, so ExifTool would not write into it"
    is_tiff = img_path.suffix.lower() in (".tif", ".tiff")
    if not writes_exif(is_tiff, commands):
        return None  # the EXIF segment is copied as it is
    with _exif_source(img_path) as source:
        damage = None if source is None else exif_damage(source)
        if source is not None:
            source.seek(0)
        endian = ">" if source is not None and source.read(2) == b"MM" else "<"
    if damage:
        return f"its EXIF is damaged: {damage}"
    if is_tiff:
        in_place = maker_note(img_path)
        note = maker_note(img_path, "IFD0") if in_place is None else in_place
        # SilverFast's own note does not stop a run (see write_side_file).
        if note is not None and not (in_place or b"").startswith(SILVERFAST_NOTE):
            new = {**snapshot, **intended_values(snapshot, commands)}
            if _note_cannot_be_written(note, snapshot.get("IFD0:Make"), new.get("IFD0:Make"), new.get("IFD0:Model"),
                                       endian, timeout):
                return _NOTE_HINT
    return way_back_problem(img_path, first_camera(img_path, snapshot, own or {}), timeout)


def read_only_problem(path: Path) -> Optional[str]:
    """Why Windows will not let a file be replaced: its read-only mark (None: no mark; other systems replace it)."""
    if getattr(path.stat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_READONLY:
        return "it is marked read-only; take the mark off (Properties, or attrib -r) and run again"
    return None


# What ExifTool adds to a file that lacks it, when the injection writes:
# the injector writes EXIF, XMP and IPTC only into these places.
_EXPECTED_NEW_BLOCKS = {
    "tiff": {("IFD0", "EXIF"), ("IFD0", "XMP"), ("IFD0", "IPTC")},
    "jpeg": {("APP1", "EXIF"), ("APP1", "XMP"), ("APP13", "IPTC")},
}


def layout_problem(kind: str, blocks: List[Tuple[str, str]]) -> Optional[str]:
    """
    Why a file's metadata blocks are not in a shape this tool can write and
    put back exactly (None if they are). The shapes it accepts:

    - TIFF: the EXIF block, the XMP packet and the IPTC block each in IFD0
      (page 1) or absent; no EXIF, XMP or IPTC on a later page or in a
      SubIFD; no XMP in the Photoshop block; IPTC in the Photoshop block only
      as one byte-for-byte copy of IFD0's IPTC block (Photoshop's own layout).
    - JPEG: at most one EXIF segment, one XMP packet (plus its extension)
      and one IPTC block (one IPTC resource in all its Photoshop data).

    Anything else would make ExifTool write a second block next to the old
    one (it writes into IFD0), or write a block the restore cannot reach.
    """
    if kind == "tiff":
        places: Dict[str, List[str]] = {}
        for where, block in blocks:
            places.setdefault(block, []).append(where)
        exif = places.get("EXIF", [])
        pages_with_exif = [w for w in exif if "." not in w]
        if len(pages_with_exif) > 1:
            return f"it has an EXIF block on {len(pages_with_exif)} pages"
        if exif and exif != ["IFD0"]:
            return ("it has an EXIF block in " + ", ".join(w for w in exif if w != "IFD0")
                    + " (ExifTool would write a second one into IFD0)")
        for block, name in (("XMP", "an XMP packet"), ("IPTC", "an IPTC block")):
            where = [w for w in places.get(block, []) if w != "IFD0"]
            if where:
                return f"it has {name} in {', '.join(where)} (ExifTool would write a second one into IFD0)"
        if "IRB-XMP" in places:
            return ("it has XMP inside the Photoshop block of " + ", ".join(places["IRB-XMP"])
                    + " (ExifTool would write a second XMP packet into IFD0)")
        in_irb = places.get("IRB-IPTC", []) + places.get("IRB-IPTC-copy", [])
        for where in sorted(set(in_irb)):
            if in_irb.count(where) > 1:
                return (f"it has {in_irb.count(where)} IPTC blocks inside the Photoshop block of {where} "
                        "(ExifTool calls the further ones IPTC2, IPTC3... and cannot write them back)")
        if "IRB-IPTC" in places:
            return ("it has an IPTC block inside the Photoshop block of " + ", ".join(places["IRB-IPTC"])
                    + " that is not a copy of IFD0's IPTC block (ExifTool calls it IPTC2 and "
                    "cannot write it back)")
        copies = [w for w in places.get("IRB-IPTC-copy", []) if w != "IFD0"]
        if copies:
            return f"it has an IPTC block inside the Photoshop block of {', '.join(copies)}"
        return None
    if kind == "jpeg":
        counts: Dict[str, int] = {}
        for _, block in blocks:
            counts[block] = counts.get(block, 0) + 1
        for block, name in (("EXIF", "EXIF segments"), ("XMP", "XMP packets")):
            if counts.get(block, 0) > 1:
                return f"it has {counts[block]} {name}"
        if counts.get("IPTC", 0) > 1:
            return (f"it has {counts['IPTC']} IPTC blocks in its Photoshop (APP13) data (ExifTool calls "
                    "the further ones IPTC2, IPTC3... and cannot write them back)")
        if counts.get("IRB-XMP"):
            return "it has XMP inside its Photoshop block"
        return None
    return None


# Takes the EXIF blocks off the later pages of a TIFF and leaves page 1's as it is, if all of them are equal.
_ONE_EXIF_ARGS = ["-ExifIFD:all=", "-tagsfromfile", "@", "-ExifIFD:all", "-MakerNotes"]


def repeated_exif_text(path: Path, blocks: List[Tuple[str, str]], timeout: int = 60) -> str:
    """
    What to do about a TIFF with an EXIF block on more than one page (""
    for any other file). jxl-photo gave every page the EXIF of page 1 when it
    decoded a multi-page JXL of its older versions. Only if the blocks are
    equal byte for byte, nothing else would stop the file, and ExifTool
    gives this very block back unchanged (tried with a tiny TIFF in the temp
    folder), the ExifTool line that takes the copies off is named.
    """
    pages = [where for where, block in blocks if block == "EXIF"]
    if len(pages) < 2 or any("." in where for where in pages):
        return ""
    try:
        with open(path, "rb") as f:
            endian = "<" if f.read(2) == b"II" else ">"
            tags = {key: (typ, count, b"" if key[1] in _SUB_IFDS else value)
                    for key, (typ, count, value) in tiff_entries(f).items()}
    except (LayoutError, struct.error, OSError):
        return ""
    exif = [{key: value for key, value in tags.items() if key[0].startswith(f"{page}.Exif")} for page in pages]
    first = {(where.partition(".")[2], tag): value for (where, tag), value in exif[0].items()}
    if any({(where.partition(".")[2], tag): value for (where, tag), value in block.items()} != first for block in exif):
        return ". The blocks are not the same, so no program can tell which one is right"
    text = ". The blocks are equal (older versions of jxl-photo gave every page the one of page 1)"
    if pages[0] != "IFD0" or layout_problem("tiff", [b for b in blocks if b[1] != "EXIF" or b[0] == "IFD0"]):
        return text
    file = Path(tempfile.mkdtemp(prefix="fmi-exif-")) / "exif.tif"
    try:
        file.write_bytes(_tiny_tiff(tags.get(("IFD0", 271), (2, 0, b""))[2].decode("utf-8", "replace").strip("\0"),
                                    [(tag, typ, value) for (_, tag), (typ, _, value) in first.items()], endian))
        run_exiftool_with_args_file(["-q", "-P", "-overwrite_original", *_ONE_EXIF_ARGS, str(file)], timeout=timeout)
        with open(file, "rb") as f:
            again = {key: value for key, value in tiff_entries(f).items() if key[0] != "IFD0"}
    except (LayoutError, struct.error, KeyError, OSError, subprocess.SubprocessError):
        return text
    finally:
        shutil.rmtree(file.parent, ignore_errors=True)
    if again != {(f"IFD0.{where}", tag): value for (where, tag), value in first.items()}:
        return text
    return (text + ", so the further ones can go. This line writes a copy without them, NEW.tif, and leaves the file as "
            "it is; look at the copy before you use it in place of the file: exiftool -P -o NEW.tif "
            + " ".join('"@"' if arg == "@" else arg for arg in _ONE_EXIF_ARGS)  # PowerShell takes no bare @
            + f' "{path.name}" (in its folder)')


def invented_tag_args(
    img_path: Path, layout: Tuple[str, List[Tuple[str, str]]], commands: List[Tuple[str, str, str, str]]
) -> List[str]:
    """
    The arguments that keep out what ExifTool invents when it creates the
    ExifIFD (or a JPEG's whole EXIF block): "ExifVersion 0232",
    "ColorSpace Uncalibrated", "ComponentsConfiguration Y Cb Cr" (false for a
    TIFF), "YCbCrPositioning". Only where the file has no such directory, so
    no tag of the file itself is ever deleted. (The resolution that ExifTool
    also writes into a new block of a JPEG comes from its JFIF header.)
    """
    if all(field.startswith(("-IPTC:", "-XMP", "-Photoshop:")) for field, _, _, _ in commands):
        return []
    kind, blocks = layout
    try:
        with _exif_source(img_path) as source:
            directories = set() if source is None else {where for where, _ in tiff_entries(source)}
    except (LayoutError, struct.error):  # a value too large to read: what the layout tells must do
        directories = {name for where, block in blocks if block == "EXIF" for name in ("IFD0", "IFD0.Exif")}
    out: List[str] = []
    if "IFD0.Exif" not in directories:
        out += ["-ExifIFD:ExifVersion=", "-ExifIFD:ColorSpace=", "-ExifIFD:ComponentsConfiguration="]
    if kind == "jpeg" and "IFD0" not in directories:
        out.append("-IFD0:YCbCrPositioning=")
    return out


def layout_change_problem(
    kind: str, before: List[Tuple[str, str]], after: List[Tuple[str, str]]
) -> Optional[str]:
    """
    Why a write changed a file's blocks in a way it must not (None if it did
    not): every block must stay where it was, and the only new ones allowed
    are those the injection creates where the file had none (EXIF, XMP and
    IPTC in IFD0 of a TIFF, in APP1/APP13 of a JPEG).
    """
    from collections import Counter

    problem = layout_problem(kind, after)
    if problem:
        return problem
    old, new = Counter(before), Counter(after)
    gone = old - new
    if kind == "jpeg":  # ExifTool re-splits a long XMP packet as it likes
        gone.pop(("APP1", "XMP-extension"), None)
    if gone:
        return "it moved or removed " + ", ".join(f"{b} in {w}" for w, b in sorted(gone))
    added = new - old
    if kind == "jpeg":
        added.pop(("APP1", "XMP-extension"), None)
    allowed = _EXPECTED_NEW_BLOCKS.get(kind, set())
    unexpected = [(w, b) for (w, b), n in added.items() if (w, b) not in allowed or n > 1 or old[(w, b)]]
    if unexpected:
        return "it added " + ", ".join(f"{b} in {w}" for w, b in sorted(unexpected))
    return None


class PixelHashError(Exception):
    """The pixels of a TIFF's first page cannot be decoded here."""


def tiff_pixel_hash(path: Path) -> str:
    """
    A hash of the decoded pixels of a TIFF's first page: sample type, shape
    and little-endian bytes, always with the samples last (height, width,
    samples), so a planar-separate TIFF rewritten as contiguous - which
    tiff-workflow compress does - keeps its hash. Unlike ExifTool's
    ImageDataHash it survives a lossless recompression (uncompressed/LZW ->
    Deflate), and it still tells one photo from another. Needs tifffile and
    imagecodecs; raises PixelHashError (with the reason) if it cannot be made.
    """
    try:
        import numpy
        import tifffile
    except ImportError as exc:
        raise PixelHashError(f"{exc.name or exc} is not installed (pip install tifffile imagecodecs)")
    try:
        with tifffile.TiffFile(str(path)) as tif:
            page = tif.pages[0]
            pixels = page.asarray()
            separate = int(getattr(page, "planarconfig", 1)) == 2 and int(getattr(page, "samplesperpixel", 1)) > 1
        if separate and pixels.ndim >= 3:
            pixels = numpy.moveaxis(pixels, -3, -1)  # (samples, height, width) -> (height, width, samples)
        pixels = numpy.ascontiguousarray(pixels.astype(pixels.dtype.newbyteorder("<"), copy=False))
        digest = hashlib.sha256(f"{pixels.dtype.str}|{pixels.shape}|".encode("ascii"))
        digest.update(memoryview(pixels).cast("B"))
        return digest.hexdigest()
    except Exception as exc:  # any decoder problem: no pixel identity for this file
        raise PixelHashError(f"{type(exc).__name__}: {exc}")


def tiff_pixel_problem(path: Path) -> Optional[str]:
    """
    Why tiff_pixel_hash would not work for this TIFF, as far as its header
    tells (None if it looks fine): a module or a codec is missing, or the
    file is cut. The pixels are read only if the image data seems to run past
    the end of the file, so the dry run can ask this of every TIFF; damage
    inside compressed data shows only at the write.
    """
    try:
        import tifffile
    except ImportError as exc:
        return f"{exc.name or exc} is not installed (pip install tifffile imagecodecs)"
    try:
        size = path.stat().st_size
        with tifffile.TiffFile(str(path)) as tif:
            page = tif.pages[0]
            tifffile.TIFF.DECOMPRESSORS[page.compression]  # raises if its codec is missing
            cut = any(at + n > size for at, n in zip(page.dataoffsets, page.databytecounts))
    except Exception as exc:  # as in tiff_pixel_hash
        return f"{type(exc).__name__}: {exc}"
    if cut:
        try:
            tiff_pixel_hash(path)
        except PixelHashError as exc:
            return str(exc)
    return None


def _no_pixels_text(img_path: Path, reason: str) -> str:
    return (
        f"'{img_path.name}' was not changed: the pixels of its first page cannot be read "
        f"({reason}). Without them the restore could not recognise this TIFF after a lossless "
        "recompression (tiff-workflow compress) and could never put it back."
    )


def snapshot_from_json(entry: Dict[str, Any], extra: Tuple[str, ...] = ()) -> Tuple[Dict[str, Any], str]:
    """
    One file's entry of the snapshot read (`-j -a -G1:4 -n -b`, JSONQ) as
    (snapshot, image-data hash). Raises SnapshotError if the tags cannot be
    put back exactly: the same tag twice in one group, a structure. The extra
    tags (family-1 names) are only looked at, not put back: they come under
    "@" + name, without these checks.
    """
    entry = dict(entry)
    entry.pop("SourceFile", None)
    image_hash = ""
    for key in [k for k in entry if k.endswith(":ImageDataHash")]:
        image_hash = str(entry.pop(key))
    # Family 4 numbers every further copy of a tag name ("Copy1"...), across
    # groups: IPTC:X and IPTC2:Copy1:X are two blocks, ExifIFD:X and
    # ExifIFD:Copy1:X are the same tag twice in one group.
    plain: Dict[str, Any] = {}
    looked_at: Dict[str, Any] = {}
    for key, value in entry.items():
        short = re.sub(r"^([^:]+):Copy\d+:", r"\1:", key)
        if short in extra:
            looked_at["@" + short] = value
            continue
        if short in plain:
            raise SnapshotError(f"{short} occurs more than once in the file (on more than one page?)")
        plain[short] = value
    snapshot = {k: _check_value(k, v) for k, v in plain.items() if v is not None}
    snapshot.update(looked_at)
    return snapshot, image_hash


_FURTHER_IPTC = re.compile(r"^IPTC(\d+):")


def _is_further_iptc(tag: str) -> bool:
    """A tag of a second, third... IPTC block (ExifTool's IPTC2:, IPTC3:...)."""
    return _FURTHER_IPTC.match(tag) is not None


def iptc2_problem(
    snapshot: Dict[str, Any], layout: Optional[Tuple[str, List[Tuple[str, str]]]] = None
) -> Optional[str]:
    """
    A second IPTC block (ExifTool's IPTC2) cannot be written by name, nor a
    third (IPTC3...). Writing IPTC writes the first block and its one copy
    in a TIFF's Photoshop block, so an IPTC2 can only be that copy, holding
    the same values as the first block; anything else cannot be put back.
    With the file's layout (metadata_layout), IPTC2 is allowed only in a
    TIFF whose IFD0 has its IPTC block and its one copy in the Photoshop
    block. A third block is always refused.
    """
    groups = sorted({m.group(0)[:-1] for m in (_FURTHER_IPTC.match(k) for k in snapshot) if m},
                    key=lambda g: int(g[4:]))
    if not groups:
        return None
    if groups != ["IPTC2"]:
        return (f"it has {int(groups[-1][4:])} IPTC blocks ({', '.join(['IPTC'] + groups)}); ExifTool "
                "cannot write the further ones back")
    if layout is not None:
        kind, blocks = layout
        if not (kind == "tiff" and ("IFD0", "IPTC") in blocks
                and blocks.count(("IFD0", "IRB-IPTC-copy")) == 1):
            return ("it has a second IPTC block (IPTC2) that is not the copy of IFD0's IPTC block in a "
                    "TIFF's Photoshop block; ExifTool cannot write that block back")
    for name in sorted({k.partition(":")[2] for k in snapshot if k.startswith(("IPTC:", "IPTC2:"))}):
        if snapshot.get("IPTC:" + name) != snapshot.get("IPTC2:" + name):
            return (f"it has a second IPTC block (IPTC2) whose {name} differs from the first's; "
                    "ExifTool cannot write that block back")
    return None


def shape_problem(image_path: Path) -> Optional[str]:
    """Why a file's metadata blocks are in a shape this tool must not write (see layout_problem)."""
    try:
        kind, blocks = metadata_layout(image_path)
    except LayoutError as exc:
        return layout_error_text(exc)
    return layout_problem(kind, blocks)


def _abs(path: Path) -> str:
    """
    The absolute path, as one ExifTool argument-file line: ExifTool strips the
    leading white space of a line, so a relative " x.jpg" would be read as
    "x.jpg", and a name starting with "-" would be taken for an option.
    """
    return os.path.abspath(str(path))


def read_tag_snapshot(
    image_path: Path,
    timeout: int = 60,
    with_hash: bool = False,
    check_shape: bool = True,
    layout: Optional[Tuple[str, List[Tuple[str, str]]]] = None,
    extra: Tuple[str, ...] = (),
    iptc: Optional[List[bytes]] = None,
) -> Optional[Dict[str, Any]]:
    """
    The managed tags (and their side-effect tags) of one image, keyed by
    family-1 group (IFD0:Make, ExifIFD:ISO, XMP-dc:Subject...), exactly as
    they are in the file: raw values (-n), every value quoted as text
    (`-api StructFormat=JSONQ`, so `TRUE` stays `TRUE` and `1.50` stays
    `1.50`), and a value that is not valid UTF-8 as {"base64": <its bytes>}.
    A list tag with one item comes as that item. With with_hash=True the
    image-data hash is added under IMAGE_HASH_KEY; the extra tags (family-1
    names) that the file has are added under "@" + name (see
    snapshot_from_json).

    Returns None (and says why) if the file could not be read, or if it is
    not in a shape whose tags can be put back exactly: its metadata blocks
    not where this tool writes them (check_shape, see layout_problem), the
    same tag twice in one group (ExifTool's JSON would keep only one of them,
    so it is read with family-4 copy numbers to see it), a second IPTC block
    (ExifTool's IPTC2) that is not a TIFF's copy of the first, or a third
    one, a structure. Such a file must not be written. layout: the file's
    metadata_layout when the caller has read it already (check_shape=False).
    iptc: gets the bytes of its IPTC block (with check_shape).
    """
    if check_shape:
        try:
            layout = metadata_layout(Path(image_path), iptc)
            problem = layout_problem(*layout)
        except LayoutError as exc:
            problem = layout_error_text(exc)
        except OSError as exc:
            logger.error(f"Could not read '{image_path}': {exc}")
            return None
        if problem:
            logger.error(
                f"'{image_path}': {problem}; its tags cannot be backed up and put back exactly, "
                f"so it is not changed{repeated_exif_text(Path(image_path), layout[1] if layout else [], timeout)}."
            )
            return None
    args = ["-j", "-a", "-G1:4", "-n", "-b", "-api", "StructFormat=JSONQ"]
    if with_hash:
        args += ["-api", "RequestTags=ImageDataHash", "-ImageDataHash"]
    try:
        result = run_exiftool_with_args_file(
            [*args, *SNAPSHOT_READ_ARGS, *[f"-{t}" for t in extra], _abs(image_path)], timeout=timeout
        )
        data = json.loads(result.stdout, object_pairs_hook=_pairs_no_duplicates)
        if not data or not isinstance(data, list) or not isinstance(data[0], dict):
            return {}
        snapshot, image_hash = snapshot_from_json(data[0], extra)
        problem = iptc2_problem(snapshot, layout)
        if problem:
            raise SnapshotError(problem)

        ambiguous = [
            k for k, v in snapshot.items()
            if not k.startswith("@")
            and any(item.startswith("base64:") for item in (v if isinstance(v, list) else [v]))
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
    """Read a backup of format 2 to 5. None if there is none; BackupError if it is unusable."""
    if not path.exists():
        return None
    try:
        # The analysis reads it without the image's lock, so another run may be
        # replacing or removing it at this moment.
        data = json.loads(_retry_busy(lambda: path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None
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
            if entry.get("status") == "failed" and not (
                _valid_tags(entry.get("before")) and _valid_tags(entry.get("after"))
            ):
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
        _retry_busy(lambda: os.replace(tmp, path))  # the analysis of another run may be reading it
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


# The command that makes the digest current. Its value is known only once the
# block is written (see refresh_digest).
_NEW_DIGEST = ("-Photoshop:IPTCDigest", "new")

# Where each injection command lands (family-1), to predict what a run writes.
_COMMAND_TARGETS: Dict[str, str] = {
    "-EXIF:Make": "IFD0:Make",
    "-EXIF:Model": "IFD0:Model",
    "-IFD0:Model=": "IFD0:Model",
    "-EXIF:ISO": "ExifIFD:ISO",
    "-EXIF:LensModel": "ExifIFD:LensModel",
    "-EXIF:DateTimeOriginal": "ExifIFD:DateTimeOriginal",
    "-EXIF:CreateDate": "ExifIFD:CreateDate",
    "-EXIF:SubSecTimeOriginal=": "ExifIFD:SubSecTimeOriginal",
    "-EXIF:OffsetTimeOriginal=": "ExifIFD:OffsetTimeOriginal",
    "-EXIF:SubSecTimeDigitized": "ExifIFD:SubSecTimeDigitized",
    "-EXIF:SubSecTimeDigitized=": "ExifIFD:SubSecTimeDigitized",
    "-EXIF:OffsetTimeDigitized": "ExifIFD:OffsetTimeDigitized",
    "-EXIF:OffsetTimeDigitized=": "ExifIFD:OffsetTimeDigitized",
    "-EXIF:UserComment": "ExifIFD:UserComment",
    "-XMP-exif:DateTimeDigitized": "XMP-exif:DateTimeDigitized",
    "-XMP-exif:DateTimeDigitized=": "XMP-exif:DateTimeDigitized",
    "-XMP-exif:DateTimeOriginal": "XMP-exif:DateTimeOriginal",
    "-XMP-photoshop:DateCreated": "XMP-photoshop:DateCreated",
    _IPTC_MARK: IPTC_MARK_TAG,
    _NEW_DIGEST[0]: DIGEST_TAG,
    **{field: tag for places in TEXT_FIELDS.values() for tag, field in places},
    "-IPTC:DateCreated": _IPTC_DATE,
    "-IPTC:Keywords=": "IPTC:Keywords",
    "-IPTC:Keywords+=": "IPTC:Keywords",
    "-IPTC:Keywords-=": "IPTC:Keywords",
    "-XMP-dc:Subject=": "XMP-dc:Subject",
    "-XMP-dc:Subject+=": "XMP-dc:Subject",
    "-XMP-dc:Subject-=": "XMP-dc:Subject",
}


def intended_values(
    before: Dict[str, Any], commands: List[Tuple[str, str, str, str]]
) -> Dict[str, Any]:
    """
    What a run means to leave in each tag it writes (None = deleted),
    worked out from the commands the way ExifTool applies them: in a list
    tag the first assignment replaces the list and the next ones add to it;
    "-=" takes every item equal to the value out, and what "+=" adds then
    goes where the first of them was (without one: at the end).
    Raises ValueError for a command that is not in _COMMAND_TARGETS: the
    backup would not know what it changes, so nothing may be written.
    """
    state: Dict[str, List[Any]] = {}
    replaced: set = set()
    freed: Dict[str, int] = {}  # where in the list the next added item goes
    for field, _, new_val, _ in commands:
        tag = _COMMAND_TARGETS.get(field)
        if tag is None:
            raise ValueError(f"{field!r} writes a tag that the backup does not cover")
        current = state.get(tag, _items(before.get(tag)))
        if field.endswith("-="):
            if new_val in current:
                freed[tag] = min(current.index(new_val), freed.get(tag, len(current)))
            state[tag] = [item for item in current if item != new_val]
        elif field.endswith("+="):
            at = freed.get(tag, len(current))
            state[tag] = current[:at] + [new_val] + current[at:]
            if tag in freed:
                freed[tag] = at + 1
        elif tag in ("IPTC:Keywords", "XMP-dc:Subject"):
            if tag not in replaced:
                current = []
                replaced.add(tag)
            state[tag] = current + ([new_val] if new_val else [])
        else:
            state[tag] = [_RAW_VALUES.get((field, new_val), new_val)] if new_val else []
    return {tag: _single(items) for tag, items in state.items()}


# Values that ExifTool converts when it writes them: what they read back as.
_RAW_VALUES = {(_IPTC_MARK, "UTF8"): "\x1b%G"}


def digest_is_current(snapshot: Dict[str, Any], current: Any) -> bool:
    """
    Whether a file has an IPTCDigest and it is the one of its IPTC block
    (current: CURRENT_DIGEST_TAG). Without a block that is the MD5 of nothing.
    """
    return snapshot.get(DIGEST_TAG) is not None and snapshot[DIGEST_TAG] == (current or NO_IPTC_DIGEST)


def _block(tag: str) -> str:
    if tag.startswith("XMP-"):
        return "XMP-"
    if tag.startswith("Photoshop:"):
        return "Photoshop:"
    return "IPTC:" if tag.startswith("IPTC:") or _is_further_iptc(tag) else "EXIF"


# ExifTool reads any text in these tags, but writes only these forms, also
# when it is given a raw value (13.59).
_XMP_DATE_FORM = re.compile(
    r"^\d{4}(:\d{2}){0,2}$|^\d{4}:\d{2}:\d{2} \d{2}:\d{2}(:\d{2}(\.\d*)?)?(Z|[+-]\d{2}:\d{2})?$")
_WRITABLE_FORMS = {
    **{tag: _XMP_DATE_FORM for tag in (_XMP_DTD, *_XMP_DATE_COPIES)},
    **{tag: re.compile(r"^\d+$") for tag in (_SUBSEC_O, _SUBSEC_D)},
    _IPTC_DATE: re.compile(r"^\d{4}:\d{2}:\d{2}$"),
    DIGEST_TAG: re.compile(r"^[0-9a-f]{32}$"),
}


def restore_problem(before: Dict[str, Any], intended: Dict[str, Any]) -> Optional[str]:
    """
    Why the run may not write these values: it would change a tag whose value
    now cannot be put back exactly (None if every one can).
    """
    changed = [tag for tag, value in intended.items() if value != before.get(tag)]
    not_text = [t for t in changed if _is_binary(before.get(t)) and t not in BINARY_RESTORABLE]
    # A side-effect tag of a block the run rewrites changes with it, and must
    # come back exactly too (e.g. an XMPToolkit that is not UTF-8 cannot).
    blocks = {_block(t) for t in changed}
    not_text += [
        side_tag for side_tag, prefix in SIDE_EFFECT_TAGS.items()
        if prefix in blocks and _is_binary(before.get(side_tag))
    ]
    if not_text:
        return (f"the original value of {', '.join(not_text)} is not text (bytes that are not UTF-8), "
                "and ExifTool could not write it back exactly")
    for tag in changed:
        form = _WRITABLE_FORMS.get(tag)
        if form and tag in before and not form.match(str(before[tag])):
            return (f"the original value of {tag} ({before[tag]!r}) is not in a form ExifTool accepts, "
                    "and ExifTool could not write it back exactly")
    return None


def read_back_problem(intended: Dict[str, Any], after: Dict[str, Any], warned: bool = False) -> Optional[str]:
    """
    Why a run's values do not read back from ExifTool's new version (None if
    they do): every tag the run writes must hold exactly what the run meant
    to write, a list item by item, and a tag it deletes must be gone. If not,
    ExifTool changed the value (cut it, put "?" for a character), or wrote it
    into a block its reader does not show (a damaged block, a record it reads
    past), where the backup never saw it and the restore could never take it
    out. warned: whether ExifTool gave a warning, which then says why.
    """
    for tag, want in intended.items():
        got = after.get(tag)
        if got != want:
            return (f"the run's {tag} does not read back from it (it reads {got!r}, the run wrote {want!r}): "
                    f"ExifTool did not write it as it is{' (see its warning)' if warned else ''}, or wrote it where "
                    "its reader does not see it")
    return None


def _decoded_notes(path: Path, timeout: int) -> Dict[str, Any]:
    """The maker notes (and the PrintIM block) of a file as ExifTool reads them, without its pointers."""
    result = run_exiftool_with_args_file(
        ["-j", "-a", "-G1:4", "-n", "-b", "-u", "-MakerNotes:all", "-PrintIM:all", _abs(path)], timeout=timeout)
    return {key: value for key, value in json.loads(result.stdout)[0].items()
            if key != "SourceFile" and not re.search(r"(Offset|Offsets|Start|Pointer)$", key)}


def maker_note_problem(img_path: Path, side_file: Path, camera: bool, timeout: int) -> Optional[str]:
    """
    Why the maker note of a side file is not the image's (None if it is).
    ExifTool chooses by the Make how to read a maker note and how to move the
    pointers in it, and the run may change the Make. The same bytes are right
    for a scanner's note (SilverFast's, the Frontier's: some programs no
    longer decode it, and do again after a restore). A camera's note, or one
    whose bytes changed, must read the same as before.
    """
    note = maker_note(img_path)
    if note is None and not camera:
        return None
    same = maker_note(side_file) == note
    if note is not None and note.startswith(SILVERFAST_NOTE):
        return None if same else "SilverFast's maker note is not the same in it"
    if same and not camera:
        return None
    try:
        old, new = _decoded_notes(img_path, timeout), _decoded_notes(side_file, timeout)
    except (subprocess.SubprocessError, ValueError, OSError) as exc:
        return f"its maker notes cannot be compared ({exc})"
    differ = sorted(key for key in set(old) | set(new) if old.get(key) != new.get(key))
    if not differ:
        return None
    return (f"the camera's maker notes do not read the same in it ({len(differ)} tags: {', '.join(differ[:3])}...): "
            "ExifTool reads them by the Make and the Model, which the metadata file changes")


def side_file_image_problem(
    side_file: Path, image_hash: str, side_hash: str, pixel_hash: str = ""
) -> Optional[str]:
    """
    Why a side file's image data is not that of the image it is to replace
    (None if it is): its ImageDataHash (every page of a TIFF) must be the
    image's, and for a TIFF the pixels of its first page too (pixel_hash:
    the image's tiff_pixel_hash). ExifTool never changes either; a side file
    cut or damaged by something ExifTool did not see would otherwise replace
    the image, and its pixels would be lost.
    """
    if not image_hash and not pixel_hash:
        return "the image data of the image cannot be identified, so its new version cannot be checked"
    if image_hash and side_hash != image_hash:
        return "its image data differs from the image's (ImageDataHash), so it may be cut or damaged"
    if pixel_hash:
        try:
            side_pixels = tiff_pixel_hash(side_file)
        except PixelHashError as exc:
            return f"the pixels of its first page cannot be read ({exc}), so it may be cut or damaged"
        if side_pixels != pixel_hash:
            return "the pixels of its first page differ from the image's, so it may be cut or damaged"
    return None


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
        known = {t: v for t, v in current.items() if t in before or _first_format(t) == 2}
        return (None if known == before else known), []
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


APPLIED, UNCHANGED, FAILED = "applied", "unchanged", ""


def backup_and_apply(
    img_path: Path,
    commands: List[Tuple[str, str, str, str]],
    backup_root: Path,
    timeout: int = 60,
    analysed: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Back up the managed tags of one image, write the new values, and record
    what was written. Returns APPLIED ("applied") when the image was replaced
    by its new version, UNCHANGED ("unchanged") when ExifTool had nothing to
    change, FAILED ("", false) otherwise: the image is then untouched.

    The backup is one small JSON per image outside the photo library. It is
    never overwritten: each run appends an entry with the managed tags as they
    were before ("before"), what it means to write ("intended") and how it
    left them ("after"), plus the image-data hash that identifies the image.
    The first entry always holds the true original. A run that did not change
    the file leaves no entry, so --restore never touches a file this tool did
    not change. The whole step holds the image's lock (see _image_lock).

    analysed: the tags the commands were worked out from (analyse_image). If
    the file no longer holds them, another program or another run changed it
    in between, and it is not written.
    """
    bpath = backup_path_for(img_path, backup_root)
    try:
        with _image_lock(bpath):
            return _backup_and_apply_locked(img_path, commands, bpath, timeout, analysed)
    except BackupBusy as exc:
        logger.error(f"'{img_path.name}' was not changed: {exc}.")
        return FAILED
    except OSError as exc:
        logger.error(f"'{img_path.name}' was not changed: cannot lock its backup: {exc}")
        return FAILED


# ExifTool writes the new version of an image to this side file next to it
# (same folder, so the swap is one rename); it replaces the image only after
# its metadata blocks have been checked. Not a .jpg/.tif name, so no run
# takes a leftover one for an image.
WRITE_TMP_SUFFIX = ".fmi-write-tmp"


def write_tmp_path(img_path: Path) -> Path:
    return Path(_abs(img_path) + WRITE_TMP_SUFFIX)


def exiftool_out_name(path: Path) -> str:
    """
    The side file's path as ExifTool's -o must be given it. -o reads its
    value as a format twice: first %d, %f, %e... (the source file's folder,
    name, extension), then %c / %C (a copy number), and neither step has an
    escape. So a "%" of the real path ("scan %c.jpg", "Roll 100%Color")
    would be read as a code. Every "%" is written "%%c": the "%c" is a copy
    number that comes out empty (the side file does not exist: a leftover
    was removed first), and it keeps the "%" before it from forming a code
    with what follows, in both steps.
    """
    return str(path).replace("%", "%%c")


# Another program that holds the image open (an indexer, Explorer's preview,
# a viewer) makes a rename or a delete fail for a moment: tried again after
# these pauses (about 1.5 s in all), as ExifTool does for its own rename.
_RETRY_PAUSES = (0.05, 0.1, 0.2, 0.4, 0.8)


def _retry_busy(action: Callable[[], Any]) -> Any:
    """Run a file operation; while Windows says the file is in use, try again a few times."""
    for pause in _RETRY_PAUSES:
        try:
            return action()
        except PermissionError:
            time.sleep(pause)
    return action()


def replace_with_side_file(tmp: Path, img_path: Path, mtime_ns: int) -> None:
    """
    Put the checked new version (the side file) over the image in one
    rename. The image's modified date is set on the side file first, so the
    image never shows another date, even for a moment. Raises OSError if the
    rename still fails after the retries; the image is then untouched.
    """
    st = tmp.stat()
    if st.st_mtime_ns != mtime_ns:
        os.utime(tmp, ns=(st.st_atime_ns, mtime_ns))
    _retry_busy(lambda: os.replace(tmp, img_path))


def _remove_quietly(path: Path, stale: bool = False) -> bool:
    """Remove a side file if it is there. False (and a warning) if it cannot be removed."""

    def remove(file: Path) -> None:
        os.chmod(file, 0o666)
        file.unlink()

    # ExifTool's own temporary file, if it was killed while it changed the
    # side file in place (refresh_digest), goes first.
    for file in (path.with_name(path.name + "_exiftool_tmp"), path):
        try:
            if file.exists():
                _retry_busy(lambda file=file: remove(file))
                if stale:
                    logger.info(f"Removed '{file.name}', left by an interrupted run (the image itself was not changed by it).")
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning(f"Could not remove '{file}': {exc}")
            return False
    return True


def _drop_entry(record: Dict[str, Any], entry: Dict[str, Any], bpath: Path, format_version: int) -> None:
    """
    Remove this run's own entry (and only that one): the file was not changed.
    format_version: the one the record had before that entry.
    """
    record["format_version"] = format_version
    record["entries"] = [e for e in record["entries"] if e.get("run_id") != entry["run_id"]]
    try:
        if not record["entries"]:
            bpath.unlink()  # holds nothing (any more): no change of this image is recorded
        else:
            _save_backup(bpath, record)
    except OSError as exc:
        logger.warning(
            f"Could not update backup '{bpath}': {exc}. It keeps a pending entry for a run that "
            "did not change the file; the next run or --restore drops it."
        )


def _backup_and_apply_locked(
    img_path: Path,
    commands: List[Tuple[str, str, str, str]],
    bpath: Path,
    timeout: int,
    analysed: Optional[Dict[str, Any]] = None,
) -> str:
    try:
        record = _load_backup(bpath)
    except BackupError as exc:
        logger.error(f"{exc}. '{img_path.name}' was not changed; fix or move that file first.")
        return FAILED

    # A side file left by a run that was killed while ExifTool wrote it (this
    # run holds the image's lock, so no other run is writing it now).
    tmp = write_tmp_path(img_path)
    if not _remove_quietly(tmp, stale=True):
        logger.error(
            f"'{img_path.name}' was not changed: its side file '{tmp.name}' is still in use (the "
            "ExifTool of an interrupted run may still be writing it; the image itself is not "
            "changed by it). Run again in a moment."
        )
        return FAILED

    # The metadata blocks must be where this tool writes them (read_tag_snapshot
    # refuses any other shape); their layout is kept to check the write.
    try:
        kind, layout_before = metadata_layout(img_path)
    except LayoutError as exc:
        logger.error(f"'{img_path.name}' was not changed: {layout_error_text(exc)}.")
        return FAILED
    except OSError as exc:
        logger.error(f"'{img_path.name}' was not changed: the structure of its metadata blocks "
                     f"cannot be read ({exc}).")
        return FAILED
    iptc: List[bytes] = []
    before = read_tag_snapshot(img_path, timeout, with_hash=True, extra=(CURRENT_DIGEST_TAG, *CAMERA_TAGS), iptc=iptc)
    if before is None:
        logger.error(f"'{img_path.name}' was not changed: its tags could not be read for the backup.")
        return FAILED
    image_hash = before.pop(IMAGE_HASH_KEY, "")
    digest_now = before.pop("@" + CURRENT_DIGEST_TAG, None)
    camera = [tag for tag in CAMERA_TAGS if before.pop("@" + tag, None) is not None]
    refresh = any((field, value) == _NEW_DIGEST for field, _, value, _ in commands)
    if (analysed is not None and before != analysed) or (refresh and not digest_is_current(before, digest_now)):
        logger.error(
            f"'{img_path.name}' was not changed: another program or another run changed its tags "
            "after this run analysed it. Run again."
        )
        return FAILED

    way_back = first_camera(img_path, before, own_tags(record, before)[0])

    intended = intended_values(before, commands)
    planned = dict(intended)
    problem = (iptc_text_problem(iptc_text_state(iptc[0] if iptc else None), commands)
               or restore_problem(before, intended))
    if problem:
        logger.error(f"'{img_path.name}' was not changed: {problem}.")
        return FAILED

    # A TIFF is recognised by its pixels too (see tiff_pixel_hash). Without
    # that identity, a TIFF recompressed after the run (tiff-workflow
    # compress) could never be restored, so it is not changed at all.
    pixel_hash = ""
    if img_path.suffix.lower() in (".tif", ".tiff"):
        try:
            pixel_hash = tiff_pixel_hash(img_path)
        except PixelHashError as exc:
            logger.error(_no_pixels_text(img_path, str(exc)))
            return FAILED

    if record is None:
        try:
            st = img_path.stat()
        except OSError as exc:
            logger.error(f"Cannot stat '{img_path}': {exc}")
            return FAILED
        record = {
            "format": BACKUP_FORMAT,
            "format_version": BACKUP_FORMAT_VERSION,
            "image": _abs(img_path),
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
        "pixel_hash": pixel_hash,
        "before": before,
        "intended": intended,
    }
    old_version = record["format_version"]
    record["entries"].append(entry)
    record["format_version"] = BACKUP_FORMAT_VERSION
    try:
        _save_backup(bpath, record)
    except OSError as exc:
        logger.error(f"Could not write backup '{bpath}': {exc}. '{img_path.name}' was not changed.")
        return FAILED

    # ExifTool writes the new version to the side file; it replaces the image
    # only if its blocks are still where they were (ExifTool adds a block
    # where it expects one, and keeps the old one elsewhere: then the restore
    # could never put the file back) and its tags read back exactly.
    try:
        mtime_ns = img_path.stat().st_mtime_ns
    except OSError as exc:
        logger.error(f"Cannot stat '{img_path}': {exc}")
        _drop_entry(record, entry, bpath, old_version)
        return FAILED
    if not commands:
        _drop_entry(record, entry, bpath, old_version)
        return UNCHANGED
    result = apply_exif_commands(img_path, commands, timeout, out_path=tmp, new_digest=refresh,
                                 make=intended.get("IFD0:Make", before.get("IFD0:Make")),
                                 leave_out=invented_tag_args(img_path, (kind, layout_before), commands))
    ok = bool(result)
    minor, warnings = exiftool_warnings(getattr(result, "stderr", None) or "")
    for line in minor:
        logger.debug(f"{img_path.name}: {line}")
    after: Optional[Dict[str, Any]] = None
    if ok and not tmp.exists():
        # ExifTool's -o always writes its output: if it is not where it was
        # asked, the image was not written (and "Applied" would be untrue).
        logger.error(
            f"'{img_path}' was not changed: ExifTool did not write its new version to '{tmp}'."
        )
        ok = False
    elif ok:
        try:
            kind_after, layout_after = metadata_layout(tmp)
            problem = (layout_change_problem(kind, layout_before, layout_after)
                       if kind_after == kind else "its file type changed")
        except LayoutError as exc:
            problem = layout_error_text(exc)
        except OSError as exc:
            problem = f"the structure of its metadata blocks cannot be read ({exc})"
        if problem is None:
            after = read_tag_snapshot(tmp, timeout, with_hash=True, check_shape=False,
                                      layout=(kind_after, layout_after), extra=(CURRENT_DIGEST_TAG,))
            if after is None:
                problem = "its tags cannot be read back exactly"
            else:
                digest_now = after.pop("@" + CURRENT_DIGEST_TAG, None)
                if refresh and digest_is_current(after, digest_now):
                    intended[DIGEST_TAG] = after[DIGEST_TAG]
                subject = _items(intended.get("XMP-dc:Subject"))
                if before.get("XMP-dc:Subject") == "" and after.get("XMP-dc:Subject") == _single(subject[1:]):
                    # An empty list reads like a list with one empty item;
                    # ExifTool keeps the item and drops the empty list.
                    intended["XMP-dc:Subject"] = _single(subject[1:])
                problem = (side_file_image_problem(tmp, image_hash, after.pop(IMAGE_HASH_KEY, ""), pixel_hash)
                           or read_back_problem(intended, after, bool(warnings))
                           or maker_note_problem(img_path, tmp, bool(camera), timeout)
                           or (way_back_problem(tmp, way_back, timeout) if writes_exif(kind == "tiff", commands)
                               else None))
    if problem:
        logger.error(
            f"'{img_path}' was not changed: ExifTool's new version was thrown away because "
            f"{problem}; the backup could not have put that version back to the original."
        )
    if ok and warnings:
        # Any warning but a "[minor]" one can mean that ExifTool wrote
        # something else than it was given ("?" for a character the IPTC block
        # cannot hold, a value cut at its length limit, a date left out).
        logger.error(
            f"'{img_path}' was not changed: ExifTool's new version was thrown away because ExifTool "
            f"warned about it: {' | '.join(warnings)}"
        )
        ok = False
    if not ok or problem or after is None or after == before:
        # The image was not replaced: it is exactly as it was.
        _remove_quietly(tmp)
        _drop_entry(record, entry, bpath, old_version)
        return UNCHANGED if ok and not problem else FAILED
    try:
        if intended != planned:
            # The entry said "new" for the digest so far: a run killed right
            # after the swap must find its own value.
            _save_backup(bpath, record)
    except OSError as exc:
        logger.error(f"Could not write backup '{bpath}': {exc}. '{img_path.name}' was not changed.")
        _remove_quietly(tmp)
        _drop_entry(record, entry, bpath, old_version)
        return FAILED
    try:
        replace_with_side_file(tmp, img_path, mtime_ns)
    except OSError as exc:
        logger.error(
            f"'{img_path}' was not changed: it could not be replaced by its new version ({exc}); "
            "another program may be holding it open."
        )
        _remove_quietly(tmp)
        _drop_entry(record, entry, bpath, old_version)
        return FAILED

    try:
        entry["after"] = after
        entry["status"] = "done"
        _save_backup(bpath, record)
    except OSError as exc:
        logger.error(
            f"Could not update backup '{bpath}': {exc}. It keeps this run as pending; "
            "the next run or --restore settles it."
        )
    return APPLIED


_MISSING = object()


def _plan_backup_restore(
    record: Dict[str, Any],
    current: Dict[str, Any],
    same_image: Callable[[Dict[str, Any]], Optional[bool]],
) -> Tuple[Dict[str, Any], List[str], List[str], List[str], Optional[str]]:
    """
    What to write to undo the runs recorded in a backup.

    Returns (targets, left, undone, unsure, refusal): targets maps a family-1
    tag to the value it must get back (None = delete it); left lists the tags
    left in place - another program changed them after this tool wrote them,
    or an interrupted run left them uncertain (those are also in unsure);
    undone lists the run ids being undone; refusal says why the file must not
    be touched at all (None if it may be).

    For each tag the runs are walked from the newest back: as long as the tag
    holds what a run wrote, it goes back to what that run found. A tag that no
    longer holds what the last run wrote was changed by someone else and
    stays. A tag a previous restore left in place is still handled. A restore
    that failed its own check (status "failed") counts as one more run: what
    it wrote half-way is its own, not another program's edit.

    Every run to undo must have been made on this image (same_image: its
    image-data hash, or for a TIFF the hash of page 1's pixels, which a
    lossless recompression keeps). If any of them was not, nothing is undone
    at all: the file is refused, so the way back to the original stays open.
    """
    entries = record["entries"]
    injects = [(i, e) for i, e in enumerate(entries) if e.get("action") == "inject"]
    restores = [(i, e) for i, e in enumerate(entries)
                if e.get("action") == "restore" and e.get("status") != "failed"]
    failed_restores = [(i, e) for i, e in enumerate(entries)
                       if e.get("action") == "restore" and e.get("status") == "failed"]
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
    settled = sorted(settled + failed_restores, key=lambda item: item[0])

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
            "image data: files renamed onto each other's names, a file replaced, or the image "
            "data changed (a TIFF recompressed without the pixel identity of fix pass 3, or "
            "re-encoded with other pixels)"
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


def _history(
    record: Dict[str, Any], snapshot: Dict[str, Any]
) -> List[Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]]:
    """
    The runs and restores of a backup as (entry, tags before, tags after),
    oldest first. An interrupted run counts as far as its values show in the
    file (snapshot: the tags now); one that shows nothing is left out.
    """
    steps = []
    for entry in record["entries"]:
        before, after = entry.get("before"), entry.get("after")
        if entry.get("action") == "inject" and (entry.get("status") == "pending" or not isinstance(after, dict)):
            after, _ = _settle_pending(entry, snapshot)
            if after is None:
                continue
        steps.append((entry, before if isinstance(before, dict) else {}, after if isinstance(after, dict) else {}))
    return steps


def own_tags(record: Optional[Dict[str, Any]], snapshot: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    What the backup says about the values in the file now, as (own,
    changed_since). own: the tags that hold a value this tool wrote - exactly
    those a --restore would put back now, with the value they would get.
    changed_since: the tags another program changed after this tool wrote
    them, with the value the tool wrote. A tag in neither holds a value this
    tool did not write (or there is no backup that says so).

    Whether the runs were made on this very image is not asked: for a file
    renamed onto another's name the values differ from what the runs wrote,
    so its tags come out as changed_since, the careful side.

    The restore's plan names a tag as left only while the newest run is the
    one that wrote it. A later run that wrote other tags recorded the other
    program's value as the one it found, so that is looked up here. For the
    same reason a restore does not always name such a tag: it forgets only
    the tags it put back.
    """
    if record is None:
        return {}, {}
    targets, left, _, _, _ = _plan_backup_restore(record, snapshot, lambda entry: None)

    # The value each tag got from the newest run that changed it, and that no
    # later restore undid.
    wrote: Dict[str, Any] = {}
    for entry, before, after in _history(record, snapshot):
        if entry.get("action") == "restore":
            if entry.get("status") != "failed":
                wrote = {tag: value for tag, value in wrote.items() if tag in (entry.get("left") or [])
                         or (tag not in (entry.get("restored") or []) and after.get(tag) != value)}
            continue
        for tag in set(before) | set(after):
            if before.get(tag) != after.get(tag):
                wrote[tag] = after.get(tag)
    changed_since = {tag: wrote.get(tag) for tag in left}
    changed_since.update({tag: value for tag, value in wrote.items()
                          if tag not in targets and snapshot.get(tag) != value})
    return ({tag: value for tag, value in targets.items() if tag not in SIDE_EFFECT_TAGS},
            {tag: value for tag, value in changed_since.items() if tag not in SIDE_EFFECT_TAGS})


def tool_added_items(record: Optional[Dict[str, Any]], snapshot: Dict[str, Any], tag: str) -> List[str]:
    """
    The items of a keyword list that this tool added and that are still in
    it, whatever another program did to the rest of the list. A restore can
    bring one back: an earlier film name, if another program changed the list
    before the film was corrected. The runs of 1.1.0-dev1 and -dev2 also
    copied other programs' keywords from one list to the other: of theirs
    only the film name they wrote (it is in their UserComment) counts.
    """
    added: List[Any] = []
    ever: List[Any] = []  # what this tool added at some time, and no other program since
    held: Optional[List[Any]] = None  # the list as the last run or restore left it
    for entry, before, after in [] if record is None else _history(record, snapshot):
        old, new = _items(before.get(tag)), _items(after.get(tag))
        added = [item for item in added if item in old]  # what another program took out is not ours any more
        ever = [item for item in ever if held is None or item in held or item not in old]
        held = new
        if entry.get("action") == "restore":
            added = [item for item in new if item in added or (item in ever and item not in old)]
            continue
        fresh = [item for item in new if item not in old]
        if _entry_format(entry) < 4:
            comment = after.get("ExifIFD:UserComment")
            film = re.match(r"Film: ([^|]*?)(?: \| |$)", comment) if isinstance(comment, str) else None
            fresh = [item for item in fresh if film and item == film.group(1)]
        added = [item for item in added if item in new] + fresh
        ever += fresh
    now = _items(snapshot.get(tag))
    return [item for item in added if isinstance(item, str) and item in now]


# The tags that say something about a date, and the date they belong to.
_DATE_COMPANIONS = {
    _SUBSEC_O: _DTO, _OFFSET_O: _DTO, **{tag: _DTO for tag in _XMP_DATE_COPIES}, _IPTC_DATE: _DTO,
    _SUBSEC_D: _CREATE, _OFFSET_D: _CREATE,
}


def _entry_format(entry: Dict[str, Any]) -> int:
    """The backup format of one entry: which managed tags its run read (see BACKUP_FORMAT_VERSION)."""
    return {"1.1.0-dev1": 2, "1.1.0-dev2": 3, "1.1.0-dev3": 4, "1.1.0-dev4": 4}.get(str(entry.get("tool_version")), BACKUP_FORMAT_VERSION)


def _entry_knows(entry: Dict[str, Any], tag: str) -> bool:
    """Whether the run read this tag, so that not finding it in the entry means the file did not have it."""
    return _entry_format(entry) >= _first_format(tag)


def _says_date(value: Any, date: Any) -> bool:
    """Whether a date text says the same as an EXIF date, as far as it goes (day only, no seconds, a time zone)."""
    if not isinstance(value, str) or not isinstance(date, str):
        return False
    match = re.match(r"^(\d{4}:\d{2}:\d{2}(?: \d{2}:\d{2}(?::\d{2})?)?)(?:\.\d*)?(?:Z|[+-]\d{2}:\d{2})?$", value)
    return match is not None and date.startswith(match.group(1))


def edited_companions(record: Optional[Dict[str, Any]], snapshot: Dict[str, Any]) -> List[str]:
    """
    The companions of a date (_DATE_COMPANIONS) that hold what another
    program put there after a run of this tool: a date corrected in the XMP
    only, a fraction or a time zone added. Such a value is kept. A copy that
    only repeats the date the file had then (Lightroom writes one with every
    save) is not an edit: it follows the date.
    """
    edited = set()
    held: Optional[Dict[str, Any]] = None  # the tags as the last run or restore left them
    known: Dict[str, Any] = {}
    steps = [] if record is None else _history(record, snapshot)
    for entry, before, after in [*steps, ({}, snapshot, snapshot)]:
        for tag, date in _DATE_COMPANIONS.items():
            if held is not None and _entry_knows(known, tag) and before.get(tag) != held.get(tag):
                if before.get(tag) is None or _says_date(before[tag], held.get(date)):
                    edited.discard(tag)
                else:
                    edited.add(tag)
            if before.get(tag) != after.get(tag):
                edited.discard(tag)
        held, known = after, entry
    return sorted(edited)


def set_after_a_run(record: Optional[Dict[str, Any]], snapshot: Dict[str, Any], tag: str) -> bool:
    """Whether another program set this tag after a run of this tool, also one that did not write it, and no run did since."""
    edited = False
    held: Optional[Dict[str, Any]] = None  # the tags as the last run or restore left them
    known: Dict[str, Any] = {}
    for entry, before, after in [*([] if record is None else _history(record, snapshot)), ({}, snapshot, snapshot)]:
        if held is not None and _entry_knows(known, tag) and before.get(tag) != held.get(tag):
            edited = before.get(tag) is not None
        if before.get(tag) != after.get(tag):
            edited = False
        held, known = after, entry
    return edited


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
    out_path: Optional[Path] = None,
) -> List[str]:
    """
    ExifTool arguments for a restore: only the target tags, in their own
    groups, -P. With out_path the restored version is written there (the
    side file, see exiftool_out_name) and the image is not touched; without
    it, in place. Every line is a plain argument-file line: with `#^=` ExifTool
    keeps the value as it is ($, @, %, #, quotes, backslashes, leading and
    trailing spaces). A `#[CSTR]` line is never used: ExifTool 13.59 leaves a
    backslash before every $ and @ there. A value with a line break or a NUL,
    and a binary value, go through a value file (`-TAG#<=file`, its bytes).
    """
    args = ["-q", "-P"] + (["-o", exiftool_out_name(out_path)] if out_path is not None else ["-overwrite_original"])

    def add(tag: str, item: Any, raw: bool) -> None:
        tag = _RIGHTS_FIELD[1:] if tag == _RIGHTS else tag  # not the other languages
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
        if _is_further_iptc(tag):
            # ExifTool cannot write IPTC2 (or IPTC3...) by name; the IPTC
            # write goes to IFD0's block and its Photoshop copy, and only files
            # whose second block is that copy are written at all
            # (layout_problem, iptc2_problem). The check after the write
            # still compares it.
            continue
        if value is None:
            args.append(f"{_RIGHTS_FIELD if tag == _RIGHTS else '-' + tag}=")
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
    args.append(_abs(img_path))
    return args


def _needs_iptc_mark(block: bytes, targets: Dict[str, Tuple[Any, bool]]) -> bool:
    """Whether an IPTC block still holds text that is not ASCII once the restore has put back its targets."""
    back = {number: _items(targets[tag][0]) for tag, number in _IPTC_TEXT.items() if tag in targets}
    if any(not isinstance(word, str) or not word.isascii() for words in back.values() for word in words):
        return True
    return any(not value.isascii() for record, number, value in iptc_datasets(block) if (record, number) not in back)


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
    lock_file: Optional[Path] = None,
) -> str:
    """
    Put back the managed tags of one image. Returns "restored", "unchanged"
    (nothing to undo) or "failed". Holds the image's lock: the one --apply
    takes (lock_file, the image's format-2 backup path under the backup
    root, whether that backup exists or not: an image with only an old
    v1.0.0 backup is then locked by the same file as an --apply of it).
    Without lock_file: the backup file, else a lock under the temp folder.
    """
    lock_file = lock_file or backup_file or backup_path_for(img_path, Path(tempfile.gettempdir()) / "fmi-locks")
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

    # A side file of an interrupted --apply or --restore (this restore holds
    # the image's lock, so no other run is writing it now).
    tmp = write_tmp_path(img_path)
    if not _remove_quietly(tmp, stale=True):
        logger.error(
            f"'{img_path.name}' was not restored: its side file '{tmp.name}' is still in use (the "
            "ExifTool of an interrupted run may still be writing it; the image itself is not "
            "changed by it). Run again in a moment."
        )
        return "failed"

    # With the image-data hash: it identifies the image for the backup's runs,
    # and the restored version must have the same image data (see below).
    iptc: List[bytes] = []
    current = read_tag_snapshot(img_path, timeout, with_hash=True, iptc=iptc)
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
                try:
                    pixel_cache.append(tiff_pixel_hash(img_path))
                except PixelHashError as exc:
                    logger.warning(f"{img_path.name}: no pixel identity ({exc}).")
                    pixel_cache.append("")
            if pixel_cache[0]:
                return run_pixels == pixel_cache[0]
        if run_hash and current_hash:
            return False
        return None

    targets: Dict[str, Tuple[Any, bool]] = {}
    left: List[str] = []
    undone: List[str] = []
    unsure: List[str] = []
    if record is not None:
        planned, left, undone, unsure, refusal = _plan_backup_restore(record, current, same_image)
        if refusal:
            logger.error(
                f"'{img_path}' was not restored: {refusal}. The file and its backup are left "
                f"as they are; the original values are in the first entry's \"before\" of "
                f"'{backup_file}'."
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
        record["format_version"] = BACKUP_FORMAT_VERSION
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

    held: List[str] = []

    def hold(tag: str) -> None:
        """Leave a tag as it is now, and with it its copy in a TIFF's Photoshop block (ExifTool's IPTC2)."""
        for t in (tag, re.sub(r"^IPTC:", "IPTC2:", tag)):
            if t in targets:
                del targets[t]
                held.append(t)

    # A side-effect tag goes back too (also alone: the runs of a corrected
    # film can cancel out, and only ExifTool's own stamp is left of them),
    # unless a managed tag of its block is being left in place.
    for side_tag, prefix in SIDE_EFFECT_TAGS.items():
        if any(t.startswith(prefix) and t not in SIDE_EFFECT_TAGS for t in left):
            hold(side_tag)
    if IPTC_MARK_TAG in targets and targets[IPTC_MARK_TAG][0] is None and (
            any(_block(t) == "IPTC:" for t in left) or _needs_iptc_mark(iptc[0] if iptc else b"", targets)):
        # The mark this tool added stays as long as another program's text needs it.
        hold(IPTC_MARK_TAG)
        logger.info(f"{img_path.name}: its IPTC block stays marked as UTF-8: another program wrote text into it.")

    def not_back(after: Dict[str, Any]) -> str:
        # An interrupted run left a tag that holds neither its old value nor
        # the run's (ExifTool cut or trimmed it): it is not the original.
        logger.error(
            f"'{img_path}' is not back to its original: {', '.join(unsure)} left as it is (see the "
            f"warning above); its original value is in the first entry's \"before\" of '{backup_file}'."
        )
        return "failed"

    if not targets:
        # Nothing to put back: do not rewrite the file at all.
        logger.debug(f"{img_path.name}: managed tags already match the backup.")
        record_restore(current)
        return not_back(current) if unsure else "unchanged"
    locked = read_only_problem(img_path)
    if locked:
        logger.error(f"'{img_path}' was not restored: {locked}.")
        return "failed"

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

    # Like the apply, ExifTool writes the restored version to the side file;
    # it replaces the image (one rename) only once it has been read back. A
    # restore killed on the way leaves the image as it was (and at most the
    # side file, which the next run removes); the image is never deleted
    # and renamed again, which ExifTool's in-place write does when its own
    # rename fails (through a network share that can lose the image).
    held_now = {t: current.get(t) for t in _held_side_tags(targets)}
    wrote = False
    mtime_ns = 0
    try:
        args = _restore_args(img_path, targets, current, value_file, out_path=tmp)
        if any(not _is_further_iptc(t) for t in targets):  # else nothing ExifTool can write
            mtime_ns = img_path.stat().st_mtime_ns
            make = targets["IFD0:Make"][0] if "IFD0:Make" in targets else current.get("IFD0:Make")
            write_side_file(args, img_path, tmp, make, timeout)
            wrote = True
    except subprocess.CalledProcessError as exc:
        detail = ((exc.stderr or "") + (exc.stdout or "")).strip() or str(exc)
        if re.match(r"Error: \[minor\] .*Maker ?Notes", detail, re.IGNORECASE) and record is not None:
            # Only 1.1.0-dev5 and older wrote such a file (see way_back_problem).
            detail += (" - its maker notes are damaged and ExifTool stops at them, now that the Make goes back. On a COPY "
                       "it writes past them with -m; the original values are in the first entry's \"before\" of "
                       f"'{backup_file}'")
        logger.error(f"Restore failed for '{img_path}': {detail}")
        _remove_quietly(tmp)
        return "failed"
    except subprocess.TimeoutExpired:
        logger.error(f"Timeout restoring '{img_path}'")
        _remove_quietly(tmp)
        return "failed"
    except (OSError, SideFileError) as exc:
        logger.error(f"Restore failed for '{img_path}': {exc}")
        _remove_quietly(tmp)
        return "failed"
    finally:
        for folder in workdir:
            shutil.rmtree(folder, ignore_errors=True)

    if wrote and not tmp.exists():
        logger.error(f"'{img_path}' was not restored: ExifTool did not write the restored version to "
                     f"'{tmp}'. The image is left as it was.")
        return "failed"
    after = read_tag_snapshot(tmp if wrote else img_path, timeout, with_hash=wrote)
    if after is None:
        _remove_quietly(tmp)
        logger.error(f"'{img_path}' was not restored: the restored version cannot be read back (see "
                     "above). The image is left as it was.")
        return "failed"
    side_hash = after.pop(IMAGE_HASH_KEY, "")
    if wrote and after != current:
        # The restored version must hold the image's own image data before
        # it replaces the image (see side_file_image_problem).
        image_pixels = ""
        if is_tiff:
            if not pixel_cache:
                try:
                    pixel_cache.append(tiff_pixel_hash(img_path))
                except PixelHashError as exc:
                    logger.warning(f"{img_path.name}: no pixel identity ({exc}).")
                    pixel_cache.append("")
            image_pixels = pixel_cache[0]
        problem = side_file_image_problem(tmp, current_hash, side_hash, image_pixels)
        note = maker_note(img_path) or b""
        if not problem and note.startswith(SILVERFAST_NOTE) and maker_note(tmp) != note:
            problem = "SilverFast's maker note is not the same in it"
        if problem:
            _remove_quietly(tmp)
            logger.error(f"'{img_path}' was not restored: its restored version was thrown away because "
                         f"{problem}. The image is left as it was.")
            return "failed"
        try:
            replace_with_side_file(tmp, img_path, mtime_ns)
        except OSError as exc:
            _remove_quietly(tmp)
            logger.error(f"'{img_path}' was not restored: it could not be replaced by its restored "
                         f"version ({exc}); another program may be holding it open. The image is "
                         "left as it was.")
            return "failed"
    else:
        _remove_quietly(tmp)  # nothing changed: the image stays as it is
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
        if record is not None and backup_file is not None and after != current:
            # Recorded as a failed restore: the next --restore takes what this
            # one wrote for its own (not for another program's edit), tries
            # again, and fails again rather than leave the value as it is.
            pixels = pixel_cache[0] if pixel_cache else ""
            if is_tiff and not pixels:
                try:
                    pixels = tiff_pixel_hash(img_path)
                except PixelHashError:
                    pass
            failed_entry: Dict[str, Any] = {
                "action": "restore",
                "status": "failed",
                "time": _now(),
                "tool_version": __version__,
                "image_hash": current_hash,
                "pixel_hash": pixels,
                "before": current,
                "after": after,
                "wrong": sorted(wrong),
                "left": [],
            }
            record["entries"].append(failed_entry)
            record["format_version"] = BACKUP_FORMAT_VERSION
            try:
                _save_backup(backup_file, record)
            except OSError as exc:
                logger.warning(f"Could not record the failed restore in '{backup_file}': {exc}")
        return "failed"
    record_restore(after)
    if unsure:
        return not_back(after)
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
            # Locked by the same file as --apply (v2), also when only the old
            # backup exists: an --apply and a --restore of this image at the
            # same time must keep each other out (they share the side file).
            status = restore_image(img, v2 if has_v2 else None, v1 if has_v1 else None, timeout, lock_file=v2)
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


# SilverFast writes its own maker note (130 bytes, not an IFD) into its
# TIFFs. With a Make whose maker notes are an IFD (Canon, Nikon, Minolta...)
# ExifTool tries to read it as one and refuses the whole file with this
# error; it passes only with -m, which hides every minor warning too.
SILVERFAST_NOTE = b"LSI1\0"
_NOTE_ERROR = "Error: [minor] Maker notes could not be parsed"
_NOTE_WARNING = "Warning: Maker notes could not be parsed"  # the same with -m
_NEUTRAL_MAKE = "SilverFast"
_NOTE_HINT = ("it has maker notes that ExifTool cannot read with this camera_make, and it writes no TIFF then; take "
              "camera_make and camera_model out of this folder's metadata file, or accept that this file is left")


class SideFileError(Exception):
    """A step of writing a side file did not do what it should; the side file must be thrown away."""


def write_side_file(
    args: List[str], img_path: Path, tmp: Path, make: Any, timeout: int, new_digest: bool = False
) -> subprocess.CompletedProcess:
    """
    Run ExifTool with args (the last one is the image), which writes the
    image's new version to the side file tmp. Returns ExifTool's result, with
    the stderr of every step but the one below. new_digest: make the
    IPTCDigest current (refresh_digest). make: the Make the new version has
    (None: none).

    A file with SilverFast's maker note that ExifTool refuses only because of
    that note (_NOTE_ERROR) is written in two steps: everything with a
    neutral Make, as any other file, so every warning is seen; then the Make
    alone over the side file, with -m (_write_make).
    """
    try:
        result = run_exiftool_with_args_file(args, timeout=timeout)
        neutral = False
    except subprocess.CalledProcessError as exc:
        errors = exiftool_warnings(exc.stderr or "")[1]
        if (len(errors) != 1 or not errors[0].startswith(_NOTE_ERROR)
                or not (make is None or (isinstance(make, str) and not _needs_value_file(make)))
                or not (maker_note(img_path) or b"").startswith(SILVERFAST_NOTE)):
            raise
        _remove_quietly(tmp)
        result = run_exiftool_with_args_file([*args[:-1], f"-IFD0:Make={_NEUTRAL_MAKE}", args[-1]], timeout=timeout)
        neutral = True
    if tmp.exists():  # else the caller says so
        if new_digest:
            result.stderr += refresh_digest(tmp, timeout)
        if neutral:
            _write_make(tmp, make, timeout)
    return result


def _write_make(tmp: Path, make: Optional[str], timeout: int) -> None:
    """
    Write the Make, and nothing else, into a side file with SilverFast's
    maker note, past ExifTool's error about that note. -m would hide a minor
    warning, so what it did is read from the file's own structure: no other
    tag of any page may have changed. Raises SideFileError if one has, or if
    ExifTool says anything but that it could not read the note.
    """
    def entries() -> Dict[Tuple[str, int], Tuple[int, int, bytes]]:
        with open(tmp, "rb") as f:
            return {key: value for key, value in tiff_entries(f).items() if key[1] not in _OFFSET_TAGS}

    try:
        before = entries()
        result = run_exiftool_with_args_file(
            ["-m", "-q", "-P", "-overwrite_original", "-IFD0:Make=" if make is None else f"-IFD0:Make#^={make}",
             _abs(tmp)], timeout=timeout)
        after = entries()
    except (LayoutError, struct.error) as exc:
        raise SideFileError(f"the structure of its new version cannot be read ({exc})")
    said = [line for line in result.stderr.splitlines() if line.strip() and not line.startswith(_NOTE_WARNING)]
    changed = sorted(key for key in set(before) | set(after)
                     if before.get(key) != after.get(key) and key != ("IFD0", 271))
    if said or changed:
        raise SideFileError("writing the Make next to SilverFast's maker note did more than that ("
                            + "; ".join(said + [f"tag {tag} of {where}" for where, tag in changed]) + ")")


def refresh_digest(path: Path, timeout: int) -> str:
    """
    Make the IPTCDigest of a side file the one of its IPTC block, if it is
    not. ExifTool's "new" does that in a JPEG; in a TIFF it hashes the block
    before it pads it to 4 bytes and reads it padded, so the digest it wrote
    is never current. The value it computes when it reads the file is written
    then, in a second pass over the side file. Returns ExifTool's stderr.
    """
    result = run_exiftool_with_args_file(
        ["-j", "-G1", "-n", f"-{DIGEST_TAG}", f"-{CURRENT_DIGEST_TAG}", _abs(path)], timeout=timeout)
    tags = json.loads(result.stdout)[0]
    current = tags.get(CURRENT_DIGEST_TAG)
    if not current or tags.get(DIGEST_TAG) == current:
        return ""
    return run_exiftool_with_args_file(
        ["-q", "-P", "-overwrite_original", f"-{DIGEST_TAG}#={current}", _abs(path)], timeout=timeout).stderr


def apply_exif_commands(
    image_path: Path,
    commands: List[Tuple[str, str, str, str]],
    timeout: int = 60,
    out_path: Optional[Path] = None,
    new_digest: bool = False,
    make: Any = None,
    leave_out: Sequence[str] = (),
) -> Optional[subprocess.CompletedProcess]:
    """
    Apply ExifTool commands to an image. Returns ExifTool's result (with its
    stderr: see exiftool_warnings), or None if it failed. With out_path,
    ExifTool writes the new version there and the image is not touched
    (backup_and_apply checks it before it replaces the image). new_digest,
    make: see write_side_file. leave_out: see invented_tag_args.
    """
    if not commands:
        return subprocess.CompletedProcess([], 0, "", "")

    # -q: no summary lines, so stderr holds warnings only.
    args: List[str] = ["-q"]
    # -P keeps the file's modified date: for most scans it is the only record
    # of when they were scanned.
    args.append("-P")
    if out_path is None:
        args.append("-overwrite_original")
    else:
        # -o reads its file name as a format ("%d", "%f", "%c"...): the
        # side file's own path, every "%" escaped (see exiftool_out_name).
        args += ["-o", exiftool_out_name(out_path)]
    for field, _, new_val, _ in commands:
        # Bug A fix: ExifTool operators like += already include = in the field name
        # Don't add another = or we get -Keywords+==value (keyword starts with =)
        tag, op = (field[:-2], field[-2:]) if field.endswith(("+=", "-=")) else (
            (field[:-1], "=") if field.endswith("=") else (field, "="))
        if not re.match(r"^-[-_0-9A-Z:]+$", tag, re.IGNORECASE):
            raise ValueError(f"unexpected ExifTool tag argument {field!r}")
        # ExifTool drops ONE space after the "=" of a plain argument-file line
        # (`-TAG= value`): this space is the one it drops, so a value that
        # starts with spaces keeps all of them.
        args.append(f"{tag}{op} {new_val}")
    args += leave_out
    args.append(_abs(image_path))

    try:
        mtime_ns = image_path.stat().st_mtime_ns
        if out_path is None:
            result = run_exiftool_with_args_file(args, timeout=timeout)
            keep_mtime(image_path, mtime_ns)
        else:
            result = write_side_file(args, image_path, out_path, make, timeout, new_digest)
        logger.debug(f"ExifTool OK: {image_path}")
        return result
    except subprocess.CalledProcessError as exc:
        hint = f" ({_NOTE_HINT})" if _NOTE_ERROR in (exc.stderr or "") else ""
        logger.error(f"Failed to write EXIF to '{image_path}': {(exc.stderr or '').strip() or exc}{hint}")
        return None
    except subprocess.TimeoutExpired:
        logger.error(f"Timeout writing EXIF to '{image_path}'")
        return None
    except (OSError, ValueError, IndexError, SideFileError) as exc:
        logger.error(f"Failed to write EXIF to '{image_path}': {exc}")
        return None


# ---------------------------------------------------------------------------
# Report and table
# ---------------------------------------------------------------------------
def output_file_problem(path: Path, start: bytes) -> Optional[str]:
    """
    Why --report or --log must not write to this file (None if it may): a
    slip in the command line must not cost an image, a metadata file or any
    other file. start: a regular expression for how an existing file of
    this kind starts.
    """
    if path.suffix.lower() in SUPPORTED_EXTENSIONS or path.name.lower() in METADATA_FILENAMES or path.is_dir():
        return f"'{path}' is no file for a report or a log"
    if not path.parent.is_dir():
        return f"the folder of '{path}' does not exist"
    if path.exists() and path.stat().st_size:
        with open(path, "rb") as f:
            if not re.match(start, f.read(200)):
                return f"'{path}' exists and is not one that this tool wrote"
    return None


class Report:
    """
    The CSV file of --report: one line per image and change, and one for each
    image (or folder) that is left as it is, with the reason. UTF-8 with a
    mark, so that Excel reads it.
    """

    COLUMNS = ("folder", "file", "tag", "action", "old", "new", "result", "reason")

    def __init__(self, path: Path) -> None:
        problem = output_file_problem(path, re.escape(",".join(self.COLUMNS).encode("utf-8-sig")))
        if problem:
            raise OSError(problem)
        self._file = open(path, "w", encoding="utf-8-sig", newline="")
        self._csv = csv.writer(self._file)
        self._csv.writerow(self.COLUMNS)

    def add(self, folder: Path, name: str, result: str, reason: str = "",
            commands: Sequence[Tuple[str, str, str, str]] = ()) -> None:
        for field, old, new, _ in commands:
            action = {"-=": "remove", "+=": "add"}.get(field[-2:], "delete" if field.endswith("=") else "set")
            self._csv.writerow((folder, name, _COMMAND_TARGETS.get(field, field), action, old, new, result, reason))
        if not commands:
            self._csv.writerow((folder, name, "", "", "", "", result, reason))

    def flush(self) -> None:
        self._file.flush()

    def close(self) -> None:
        self._file.close()


def _reasons(said: Sequence[Tuple[int, str]], failed: bool) -> str:
    """What the log said about an image, as one text: the errors if it failed, else its notes and warnings."""
    return " / ".join(text for level, text in said if (level >= logging.ERROR) == failed)


def folder_summary(folder: Path, analyses: Sequence["Analysis"], apply: bool) -> str:
    """One line on what a run does (or would do) in a folder."""
    changing = [a for a in analyses if a.commands]
    tags: Dict[str, int] = {}
    for a in changing:
        for tag in dict.fromkeys(_COMMAND_TARGETS[command[0]] for command in a.commands):
            tags[tag] = tags.get(tag, 0) + 1
    parts = [f"{len(changing)} of {len(analyses)} image(s) {'to change' if apply else 'would change'} ("
             + ", ".join(f"{re.sub(r'^(IFD0|ExifIFD):', '', tag)} {n}" for tag, n in tags.items()) + ")"]
    for status, text in ((ANALYSIS_FAILED, "refused (see above)"), (SKIPPED, "skipped (made by a camera)")):
        n = sum(a.status == status for a in analyses)
        if n:
            parts.append(f"{n} {text}")
    return f"{folder}: " + ", ".join(parts)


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
                escape(img_path.name),  # "[x]" is text here, not Rich's markup
                field.lstrip("-"),
                escape(current) or "(empty)",
                escape(new_val),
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
def in_write_order(commands: List[Tuple[str, str, str, str]]) -> List[Tuple[str, str, str, str]]:
    """The commands block by block: EXIF, XMP, IPTC (its character set first), the IPTC digest."""
    def place(command: Tuple[str, str, str, str]) -> int:
        field = command[0]
        for i, start in enumerate((_NEW_DIGEST[0], _IPTC_MARK, "-IPTC:", "-XMP")):
            if field.startswith(start):
                return (5, 3, 4, 2)[i]
        return 1
    return sorted(commands, key=place)


class AnalysisOptions(NamedTuple):
    """The choices that decide what is written to an image. images: how many the folder has."""

    cleanup_xmp_dtd: bool = False
    include_camera_files: bool = False
    timeout: int = 60
    images: int = 1
    replace_usercomment: bool = False


ANALYSED, SKIPPED, ANALYSIS_FAILED = "analysed", "skipped", "failed"


class Analysis(NamedTuple):
    """
    What a run would do to one image: the commands (none: nothing to change)
    and the tags they were worked out from (see backup_and_apply), or the
    status SKIPPED or ANALYSIS_FAILED (the reason has been logged).
    """

    status: str
    commands: List[Tuple[str, str, str, str]]
    snapshot: Dict[str, Any]
    said: Sequence[Tuple[int, str]] = ()  # what the log says about it: (level, message)


def analyse_image(
    img_path: Path,
    metadata: Dict[str, Any],
    index: int,
    backup_root: Path,
    options: AnalysisOptions,
) -> Analysis:
    """
    Work out what the metadata file changes in one image. Reads only: the
    image, and its backup if there is one (the backup root is never created
    here). index: the image's place in its folder (see frame_datetime).
    Everything the run refuses to write is refused here already, as
    far as it can be told without writing, so the dry run names it.
    """
    failed = Analysis(ANALYSIS_FAILED, [], {})
    iptc: List[bytes] = []
    snapshot = read_tag_snapshot(img_path, options.timeout, extra=(*CAMERA_TAGS, CURRENT_DIGEST_TAG), iptc=iptc)
    if snapshot is None:
        return failed  # read_tag_snapshot said why
    digest_now = snapshot.get("@" + CURRENT_DIGEST_TAG)
    camera = [t for t in CAMERA_TAGS if "@" + t in snapshot]
    snapshot = {tag: value for tag, value in snapshot.items() if not tag.startswith("@")}
    if camera and not options.include_camera_files:
        logger.warning(
            f"{img_path.name}: skipped, it was made by a camera, not by a scanner (it has "
            f"{' and '.join(t.partition(':')[2] for t in camera)}). If it is a scan made with a camera, "
            "use --include-camera-files."
        )
        return Analysis(SKIPPED, [], snapshot)
    problem = name_problem(img_path)
    if problem:
        logger.error(f"'{img_path.name}' was not changed: {problem}.")
        return failed
    try:
        record = _load_backup(backup_path_for(img_path, backup_root))
        own, changed_since = own_tags(record, snapshot)
        edited = edited_companions(record, snapshot)
        if set_after_a_run(record, snapshot, "IFD0:Model"):  # then it is no scanner's (see build_exif_commands)
            changed_since.setdefault("IFD0:Model", None)
        tool_added = {tag: tool_added_items(record, snapshot, tag) for tag in ("IPTC:Keywords", "XMP-dc:Subject")}
    except BackupError as exc:
        logger.error(f"{exc}. '{img_path.name}' was not changed; fix or move that file first.")
        return failed
    try:
        commands = date_commands(snapshot, own, changed_since, metadata, index, options.cleanup_xmp_dtd,
                                 img_path.name, options.images, edited)
    except DateRefused as exc:
        logger.error(f"'{img_path.name}' was not changed: {exc}.")
        return failed
    commands += build_exif_commands(metadata, snapshot, tool_added, own, changed_since,
                                    options.replace_usercomment, img_path.name, v100_camera(img_path))
    state = iptc_text_state(iptc[0] if iptc else None)
    commands += iptc_mark_commands(state, commands)
    if digest_is_current(snapshot, digest_now) and any(c[0].startswith("-IPTC:") for c in commands):
        # A digest that was not current, or is not there, is left so.
        commands.append((_NEW_DIGEST[0], snapshot[DIGEST_TAG], _NEW_DIGEST[1], "IPTC digest (kept current)"))
    commands = in_write_order(commands)
    if commands:
        problem = (read_only_problem(img_path)
                   or iptc_text_problem(state, commands)
                   or restore_problem(snapshot, intended_values(snapshot, commands))
                   or write_problem(img_path, iptc[0] if iptc else None, commands, snapshot, options.timeout, own))
        if problem:
            logger.error(f"'{img_path.name}' was not changed: {problem}.")
            return failed
        if img_path.suffix.lower() in (".tif", ".tiff"):
            problem = tiff_pixel_problem(img_path)
            if problem:
                logger.error(_no_pixels_text(img_path, problem))
                return failed
        if camera and any(c[0].startswith(("-EXIF:Make", "-EXIF:Model", "-IFD0:Model")) for c in commands):
            logger.info(f"{img_path.name}: only the write shows whether the camera's maker notes read the same with "
                        "the new Make and Model; if they do not, it is refused then.")
    return Analysis(ANALYSED, commands, snapshot)



def name_leftovers(folder: Path) -> None:
    """
    Name the temporary files that ExifTool left in a folder when another
    program's write was interrupted. They are not touched. (This tool's own
    side files are removed by its next run of the image.)
    """
    suffix = "_exiftool_tmp"
    for file in sorted(folder.glob("*" + suffix)):
        image = file.name[:-len(suffix)]
        if image.endswith(WRITE_TMP_SUFFIX):
            continue
        if (folder / image).exists():
            logger.warning(f"'{file}' was left there by an interrupted ExifTool (not by this run). If no program is "
                           f"writing now and '{image}' opens, it is safe to delete.")
        else:
            logger.warning(f"'{file}' was left there by an interrupted ExifTool, and there is no '{image}': it may be "
                           "the only copy of that image. Do not delete it before you have looked at it.")


def process_folder(
    folder: Path,
    metadata: Dict[str, Any],
    apply: bool,
    workers: int = 1,
    timeout_override: Optional[int] = None,
    cleanup_xmp_dtd: bool = False,
    backup_root: Path = DEFAULT_BACKUP_ROOT,
    include_camera_files: bool = False,
    replace_usercomment: bool = False,
    details: bool = False,
    report: Optional[Report] = None,
) -> Tuple[int, int, int]:
    """
    Process a single film-roll folder.
    Returns (modified, failed, skipped): images that were (or would be)
    modified, images that failed at any stage (read, backup, or apply), and
    camera photos left alone. details: print every change, not only one line
    for the folder. report: gets every change and every image left as it is.
    """
    name_leftovers(folder)
    images = get_image_files(folder)
    if not images:
        logger.info(f"No images found in: {folder}")
        return 0, 0, 0

    problem = metadata_problem(metadata)
    if problem:
        logger.error(f"Nothing written in {folder}: {problem}.")
        if report:
            report.add(folder, "", "folder left out", problem)
        return 0, len(images), 0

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

    # Phase 1: Analysis (parallel if workers > 1)
    # The place in the folder is fixed here, before any image is read: a file
    # that fails or is skipped keeps its second.
    options = AnalysisOptions(cleanup_xmp_dtd, include_camera_files, timeout, len(images), replace_usercomment)

    def analyse(index: int, img_path: Path) -> Analysis:
        with _listener.listen() as said:
            try:
                analysis = analyse_image(img_path, metadata, index, backup_root, options)
            except Exception as exc:  # one bad file must not stop the folder
                logger.error(f"Failed to analyze {img_path}: {exc}")
                analysis = Analysis(ANALYSIS_FAILED, [], {})
        return analysis._replace(said=said)

    if workers > 1 and len(images) > 1:
        logger.info(f"Analyzing with {workers} parallel workers...")
        with ThreadPoolExecutor(max_workers=workers) as ex:
            analyses = list(ex.map(analyse, range(len(images)), images))
    else:
        analyses = [analyse(index, img_path) for index, img_path in enumerate(images)]

    failed_count = sum(a.status == ANALYSIS_FAILED for a in analyses)
    skipped_count = sum(a.status == SKIPPED for a in analyses)
    if skipped_count:
        logger.info(f"{skipped_count} image(s) skipped in {folder} (made by a camera).")
    images_to_apply = {img_path: a for img_path, a in zip(images, analyses) if a.commands}
    all_changes = [(img_path, *command) for img_path, a in images_to_apply.items() for command in a.commands]
    if report:
        for img_path, a in zip(images, analyses):
            if a.status != ANALYSED or not a.commands or not apply:
                failed = a.status == ANALYSIS_FAILED
                result = ("refused" if failed else "skipped" if a.status == SKIPPED
                          else "would change" if a.commands else "no change")
                report.add(folder, img_path.name, result, _reasons(a.said, failed), a.commands)
        report.flush()

    if not all_changes:
        if failed_count:
            logger.info(f"No image to change in: {folder} ({failed_count} of {len(images)} refused, see above)")
        else:
            logger.info(f"No changes needed in: {folder}")
        return 0, failed_count, skipped_count

    if details:
        print_dry_run_table(all_changes)
    logger.info(folder_summary(folder, analyses, apply))

    if not apply:
        return len(images_to_apply), failed_count, skipped_count

    # Phase 2: back up each image's managed tags, write, record what was written.
    # Done per image, so no image is ever written without its own backup.
    logger.info(f"Backups of the managed tags go to: {backup_root}")

    def write(img_path: Path) -> str:
        a = images_to_apply[img_path]
        with _listener.listen() as said:
            try:
                result = backup_and_apply(img_path, a.commands, backup_root, timeout, a.snapshot)
            except Exception as exc:  # one bad file must not stop the folder
                logger.error(f"Failed to apply {img_path}: {exc}")
                result = FAILED
        if result == APPLIED:
            logger.info(f"Applied: {img_path.name}")
        elif result == UNCHANGED:
            logger.info(f"Not changed (ExifTool had nothing to change): {img_path.name}")
        written[img_path] = (result, said)
        return result

    written: Dict[Path, Tuple[str, Sequence[Tuple[int, str]]]] = {}
    try:
        if workers > 1 and len(images_to_apply) > 1:
            logger.info(f"Applying with {workers} parallel workers...")
            with ThreadPoolExecutor(max_workers=workers) as ex:
                results = list(ex.map(write, images_to_apply))
        else:
            results = [write(img_path) for img_path in images_to_apply]
    finally:  # an interrupted run reports what it had done
        if report:
            for img_path, a in images_to_apply.items():
                if img_path in written:
                    result, said = written[img_path]
                    report.add(folder, img_path.name,
                               {APPLIED: "changed", UNCHANGED: "no change"}.get(result, "refused"),
                               _reasons(said if result == FAILED else a.said, result == FAILED), a.commands)
            report.flush()
    return results.count(APPLIED), failed_count + results.count(FAILED), skipped_count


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
        default=None,
        help="No longer used (accepted so that old commands still run): the roll date "
             "replaces whatever date the scanner wrote.",
    )
    parser.add_argument(
        "--include-camera-files",
        action="store_true",
        help="Also process files made by a camera (they have an ExposureTime or an FNumber). "
             "By default they are skipped: a camera photo in a roll folder has its own real "
             "date. Use it for film scanned with a camera.",
    )
    parser.add_argument(
        "--replace-usercomment",
        action="store_true",
        help="Replace a UserComment that another program wrote. By default it is left as it "
             "is, with a warning.",
    )
    parser.add_argument(
        "--author",
        default="",
        metavar="TEXT",
        help="The author (EXIF Artist, XMP creator, IPTC by-line) for every folder whose metadata "
             "file has none. A folder with author=none is left out.",
    )
    parser.add_argument(
        "--copyright",
        default="",
        metavar="TEXT",
        help="The copyright text (EXIF, XMP, IPTC) for every folder whose metadata file has none. "
             "A folder with copyright=none is left out.",
    )
    parser.add_argument(
        "--copyright-from",
        type=Path,
        default=None,
        metavar="PHOTO",
        help="Take the copyright text from the EXIF Copyright of this photo.",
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
        default=None,
        help="No longer used (accepted so that old commands still run): the film name is "
             "added where it is missing, and no other keyword is changed.",
    )
    parser.add_argument(
        "--cleanup-xmp-dtd",
        action="store_true",
        help="Remove legacy XMP-exif:DateTimeDigitized values. "
             "Useful for cleaning up files processed by older script versions.",
    )
    parser.add_argument(
        "--details",
        action="store_true",
        help="Print a table of every change of every image. By default one line per folder "
             "and the images that are refused, with the reason.",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        metavar="FILE.csv",
        help="Write one line per image and change to this CSV file (folder, file, tag, action, "
             "old, new, result, reason), also for the images that are refused or skipped.",
    )
    parser.add_argument(
        "--log",
        type=Path,
        default=None,
        metavar="FILE",
        help="Also write everything the run says to this file (added at its end).",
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
    if args.report and args.restore:
        parser.error("--report is for the dry run and --apply, not for --restore (use --log)")
    if args.copyright and args.copyright_from:
        parser.error("give --copyright or --copyright-from, not both")
    return args


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> None:
    args = parse_cli_args()

    if args.verbose:
        logger.setLevel(logging.DEBUG)
    if args.log:
        log_path = Path(_abs(args.log.expanduser()))
        problem = output_file_problem(log_path, rb"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \| ")
        if problem:
            error_exit(f"--log: {problem}.")
        try:
            handler = logging.FileHandler(log_path, encoding="utf-8")
        except OSError as exc:
            error_exit(f"--log: {exc}")
        handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s", "%Y-%m-%d %H:%M:%S"))
        logging.getLogger().addHandler(handler)

    # Absolute from here on: every file is then read and written by the same
    # exact path (a relative " x.jpg" would lose its leading space).
    args.path = Path(_abs(args.path))

    # Validate path
    if not args.path.exists():
        error_exit(f"Path not found: {args.path}")
    if not args.path.is_dir():
        error_exit(f"Path is not a directory: {args.path}")

    # Check dependencies
    logger.info(f"film-metadata-injector {__version__}")
    if args.scanner_threshold is not None:
        logger.info("--scanner-threshold is no longer used: the roll date replaces whatever date the scanner wrote.")
    if args.dedup_mode is not None:
        logger.info("--dedup-mode is no longer used: only the film name is added, other keywords are not changed.")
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

    defaults = {"author": _text(args.author), "copyright": _text(args.copyright)}
    if args.copyright_from:
        try:
            defaults["copyright"] = read_copyright(args.copyright_from.expanduser())
        except ValueError as exc:
            error_exit(f"--copyright-from: {exc}.")
        logger.info(f"The copyright text ({len(defaults['copyright'])} characters) is that of '{args.copyright_from}'.")
    problem = metadata_problem(defaults)
    if problem:
        error_exit(f"--author, --copyright: {problem}.")

    report: Optional[Report] = None
    if args.report:
        try:
            report = Report(Path(_abs(args.report.expanduser())))
        except OSError as exc:
            error_exit(f"--report: {exc}")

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
    total_skipped = 0
    bad_folders: List[Path] = []  # their metadata file cannot be used

    for folder, meta_file in target_folders.items():
        logger.info(f"Processing: {folder} (metadata: {meta_file.name})")

        try:
            metadata = with_defaults(read_metadata(meta_file), defaults)
        except MetadataParseError as exc:
            logger.error(f"Nothing written in {folder}: {meta_file.name}: {exc}.")
            bad_folders.append(folder)
            if report:
                report.add(folder, "", "folder left out", f"{meta_file.name}: {exc}")
            continue
        if not any(_text(value).strip() for value in metadata.values()):
            logger.info(f"{meta_file.name} is empty (every field blank): it asks for no change.")

        # One bad folder must not abort the remaining folders of a batch.
        try:
            modified, failed, skipped = process_folder(
                folder, metadata, args.apply, args.workers,
                args.timeout, args.cleanup_xmp_dtd,
                backup_root, args.include_camera_files, args.replace_usercomment, args.details, report,
            )
        except Exception as exc:
            logger.exception(f"Unexpected error processing {folder}: {exc}")
            total_failed += 1
            if report:
                report.add(folder, "", "folder left out", str(exc))
            continue
        total_modified += modified
        total_failed += failed
        total_skipped += skipped

    action = "applied" if args.apply else "detected (dry-run)"
    logger.info(f"Total images {action}: {total_modified}")
    if report:
        report.close()
        logger.info(f"Report: {args.report}")
    if not args.apply:
        logger.info("Dry-run mode: nothing was written. Use --apply to execute changes. It can still refuse an image, "
                    "if ExifTool finds something in it that shows only when it writes.")
    if total_skipped:
        logger.warning(f"Total images skipped (made by a camera): {total_skipped}")
    if total_failed:
        logger.error(f"Total images with failures: {total_failed}")
    if bad_folders:
        logger.error(f"Folders left out, their metadata file cannot be used: {len(bad_folders)} "
                     f"({'; '.join(str(f) for f in bad_folders)})")
    if total_failed or bad_folders:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
        logger.error("Interrupted by user (Ctrl+C).")
        sys.exit(130)
