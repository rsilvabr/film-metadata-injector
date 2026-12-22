#!/usr/bin/env python3
"""
The shape table: one entry per kind of file the script meets (containers and
date states), built byte by byte, with what a run must do to it.
tests/test_shape_matrix.py takes every row through dry run, apply, second
apply, an edit of the metadata file, restore and second restore.

To add a row: add a Row to ROWS (its id becomes the test name). after and
after_edit name only the tags the row is about; everything the script does
not manage is compared for every row anyway.
"""

import hashlib
import struct
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple, Union

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_restore_backup import (  # noqa: E402
    DAMAGED_IPTC, MAKE_EPSON, PS_SIG, XMP_SIG, iptc_block, iptc_city, jpeg_with_segments, photoshop_block,
    tiff_with_blocks, xmp_packet)

Entry = Tuple[int, int, bytes]  # tag, type, value bytes

BASE_INI = "camera_make=Olympus\ncamera_model=Pen-F\nfilm=Kodak Gold 200\nnotes=trip\n"
INI = BASE_INI + "iso=200\ndate=2023-03-01\n"
EDITED = BASE_INI + "iso=400\ndate=2023-03-08\n"
GOLD, PORTRA, FUJI = "Kodak Gold 200", "Kodak Portra 400", "Fuji \u696d\u52d9\u7528400"
V, V2 = "2023:03:01 00:00:00", "2023:03:08 00:00:00"
OLD, SCANNED, SCAN_INI = "2019:08:15 15:02:12", "2019:06:03 11:13:51", "2024:03:10 00:00:00"

DTO, CREATE = "ExifIFD:DateTimeOriginal", "ExifIFD:CreateDate"
SUB_O, OFF_O = "ExifIFD:SubSecTimeOriginal", "ExifIFD:OffsetTimeOriginal"
SUB_D, OFF_D = "ExifIFD:SubSecTimeDigitized", "ExifIFD:OffsetTimeDigitized"
XMP_DTD, XMP_DTO, XMP_CREATED = (
    "XMP-exif:DateTimeDigitized", "XMP-exif:DateTimeOriginal", "XMP-photoshop:DateCreated")

IPTC_DATE, IPTC_DAY = "IPTC:DateCreated", "2019:05:08 00:00:00"

FRONTIER_BLANK = "    :  :     :  :  "
NORITSU_BLANK = " " * 19


# ---------------------------------------------------------------------------
# Blocks
# ---------------------------------------------------------------------------
def text_entry(tag: int, value: str) -> Entry:
    return tag, 2, value.encode("utf-8") + b"\0"


def exif_dates(original: Optional[str] = None, created: Optional[str] = None, subsec: Optional[str] = None,
               offset: Optional[str] = None, subsec_d: Optional[str] = None,
               offset_d: Optional[str] = None) -> List[Entry]:
    fields = ((0x9003, original), (0x9004, created), (0x9291, subsec), (0x9011, offset), (0x9292, subsec_d),
              (0x9012, offset_d))
    return sorted(text_entry(tag, value) for tag, value in fields if value is not None)


CAMERA = [(0x829A, 5, struct.pack("<II", 1, 50)), (0x829D, 5, struct.pack("<II", 18, 10))]


# SilverFast's own maker note: 130 bytes that are not an IFD. ExifTool refuses to write a TIFF that has it when the Make
# is one whose maker notes are an IFD (Canon, Nikon, Minolta...).
SILVERFAST_NOTE = (0x927C, 7, b"LSI1\0\x0f\xc0\x02\0\x01\0\0\0\x08\xc0\x09\0\x01" + bytes(range(112)))


def exif_app1(ifd0: List[Entry], exif: Optional[List[Entry]]) -> bytes:
    """A JPEG's EXIF segment: IFD0 with these entries and an ExifIFD with those (None: no ExifIFD)."""
    out = bytearray(b"II*\0" + struct.pack("<I", 8))

    def ifd(entries: List[Tuple[int, int, int, bytes]]) -> None:
        extra_at = len(out) + 2 + 12 * len(entries) + 4
        extra = bytearray()
        out.extend(struct.pack("<H", len(entries)))
        for tag, typ, count, raw in entries:
            if len(raw) > 4:
                field = struct.pack("<I", extra_at + len(extra))
                extra.extend(raw + b"\0" * (len(raw) % 2))
            else:
                field = raw.ljust(4, b"\0")
            out.extend(struct.pack("<HHI", tag, typ, count) + field)
        out.extend(struct.pack("<I", 0) + extra)

    def counted(entries: List[Entry]) -> List[Tuple[int, int, int, bytes]]:
        return [(tag, typ, len(raw) // {3: 2, 4: 4, 5: 8}.get(typ, 1), raw) for tag, typ, raw in sorted(entries)]

    first = counted(ifd0)
    if exif is None:
        ifd(first)
        return b"Exif\0\0" + bytes(out)
    size = 2 + 12 * (len(first) + 1) + 4 + sum(len(r) + len(r) % 2 for *_, r in first if len(r) > 4)
    ifd([*first, (0x8769, 4, 1, struct.pack("<I", 8 + size))])
    assert len(out) == 8 + size
    ifd(counted(exif))
    return b"Exif\0\0" + bytes(out)


def xmp_dates(**dates: str) -> bytes:
    """An XMP packet with these dates: exif_DateTimeOriginal="2019-08-15T15:02:12"..."""
    attributes = " ".join(f"{name.replace('_', ':')}='{value}'" for name, value in dates.items())
    return (
        "<?xpacket begin='\ufeff' id='W5M0MpCehiHzreSzNTczkc9d'?><x:xmpmeta xmlns:x='adobe:ns:meta/' x:xmptk='TK'>"
        "<rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'><rdf:Description rdf:about='' "
        "xmlns:exif='http://ns.adobe.com/exif/1.0/' xmlns:photoshop='http://ns.adobe.com/photoshop/1.0/' "
        f"{attributes}/></rdf:RDF></x:xmpmeta><?xpacket end='w'?>").encode()


def dataset(number: int, value: str) -> bytes:
    return bytes([0x1C, 2, number]) + struct.pack(">H", len(value)) + value.encode("ascii")


def ds(record: int, number: int, value: bytes) -> bytes:
    return bytes([0x1C, record, number]) + struct.pack(">H", len(value)) + value


UTF8_MARK, V4 = ds(1, 90, b"\x1b%G"), ds(2, 0, b"\0\x04")


def text_block(encoding: str, mark: bytes = b"") -> bytes:
    """Another program's IPTC block: two keywords, a time, a city, a caption."""
    city, caption = ("Sendai", "beach") if encoding == "ascii" else ("Bragan\u00e7a", "A\u00e7a\u00ed")
    if encoding == "shift_jis":
        city, caption = "\u4ed9\u53f0", "\u590f\u306e\u6d77"
    return (mark + V4 + ds(2, 25, caption.encode(encoding)) + ds(2, 25, b"x, y") + ds(2, 60, b"150212")
            + ds(2, 90, city.encode(encoding)) + ds(2, 120, caption.encode(encoding)))


# The IPTC blocks of the table: id -> (block, its state as the script names it, whether text that is not ASCII can go
# in). tests/test_keywords_iptc.py takes each of them with an ASCII, a Latin and a Japanese film.
IPTC_BLOCKS: Dict[str, Tuple[Optional[bytes], str, bool]] = {
    "I0_none": (None, "none", True),
    "I1_utf8": (text_block("utf-8", ds(1, 0, b"\0\x04") + UTF8_MARK), "utf8", True),
    "I1e_lightroom_empty": (UTF8_MARK + ds(2, 0, b"\0\0"), "utf8", True),
    "I2_ascii": (text_block("ascii"), "ascii-unmarked", True),
    "I2_silverfast_date": (ds(2, 55, b"20190508") + b"\0" * 3, "ascii-unmarked", True),
    "I3_latin": (text_block("latin-1"), "other", False),
    "I3_shift_jis": (text_block("shift_jis"), "other", False),
    "I3_unmarked_utf8": (text_block("utf-8"), "other", False),
    "I3_binary_dataset": (text_block("ascii") + ds(2, 202, b"\xff\xd8\0\1"), "other", False),
    "I4_latin_mark": (text_block("latin-1", ds(1, 90, b"\x1b.A")), "other", False),
    "I5_over_the_limit": (V4 + ds(2, 25, b"K" * 80) + ds(2, 90, b"C" * 40), "ascii-unmarked", True),
}


def xmp_with(body: str) -> bytes:
    """An XMP packet with these elements (dc, photoshop)."""
    return (
        "<?xpacket begin='\ufeff' id='W5M0MpCehiHzreSzNTczkc9d'?><x:xmpmeta xmlns:x='adobe:ns:meta/' x:xmptk='TK'>"
        "<rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'><rdf:Description rdf:about='' "
        "xmlns:dc='http://purl.org/dc/elements/1.1/' xmlns:photoshop='http://ns.adobe.com/photoshop/1.0/'>"
        f"{body}</rdf:Description></rdf:RDF></x:xmpmeta><?xpacket end='w'?>").encode()


def xmp_rights(text: str, language: str = "x-default") -> bytes:
    return xmp_with(f"<dc:rights><rdf:Alt><rdf:li xml:lang='{language}'>{text}</rdf:li></rdf:Alt></dc:rights>")


def xmp_subjects(*words: str) -> bytes:
    items = "".join(f"<rdf:li>{word}</rdf:li>" for word in words)
    return xmp_packet("@").replace(b"<rdf:li>@</rdf:li>", items.encode("utf-8"))


# ---------------------------------------------------------------------------
# Containers
# ---------------------------------------------------------------------------
CURRENT = b"current"


def build(path: Path, exif: Optional[List[Entry]] = None, xmp: Optional[bytes] = None,
          iptc: Optional[bytes] = None, make: Union[bool, str] = True, pages: int = 1, digest: Optional[bytes] = None,
          copy: bool = False, endian: str = "<", ifd0_only: bool = False, more_ifd0: Sequence[Entry] = ()) -> Path:
    """
    One small image, a JPEG or a TIFF by its extension, with these blocks
    (exif None: no EXIF block). pages: 1, or 3 (main image, reduced copy,
    mask) as SilverFast writes them; TIFF only. digest: an IPTCDigest in the
    Photoshop block (CURRENT: the MD5 of iptc). copy: a TIFF's IPTC block
    again in its Photoshop block, as Photoshop writes it. endian: "<" or ">"
    (TIFF only; then give no SHORT or LONG entries). ifd0_only: a JPEG's EXIF
    segment without an ExifIFD. more_ifd0: further entries of IFD0, after the
    Make.
    """
    if digest == CURRENT:
        digest = hashlib.md5(iptc or b"").digest()
    resources = [] if digest is None else [(0x0425, digest)]
    if iptc is not None and (copy or path.suffix.lower() in (".jpg", ".jpeg")):
        resources.insert(0, (0x0404, iptc))
    path.parent.mkdir(parents=True, exist_ok=True)
    ifd0 = [text_entry(0x010F, make)] if isinstance(make, str) else [MAKE_EPSON] if make else []
    ifd0 = [*ifd0, *more_ifd0]
    if path.suffix.lower() in (".jpg", ".jpeg"):
        segments = []
        if ifd0_only:
            segments.append((0xE1, exif_app1([*ifd0, (0x0213, 3, b"\2\0")], None)))
        elif exif is not None:
            segments.append((0xE1, exif_app1(ifd0, exif)))
        if xmp is not None:
            segments.append((0xE1, XMP_SIG + xmp))
        if resources:
            segments.append((0xED, PS_SIG + photoshop_block(*resources)))
        return jpeg_with_segments(path, segments)
    page: Dict[str, Any] = {"ifd": ifd0}
    if resources:
        page["irb"] = photoshop_block(*resources)
    for key, value in (("exif", exif), ("xmp", xmp), ("iptc", iptc)):
        if value is not None:
            page[key] = value
    tiff_with_blocks(path, [page, {"subfile": 1}, {"subfile": 4}][:pages], endian)
    return path


# The containers every date row is run in: name -> (file name, pages).
CONTAINERS = {"jpeg": ("a.jpg", 1), "tiff": ("a.tif", 1), "tiff3": ("a.tif", 3)}


class Row(NamedTuple):
    """
    One row of the table. blocks: the arguments of build. after / after_edit:
    tag -> value (None: absent) after the first apply, and after the metadata
    file was changed from ini to edited and applied. refused: the reason, if
    the file must be left alone and counted as failed (seen in the dry run).
    """

    blocks: Dict[str, Any]
    after: Dict[str, Optional[str]] = {}
    after_edit: Dict[str, Optional[str]] = {}
    ini: str = INI
    edited: str = EDITED
    refused: str = ""
    says: str = ""  # text the first apply must print
    containers: Tuple[str, ...] = tuple(CONTAINERS)


def _follows(iptc: bool = False, **fixed: Optional[str]) -> Dict[str, Dict[str, Optional[str]]]:
    """DateTimeOriginal (and IPTC:DateCreated) follows the metadata file; the other tags named stay as given."""
    tags = {{"create": CREATE, "dtd": XMP_DTD, "sub": SUB_O, "off": OFF_O, "sub_d": SUB_D,
             "off_d": OFF_D}[k]: v for k, v in fixed.items()}
    return {step: {DTO: date, **({IPTC_DATE: date[:10]} if iptc else {}), **tags}
            for step, date in (("after", V), ("after_edit", V2))}


ROWS: Dict[str, Row] = {
    # --- containers (C5 is every date row in "tiff3")
    "C1_C3_C5_with_exif": Row({"exif": exif_dates(created=SCANNED)}, **_follows(create=SCANNED)),
    "C2_C4_no_exif_block": Row({"exif": None, "make": False}, **_follows(create=None, dtd=None)),
    # An EXIF block without an ExifIFD (a TIFF always is one): ExifTool invents the same tags in the new directory.
    "C2_exif_block_without_exififd": Row({"exif": None, "ifd0_only": True}, **_follows(create=None, dtd=None),
                                         containers=("jpeg",)),
    "C2_exififd_without_entries": Row({"exif": []}, **_follows(create=None, dtd=None)),
    # --- dates
    "D0_absent": Row({"exif": [(0xA001, 3, struct.pack("<H", 1))]}, **_follows(create=None, dtd=None)),
    "D1_frontier_blank": Row({"exif": exif_dates(FRONTIER_BLANK, SCANNED)}, **_follows(create=SCANNED, dtd=None)),
    "D2_noritsu_spaces": Row({"exif": exif_dates(NORITSU_BLANK, NORITSU_BLANK)},
                             **_follows(create=NORITSU_BLANK, dtd=None)),
    "D2_noritsu_empty": Row({"exif": exif_dates("", "")}, **_follows(create="", dtd=None)),
    "D3_zeros": Row({"exif": exif_dates("0000:00:00 00:00:00", "0000:00:00 00:00:00")},
                    **_follows(create="0000:00:00 00:00:00", dtd=None)),
    "D4a_real_date_no_createdate": Row({"exif": exif_dates(OLD)}, **_follows(create=OLD, dtd=OLD)),
    "D4a_real_date_blank_createdate": Row({"exif": exif_dates(OLD, NORITSU_BLANK)}, **_follows(create=OLD, dtd=OLD)),
    "D4b_real_date_real_createdate": Row({"exif": exif_dates(OLD, SCANNED)}, **_follows(create=SCANNED, dtd=None),
                                         says="the old date is only in the backup"),
    "D4c_scan_date": Row({"exif": exif_dates(OLD)}, **_follows(create=SCAN_INI, dtd=SCAN_INI),
                         ini=INI + "scan_date=2024-03-10\n", edited=EDITED + "scan_date=2024-03-10\n"),
    # Written by v1.0.0, or by this version with the backup out of reach (addition of round 3).
    "D4d_frame_date_the_backup_does_not_know": Row(
        {"exif": exif_dates("2023:03:01 00:00:07", NORITSU_BLANK)},
        after={DTO: "2023:03:01 00:00:07", CREATE: NORITSU_BLANK, XMP_DTD: None},
        after_edit={DTO: "2023:03:01 00:00:07", CREATE: NORITSU_BLANK, XMP_DTD: None},
        edited=EDITED.replace("2023-03-08", "2023-03-01")),
    "D7_not_a_date": Row({"exif": exif_dates("yesterday at 15h")}, refused="neither a date nor blank"),
    "D8_camera_photo": Row({"exif": sorted(exif_dates(OLD) + CAMERA)}, **_follows(create=OLD, dtd=OLD)),
    "D9_fraction_and_zone_deleted": Row({"exif": exif_dates(OLD, SCANNED, "65", "+09:00")},
                                        **_follows(create=SCANNED, sub=None, off=None, sub_d=None, off_d=None)),
    "D9_fraction_and_zone_moved": Row({"exif": exif_dates(OLD, None, "65", "+09:00")},
                                      **_follows(create=OLD, sub=None, off=None, sub_d="65", off_d="+09:00")),
    # The next five: the minors of the round 2 check.
    "D9_digitized_fraction_and_zone_replaced": Row(
        {"exif": exif_dates(OLD, NORITSU_BLANK, None, None, "31", "-03:00")},
        **_follows(create=OLD, dtd=OLD, sub_d=None, off_d=None)),
    "D9_scan_date_over_digitized_fraction": Row(
        {"exif": exif_dates(OLD, SCANNED, "65", "+09:00", "31", "-03:00")},
        **_follows(create=SCAN_INI, sub=None, off=None, sub_d=None, off_d=None),
        ini=INI + "scan_date=2024-03-10\n", edited=EDITED + "scan_date=2024-03-10\n"),
    "D9_blank_fraction_left_alone": Row({"exif": exif_dates(OLD, None, "  ", None, " ")},
                                        **_follows(create=OLD, dtd=OLD, sub="", sub_d="")),
    "D4e_real_xmp_digitized_date": Row(
        {"exif": exif_dates(OLD), "xmp": xmp_dates(exif_DateTimeDigitized="2018-01-02T03:04:05")},
        **_follows(create=None, dtd="2018:01:02 03:04:05"), says="the old date is only in the backup"),
    "D4e_same_xmp_digitized_date": Row(
        {"exif": exif_dates(OLD), "xmp": xmp_dates(exif_DateTimeDigitized="2019-08-15T15:02:12.50+09:00")},
        **_follows(create=OLD, dtd="2019:08:15 15:02:12.50+09:00")),
    "D10_xmp_copies": Row(
        {"exif": exif_dates(OLD, SCANNED),
         "xmp": xmp_dates(exif_DateTimeOriginal="2019-08-15T15:02:12.65+09:00", photoshop_DateCreated="2019-08-15")},
        after={DTO: V, XMP_DTO: V, XMP_CREATED: V}, after_edit={DTO: V2, XMP_DTO: V2, XMP_CREATED: V2}),
    "D10_one_xmp_copy": Row(
        {"exif": exif_dates(OLD, SCANNED), "xmp": xmp_dates(photoshop_DateCreated="2019-08-15T15:02")},
        after={DTO: V, XMP_DTO: None, XMP_CREATED: V}, after_edit={DTO: V2, XMP_DTO: None, XMP_CREATED: V2}),
    "D11_iptc_date": Row({"exif": exif_dates(), "iptc": dataset(55, "20190508") + b"\0" * 3},
                         **_follows(create=IPTC_DAY, dtd=IPTC_DAY, iptc=True)),
    "D11_iptc_date_and_time": Row({"exif": exif_dates(FRONTIER_BLANK, SCANNED, "65"),
                                   "iptc": dataset(55, "20190508") + dataset(60, "150212")},
                                  **_follows(create=SCANNED, dtd=None, sub=None, sub_d=None, iptc=True),
                                  says="the old date is only in the backup"),
    "D11_iptc_date_and_real_date": Row({"exif": exif_dates(OLD), "iptc": dataset(55, "20190508")},
                                       **_follows(create=OLD, dtd=OLD, iptc=True)),
    "D11_iptc_date_with_scan_date": Row({"exif": exif_dates(), "iptc": dataset(55, "20190508")},
                                        **_follows(create=SCAN_INI, dtd=SCAN_INI, iptc=True),
                                        ini=INI + "scan_date=2024-03-10\n", edited=EDITED + "scan_date=2024-03-10\n"),
    # --- SilverFast's maker note with a camera whose own notes ExifTool would look for
    "MN_silverfast_note_canon": Row({"exif": sorted([*exif_dates(OLD, SCANNED), SILVERFAST_NOTE])},
                                    **_follows(create=SCANNED), ini=INI.replace("Olympus", "Canon"),
                                    edited=EDITED.replace("Olympus", "Canon")),
    "MN_silverfast_note_nikon": Row({"exif": [SILVERFAST_NOTE], "make": False, "iptc": iptc_block("four"),
                                     "digest": CURRENT},
                                    **_follows(), ini=INI.replace("Olympus", "Nikon"),
                                    edited=EDITED.replace("Olympus", "Minolta")),
    # camera_make alone: the scanner's Model goes, next to a note that needs the two steps (N5).
    "MN_silverfast_note_make_alone": Row(
        {"exif": [SILVERFAST_NOTE], "more_ifd0": [text_entry(0x0110, "Perfection V700")]},
        after={DTO: V, "IFD0:Make": "Minolta", "IFD0:Model": None,
               "ExifIFD:UserComment": "Film: Kodak Gold 200 | Scanner: EPSON Perfection V700 | Notes: trip"},
        after_edit={DTO: V2, "IFD0:Make": "Canon", "IFD0:Model": None},
        ini=INI.replace("Olympus\ncamera_model=Pen-F", "Minolta"), edited=EDITED.replace("Olympus\ncamera_model=Pen-F", "Canon")),
    "D12_no_date": Row({"exif": exif_dates(OLD, SCANNED, "65", "+09:00"),
                        "xmp": xmp_dates(exif_DateTimeOriginal="2019-08-15T15:02:12")},
                       after={DTO: OLD, CREATE: SCANNED, SUB_O: "65", OFF_O: "+09:00", XMP_DTO: OLD},
                       after_edit={DTO: OLD, CREATE: SCANNED, SUB_O: "65", OFF_O: "+09:00", XMP_DTO: OLD},
                       ini=BASE_INI + "iso=200\n", edited=BASE_INI + "iso=400\n"),
    "D12_date_unknown": Row({"exif": exif_dates(FRONTIER_BLANK, SCANNED)},
                            after={DTO: FRONTIER_BLANK, CREATE: SCANNED},
                            after_edit={DTO: FRONTIER_BLANK, CREATE: SCANNED},
                            ini=INI + "date_precision=Unknown\n", edited=EDITED + "date_precision=Unknown\n"),
}
TIFFS = ("tiff", "tiff3")
KEYWORDS, SUBJECT, COMMENT = "IPTC:Keywords", "XMP-dc:Subject", "ExifIFD:UserComment"


def _films(first: str, second: str, others: Tuple[List[str], List[str]] = ([], []), **more: Any) -> Dict[str, Any]:
    """A row whose film is corrected: the first name goes, the second comes; others (IPTC, XMP) stay before it."""
    def lists(film: str) -> Dict[str, Any]:
        return {tag: [*words, film] if words else film for tag, words in zip((KEYWORDS, SUBJECT), others)}
    return {"after": {DTO: V, **lists(first)}, "after_edit": {DTO: V2, **lists(second)},
            "ini": INI.replace(GOLD, first), "edited": EDITED.replace(GOLD, second), **more}


def _refused_film(block: str) -> Row:
    return Row({"exif": exif_dates(), "iptc": IPTC_BLOCKS[block][0]}, ini=INI.replace(GOLD, FUJI),
               refused="is not marked as UTF-8 and holds other text")


def _iptc_row(block: str, first: str, second: str, *words: str, **more: Any) -> Row:
    return Row({"exif": exif_dates(), "iptc": IPTC_BLOCKS[block][0]},
               **_films(first, second, (list(words), []), containers=("jpeg", "tiff3"), **more))


ROWS.update({
    # --- IPTC (K3 and U1 are every row whose film changes)
    "C7_iptc_copy_in_the_photoshop_block": Row(
        {"exif": exif_dates(), "iptc": iptc_block("four"), "copy": True, "digest": CURRENT},
        **_films(FUJI, PORTRA, (["four"], []), containers=TIFFS)),
    "C8_big_endian": Row(
        {"exif": exif_dates(OLD), "iptc": IPTC_BLOCKS["I2_silverfast_date"][0], "digest": b"\0" * 16, "endian": ">",
         "xmp": xmp_subjects("a")}, **_films(GOLD, FUJI, ([], ["a"]), containers=TIFFS)),
    "I0_none": _iptc_row("I0_none", FUJI, PORTRA),
    "I1_utf8": _iptc_row("I1_utf8", FUJI, PORTRA, "A\u00e7a\u00ed", "x, y"),
    "I1e_lightroom_empty": _iptc_row("I1e_lightroom_empty", PORTRA, FUJI),
    "I2_ascii": _iptc_row("I2_ascii", GOLD, FUJI, "beach", "x, y"),
    "I2_silverfast_date": _iptc_row("I2_silverfast_date", FUJI, GOLD),
    "I3_latin": _iptc_row("I3_latin", GOLD, PORTRA, "A\u00e7a\u00ed", "x, y"),
    "I3_shift_jis": _iptc_row("I3_shift_jis", GOLD, PORTRA, b"\x89\xc4\x82\xcc\x8aC".decode("cp1252"),
                              "x, y"),
    "I3_latin_film_in_japanese": _refused_film("I3_latin"),
    "I3_shift_jis_film_in_japanese": _refused_film("I3_shift_jis"),
    "I3_unmarked_utf8_film_in_japanese": _refused_film("I3_unmarked_utf8"),
    "I4_latin_mark": _iptc_row("I4_latin_mark", GOLD, PORTRA, "A\u00e7a\u00ed", "x, y"),
    "I4_latin_mark_film_in_japanese": _refused_film("I4_latin_mark"),
    "I5_over_the_limit": _iptc_row("I5_over_the_limit", GOLD, FUJI, "K" * 80),
    # --- the digest (G0, absent, is every other row)
    "G1_current": Row({"exif": exif_dates(), "iptc": iptc_block("four"), "digest": CURRENT},
                      **_films(GOLD, FUJI, (["four"], []))),
    "G2_digest_of_nothing": Row({"exif": exif_dates(), "digest": CURRENT}, **_films(GOLD, FUJI)),
    "G3_stale": Row({"exif": exif_dates(), "iptc": iptc_block("four"), "digest": b"0123456789abcdef"},
                    **_films(GOLD, FUJI, (["four"], []))),
    # --- keywords and UserComment
    "K1_other_programs_keywords": Row(
        {"exif": exif_dates(), "iptc": V4 + b"".join(ds(2, 25, w) for w in (b"1.50", b"007", b"a", b"a")),
         "xmp": xmp_subjects("b", "1e5")},
        **_films(GOLD, PORTRA, (["1.50", "007", "a", "a"], ["b", "1e5"]))),
    "K2_film_in_another_case": Row(
        {"exif": exif_dates(), "iptc": ds(2, 25, b"KODAK GOLD 200"), "xmp": xmp_subjects("kodak gold 200", "x")},
        after={DTO: V, KEYWORDS: "KODAK GOLD 200", SUBJECT: ["kodak gold 200", "x"]},
        after_edit={DTO: V2, KEYWORDS: "KODAK GOLD 200", SUBJECT: ["kodak gold 200", "x"]}),
    "U2_other_programs_comment": Row(
        {"exif": [*exif_dates(), (0x9286, 7, b"ASCII\0\0\0Bought at the market")]},
        after={DTO: V, COMMENT: "Bought at the market"}, after_edit={DTO: V2, COMMENT: "Bought at the market"},
        says="its UserComment is not from this tool"),
})

# --- the fields of round 5 (invented names). NEW_INI and NEW_EDITED go to the end of any row's metadata files.
ARTIST, CREATOR, BYLINE = "IFD0:Artist", "XMP-dc:Creator", "IPTC:By-line"
COPYRIGHT, RIGHTS, NOTICE = "IFD0:Copyright", "XMP-dc:Rights", "IPTC:CopyrightNotice"
XMP_HEADLINE, IPTC_HEADLINE = "XMP-photoshop:Headline", "IPTC:Headline"
XMP_JOB, IPTC_JOB = "XMP-photoshop:TransmissionReference", "IPTC:OriginalTransmissionReference"
FIELDS = {"author": (ARTIST, CREATOR, BYLINE), "copyright": (COPYRIGHT, RIGHTS, NOTICE),
          "headline": (XMP_HEADLINE, IPTC_HEADLINE), "roll": (XMP_JOB, IPTC_JOB)}


def new_fields(ascii_only: bool, edited: bool) -> Tuple[str, Dict[str, Any]]:
    """The lines for a metadata file with every field of round 5, and what the tags must then hold."""
    if edited:
        texts = {"author": "A. Exemplo", "copyright": "(c) 2026 A. Exemplo", "headline": "Sendai", "roll": "125-126"}
    else:
        texts = {"author": "Ana Exemplo", "copyright": "\u00a9 2026 Ana Exemplo", "headline": "\u91d1\u6ca2\u65c5\u884c <&> x",
                 "roll": "23"}
        if ascii_only:
            texts.update(copyright="(c) 2026 Ana Exemplo", headline="Kanazawa <&> x")
    ini = "lab_no=1005\n" + "".join(f"{key}={text}\n" for key, text in texts.items())
    held = {**texts, "roll": "Roll 0125-0126" if edited else "Roll 0023"}
    return ini, {tag: held[key] for key, tags in FIELDS.items() for tag in tags}


def _left(key: str, blocks: Dict[str, Any], held: Dict[str, Optional[str]], **more: Any) -> Row:
    """A row where another program's text keeps one field out; the other three are written."""
    steps = {}
    for step, edited, date in (("after", False, V), ("after_edit", True, V2)):
        steps[step] = {**new_fields(False, edited)[1], DTO: date, **{tag: held.get(tag) for tag in FIELDS[key]}, **{
            t: v for t, v in held.items() if t not in FIELDS[key]}}
    return Row({"exif": exif_dates(), **blocks}, **steps, ini=INI + new_fields(False, False)[0],
               edited=EDITED + new_fields(False, True)[0], says=f"its {key} is not from this tool", **more)


_same = new_fields(False, False)
ROWS.update({
    "A1_copyright_in_the_exif": _left("copyright", {"more_ifd0": [text_entry(0x8298, "(c) 2019 Lab")]},
                                      {COPYRIGHT: "(c) 2019 Lab"}),
    "A1_copyright_in_another_language": _left("copyright", {"xmp": xmp_rights("Direitos", "pt-BR")},
                                              {"XMP-dc:Rights-pt-BR": "Direitos"}),
    "A1_copyright_in_the_xmp": _left("copyright", {"xmp": xmp_rights("Lab")}, {RIGHTS: "Lab"}),
    "A1_author_in_the_iptc": _left("author", {"iptc": UTF8_MARK + V4 + ds(2, 80, "Jos\u00e9".encode()) + ds(2, 80, b"Second")},
                                   {BYLINE: ["Jos\u00e9", "Second"]}),
    # (A block of 20 bytes: one that ExifTool must pad gets a stale digest from a restore, see the README.)
    "A1_headline_in_the_iptc": _left("headline", {"iptc": V4 + ds(2, 105, b"Their 01"), "digest": CURRENT},
                                     {IPTC_HEADLINE: "Their 01"}),
    "A1_roll_in_the_xmp": _left("roll", {"xmp": xmp_with(
        "<photoshop:TransmissionReference>Job 5</photoshop:TransmissionReference>")}, {XMP_JOB: "Job 5"}),
    "A1_blank_fields_are_filled": Row(
        {"exif": exif_dates(), "more_ifd0": [text_entry(0x013B, "   "), text_entry(0x8298, "")],
         "iptc": V4 + ds(2, 80, b"") + ds(2, 105, b"  "),
         "xmp": xmp_with("<photoshop:Headline></photoshop:Headline>")},
        after={DTO: V, **_same[1]}, after_edit={DTO: V2, **new_fields(False, True)[1]},
        ini=INI + _same[0], edited=EDITED + new_fields(False, True)[0]),
})

# C6: shapes refused before anything is written; the dry run says so too.
# name -> (file name, builder arguments for tiff_with_blocks or jpeg_with_segments, reason)
REFUSED_SHAPES: Dict[str, Tuple[str, Any, str]] = {
    "C6_exif_on_page_2": ("a.tif", [{}, {"exif": exif_dates(OLD)}], "EXIF block in IFD1"),
    "C6_exif_on_two_pages": ("a.tif", [{"exif": exif_dates(OLD)}, {"exif": exif_dates(OLD)}], "EXIF block on 2 pages"),
    "C6_exif_in_subifd": ("a.tif", [{"subifd_exif": exif_dates(OLD)}], "IFD0.SubIFD0"),
    "C6_xmp_on_page_2": ("a.tif", [{}, {"xmp": xmp_packet("two")}], "XMP packet in IFD1"),
    "C6_iptc_on_page_2": ("a.tif", [{}, {"iptc": iptc_block("two")}], "IPTC block in IFD1"),
    "C6_xmp_in_photoshop_block": ("a.tif", [{"irb": photoshop_block((0x0424, xmp_packet("ps")))}],
                                  "XMP inside the Photoshop block"),
    "C6_second_iptc_block": ("a.jpg", [(0xED, PS_SIG + photoshop_block((0x0404, iptc_block("one")),
                                                                       (0x0404, iptc_city("Sendai"))))],
                             "IPTC blocks"),
    "C6_rare_photoshop_record": ("a.jpg", [(0xED, PS_SIG + photoshop_block((0x0404, iptc_block("one"))).replace(
        b"8BIM", b"MeSa"))], "'MeSa' record"),
    "C6_old_photoshop_header": ("a.jpg", [(0xED, b"Adobe_Photoshop2.5:" + b"\0" * 8)], "Adobe_Photoshop2.5"),
    "C6_damaged_iptc": ("a.jpg", [(0xED, PS_SIG + photoshop_block((0x0404, DAMAGED_IPTC)))], "is damaged"),
}


def _patched(name: str, find: bytes, patch: bytes, **blocks: Any) -> Callable[[Path], None]:
    """An image whose directory entry that starts with find gets patch there."""
    def make(path: Path) -> None:
        data = build(path, **{"exif": exif_dates(OLD), **blocks}).read_bytes()
        assert data.count(find) == 1, name
        path.write_bytes(data.replace(find, patch))
    return make


def _entry(tag: int, typ: int, count: int) -> bytes:
    return struct.pack("<HHI", tag, typ, count)


# C9 and MN: what ExifTool finds only when it writes, and the dry run finds by reading (round 4).
for _ext in ("jpg", "tif"):
    _date = _entry(0x9003, 2, 20)
    REFUSED_SHAPES.update({f"{_name}__{_ext}": (f"a.{_ext}", _made, _reason) for _name, _made, _reason in (
        ("C9_bad_type", _patched("type", _date, _entry(0x9003, 99, 20)), "has an unknown type (99)"),
        ("C9_value_past_the_end", _patched("end", _date, _entry(0x9003, 2, 0xFFFFFF)), "runs past the end"),
        ("C9_two_entries_for_a_tag", _patched("twice", _entry(0xA431, 2, 3), _entry(0xA430, 2, 3),
                                              exif=[text_entry(0xA430, "ab"), text_entry(0xA431, "cd")]),
         "it has two entries for tag 0xa430"),
        ("C6_iptc_records_out_of_order",
         lambda path: build(path, exif=exif_dates(), iptc=V4 + ds(2, 25, b"a") + ds(1, 20, b"x")),
         "records of its IPTC block are not in order"),
    )})
REFUSED_SHAPES.update({
    "C9_tiff_named_jpg": ("a.jpg", lambda path: path.write_bytes(
        build(path.with_name("x.tif"), exif=exif_dates()).read_bytes()) and path.with_name("x.tif").unlink(),
        "it is not a JPEG, as its name says, but a TIFF"),
    "C9_png_named_jpg": ("a.jpg", lambda path: path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 40),
                         "it is not a JPEG, as its name says, but a PNG"),
    "MN_unreadable_note": ("a.tif", lambda path: build(path, exif=[(0x927C, 7, b"LSI2\0" + bytes(range(125)))]),
                           "maker notes that ExifTool cannot read with this camera_make"),
    "MN_two_notes": ("a.tif", lambda path: build(path, exif=[SILVERFAST_NOTE, SILVERFAST_NOTE]), "two entries for tag 0x927c"),
})


def build_refused(path: Path, blocks: Any) -> Path:
    if callable(blocks):
        path.parent.mkdir(parents=True, exist_ok=True)
        blocks(path)
        return path
    if path.suffix == ".jpg":
        return jpeg_with_segments(path, blocks)
    tiff_with_blocks(path, blocks)
    return path
