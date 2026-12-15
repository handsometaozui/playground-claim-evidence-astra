#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
nanopub.py -- evidence-bound scientific assertions (Nanopublication-style) for an Agent.

What the program does (deterministic, repeatable):
  * reads /input/case.json + task.md + every material file (PDF, text, Markdown, HTML/XML/JATS,
    DOCX, XLSX/CSV/TSV, JSON, BibTeX/RIS, images) into addressable units with stable locators
    (file + page + paragraph + sentence / table cell / JSON pointer);
  * interprets the case's output_contract (JSON Schema, field->description maps, nested objects,
    enums, required files, question IDs) and keeps result.json valid from the first command on;
  * re-checks every assertion the Agent submits against the source: exact quote at the cited
    location (occurrence, cross-page spans, header/value table cells, antecedents), numbers and
    units, entities, group-value pairing, negation, hedging, causal-vs-correlational wording,
    "not significant" vs "equivalent", compound claims, minimal evidence size, stable IDs,
    duplicates, conflicts and version changes, dangling references;
  * exports result.json (mapped onto the contract), assertions.jsonl, a review table and
    TriG / N-Quads nanopublications (Head / Assertion / Provenance / PublicationInfo graphs),
    then reads them back with an independent parser (rdflib when installed, else a separate
    built-in parser) and checks the four-graph structure.
What the Agent does: reads the material, splits claims into atomic assertions, decides the
relation, qualifiers and evidence type, and resolves every warning the program raises.

Standard library only (Python >= 3.8). Optional, auto-detected: PyMuPDF, pdftotext, pdfplumber,
pypdf, tesseract, pdftoppm, rdflib, jsonschema.  Run `python3 nanopub.py -h` or
`python3 nanopub.py selftest`.  Nothing runs on import; nothing is written next to this file.
"""
from __future__ import annotations

import argparse
import base64
import collections
import csv
import datetime
import difflib
import hashlib
import html
import io
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import textwrap
import time
import traceback
import unicodedata
import zipfile
import zlib
import xml.etree.ElementTree as ET

VERSION = "1.0.1"
STATE_VERSION = 1
INDEX_VERSION = 3
NP_BASE = "http://purl.org/nanopub/temp/npskill/"
TOOL_IRI = NP_BASE + "tool/nanopub.py/" + VERSION


# ---------------------------------------------------------------------------
# errors with recovery hints
# ---------------------------------------------------------------------------
class NpError(Exception):
    """User-facing error: what went wrong, where, and how to recover."""

    def __init__(self, code, message, hint=None, where=None):
        Exception.__init__(self, message)
        self.code, self.message, self.hint, self.where = code, message, hint, where

    def render(self):
        out = "ERROR [%s] %s" % (self.code, self.message)
        if self.where:
            out += "\n  where: %s" % self.where
        if self.hint:
            out += "\n  fix:   %s" % self.hint
        return out


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def b32id(text, n=10):
    return base64.b32encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii")[:n]


def atomic_write_text(path, text):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        try:      # mkstemp creates 0600; give the file the normal permissions (umask) so other readers can open it
            um = os.umask(0)
            os.umask(um)
            os.chmod(tmp, 0o666 & ~um)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path, obj, indent=2):
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=indent) + "\n")


def load_json_file(path, what="JSON file"):
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        raise NpError("io", "cannot read %s: %s" % (what, e), "check the path and permissions", path)
    if not raw.strip():
        raise NpError("empty", "%s is empty" % what, "provide a non-empty JSON document", path)
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except UnicodeDecodeError as e:
        raise NpError("encoding", "%s is not UTF-8 (%s)" % (what, e), "re-save the file as UTF-8", path)
    except ValueError as e:
        line = getattr(e, "lineno", None)
        raise NpError("json", "%s is not valid JSON: %s" % (what, e),
                      "fix the JSON syntax (an online/offline JSON linter shows the exact position)",
                      "%s%s" % (path, (":%s" % line) if line else ""))


def clip(s, n=160):
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[:n - 1] + "…"


def out(msg=""):
    try:
        sys.stdout.write(msg + "\n")
    except UnicodeEncodeError:
        sys.stdout.write(msg.encode("ascii", "replace").decode("ascii") + "\n")


def is_cjk(ch):
    """True if the (first) character is CJK; empty strings are not."""
    if not ch:
        return False
    o = ord(ch[0])
    return 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF or 0x3040 <= o <= 0x30FF or 0xAC00 <= o <= 0xD7AF


# ---------------------------------------------------------------------------
# text normalisation (for matching only; stored text keeps the source form)
# ---------------------------------------------------------------------------
LIGATURES = {0xFB00: "ff", 0xFB01: "fi", 0xFB02: "fl", 0xFB03: "ffi", 0xFB04: "ffl", 0xFB05: "st", 0xFB06: "st"}
DASHES = "‐‑‒–—―−﹘﹣－"
QUOTES_S = "‘’‚‛′´`"
QUOTES_D = "“”„‟″«»"
SPACE_CHARS = "\x00\xa0             　"
_TRANS = {}
for _c in DASHES:
    _TRANS[ord(_c)] = "-"
for _c in QUOTES_S:
    _TRANS[ord(_c)] = "'"
for _c in QUOTES_D:
    _TRANS[ord(_c)] = '"'
for _c in SPACE_CHARS:
    _TRANS[ord(_c)] = " "
for _k, _v in LIGATURES.items():
    _TRANS[_k] = _v
_TRANS[0xAD] = ""       # soft hyphen
_TRANS[0x200B] = ""     # zero width space
_TRANS[0xFEFF] = ""
_TRANS[0x00B5] = "μ"  # micro sign -> greek mu


def norm_text(s):
    """Display-safe normalisation: NFKC, ligatures, dashes, quotes, spaces."""
    s = unicodedata.normalize("NFKC", (s or "").translate(_TRANS))
    return re.sub(r"[ \t\r\n\f\v]+", " ", s).strip()


def match_form(s):
    """Lower-case matching form + mapping to original indices.
    Removes hyphens between letters (line-break hyphenation, compound spelling) and collapses spaces."""
    s = s or ""
    chars, mapping = [], []
    prev_space = True
    for i, ch in enumerate(s):
        t = ch.translate(_TRANS) if ord(ch) in _TRANS else ch
        if t == "":
            continue
        t = unicodedata.normalize("NFKC", t).lower()
        for c in t:
            if c in " \t\r\n\f\v":
                if prev_space:
                    continue
                chars.append(" ")
                mapping.append(i)
                prev_space = True
            else:
                chars.append(c)
                mapping.append(i)
                prev_space = False
    # drop hyphens between letters, and "- " artefacts after letters
    out_c, out_m = [], []
    n = len(chars)
    k = 0
    while k < n:
        c = chars[k]
        if c == "-" and out_c and out_c[-1].isalpha():
            j = k + 1
            if j < n and chars[j] == " ":
                j += 1
            if j < n and chars[j].isalpha():
                k = j
                continue
        out_c.append(c)
        out_m.append(mapping[k])
        k += 1
    while out_c and out_c[-1] == " ":
        out_c.pop()
        out_m.pop()
    return "".join(out_c), out_m


def norm_key(s):
    """Key for entity/term comparison."""
    t = match_form(s)[0]
    t = re.sub(r"[^\w%.一-鿿]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def slug(s, n=48):
    """File/IRI-safe identifier part; keeps hyphens (unlike norm_key, which is for matching)."""
    t = unicodedata.normalize("NFKC", str(s if s is not None else "")).lower()
    t = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "-", t).strip("-")
    return (t[:n].strip("-") or "x")


# ---------------------------------------------------------------------------
# sentences
# ---------------------------------------------------------------------------
ABBREV = set("e.g i.e et al fig figs eq eqs ref refs sec vs cf approx no nos dr mr mrs ms prof inc ltd jr st etc resp tab "
             "suppl ca var min max mean sd se ci std avg vol pp ed eds univ dept est jan feb mar apr jun jul aug sep sept "
             "oct nov dec".split())


def sentence_spans(text):
    """[(start, end)] sentence spans; English punctuation rules with abbreviation guard, CJK full stops."""
    spans = []
    start = 0
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch in "。！？":
            spans.append((start, i + 1))
            start = i + 1
        elif ch in ".!?":
            j = i + 1
            while j < n and text[j] in "\"')]”’":
                j += 1
            if j >= n:
                break
            if text[j] in " \n\t" and j + 1 < n:
                k = j
                while k < n and text[k] in " \n\t":
                    k += 1
                nxt = text[k] if k < n else ""
                if ch == ".":
                    m = re.search(r"([A-Za-z]+)\.$", text[start:i + 1])
                    word = m.group(1).lower() if m else ""
                    if word in ABBREV or (m and len(m.group(1)) == 1 and m.group(1).isupper()):
                        i += 1
                        continue
                    if re.search(r"\d\.$", text[max(start, i - 1):i + 1]) and nxt.isdigit():
                        i += 1
                        continue
                if nxt and (nxt.isupper() or nxt.isdigit() or nxt in "\"'(“[" or is_cjk(nxt)):
                    spans.append((start, j))
                    start = k
                    i = k
                    continue
        i += 1
    if start < n and text[start:].strip():
        spans.append((start, n))
    out_spans = []
    for a, b in spans:
        while a < b and text[a].isspace():
            a += 1
        while b > a and text[b - 1].isspace():
            b -= 1
        if b > a:
            out_spans.append((a, b))
    return out_spans or ([(0, len(text))] if text.strip() else [])


# =============================================================================
#  PDF: built-in stdlib reader (fallback), optional backends, OCR, tiny writer
# =============================================================================
PDF_WS = b" \t\r\n\f\x00"
PDF_DELIM = b"()<>[]{}/%"
RE_PDF_OBJ = re.compile(rb"(?<![0-9])(\d{1,10})[ \t\r\n\f\x00]+(\d{1,5})[ \t\r\n\f\x00]+obj(?![A-Za-z])")
RE_PDF_REF = re.compile(rb"(\d{1,10})[ \t\r\n\f\x00]+(\d{1,5})[ \t\r\n\f\x00]+R(?=[ \t\r\n\f\x00/\[\]<>()%]|$)")
RE_PDF_NUM = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)")
RE_PDF_REGULAR = re.compile(rb"[^ \t\r\n\f\x00()<>\[\]{}/%]+")


class PDFError(Exception):
    pass


class PDFEncrypted(PDFError):
    pass


class PRef(object):
    __slots__ = ("num", "gen")

    def __init__(self, num, gen):
        self.num, self.gen = num, gen

    def __repr__(self):
        return "%d %d R" % (self.num, self.gen)

    def __eq__(self, other):
        return isinstance(other, PRef) and other.num == self.num

    def __hash__(self):
        return hash(("ref", self.num))


class PName(str):
    pass


class POp(str):
    pass


class PStream(object):
    __slots__ = ("dic", "raw", "_data")

    def __init__(self, dic, raw):
        self.dic, self.raw, self._data = dic, raw, None


def _pdf_skip_ws(buf, i):
    n = len(buf)
    while i < n:
        c = buf[i]
        if c in PDF_WS:
            i += 1
        elif c == 37:  # % comment
            j = buf.find(b"\n", i)
            k = buf.find(b"\r", i)
            ends = [x for x in (j, k) if x != -1]
            i = min(ends) + 1 if ends else n
        else:
            break
    return i


def _pdf_literal_string(buf, i):
    """buf[i] == '(' ; returns (bytes, new_index)"""
    i += 1
    depth = 1
    out = bytearray()
    n = len(buf)
    while i < n:
        c = buf[i]
        if c == 92:  # backslash
            i += 1
            if i >= n:
                break
            c = buf[i]
            esc = {110: 10, 114: 13, 116: 9, 98: 8, 102: 12, 40: 40, 41: 41, 92: 92}
            if c in esc:
                out.append(esc[c])
                i += 1
            elif 48 <= c <= 55:
                j = i
                while j < n and j < i + 3 and 48 <= buf[j] <= 55:
                    j += 1
                out.append(int(buf[i:j], 8) & 0xFF)
                i = j
            elif c in (10, 13):
                i += 1
                if c == 13 and i < n and buf[i] == 10:
                    i += 1
            else:
                out.append(c)
                i += 1
            continue
        if c == 40:
            depth += 1
        elif c == 41:
            depth -= 1
            if depth == 0:
                return bytes(out), i + 1
        out.append(c)
        i += 1
    return bytes(out), i


def _pdf_hex_string(buf, i):
    j = buf.find(b">", i)
    if j == -1:
        j = len(buf)
    hx = re.sub(rb"[^0-9A-Fa-f]", b"", buf[i + 1:j])
    if len(hx) % 2:
        hx += b"0"
    try:
        return bytes.fromhex(hx.decode("ascii")), j + 1
    except ValueError:
        return b"", j + 1


def _pdf_name(buf, i):
    m = RE_PDF_REGULAR.match(buf, i + 1)
    raw = m.group(0) if m else b""
    end = m.end() if m else i + 1
    if b"#" in raw:
        raw = re.sub(rb"#([0-9A-Fa-f]{2})", lambda mm: bytes([int(mm.group(1), 16)]), raw)
    return PName(raw.decode("latin-1")), end


def pdf_parse_value(buf, i, allow_ops=False):
    """Parse one PDF object at buf[i:]. Returns (value, new_index). Operators returned as POp when allow_ops."""
    i = _pdf_skip_ws(buf, i)
    n = len(buf)
    if i >= n:
        raise PDFError("unexpected end of data")
    c = buf[i]
    if c == 47:  # /
        return _pdf_name(buf, i)
    if c == 40:  # (
        return _pdf_literal_string(buf, i)
    if c == 60:  # <
        if i + 1 < n and buf[i + 1] == 60:
            i += 2
            d = {}
            while True:
                i = _pdf_skip_ws(buf, i)
                if i >= n:
                    break
                if buf[i] == 62 and i + 1 < n and buf[i + 1] == 62:
                    i += 2
                    break
                k, i = pdf_parse_value(buf, i)
                v, i = pdf_parse_value(buf, i)
                if isinstance(k, PName):
                    d[str(k)] = v
            return d, i
        return _pdf_hex_string(buf, i)
    if c == 91:  # [
        i += 1
        arr = []
        while True:
            i = _pdf_skip_ws(buf, i)
            if i >= n:
                break
            if buf[i] == 93:
                i += 1
                break
            v, i = pdf_parse_value(buf, i, allow_ops=allow_ops)
            arr.append(v)
        return arr, i
    if c in b"+-.0123456789":
        m = RE_PDF_REF.match(buf, i)
        if m and not allow_ops:
            return PRef(int(m.group(1)), int(m.group(2))), m.end()
        m = RE_PDF_NUM.match(buf, i)
        if m:
            t = m.group(0)
            try:
                v = float(t) if (b"." in t) else int(t)
            except ValueError:
                v = 0
            return v, m.end()
    if c in b")>]}{":
        return POp(chr(c)), i + 1
    m = RE_PDF_REGULAR.match(buf, i)
    if m:
        t = m.group(0)
        if t == b"true":
            return True, m.end()
        if t == b"false":
            return False, m.end()
        if t == b"null":
            return None, m.end()
        return POp(t.decode("latin-1")), m.end()
    return POp(chr(c)), i + 1


# ---- filters ----------------------------------------------------------------
def _png_unpredict(data, columns, colors=1, bpc=8):
    bpp = max(1, colors * bpc // 8)
    row_len = (columns * colors * bpc + 7) // 8
    out = bytearray()
    prev = bytearray(row_len)
    i = 0
    n = len(data)
    while i + 1 <= n:
        ft = data[i]
        row = bytearray(data[i + 1:i + 1 + row_len])
        if len(row) < row_len:
            row.extend(b"\x00" * (row_len - len(row)))
        i += 1 + row_len
        if ft == 1:
            for k in range(bpp, row_len):
                row[k] = (row[k] + row[k - bpp]) & 0xFF
        elif ft == 2:
            for k in range(row_len):
                row[k] = (row[k] + prev[k]) & 0xFF
        elif ft == 3:
            for k in range(row_len):
                left = row[k - bpp] if k >= bpp else 0
                row[k] = (row[k] + ((left + prev[k]) >> 1)) & 0xFF
        elif ft == 4:
            for k in range(row_len):
                a = row[k - bpp] if k >= bpp else 0
                b = prev[k]
                cc = prev[k - bpp] if k >= bpp else 0
                p = a + b - cc
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - cc)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else cc)
                row[k] = (row[k] + pr) & 0xFF
        out.extend(row)
        prev = row
    return bytes(out)


def _ascii85_decode(data):
    data = re.sub(rb"\s", b"", data)
    if data.startswith(b"<~"):
        data = data[2:]
    end = data.find(b"~>")
    if end != -1:
        data = data[:end]
    out = bytearray()
    group = []
    for c in data:
        if c == 122 and not group:  # 'z'
            out.extend(b"\x00\x00\x00\x00")
            continue
        if c < 33 or c > 117:
            continue
        group.append(c - 33)
        if len(group) == 5:
            v = 0
            for g in group:
                v = v * 85 + g
            out.extend(struct.pack(">I", v & 0xFFFFFFFF))
            group = []
    if group:
        k = len(group)
        group += [84] * (5 - k)
        v = 0
        for g in group:
            v = v * 85 + g
        out.extend(struct.pack(">I", v & 0xFFFFFFFF)[:k - 1])
    return bytes(out)


def _lzw_decode(data, early=1):
    out = bytearray()
    table = [bytes([i]) for i in range(256)] + [b"", b""]
    bits, buf_v, nbits = 9, 0, 0
    prev = None
    for byte in data:
        buf_v = (buf_v << 8) | byte
        nbits += 8
        while nbits >= bits:
            nbits -= bits
            code = (buf_v >> nbits) & ((1 << bits) - 1)
            if code == 256:
                table = table[:258]
                bits, prev = 9, None
                continue
            if code == 257:
                return bytes(out)
            if prev is None:
                entry = table[code] if code < len(table) else b""
                out.extend(entry)
                prev = entry
                continue
            if code < len(table):
                entry = table[code]
                table.append(prev + entry[:1])
            else:
                entry = prev + prev[:1]
                table.append(entry)
            out.extend(entry)
            prev = entry
            if len(table) + early >= (1 << bits) and bits < 12:
                bits += 1
    return bytes(out)


def _runlength_decode(data):
    out = bytearray()
    i = 0
    while i < len(data):
        n = data[i]
        if n == 128:
            break
        if n < 128:
            out.extend(data[i + 1:i + 2 + n])
            i += n + 2
        else:
            out.extend(data[i + 1:i + 2] * (257 - n))
            i += 2
    return bytes(out)


def _flate(data):
    try:
        return zlib.decompress(data)
    except zlib.error:
        d = zlib.decompressobj()
        try:
            return d.decompress(data)
        except zlib.error:
            for wbits in (-15, 31):
                try:
                    return zlib.decompressobj(wbits).decompress(data)
                except zlib.error:
                    continue
            return b""


IMAGE_FILTERS = ("DCTDecode", "JPXDecode", "CCITTFaxDecode", "JBIG2Decode", "DCT", "CCF")


# ---- document ------------------------------------------------------------------
class MiniPDF(object):
    """Small, dependency-free PDF reader: objects (incl. xref streams and object streams),
    page tree, content streams, fonts (ToUnicode / Encoding+Differences / standard encodings)."""

    def __init__(self, data):
        if not data or not data.lstrip()[:5].startswith(b"%PDF"):
            head = data[:1024] if data else b""
            if b"%PDF" not in head:
                raise PDFError("not a PDF file (no %PDF header)")
        self.data = data
        self.offsets = {}      # num -> file offset of "num gen obj"
        self.compressed = {}   # num -> (objstm_num, index)
        self.cache = {}
        self.trailer = {}
        self.warnings = []
        self._load_xref()
        if not self.offsets and not self.compressed:
            raise PDFError("no PDF objects found (file truncated or not a PDF)")
        if self.trailer.get("Encrypt") is not None:
            raise PDFEncrypted("PDF is encrypted")

    # -- xref ---------------------------------------------------------------
    def _load_xref(self):
        ok = False
        try:
            sx = self.data.rfind(b"startxref")
            if sx != -1:
                m = re.match(rb"startxref[\s]+(\d+)", self.data[sx:sx + 40])
                if m:
                    seen = set()
                    off = int(m.group(1))
                    trailers = []
                    while off and off not in seen and off < len(self.data):
                        seen.add(off)
                        tr = self._read_xref_at(off)
                        if tr is None:
                            break
                        trailers.append(tr)
                        prev = tr.get("Prev")
                        off = prev if isinstance(prev, int) else 0
                        xs = tr.get("XRefStm")
                        if isinstance(xs, int) and xs not in seen:
                            seen.add(xs)
                            self._read_xref_at(xs)
                    if trailers:
                        merged = {}
                        for tr in reversed(trailers):
                            merged.update(tr)
                        self.trailer = merged
                        ok = bool(self.offsets or self.compressed) and "Root" in merged
        except Exception as e:  # damaged xref -> scan
            self.warnings.append("xref unreadable (%s); scanned objects instead" % type(e).__name__)
        if not ok:
            self._scan_objects()

    def _read_xref_at(self, off):
        d = self.data
        i = _pdf_skip_ws(d, off)
        if d.startswith(b"xref", i):
            i += 4
            while True:
                i = _pdf_skip_ws(d, i)
                if d.startswith(b"trailer", i):
                    tr, _ = pdf_parse_value(d, i + 7)
                    return tr if isinstance(tr, dict) else {}
                m = re.match(rb"(\d+)\s+(\d+)", d[i:i + 40])
                if not m:
                    return None
                start, count = int(m.group(1)), int(m.group(2))
                i += m.end()
                for k in range(count):
                    i = _pdf_skip_ws(d, i)
                    ent = d[i:i + 20]
                    mm = re.match(rb"(\d{10})\s(\d{5})\s([nf])", ent)
                    if not mm:
                        mm = re.match(rb"(\d+)\s+(\d+)\s+([nf])", ent)
                        if not mm:
                            return None
                    num = start + k
                    if mm.group(3) == b"n" and num not in self.offsets and num not in self.compressed:
                        self.offsets[num] = int(mm.group(1))
                    i += mm.end()
        m = RE_PDF_OBJ.match(d, i)
        if not m:
            return None
        obj, _ = self._parse_obj_at(i)
        if not isinstance(obj, PStream) or obj.dic.get("Type") != "XRef":
            return None
        data = self.stream_data(obj)
        w = obj.dic.get("W") or [1, 2, 1]
        size = obj.dic.get("Size") or 0
        index = obj.dic.get("Index") or [0, size]
        rowlen = sum(w)
        pos = 0
        for s in range(0, len(index) - 1, 2):
            start, count = int(index[s]), int(index[s + 1])
            for k in range(count):
                if pos + rowlen > len(data):
                    break
                fields = []
                p = pos
                for wi in w:
                    v = 0
                    for b in data[p:p + wi]:
                        v = (v << 8) | b
                    fields.append(v)
                    p += wi
                pos += rowlen
                t = fields[0] if w[0] else 1
                num = start + k
                if num in self.offsets or num in self.compressed:
                    continue
                if t == 1:
                    self.offsets[num] = fields[1]
                elif t == 2:
                    self.compressed[num] = (fields[1], fields[2])
        return obj.dic

    def _scan_objects(self):
        self.offsets, self.compressed = {}, {}
        for m in RE_PDF_OBJ.finditer(self.data):
            self.offsets[int(m.group(1))] = m.start()
        # object streams
        for num in list(self.offsets):
            try:
                o = self.get(num)
            except Exception:
                continue
            if isinstance(o, PStream) and o.dic.get("Type") == "ObjStm":
                try:
                    for idx, onum in enumerate(self._objstm_numbers(o)):
                        if onum not in self.offsets:
                            self.compressed[onum] = (num, idx)
                except Exception:
                    continue
        # trailer
        tpos = self.data.rfind(b"trailer")
        if tpos != -1:
            try:
                tr, _ = pdf_parse_value(self.data, tpos + 7)
                if isinstance(tr, dict):
                    self.trailer = tr
            except Exception:
                pass
        if "Root" not in self.trailer:
            for num in sorted(self.offsets):
                try:
                    o = self.get(num)
                except Exception:
                    continue
                if isinstance(o, dict) and o.get("Type") == "Catalog":
                    self.trailer["Root"] = PRef(num, 0)
                    break
                if isinstance(o, PStream) and o.dic.get("Type") == "XRef" and "Root" in o.dic:
                    self.trailer.update(o.dic)
                    break
        self.cache = {}

    def _objstm_numbers(self, st):
        data = self.stream_data(st)
        n = int(st.dic.get("N") or 0)
        first = int(st.dic.get("First") or 0)
        head = data[:first].split()
        nums = []
        for k in range(min(n, len(head) // 2)):
            nums.append(int(head[2 * k]))
        return nums

    # -- objects --------------------------------------------------------------
    def _parse_obj_at(self, off):
        d = self.data
        m = RE_PDF_OBJ.match(d, off)
        if not m:
            m2 = RE_PDF_OBJ.search(d, max(0, off - 20), off + 40)
            if not m2:
                raise PDFError("no object at offset %d" % off)
            m = m2
        val, i = pdf_parse_value(d, m.end())
        j = _pdf_skip_ws(d, i)
        if isinstance(val, dict) and d.startswith(b"stream", j):
            j += 6
            if d[j:j + 2] == b"\r\n":
                j += 2
            elif d[j:j + 1] in (b"\n", b"\r"):
                j += 1
            length = val.get("Length")
            if isinstance(length, PRef):
                try:
                    length = self.get(length.num)
                except Exception:
                    length = None
            raw = None
            if isinstance(length, int) and length >= 0:
                end = j + length
                tail = d[end:end + 32]
                if b"endstream" in tail:
                    raw = d[j:end]
            if raw is None:
                k = d.find(b"endstream", j)
                if k == -1:
                    k = len(d)
                raw = d[j:k]
                if raw.endswith(b"\r\n"):
                    raw = raw[:-2]
                elif raw.endswith(b"\n") or raw.endswith(b"\r"):
                    raw = raw[:-1]
            return PStream(val, raw), int(m.group(1))
        return val, int(m.group(1))

    def get(self, num):
        if isinstance(num, PRef):
            num = num.num
        if num in self.cache:
            return self.cache[num]
        self.cache[num] = None  # cycle guard
        val = None
        if num in self.offsets:
            try:
                val, _ = self._parse_obj_at(self.offsets[num])
            except Exception:
                val = None
        if val is None and num in self.compressed:
            stnum, idx = self.compressed[num]
            st = self.get(stnum)
            if isinstance(st, PStream):
                data = self.stream_data(st)
                n = int(st.dic.get("N") or 0)
                first = int(st.dic.get("First") or 0)
                head = data[:first].split()
                if idx < n and 2 * idx + 1 < len(head):
                    off = int(head[2 * idx + 1])
                    try:
                        val, _ = pdf_parse_value(data, first + off)
                    except Exception:
                        val = None
        self.cache[num] = val
        return val

    def resolve(self, v, depth=0):
        while isinstance(v, PRef) and depth < 32:
            v = self.get(v.num)
            depth += 1
        return v

    def stream_data(self, st):
        if st._data is not None:
            return st._data
        data = st.raw
        filters = self.resolve(st.dic.get("Filter"))
        parms = self.resolve(st.dic.get("DecodeParms"))
        if filters is None:
            st._data = data
            return data
        if not isinstance(filters, list):
            filters = [filters]
            parms = [parms]
        elif not isinstance(parms, list):
            parms = [parms] * len(filters)
        for k, f in enumerate(filters):
            f = str(self.resolve(f))
            p = self.resolve(parms[k]) if k < len(parms) else None
            if f in ("FlateDecode", "Fl"):
                data = _flate(data)
            elif f in ("ASCIIHexDecode", "AHx"):
                data, _ = _pdf_hex_string(b"<" + data.replace(b">", b"") + b">", 0)
            elif f in ("ASCII85Decode", "A85"):
                data = _ascii85_decode(data)
            elif f in ("LZWDecode", "LZW"):
                early = (p or {}).get("EarlyChange", 1) if isinstance(p, dict) else 1
                data = _lzw_decode(data, early)
            elif f in ("RunLengthDecode", "RL"):
                data = _runlength_decode(data)
            elif f in IMAGE_FILTERS:
                break
            if isinstance(p, dict) and f in ("FlateDecode", "Fl", "LZWDecode", "LZW"):
                pred = p.get("Predictor", 1)
                if isinstance(pred, int) and pred >= 10:
                    data = _png_unpredict(data, int(p.get("Columns", 1)), int(p.get("Colors", 1)),
                                          int(p.get("BitsPerComponent", 8)))
        st._data = data
        return data

    # -- pages ------------------------------------------------------------------
    def info(self):
        info = self.resolve(self.trailer.get("Info"))
        out = {}
        if isinstance(info, dict):
            for k, v in info.items():
                v = self.resolve(v)
                if isinstance(v, bytes):
                    out[k] = pdf_text_string(v)
                elif isinstance(v, (str, int, float)):
                    out[k] = str(v)
        return out

    def pages(self):
        root = self.resolve(self.trailer.get("Root"))
        result = []
        seen = set()

        def walk(node_ref, inherited, depth):
            if depth > 64:
                return
            node = self.resolve(node_ref)
            key = node_ref.num if isinstance(node_ref, PRef) else id(node)
            if key in seen or not isinstance(node, dict):
                return
            seen.add(key)
            inh = dict(inherited)
            for k in ("Resources", "MediaBox", "CropBox", "Rotate"):
                if k in node:
                    inh[k] = node[k]
            t = node.get("Type")
            kids = self.resolve(node.get("Kids"))
            if t == "Pages" or (t is None and isinstance(kids, list)):
                for kid in kids or []:
                    walk(kid, inh, depth + 1)
            else:
                pg = dict(node)
                for k, v in inh.items():
                    pg.setdefault(k, v)
                result.append(pg)

        if isinstance(root, dict) and root.get("Pages") is not None:
            walk(root.get("Pages"), {}, 0)
        if not result:  # fall back: every /Type /Page object in object order
            for num in sorted(self.offsets):
                o = self.get(num)
                if isinstance(o, dict) and o.get("Type") == "Page":
                    result.append(o)
        return result

    def page_content(self, page):
        c = self.resolve(page.get("Contents"))
        parts = c if isinstance(c, list) else [c]
        out = []
        for p in parts:
            p = self.resolve(p)
            if isinstance(p, PStream):
                out.append(self.stream_data(p))
        return b"\n".join(out)


def pdf_text_string(b):
    if b.startswith(b"\xfe\xff"):
        try:
            return b[2:].decode("utf-16-be", "replace")
        except Exception:
            pass
    if b.startswith(b"\xef\xbb\xbf"):
        return b[3:].decode("utf-8", "replace")
    return b.decode("latin-1")


# ---- encodings / fonts ---------------------------------------------------------
AGL = {
    "space": " ", "exclam": "!", "quotedbl": '"', "numbersign": "#", "dollar": "$", "percent": "%", "ampersand": "&",
    "quotesingle": "'", "quoteright": "’", "quoteleft": "‘", "parenleft": "(", "parenright": ")",
    "asterisk": "*", "plus": "+", "comma": ",", "hyphen": "-", "period": ".", "slash": "/", "colon": ":",
    "semicolon": ";", "less": "<", "equal": "=", "greater": ">", "question": "?", "at": "@", "bracketleft": "[",
    "backslash": "\\", "bracketright": "]", "asciicircum": "^", "underscore": "_", "grave": "`", "braceleft": "{",
    "bar": "|", "braceright": "}", "asciitilde": "~", "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9", "fi": "fi", "fl": "fl", "ff": "ff", "ffi": "ffi",
    "ffl": "ffl", "endash": "–", "emdash": "—", "quotedblleft": "“", "quotedblright": "”",
    "quotesinglbase": "‚", "quotedblbase": "„", "bullet": "•", "dagger": "†", "daggerdbl": "‡",
    "ellipsis": "…", "minus": "−", "multiply": "×", "divide": "÷", "plusminus": "±",
    "degree": "°", "mu": "μ", "micro": "µ", "periodcentered": "·", "section": "§",
    "paragraph": "¶", "copyright": "©", "registered": "®", "trademark": "™", "dotlessi": "ı",
    "exclamdown": "¡", "questiondown": "¿", "germandbls": "ß", "ae": "æ", "AE": "Æ",
    "oe": "œ", "OE": "Œ", "oslash": "ø", "Oslash": "Ø", "lslash": "ł", "Lslash": "Ł",
    "guillemotleft": "«", "guillemotright": "»", "guilsinglleft": "‹", "guilsinglright": "›",
    "acute": "´", "dieresis": "¨", "circumflex": "ˆ", "tilde": "˜", "macron": "¯",
    "breve": "˘", "dotaccent": "˙", "ring": "˚", "cedilla": "¸", "hungarumlaut": "˝",
    "ogonek": "˛", "caron": "ˇ", "nbspace": " ", "sfthyphen": "-", "uni00A0": " ", "exclamsmall": "!",
    "lessequal": "≤", "greaterequal": "≥", "notequal": "≠", "approxequal": "≈", "infinity": "∞",
    "partialdiff": "∂", "summation": "∑", "product": "∏", "radical": "√", "integral": "∫",
    "arrowright": "→", "arrowleft": "←", "arrowup": "↑", "arrowdown": "↓", "arrowboth": "↔",
    "element": "∈", "proportional": "∝", "similar": "∼", "angleleft": "〈", "angleright": "〉",
    "prime": "′", "second": "″", "perthousand": "‰", "fraction": "⁄", "onehalf": "½",
    "onequarter": "¼", "threequarters": "¾", "currency": "¤", "yen": "¥", "sterling": "£",
    "cent": "¢", "Euro": "€", "brokenbar": "¦", "logicalnot": "¬", "ordfeminine": "ª",
    "ordmasculine": "º", "onesuperior": "¹", "twosuperior": "²", "threesuperior": "³",
    "florin": "ƒ", "Delta": "Δ", "Omega": "Ω", "pi": "π", "visiblespace": " ", "dotmath": "⋅",
    "circlecopyrt": "©", "openbullet": "◦",
}
GREEK = ("alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau upsilon "
         "phi chi psi omega").split()
for _k, _n in enumerate(GREEK):
    AGL.setdefault(_n, chr(0x3b1 + _k + (1 if _k >= 17 else 0)))
    AGL.setdefault(_n.capitalize(), chr(0x391 + _k + (1 if _k >= 17 else 0)))
AGL.update({"sigma1": "ς", "theta1": "ϑ", "phi1": "ϕ", "omega1": "ϖ", "epsilon1": "ϵ"})
AGL.update({"asteriskmath": chr(0x2217), "minusplus": chr(0x2213), "circleplus": chr(0x2295), "circlemultiply": chr(0x2297), "lessmuch": chr(0x226a), "greatermuch": chr(0x226b), "equivalence": chr(0x2261), "reflexsubset": chr(0x2286), "reflexsuperset": chr(0x2287), "propersubset": chr(0x2282), "propersuperset": chr(0x2283), "union": chr(0x222a), "intersection": chr(0x2229), "universal": chr(0x2200), "existential": chr(0x2203), "emptyset": chr(0x2205), "gradient": chr(0x2207), "arrowdblright": chr(0x21d2), "arrowdblboth": chr(0x21d4), "dotlessj": chr(0x237), "parallel": chr(0x2225), "angbracketleft": chr(0x27e8), "angbracketright": chr(0x27e9), "logicaland": chr(0x2227), "logicalor": chr(0x2228), "star": chr(0x22c6), "diamondmath": chr(0x22c4), "follows": chr(0x227b), "precedes": chr(0x227a), "lscript": chr(0x2113), "weierstrass": chr(0x2118), "aleph": chr(0x2135), "Rfractur": chr(0x211c), "Ifractur": chr(0x2111), "negationslash": "/"})
for _c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ":
    AGL.setdefault(_c, _c)
_ACC = {"acute": "́", "grave": "̀", "circumflex": "̂", "tilde": "̃", "dieresis": "̈",
        "ring": "̊", "cedilla": "̧", "caron": "̌"}
for _base in "AEIOUYCNaeiouycnSZszr":
    for _accn, _comb in _ACC.items():
        _composed = unicodedata.normalize("NFC", _base + _comb)
        if len(_composed) == 1:
            AGL.setdefault(_base + _accn, _composed)


def glyph_to_unicode(name):
    if not name:
        return None
    if name in AGL:
        return AGL[name]
    base = name.split(".")[0].split("_")[0]
    if base in AGL:
        return AGL[base]
    m = re.match(r"^uni([0-9A-Fa-f]{4,})$", base)
    if m:
        hx = m.group(1)
        try:
            return "".join(chr(int(hx[k:k + 4], 16)) for k in range(0, len(hx) - len(hx) % 4, 4))
        except ValueError:
            return None
    m = re.match(r"^u([0-9A-Fa-f]{4,6})$", base)
    if m:
        try:
            return chr(int(m.group(1), 16))
        except ValueError:
            return None
    if len(base) == 1:
        return base
    return None


def _build_std_encodings():
    win = {}
    for c in range(32, 127):
        win[c] = chr(c)
    win_extra = {128: "€", 130: "‚", 131: "ƒ", 132: "„", 133: "…", 134: "†", 135: "‡",
                 136: "ˆ", 137: "‰", 138: "Š", 139: "‹", 140: "Œ", 142: "Ž", 145: "‘",
                 146: "’", 147: "“", 148: "”", 149: "•", 150: "–", 151: "—", 152: "˜",
                 153: "™", 154: "š", 155: "›", 156: "œ", 158: "ž", 159: "Ÿ"}
    win.update(win_extra)
    for c in range(160, 256):
        win[c] = chr(c)
    std = dict((c, chr(c)) for c in range(32, 127))
    std.update({39: "’", 96: "‘", 161: "¡", 162: "¢", 163: "£", 164: "⁄", 165: "¥",
                166: "ƒ", 167: "§", 168: "¤", 169: "'", 170: "“", 171: "«", 172: "‹",
                173: "›", 174: "fi", 175: "fl", 177: "–", 178: "†", 179: "‡", 180: "·",
                182: "¶", 183: "•", 184: "‚", 185: "„", 186: "”", 187: "»",
                188: "…", 189: "‰", 191: "¿", 193: "`", 194: "´", 195: "ˆ", 196: "˜",
                197: "¯", 198: "˘", 199: "˙", 200: "¨", 202: "˚", 203: "¸",
                205: "˝", 206: "˛", 207: "ˇ", 208: "—", 225: "Æ", 227: "ª",
                232: "Ł", 233: "Ø", 234: "Œ", 235: "º", 241: "æ", 245: "ı",
                248: "ł", 249: "ø", 250: "œ", 251: "ß"})
    mac = dict((c, chr(c)) for c in range(32, 127))
    try:
        for c in range(128, 256):
            mac[c] = bytes([c]).decode("mac_roman")
    except Exception:
        pass
    return {"WinAnsiEncoding": win, "StandardEncoding": std, "MacRomanEncoding": mac, "PDFDocEncoding": win}


STD_ENCODINGS = _build_std_encodings()


def parse_tounicode(data):
    """CMap bfchar/bfrange -> {code(int): str}, code byte length"""
    cmap = {}
    nbytes = 1
    cs = re.search(rb"begincodespacerange\s*<([0-9A-Fa-f]+)>", data)
    if cs:
        nbytes = max(1, len(cs.group(1)) // 2)

    def u(hx):
        b = bytes.fromhex(hx.decode("ascii")) if len(hx) % 2 == 0 else b""
        try:
            return b.decode("utf-16-be", "replace")
        except Exception:
            return ""
    for blk in re.finditer(rb"beginbfchar(.*?)endbfchar", data, re.S):
        for m in re.finditer(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]*)>", blk.group(1)):
            cmap[int(m.group(1), 16)] = u(m.group(2))
    for blk in re.finditer(rb"beginbfrange(.*?)endbfrange", data, re.S):
        body = blk.group(1)
        for m in re.finditer(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(<[0-9A-Fa-f]*>|\[[^\]]*\])", body):
            lo, hi = int(m.group(1), 16), int(m.group(2), 16)
            if hi - lo > 65535:
                continue
            tgt = m.group(3)
            if tgt.startswith(b"["):
                items = re.findall(rb"<([0-9A-Fa-f]*)>", tgt)
                for k, it in enumerate(items):
                    if lo + k <= hi:
                        cmap[lo + k] = u(it)
            else:
                hx = tgt[1:-1]
                if not hx:
                    continue
                base = int(hx, 16)
                width = len(hx)
                for k in range(hi - lo + 1):
                    v = base + k
                    hv = ("%0*X" % (width, v)).encode("ascii")
                    cmap[lo + k] = u(hv)
    return cmap, nbytes


class PDFFont(object):
    def __init__(self, pdf, fdict):
        self.pdf = pdf
        self.d = fdict if isinstance(fdict, dict) else {}
        self.subtype = str(self.d.get("Subtype") or "")
        self.base = str(self.d.get("BaseFont") or "")
        self.bold = bool(re.search(r"Bold|Black|Heavy|Semibold|Demi|-B(?:old)?$|\.B$|CMBX", self.base, re.I))
        self.composite = self.subtype == "Type0"
        self.tounicode = {}
        self.cid2gid = {}
        self.nbytes = 2 if self.composite else 1
        tu = pdf.resolve(self.d.get("ToUnicode"))
        if isinstance(tu, PStream):
            try:
                self.tounicode, nb = parse_tounicode(pdf.stream_data(tu))
                if self.composite:
                    self.nbytes = max(1, nb)
            except Exception:
                self.tounicode = {}
        self.encoding = {}
        self.unmapped = 0
        enc = pdf.resolve(self.d.get("Encoding"))
        base_enc = None
        diffs = None
        if isinstance(enc, str):
            base_enc = str(enc)
        elif isinstance(enc, dict):
            base_enc = enc.get("BaseEncoding")
            diffs = pdf.resolve(enc.get("Differences"))
        if not self.composite:
            symbolic = self.base.split("+")[-1] in ("Symbol", "ZapfDingbats")
            table = STD_ENCODINGS.get(str(base_enc) if base_enc else ("StandardEncoding" if not symbolic else ""), {})
            self.encoding = dict(table)
            if not base_enc and self.subtype == "TrueType":
                self.encoding = dict(STD_ENCODINGS["WinAnsiEncoding"])
            if not base_enc and self.subtype in ("Type1", "MMType1"):
                builtin = self._type1_builtin_encoding()
                if builtin:
                    self.encoding.update(builtin)
            if isinstance(diffs, list):
                code = 0
                for it in diffs:
                    it = pdf.resolve(it)
                    if isinstance(it, (int, float)):
                        code = int(it)
                    elif isinstance(it, str):
                        uni = glyph_to_unicode(str(it))
                        self.encoding[code] = uni if uni is not None else "�"
                        code += 1
        # widths
        self.widths = {}
        self.default_w = 500.0
        self.gid_unicode = {}
        if self.composite:
            desc = pdf.resolve(self.d.get("DescendantFonts"))
            df = pdf.resolve(desc[0]) if isinstance(desc, list) and desc else {}
            if isinstance(df, dict) and not self.tounicode:
                self.gid_unicode, self.cid2gid = self._truetype_reverse_cmap(df)
            if isinstance(df, dict):
                self.default_w = float(pdf.resolve(df.get("DW")) or 1000)
                w = pdf.resolve(df.get("W"))
                if isinstance(w, list):
                    i = 0
                    while i < len(w):
                        a = pdf.resolve(w[i])
                        b = pdf.resolve(w[i + 1]) if i + 1 < len(w) else None
                        if isinstance(b, list):
                            for k, ww in enumerate(b):
                                ww = pdf.resolve(ww)
                                if isinstance(ww, (int, float)):
                                    self.widths[int(a) + k] = float(ww)
                            i += 2
                        else:
                            c = pdf.resolve(w[i + 2]) if i + 2 < len(w) else None
                            if isinstance(a, (int, float)) and isinstance(b, (int, float)) and isinstance(c, (int, float)):
                                for code in range(int(a), min(int(b), int(a) + 65535) + 1):
                                    self.widths[code] = float(c)
                            i += 3
        else:
            fc = pdf.resolve(self.d.get("FirstChar"))
            ws = pdf.resolve(self.d.get("Widths"))
            if isinstance(fc, (int, float)) and isinstance(ws, list):
                for k, ww in enumerate(ws):
                    ww = pdf.resolve(ww)
                    if isinstance(ww, (int, float)):
                        self.widths[int(fc) + k] = float(ww)
            fd = pdf.resolve(self.d.get("FontDescriptor"))
            if isinstance(fd, dict):
                mw = pdf.resolve(fd.get("MissingWidth"))
                if isinstance(mw, (int, float)) and mw > 0:
                    self.default_w = float(mw)
                flags = pdf.resolve(fd.get("Flags"))
                if isinstance(flags, int) and flags & (1 << 18):
                    self.bold = True
            if self.subtype == "Type3":
                fm = pdf.resolve(self.d.get("FontMatrix"))
                self.t3scale = float(fm[0]) * 1000 if isinstance(fm, list) and fm else 1.0
        self.t3scale = getattr(self, "t3scale", 1.0)

    def _truetype_reverse_cmap(self, df):
        """Composite font without usable ToUnicode: invert the embedded TrueType 'cmap' (GID -> Unicode)."""
        fd = self.pdf.resolve(df.get("FontDescriptor"))
        cid2gid = {}
        c2g = self.pdf.resolve(df.get("CIDToGIDMap"))
        if isinstance(c2g, PStream):
            try:
                raw = self.pdf.stream_data(c2g)
                cid2gid = dict((k // 2, (raw[k] << 8) | raw[k + 1]) for k in range(0, len(raw) - 1, 2))
            except Exception:
                cid2gid = {}
        if not isinstance(fd, dict):
            return {}, cid2gid
        ff = self.pdf.resolve(fd.get("FontFile2"))
        if not isinstance(ff, PStream):
            return {}, cid2gid
        try:
            data = self.pdf.stream_data(ff)
            return truetype_gid_to_unicode(data), cid2gid
        except Exception:
            return {}, cid2gid

    def _type1_builtin_encoding(self):
        """Encoding vector of an embedded Type1 program ('dup 65 /A put' in the cleartext part)."""
        fd = self.pdf.resolve(self.d.get("FontDescriptor"))
        if not isinstance(fd, dict):
            return {}
        ff = self.pdf.resolve(fd.get("FontFile"))
        if not isinstance(ff, PStream):
            return {}
        try:
            data = self.pdf.stream_data(ff)
        except Exception:
            return {}
        l1 = self.pdf.resolve(ff.dic.get("Length1"))
        clear = data[:l1] if isinstance(l1, int) and 0 < l1 <= len(data) else data[:65536]
        if b"/Encoding" not in clear or b"StandardEncoding def" in clear:
            return {}
        enc = {}
        for m in re.finditer(rb"dup\s+(\d+)\s*/([^\s/\[\]{}()<>]+)\s+put", clear):
            uni = glyph_to_unicode(m.group(2).decode("latin-1"))
            if uni is not None:
                enc[int(m.group(1))] = uni
        return enc

    def decode(self, s):
        """bytes -> list of (unicode_text, code, width_units)"""
        out = []
        if self.composite:
            nb = self.nbytes
            for k in range(0, len(s) - nb + 1, nb):
                code = int.from_bytes(s[k:k + nb], "big")
                t = self.tounicode.get(code)
                if t is None and self.gid_unicode:
                    gid = self.cid2gid.get(code, code) if self.cid2gid else code
                    t = self.gid_unicode.get(gid)
                if t is None:
                    t = chr(0xfffd)
                    self.unmapped += 1
                out.append((t, code, self.widths.get(code, self.default_w)))
            return out
        for code in s:
            t = self.tounicode.get(code) if self.tounicode else None
            if t is None:
                t = self.encoding.get(code)
            if t is None:
                if 32 <= code < 127:
                    t = chr(code)
                else:
                    t = "�"
                    self.unmapped += 1
            w = self.widths.get(code, self.default_w) * (self.t3scale if self.subtype == "Type3" else 1.0)
            out.append((t, code, w))
        return out


def truetype_gid_to_unicode(data):
    """Parse the 'cmap' table of a TrueType/OpenType font program; return {gid: unicode_char}."""
    if len(data) < 12:
        return {}
    num_tables = struct.unpack(">H", data[4:6])[0]
    cmap_off = None
    for k in range(num_tables):
        rec = data[12 + 16 * k:28 + 16 * k]
        if len(rec) < 16:
            break
        tag, _cs, off, _ln = struct.unpack(">4sIII", rec)
        if tag == b"cmap":
            cmap_off = off
    if cmap_off is None or cmap_off + 4 > len(data):
        return {}
    _ver, n = struct.unpack(">HH", data[cmap_off:cmap_off + 4])
    subs = []
    for k in range(n):
        pid, eid, off = struct.unpack(">HHI", data[cmap_off + 4 + 8 * k:cmap_off + 12 + 8 * k])
        subs.append((pid, eid, cmap_off + off))
    pref = sorted(subs, key=lambda t: {(3, 10): 0, (0, 4): 1, (3, 1): 2, (0, 3): 3}.get((t[0], t[1]), 9))
    rev = {}
    for pid, eid, off in pref:
        if (pid, eid) not in ((3, 10), (0, 4), (3, 1), (0, 3), (0, 6)) or off + 2 > len(data):
            continue
        fmt = struct.unpack(">H", data[off:off + 2])[0]
        pairs = []
        if fmt == 4:
            segx2 = struct.unpack(">H", data[off + 6:off + 8])[0]
            segs = segx2 // 2
            ends = struct.unpack(">%dH" % segs, data[off + 14:off + 14 + segx2])
            base = off + 16 + segx2
            starts = struct.unpack(">%dH" % segs, data[base:base + segx2])
            deltas = struct.unpack(">%dh" % segs, data[base + segx2:base + 2 * segx2])
            ro_base = base + 2 * segx2
            ros = struct.unpack(">%dH" % segs, data[ro_base:ro_base + segx2])
            for si in range(segs):
                for c in range(starts[si], ends[si] + 1):
                    if c == 0xFFFF:
                        continue
                    if ros[si] == 0:
                        g = (c + deltas[si]) & 0xFFFF
                    else:
                        addr = ro_base + 2 * si + ros[si] + 2 * (c - starts[si])
                        if addr + 2 > len(data):
                            continue
                        g = struct.unpack(">H", data[addr:addr + 2])[0]
                        if g:
                            g = (g + deltas[si]) & 0xFFFF
                    if g:
                        pairs.append((g, c))
        elif fmt == 12:
            ngroups = struct.unpack(">I", data[off + 12:off + 16])[0]
            for gi in range(ngroups):
                a, b, g0 = struct.unpack(">III", data[off + 16 + 12 * gi:off + 28 + 12 * gi])
                for c in range(a, min(b, a + 65535) + 1):
                    pairs.append((g0 + c - a, c))
        elif fmt == 6:
            first, count = struct.unpack(">HH", data[off + 6:off + 10])
            gids = struct.unpack(">%dH" % count, data[off + 10:off + 10 + 2 * count])
            pairs = [(g, first + k) for k, g in enumerate(gids) if g]
        for g, c in pairs:
            if 0xF000 <= c <= 0xF0FF:  # symbol-font private use; usually not text
                continue
            if g not in rev or c < ord(rev[g][0]):
                try:
                    rev[g] = chr(c)
                except ValueError:
                    continue
        if rev:
            break
    return rev


def _mat_mul(a, b):
    return (a[0] * b[0] + a[1] * b[2], a[0] * b[1] + a[1] * b[3],
            a[2] * b[0] + a[3] * b[2], a[2] * b[1] + a[3] * b[3],
            a[4] * b[0] + a[5] * b[2] + b[4], a[4] * b[1] + a[5] * b[3] + b[5])


class PDFTextExtractor(object):
    """Content-stream interpreter producing positioned glyph runs per page."""

    def __init__(self, pdf):
        self.pdf = pdf
        self.font_cache = {}
        self.stats = {"unmapped": 0, "chars": 0, "images": 0, "image_area": 0.0}

    def font(self, ref_or_dict):
        key = ref_or_dict.num if isinstance(ref_or_dict, PRef) else id(ref_or_dict)
        if key not in self.font_cache:
            self.font_cache[key] = PDFFont(self.pdf, self.pdf.resolve(ref_or_dict))
        return self.font_cache[key]

    def page_runs(self, page):
        res = self.pdf.resolve(page.get("Resources")) or {}
        data = self.pdf.page_content(page)
        runs = []
        images = []
        self._interpret(data, res if isinstance(res, dict) else {}, (1, 0, 0, 1, 0, 0), runs, images, 0)
        return runs, images

    def _interpret(self, data, resources, ctm0, runs, images, depth):
        if depth > 6 or not data:
            return
        pdf = self.pdf
        fonts = pdf.resolve(resources.get("Font")) or {}
        xobjs = pdf.resolve(resources.get("XObject")) or {}
        ctm = ctm0
        gstack = []
        tm = tlm = (1, 0, 0, 1, 0, 0)
        font = None
        fsize = 10.0
        tc = tw = rise = 0.0
        th = 1.0
        tl = 0.0
        operands = []
        i, n = 0, len(data)
        while i < n:
            i = _pdf_skip_ws(data, i)
            if i >= n:
                break
            try:
                tok, j = pdf_parse_value(data, i, allow_ops=True)
            except Exception:
                i += 1
                operands = []
                continue
            i = j
            if not isinstance(tok, POp) or tok in ("]", ">", "}", "{", ")"):
                if not isinstance(tok, POp):
                    operands.append(tok)
                continue
            op = str(tok)
            try:
                if op == "BI":  # inline image: skip to EI
                    k = data.find(b"ID", i)
                    e = re.search(rb"[\s]EI(?=[\s]|$)", data[k + 3:]) if k != -1 else None
                    i = (k + 3 + e.end()) if e else n
                    operands = []
                    continue
                if op == "q":
                    gstack.append(ctm)
                elif op == "Q":
                    if gstack:
                        ctm = gstack.pop()
                elif op == "cm" and len(operands) >= 6:
                    m6 = tuple(float(x) for x in operands[-6:])
                    ctm = _mat_mul(m6, ctm)
                elif op == "BT":
                    tm = tlm = (1, 0, 0, 1, 0, 0)
                elif op == "Tf" and len(operands) >= 2:
                    fr = fonts.get(str(operands[-2])) if isinstance(fonts, dict) else None
                    font = self.font(fr) if fr is not None else None
                    fsize = float(operands[-1])
                elif op == "Tc" and operands:
                    tc = float(operands[-1])
                elif op == "Tw" and operands:
                    tw = float(operands[-1])
                elif op == "Tz" and operands:
                    th = float(operands[-1]) / 100.0
                elif op == "TL" and operands:
                    tl = float(operands[-1])
                elif op == "Ts" and operands:
                    rise = float(operands[-1])
                elif op in ("Td", "TD") and len(operands) >= 2:
                    tx, ty = float(operands[-2]), float(operands[-1])
                    if op == "TD":
                        tl = -ty
                    tlm = _mat_mul((1, 0, 0, 1, tx, ty), tlm)
                    tm = tlm
                elif op == "Tm" and len(operands) >= 6:
                    tlm = tm = tuple(float(x) for x in operands[-6:])
                elif op == "T*":
                    tlm = _mat_mul((1, 0, 0, 1, 0, -tl), tlm)
                    tm = tlm
                elif op in ("Tj", "'", '"', "TJ"):
                    if op == "'":
                        tlm = _mat_mul((1, 0, 0, 1, 0, -tl), tlm)
                        tm = tlm
                    elif op == '"' and len(operands) >= 3:
                        tw, tc = float(operands[-3]), float(operands[-2])
                        tlm = _mat_mul((1, 0, 0, 1, 0, -tl), tlm)
                        tm = tlm
                    arr = operands[-1] if operands else b""
                    items = arr if (op == "TJ" and isinstance(arr, list)) else [arr]
                    for it in items:
                        if isinstance(it, (int, float)):
                            adj = -float(it) / 1000.0 * fsize * th
                            if it < -180 and runs and runs[-1].get("open"):
                                runs[-1]["space_after"] = True
                            tm = _mat_mul((1, 0, 0, 1, adj, 0), tm)
                            continue
                        if not isinstance(it, bytes) or font is None:
                            continue
                        glyphs = font.decode(it)
                        trm = _mat_mul((fsize * th, 0, 0, fsize, 0, rise), _mat_mul(tm, ctm))
                        x0, y0 = trm[4], trm[5]
                        scale = math.sqrt(abs(trm[0] * trm[3] - trm[1] * trm[2])) or abs(fsize)
                        text = []
                        adv_total = 0.0
                        for (t, code, w) in glyphs:
                            adv = (w / 1000.0 * fsize + tc + (tw if (code == 32 and not font.composite) else 0.0)) * th
                            adv_total += adv
                            text.append(t)
                        tm = _mat_mul((1, 0, 0, 1, adv_total, 0), tm)
                        trm2 = _mat_mul((fsize * th, 0, 0, fsize, 0, rise), _mat_mul(tm, ctm))
                        s = "".join(text)
                        self.stats["chars"] += len(s)
                        runs.append({"x0": x0, "y": y0, "x1": trm2[4], "size": scale, "text": s,
                                     "bold": font.bold, "font": font.base, "open": True,
                                     "upright": abs(trm[1]) < 0.2 * max(1e-6, abs(trm[0]))})
                elif op == "Do" and operands:
                    xo = xobjs.get(str(operands[-1])) if isinstance(xobjs, dict) else None
                    xo = pdf.resolve(xo)
                    if isinstance(xo, PStream):
                        st = xo.dic.get("Subtype")
                        if st == "Form":
                            m6 = xo.dic.get("Matrix") or [1, 0, 0, 1, 0, 0]
                            try:
                                fm = tuple(float(pdf.resolve(x)) for x in m6)
                            except Exception:
                                fm = (1, 0, 0, 1, 0, 0)
                            sub_res = pdf.resolve(xo.dic.get("Resources")) or resources
                            self._interpret(pdf.stream_data(xo), sub_res if isinstance(sub_res, dict) else resources,
                                            _mat_mul(fm, ctm), runs, images, depth + 1)
                        elif st == "Image":
                            area = abs(ctm[0] * ctm[3] - ctm[1] * ctm[2])
                            self.stats["images"] += 1
                            self.stats["image_area"] += area
                            images.append({"ref": operands[-1], "stream": xo, "area": area,
                                           "w": pdf.resolve(xo.dic.get("Width")), "h": pdf.resolve(xo.dic.get("Height"))})
            except (TypeError, ValueError, IndexError, ZeroDivisionError):
                pass
            operands = []
        for f in self.font_cache.values():
            self.stats["unmapped"] += f.unmapped
            f.unmapped = 0


def runs_to_lines(runs):
    """Group glyph runs (stream order) into lines: [{x0,x1,y,size,text,bold}]"""
    lines = []
    cur = None
    for r in runs:
        t = r["text"]
        if not t:
            continue
        if not r.get("upright", True):
            continue
        if cur is not None:
            same = abs(r["y"] - cur["y"]) <= max(1.0, 0.45 * min(r["size"], cur["size"]) if cur["size"] else 2.0)
            small, big = min(r["size"], cur["size"]), max(r["size"], cur["size"])
            if not same and small < 0.82 * big and abs(r["y"] - cur["y"]) <= 0.6 * big:
                same = True  # superscript / subscript attached to the line
            gap = r["x0"] - cur["x1"]
            if same and -0.6 * cur["size"] < gap < 4.0 * max(cur["size"], r["size"]):
                sep = ""
                if gap > 0.18 * min(r["size"], cur["size"]) or cur.get("space_after"):
                    sep = " "
                if cur["text"].endswith(" ") or t.startswith(" "):
                    sep = ""
                cur["text"] += sep + t
                cur["x1"] = max(cur["x1"], r["x1"])
                cur["space_after"] = r.get("space_after", False)
                cur["nchars"] += len(t)
                cur["bold_chars"] += len(t) if r.get("bold") else 0
                if len(t) > 2 and r["size"] > cur["size"]:
                    cur["size"], cur["y"] = r["size"], r["y"]
                continue
            lines.append(cur)
        cur = {"x0": r["x0"], "x1": r["x1"], "y": r["y"], "size": r["size"], "text": t,
               "space_after": r.get("space_after", False), "nchars": len(t),
               "bold_chars": len(t) if r.get("bold") else 0}
    if cur is not None:
        lines.append(cur)
    out = []
    for ln in lines:
        txt = re.sub(r"[ \t]+", " ", ln["text"]).strip()
        if not txt:
            continue
        ln["text"] = txt
        ln["bold"] = ln["bold_chars"] > 0.6 * max(1, ln["nchars"])
        out.append(ln)
    return out


# ---- optional backends -----------------------------------------------------------
def _disabled_backends():
    v = os.environ.get("NANOPUB_DISABLE", "")
    return set(x.strip().lower() for x in v.split(",") if x.strip())


def get_pymupdf():
    if "pymupdf" in _disabled_backends():
        return None
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        fz = None
        try:
            import pymupdf as fz  # noqa
        except Exception:
            try:
                import fitz as fz  # noqa
                if not hasattr(fz, "open"):
                    fz = None
            except Exception:
                fz = None
    if fz is not None:
        try:   # MuPDF prints repair messages for damaged files on stderr; the reader reports problems as issues instead
            fz.TOOLS.mupdf_display_errors(False)
            fz.TOOLS.mupdf_display_warnings(False)
        except Exception:
            pass
    return fz


def get_module(name):
    if name.lower() in _disabled_backends():
        return None
    if name in ("pypdf", "pdfplumber"):
        import logging
        for lg in ("pypdf", "pdfminer", "pdfplumber"):
            logging.getLogger(lg).setLevel(logging.ERROR)
    try:
        return __import__(name)
    except Exception:
        return None


def which_tool(name):
    if name.lower() in _disabled_backends():
        return None
    return shutil.which(name)


def backend_inventory():
    inv = collections.OrderedDict()
    fz = get_pymupdf()
    inv["pymupdf"] = getattr(fz, "VersionBind", "available") if fz else None
    inv["pdftotext"] = which_tool("pdftotext")
    pl = get_module("pdfplumber")
    inv["pdfplumber"] = getattr(pl, "__version__", "available") if pl else None
    pp = get_module("pypdf")
    inv["pypdf"] = getattr(pp, "__version__", "available") if pp else None
    inv["builtin"] = "stdlib"
    inv["tesseract"] = which_tool("tesseract")
    inv["pdftoppm"] = which_tool("pdftoppm")
    inv["rdflib"] = getattr(get_module("rdflib"), "__version__", None) if get_module("rdflib") else None
    inv["jsonschema"] = "available" if get_module("jsonschema") else None
    return inv


def _run(cmd, timeout=120, input_bytes=None):
    try:
        p = subprocess.run(cmd, input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return -9, b"", b"timeout"
    except OSError as e:
        return -1, b"", str(e).encode()


# ---- tiny PDF writer (self-test material; Helvetica + optional gray image page) ------
def pdf_escape_text(s):
    b = s.encode("cp1252", "replace")
    return b.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def write_simple_pdf(path, pages, compress=True, info=None):
    """pages: list of page specs; each spec is a list of (x, y, size, text) or {'image_gray': (w, h)}"""
    objs = []

    def add(body):
        objs.append(body)
        return len(objs)
    font_id = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    bold_id = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
    page_ids = []
    pages_id_placeholder = len(objs) + 1 + 2 * len(pages) + len(pages)
    kids = []
    content_ids = []
    image_ids = {}
    for pi, spec in enumerate(pages):
        if isinstance(spec, dict) and spec.get("image_gray"):
            w, h = spec["image_gray"]
            raw = bytes((x * 7 + y * 3) % 256 for y in range(h) for x in range(w))
            data = zlib.compress(raw)
            img = add(b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceGray "
                      b"/BitsPerComponent 8 /Filter /FlateDecode /Length %d >>\nstream\n" % (w, h, len(data))
                      + data + b"\nendstream")
            image_ids[pi] = img
            content = b"q 500 0 0 700 50 50 cm /Im1 Do Q"
        else:
            parts = [b"BT"]
            for (x, y, size, text) in spec:
                fname = b"/F2" if text.startswith("**") else b"/F1"
                t = text[2:] if text.startswith("**") else text
                parts.append(b"%s %.1f Tf 1 0 0 1 %.1f %.1f Tm (%s) Tj" % (fname, size, x, y, pdf_escape_text(t)))
            parts.append(b"ET")
            content = b"\n".join(parts)
        if compress:
            body = zlib.compress(content)
            cid = add(b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(body) + body + b"\nendstream")
        else:
            cid = add(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
        content_ids.append(cid)
    pages_id = len(objs) + len(pages) + 1
    for pi in range(len(pages)):
        xo = b""
        if pi in image_ids:
            xo = b" /XObject << /Im1 %d 0 R >>" % image_ids[pi]
        pid = add(b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 612 792] /Contents %d 0 R "
                  b"/Resources << /Font << /F1 %d 0 R /F2 %d 0 R >>%s >> >>" % (pages_id, content_ids[pi], font_id, bold_id, xo))
        page_ids.append(pid)
        kids.append(b"%d 0 R" % pid)
    assert len(objs) + 1 == pages_id
    add(b"<< /Type /Pages /Kids [" + b" ".join(kids) + b"] /Count %d >>" % len(pages))
    cat = add(b"<< /Type /Catalog /Pages %d 0 R >>" % pages_id)
    info_id = None
    if info:
        items = b" ".join(b"/%s (%s)" % (k.encode("ascii"), pdf_escape_text(v)) for k, v in info.items())
        info_id = add(b"<< " + items + b" >>")
    del pages_id_placeholder
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for k, body in enumerate(objs, 1):
        offsets.append(len(out))
        out.extend(b"%d 0 obj\n" % k + body + b"\nendobj\n")
    xref = len(out)
    out.extend(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        out.extend(b"%010d 00000 n \n" % off)
    out.extend(b"trailer\n<< /Size %d /Root %d 0 R%s >>\nstartxref\n%d\n%%%%EOF\n"
               % (len(objs) + 1, cat, (b" /Info %d 0 R" % info_id) if info_id else b"", xref))
    with open(path, "wb") as f:
        f.write(bytes(out))
    return path


def write_png_gray(path, w, h, pixels):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + pixels[y * w:(y + 1) * w] for y in range(h))
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)) + \
        chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)
    return path


# =============================================================================
#  MATERIALS -> documents of addressable units
# =============================================================================
RE_CAPTION = re.compile(r"^\s*(?:Figure|Fig\.|Table|Tab\.|Supplementary\s+(?:Figure|Table)|Extended\s+Data\s+(?:Fig\.|Figure|Table)"
                        r"|图|表)\s*S?\d+[a-z]?\b", re.I)
RE_SECTION_HEAD = re.compile(r"^\s*(?:\d+(?:\.\d+){0,3}\.?|[IVX]{1,5}\.|[A-H]\.)\s+[A-Z][^.!?]{1,90}$")
RE_KNOWN_HEAD = re.compile(r"^\s*(?:abstract|introduction|background|related work|methods?|materials and methods|results?"
                           r"|discussion|conclusions?|references|acknowledg(?:e)?ments?|appendix|supplementary"
                           r"|摘要|引言|方法|结果|讨论|结论|参考文献)\s*:?\s*$", re.I)
RE_PAGENUM = re.compile(r"^\s*(?:page\s*)?\d{1,4}\s*(?:of\s*\d{1,4})?\s*$", re.I)


def new_unit(uid, kind, text, page=None, para=None, **extra):
    text = (text or "").strip()
    u = {"uid": uid, "kind": kind, "page": page, "para": para, "text": text, "sents": [list(s) for s in sentence_spans(text)]}
    for k, v in extra.items():
        if v is not None:
            u[k] = v
    return u


def classify_para(text, size=None, body=None, bold=False):
    t = text.strip()
    if RE_CAPTION.match(t):
        return "caption"
    words = len(t.split())
    if RE_KNOWN_HEAD.match(t):
        return "heading"
    if words <= 14 and not re.search(r"[.!?:;,]$", t) and (RE_SECTION_HEAD.match(t) or bold or
                                                          (size and body and size > body * 1.15)):
        return "heading"
    return "para"


def join_lines(texts):
    outp = ""
    for t in texts:
        t = t.strip()
        if not t:
            continue
        if not outp:
            outp = t
            continue
        if outp.endswith("-") and len(outp) > 1 and outp[-2].isalpha() and t[:1].islower():
            outp = outp[:-1] + t          # line-break hyphenation
        elif is_cjk(outp[-1]) and is_cjk(t[0]):
            outp += t
        else:
            outp += " " + t
    return outp


# ---- geometric lines -> paragraphs ------------------------------------------------
def order_lines_geometric(lines, width):
    """Column-aware reading order for position-sorted lines (y top-down)."""
    if not lines:
        return lines
    mid = width / 2.0
    left = [l for l in lines if l["x1"] <= mid + 0.02 * width]
    right = [l for l in lines if l["x0"] >= mid - 0.02 * width]
    span = [l for l in lines if l not in left and l not in right]
    if len(left) < 5 or len(right) < 5:
        return sorted(lines, key=lambda l: (round(l["top"], 0), l["x0"]))
    out_l = []
    # full-width lines act as band separators
    cuts = sorted(l["top"] for l in span)
    bands = []
    prev = -1e9
    for c in cuts + [1e9]:
        bands.append((prev, c))
        prev = c
    used = set()
    for (a, b) in bands:
        for l in sorted([l for l in span if abs(l["top"] - a) < 0.5], key=lambda l: l["x0"]):
            if id(l) not in used:
                out_l.append(l)
                used.add(id(l))
        for col in (left, right):
            for l in sorted([l for l in col if a < l["top"] < b], key=lambda l: l["top"]):
                if id(l) not in used:
                    out_l.append(l)
                    used.add(id(l))
    for l in lines:
        if id(l) not in used:
            out_l.append(l)
    return out_l


def stream_order_ok(lines):
    if len(lines) < 6:
        return True
    good = 0
    for a, b in zip(lines, lines[1:]):
        if b["top"] >= a["top"] - 0.5 * a["size"] or (b["top"] < a["top"] - 5 * a["size"] and b["x0"] > a["x0"] + 50):
            good += 1
    return good >= 0.7 * (len(lines) - 1)


def lines_to_paragraphs(lines, width, height):
    """lines: [{x0,x1,top,size,bold,text}] in reading order (top-down coordinates)."""
    if not lines:
        return []
    sizes = collections.Counter(round(l["size"], 1) for l in lines if len(l["text"]) > 20)
    body = sizes.most_common(1)[0][0] if sizes else (lines[0]["size"] or 10.0)
    pitches = sorted(b["top"] - a["top"] for a, b in zip(lines, lines[1:])
                     if abs(a["size"] - body) < 0.6 and 0.8 * body <= b["top"] - a["top"] < 3 * body)
    if pitches:
        # line pitch = the lower cluster of baseline distances; on pages made of many short paragraphs the
        # plain median would be the paragraph gap and every paragraph would be merged
        q = pitches[len(pitches) // 4]
        pitch = statistics_median([x for x in pitches if x <= 1.3 * q])
    else:
        pitch = 1.25 * body
    lefts = collections.Counter(int(l["x0"] // 3) for l in lines)
    paras = []
    cur = []

    def col_left(x):
        cands = [k * 3 for k, c in lefts.items() if c >= 3 and abs(k * 3 - x) < 40]
        return min(cands) if cands else x

    def flush():
        if cur:
            paras.append(list(cur))
            del cur[:]
    for ln in lines:
        if not cur:
            cur.append(ln)
            continue
        p = cur[-1]
        t = ln["text"]
        new = False
        dy = ln["top"] - p["top"]
        if abs(dy) < 0.3 * body and 0 <= ln["x0"] - p["x1"] < 6 * body and not RE_CAPTION.match(t):
            new = False                     # same baseline (e.g. a section number and its title)
        elif dy < -1.5 * body or dy > 1.65 * pitch:
            new = True
        elif len(t) > 3 and abs(ln["size"] - max(cur, key=lambda l: len(l["text"]))["size"]) > max(1.0, 0.12 * body):
            new = True
        elif RE_CAPTION.match(t):
            new = True
        elif all(abs(l["top"] - cur[0]["top"]) < 0.3 * body for l in cur) and classify_para(
                join_lines([l["text"] for l in cur]), max(l["size"] for l in cur), body, all(l.get("bold") for l in cur)) == "heading":
            new = True                      # the current paragraph is a single visual line that reads as a heading
        else:
            cl = col_left(ln["x0"])
            ended = re.search(r"[.!?:;。]\s*$", p["text"]) is not None
            if ended and ln["x0"] - cl > 0.8 * body and ln["x0"] - p["x0"] > 0.5 * body:
                new = True
            elif ended and p["x1"] < max(l["x1"] for l in cur) - 4 * body and len(cur) >= 2:
                new = True
        if new:
            flush()
        cur.append(ln)
    flush()
    result = []
    for group in paras:
        text = join_lines([l["text"] for l in group])
        size = max(l["size"] for l in group)
        bold = all(l.get("bold") for l in group)
        bbox = [round(min(l["x0"] for l in group), 1), round(min(l["top"] for l in group) - size, 1),
                round(max(l["x1"] for l in group), 1), round(max(l["top"] for l in group), 1)]
        kind = classify_para(text, size, body, bold)
        if kind == "para" and height and bbox[1] > 0.62 * height and size < 0.9 * body:
            kind = "footnote"
        result.append({"text": text, "size": size, "bold": bold, "bbox": bbox, "kind": kind})
    return result


def statistics_median(xs):
    xs = sorted(xs)
    n = len(xs)
    if not n:
        return 0.0
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0


def text_to_paragraphs(text):
    """Plain text (pdftotext / OCR / txt): blank-line separated blocks, else one line per paragraph."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n\s*\n", text)
    if len(blocks) == 1 and text.count("\n") > 5:
        lines = [l for l in text.split("\n")]
        avg = sum(len(l) for l in lines) / max(1, len(lines))
        if avg > 200:
            blocks = lines
    outp = []
    for b in blocks:
        ls = [l.strip() for l in b.split("\n") if l.strip()]
        if not ls:
            continue
        # split a block where a caption or heading line starts inside it
        cur = []
        for l in ls:
            if cur and (RE_CAPTION.match(l) or (RE_KNOWN_HEAD.match(l) and len(l) < 40)):
                outp.append(join_lines(cur))
                cur = []
            cur.append(l)
        if cur:
            outp.append(join_lines(cur))
    return [{"text": t, "kind": classify_para(t)} for t in outp if t.strip()]


def drop_furniture(pages):
    """pages: list of lists of line dicts with 'top' & page height -> remove repeated headers/footers/page numbers."""
    cnt = collections.Counter()
    for pg in pages:
        seen = set()
        for l in pg["lines"]:
            if l["top"] < 0.075 * pg["height"] or l["top"] > 0.925 * pg["height"]:
                key = re.sub(r"\d+", "#", l["text"].strip().lower())
                if key not in seen:
                    cnt[key] += 1
                    seen.add(key)
    removed = 0
    for pg in pages:
        keep = []
        for l in pg["lines"]:
            edge = l["top"] < 0.075 * pg["height"] or l["top"] > 0.925 * pg["height"]
            key = re.sub(r"\d+", "#", l["text"].strip().lower())
            if edge and (RE_PAGENUM.match(l["text"]) or (cnt[key] >= 2 and len(pages) >= 3 and len(l["text"]) < 120)):
                removed += 1
                continue
            keep.append(l)
        pg["lines"] = keep
    return removed


# ---- PDF backends -> page dicts {lines, width, height, rotated, images_frac, text_chars} ---
def pdf_pages_builtin(path, data=None):
    data = data if data is not None else open(path, "rb").read()
    pdf = MiniPDF(data)
    ex = PDFTextExtractor(pdf)
    pages = []
    for pg in pdf.pages():
        box = pdf.resolve(pg.get("MediaBox")) or [0, 0, 612, 792]
        try:
            box = [float(pdf.resolve(v)) for v in box]
        except Exception:
            box = [0, 0, 612, 792]
        w, h = abs(box[2] - box[0]) or 612.0, abs(box[3] - box[1]) or 792.0
        try:
            runs, images = ex.page_runs(pg)
        except Exception as e:
            pages.append({"lines": [], "width": w, "height": h, "rotated": "", "images_frac": 0.0, "error": repr(e)})
            continue
        rot = " ".join(r["text"] for r in runs if not r.get("upright", True))
        lines = runs_to_lines(runs)
        for l in lines:
            l["top"] = h - (l["y"] - box[1])
        if not stream_order_ok(lines):
            lines = order_lines_geometric(sorted(lines, key=lambda l: (l["top"], l["x0"])), w)
        frac = min(1.0, sum(im["area"] for im in images) / (w * h)) if images else 0.0
        pages.append({"lines": lines, "width": w, "height": h, "rotated": rot, "images_frac": frac,
                      "_images": images})
    info = {}
    try:
        info = pdf.info()
    except Exception:
        info = {}
    unmapped = ex.stats["unmapped"]
    return pages, info, {"unmapped_glyphs": unmapped, "chars": ex.stats["chars"], "pdf": pdf}


def pdf_pages_pymupdf(path):
    fz = get_pymupdf()
    doc = fz.open(path)
    if getattr(doc, "needs_pass", False):
        raise PDFEncrypted("PDF is encrypted")
    pages = []
    for page in doc:
        w, h = page.rect.width, page.rect.height
        d = page.get_text("dict", sort=False)
        lines, rot = [], []
        for b in d.get("blocks", []):
            if b.get("type", 0) != 0:
                continue
            for ln in b.get("lines", []):
                spans = [s for s in ln.get("spans", []) if s.get("text", "").strip()]
                if not spans:
                    continue
                dx, dy = ln.get("dir", (1, 0))
                txt = ""
                last_x1 = None
                for s in spans:
                    if last_x1 is not None and s["bbox"][0] - last_x1 > 0.15 * s["size"] and not txt.endswith(" "):
                        txt += " "
                    txt += s["text"]
                    last_x1 = s["bbox"][2]
                if abs(dy) > 0.2:
                    rot.append(txt.strip())
                    continue
                size = max(s["size"] for s in spans)
                bold = all((s.get("flags", 0) & 16) or re.search(r"Bold|Black|Semibold", s.get("font", "")) for s in spans)
                lines.append({"x0": ln["bbox"][0], "x1": ln["bbox"][2], "top": ln["bbox"][3], "size": size,
                              "bold": bool(bold), "text": re.sub(r"\s+", " ", txt).strip()})
        if not stream_order_ok(lines):
            lines = order_lines_geometric(sorted(lines, key=lambda l: (l["top"], l["x0"])), w)
        imgs = 0.0
        try:
            for info in page.get_image_info():
                bb = info.get("bbox")
                if bb:
                    imgs += max(0.0, (bb[2] - bb[0]) * (bb[3] - bb[1]))
        except Exception:
            pass
        pages.append({"lines": lines, "width": w, "height": h, "rotated": " ".join(rot),
                      "images_frac": min(1.0, imgs / (w * h)) if w and h else 0.0})
    meta = {}
    try:
        for k, v in (doc.metadata or {}).items():
            if v:
                meta[k[:1].upper() + k[1:]] = str(v)
    except Exception:
        pass
    return pages, meta, {"doc": doc}


def pdf_pages_pdftotext(path):
    """poppler pdftotext -bbox-layout: blocks/lines/words with coordinates (reading order from poppler)."""
    tool = which_tool("pdftotext")
    rc, so, se = _run([tool, "-enc", "UTF-8", "-bbox-layout", path, "-"], timeout=240)
    if rc != 0:
        msg = se.decode("utf-8", "replace").strip()
        if "Incorrect password" in msg or "encrypted" in msg.lower():
            raise PDFEncrypted("PDF is encrypted")
        raise PDFError("pdftotext failed: %s" % clip(msg, 200))
    raw = so.decode("utf-8", "replace")
    pages, meta = [], {}
    for m in re.finditer(r'<meta name="([^"]+)" content="([^"]*)"', raw):
        meta[m.group(1).capitalize()] = html.unescape(m.group(2))
    re_word = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>', re.S)
    for pm in re.finditer(r'<page width="([\d.]+)" height="([\d.]+)">(.*?)</page>', raw, re.S):
        w, h = float(pm.group(1)), float(pm.group(2))
        lines, rot = [], []
        for lm in re.finditer(r"<line[^>]*>(.*?)</line>", pm.group(3), re.S):
            words = [(float(a), float(b), float(c), float(d), html.unescape(t).strip())
                     for a, b, c, d, t in re_word.findall(lm.group(1))]
            words = [x for x in words if x[4]]
            if not words:
                continue
            txt = " ".join(x[4] for x in words)
            x0, x1 = min(x[0] for x in words), max(x[2] for x in words)
            y0, y1 = min(x[1] for x in words), max(x[3] for x in words)
            if len(txt) > 3 and (y1 - y0) > 2.5 * max(1.0, x1 - x0):
                rot.append(txt)
                continue
            hs = sorted(x[3] - x[1] for x in words)
            size = hs[len(hs) // 2] * 0.82 if hs else 10.0
            lines.append({"x0": x0, "x1": x1, "top": y1, "size": round(size, 1), "bold": False, "text": txt})
        pages.append({"lines": lines, "width": w, "height": h, "rotated": " ".join(rot), "images_frac": 0.0})
    return pages, meta, {}


def pdf_pages_pdfplumber(path):
    pl = get_module("pdfplumber")
    pages = []
    with pl.open(path) as pdfp:
        for page in pdfp.pages:
            words = page.extract_words(extra_attrs=["size", "fontname"], keep_blank_chars=False, use_text_flow=True)
            lines = []
            cur = None
            for wd in words:
                if cur and abs(wd["bottom"] - cur["top"]) < 0.5 * wd["size"] and 0 <= wd["x0"] - cur["x1"] < 3 * wd["size"]:
                    cur["text"] += " " + wd["text"]
                    cur["x1"] = wd["x1"]
                    continue
                if cur:
                    lines.append(cur)
                cur = {"x0": wd["x0"], "x1": wd["x1"], "top": wd["bottom"], "size": wd["size"],
                       "bold": bool(re.search(r"Bold|Black", wd.get("fontname", ""))), "text": wd["text"]}
            if cur:
                lines.append(cur)
            if not stream_order_ok(lines):
                lines = order_lines_geometric(sorted(lines, key=lambda l: (l["top"], l["x0"])), page.width)
            frac = 0.0
            for im in page.images:
                frac += max(0.0, (im["x1"] - im["x0"]) * (im["bottom"] - im["top"]))
            pages.append({"lines": lines, "width": page.width, "height": page.height, "rotated": "",
                          "images_frac": min(1.0, frac / (page.width * page.height))})
        meta = dict((k, str(v)) for k, v in (pdfp.metadata or {}).items() if isinstance(v, (str, int, float)))
    return pages, meta, {}


def pdf_pages_pypdf(path):
    pp = get_module("pypdf")
    r = pp.PdfReader(path)
    if r.is_encrypted:
        try:
            r.decrypt("")
        except Exception:
            raise PDFEncrypted("PDF is encrypted")
    pages = []
    for p in r.pages:
        try:
            t = p.extract_text() or ""
        except Exception:
            t = ""
        pages.append({"plain": t, "lines": [], "width": 0, "height": 0, "rotated": "", "images_frac": 0.0})
    meta = {}
    try:
        for k, v in (r.metadata or {}).items():
            meta[str(k).lstrip("/")] = str(v)
    except Exception:
        pass
    return pages, meta, {}


PDF_BACKENDS = collections.OrderedDict([
    ("pymupdf", (lambda: get_pymupdf() is not None, pdf_pages_pymupdf)),
    ("pdftotext", (lambda: which_tool("pdftotext") is not None, pdf_pages_pdftotext)),
    ("builtin", (lambda: "builtin" not in _disabled_backends(), None)),
    ("pdfplumber", (lambda: get_module("pdfplumber") is not None, pdf_pages_pdfplumber)),
    ("pypdf", (lambda: get_module("pypdf") is not None, pdf_pages_pypdf)),
])


def page_text_chars(pg):
    if "plain" in pg:
        return len(re.sub(r"\s+", "", pg["plain"]))
    return sum(len(l["text"]) for l in pg["lines"])


# ---- OCR -------------------------------------------------------------------------
def ocr_image_tsv(img_path, lang="eng", timeout=240):
    tool = which_tool("tesseract")
    if not tool:
        return None, "tesseract not installed"
    rc, so, se = _run([tool, img_path, "stdout", "-l", lang, "--psm", "3", "tsv"], timeout=timeout)
    if rc != 0:
        if lang != "eng":
            rc, so, se = _run([tool, img_path, "stdout", "-l", "eng", "--psm", "3", "tsv"], timeout=timeout)
        if rc != 0:
            return None, "tesseract failed: %s" % clip(se.decode("utf-8", "replace"), 160)
    rows = list(csv.reader(io.StringIO(so.decode("utf-8", "replace")), delimiter="\t", quoting=csv.QUOTE_NONE))
    paras = collections.OrderedDict()
    for row in rows[1:]:
        if len(row) < 12 or row[0] != "5":
            continue
        txt = row[11].strip()
        if not txt:
            continue
        key = (row[2], row[3])
        try:
            conf = float(row[10])
        except ValueError:
            conf = -1
        lk = (row[2], row[3], row[4])
        p = paras.setdefault(key, {"lines": collections.OrderedDict(), "confs": []})
        p["lines"].setdefault(lk, []).append(txt)
        if conf >= 0:
            p["confs"].append(conf)
    result = []
    for p in paras.values():
        text = join_lines([" ".join(ws) for ws in p["lines"].values()])
        conf = sum(p["confs"]) / len(p["confs"]) if p["confs"] else None
        result.append({"text": text, "conf": round(conf, 1) if conf is not None else None, "kind": classify_para(text)})
    return result, None


def render_page_png(path, pno, workdir, extra=None):
    """Render 1-based page to PNG for OCR: PyMuPDF > pdftoppm > embedded image (built-in)."""
    os.makedirs(workdir, exist_ok=True)
    out_png = os.path.join(workdir, "ocr_p%d.png" % pno)
    fz = get_pymupdf()
    if fz is not None:
        try:
            doc = fz.open(path)
            doc[pno - 1].get_pixmap(dpi=220).save(out_png)
            return out_png, "pymupdf"
        except Exception:
            pass
    tool = which_tool("pdftoppm")
    if tool:
        prefix = os.path.join(workdir, "ocrr_p%d" % pno)
        rc, so, se = _run([tool, "-r", "220", "-f", str(pno), "-l", str(pno), "-png", "-singlefile", path, prefix])
        if rc == 0 and os.path.exists(prefix + ".png"):
            return prefix + ".png", "pdftoppm"
    imgs = (extra or {}).get("images") or []
    pdf = (extra or {}).get("pdf")
    for im in sorted(imgs, key=lambda x: -x.get("area", 0)):
        st = im.get("stream")
        if st is None or pdf is None:
            continue
        filt = pdf.resolve(st.dic.get("Filter"))
        filt = filt[0] if isinstance(filt, list) and filt else filt
        if str(filt) in ("DCTDecode", "DCT"):
            p = os.path.join(workdir, "ocr_img_p%d.jpg" % pno)
            with open(p, "wb") as f:
                f.write(st.raw)
            return p, "embedded-jpeg"
        if str(filt) in ("FlateDecode", "Fl", "None") or filt is None:
            try:
                w, h = int(pdf.resolve(st.dic.get("Width"))), int(pdf.resolve(st.dic.get("Height")))
                bpc = int(pdf.resolve(st.dic.get("BitsPerComponent")) or 8)
                cs = str(pdf.resolve(st.dic.get("ColorSpace")))
                raw = pdf.stream_data(st)
                if bpc == 8 and cs == "DeviceGray" and len(raw) >= w * h:
                    return write_png_gray(os.path.join(workdir, "ocr_img_p%d.png" % pno), w, h, raw[:w * h]), "embedded-gray"
                if bpc == 8 and cs == "DeviceRGB" and len(raw) >= 3 * w * h:
                    gray = bytes((raw[3 * k] * 30 + raw[3 * k + 1] * 59 + raw[3 * k + 2] * 11) // 100 for k in range(w * h))
                    return write_png_gray(os.path.join(workdir, "ocr_img_p%d.png" % pno), w, h, gray), "embedded-rgb"
            except Exception:
                continue
    return None, "no renderer (install PyMuPDF or poppler pdftoppm) and no extractable page image"


# ---- PDF reader --------------------------------------------------------------------
def read_pdf(path, doc, opts):
    tried = []
    want = (opts.get("pdf_backend") or "auto").lower()
    order = list(PDF_BACKENDS) if want == "auto" else [want] + [b for b in PDF_BACKENDS if b != want]
    chosen = None
    pages = info = extra = None
    data = open(path, "rb").read()
    if not data.strip():
        doc["issues"].append({"code": "empty_file", "message": "file is empty"})
        doc["text_layer"] = "none"
        return doc
    if b"%PDF" not in data[:1024]:
        doc["issues"].append({"code": "not_pdf", "message": "no %PDF header; the file is damaged or not a PDF"})
        doc["text_layer"] = "none"
        return doc
    for name in order:
        avail, fn = PDF_BACKENDS.get(name, (lambda: False, None))
        if not avail():
            tried.append("%s: unavailable" % name)
            continue
        try:
            if name == "builtin":
                pages, info, extra = pdf_pages_builtin(path, data)
            else:
                pages, info, extra = fn(path)
        except PDFEncrypted:
            doc["issues"].append({"code": "encrypted", "message": "PDF is encrypted; text cannot be read",
                                  "hint": "provide a decrypted copy (e.g. qpdf --decrypt in.pdf out.pdf)"})
            doc["text_layer"] = "none"
            doc["backend_attempts"] = tried + ["%s: encrypted" % name]
            return doc
        except Exception as e:
            tried.append("%s: failed (%s)" % (name, clip(repr(e), 120)))
            continue
        chars = sum(page_text_chars(p) for p in pages)
        if name == "builtin" and extra and extra.get("unmapped_glyphs", 0) > 0.2 * max(1, extra.get("chars", 0)):
            tried.append("builtin: %d of %d glyphs not decodable" % (extra["unmapped_glyphs"], extra["chars"]))
            if want == "auto":
                continue
        if chars == 0 and want == "auto" and any(PDF_BACKENDS[b][0]() for b in order[order.index(name) + 1:]):
            tried.append("%s: no text extracted" % name)
            # keep result in case no later backend works either
            if chosen is None:
                chosen = (name, pages, info, extra)
            continue
        chosen = (name, pages, info, extra)
        tried.append("%s: ok (%d chars)" % (name, chars))
        break
    if chosen is None:
        doc["issues"].append({"code": "no_pdf_backend", "message": "no PDF backend could read the file: " + "; ".join(tried),
                              "hint": "install PyMuPDF (pip install pymupdf) or poppler-utils, or provide a text version"})
        doc["text_layer"] = "none"
        doc["backend_attempts"] = tried
        return doc
    name, pages, info, extra = chosen
    doc["backend"] = name
    doc["backend_attempts"] = tried
    doc["pages"] = len(pages)
    if not pages:
        doc["issues"].append({"code": "corrupt_pdf", "message": "no page could be read (damaged file or not a real PDF); attempts: "
                              + "; ".join(tried), "hint": "obtain an intact copy of the file; nothing from it can be cited"})
        doc["text_layer"] = "none"
        return doc
    if extra and extra.get("unmapped_glyphs"):
        doc["unmapped_glyphs"] = extra["unmapped_glyphs"]
        if extra["unmapped_glyphs"] > 20:
            doc["issues"].append({"code": "unmapped_glyphs", "message": "%d glyphs could not be mapped to Unicode (shown as �); "
                                  "check quotes from those places against the page image" % extra["unmapped_glyphs"]})
    geo_pages = [p for p in pages if "plain" not in p]
    if geo_pages:
        removed = drop_furniture(geo_pages)
        if removed:
            doc["furniture_lines_removed"] = removed
    # OCR for pages without a text layer
    ocr_mode = opts.get("ocr", "auto")
    ocr_dir = os.path.join(opts.get("work") or tempfile.gettempdir(), "ocr", doc["key"])
    no_text_pages, ocr_pages = [], []
    units = []
    for pno, pg in enumerate(pages, 1):
        chars = page_text_chars(pg)
        paras = None
        if (chars < 25 and ocr_mode != "off") or ocr_mode == "on":
            img, how = render_page_png(path, pno, ocr_dir, {"images": pg.get("_images"), "pdf": (extra or {}).get("pdf")})
            if img:
                res, err = ocr_image_tsv(img, opts.get("lang") or "eng")
                if res:
                    paras = [dict(p, ocr=True) for p in res]
                    ocr_pages.append(pno)
                elif err and "not installed" in err:
                    doc["issues"].append({"code": "ocr_unavailable", "page": pno, "message": "page has no text layer and %s" % err,
                                          "hint": "install tesseract-ocr (and the language pack) and run `check`, or provide a text version"})
                else:
                    doc["issues"].append({"code": "ocr_failed", "page": pno, "message": err or "OCR produced no text"})
            else:
                doc["issues"].append({"code": "no_render", "page": pno, "message": how})
        if paras is None:
            if "plain" in pg:
                paras = text_to_paragraphs(pg["plain"])
            else:
                paras = lines_to_paragraphs(pg["lines"], pg["width"], pg["height"])
        if not paras or sum(len(p["text"]) for p in paras) < 25:
            no_text_pages.append(pno)
        for k, p in enumerate(paras, 1):
            extra_u = {"bbox": p.get("bbox")}
            if p.get("ocr"):
                extra_u["ocr"] = True
                extra_u["conf"] = p.get("conf")
            units.append(new_unit("p%d.para%d" % (pno, k), p["kind"], p["text"], page=pno, para=k, **extra_u))
        if pg.get("rotated"):
            doc.setdefault("margin_text", {})[str(pno)] = clip(pg["rotated"], 400)
    # tables (only on pages with a "Table N" caption, to keep runtime low)
    if opts.get("tables", True):
        doc["_pending_units"] = units
        units.extend(pdf_table_units(path, name, extra, doc))
        doc.pop("_pending_units", None)
    doc["units"] = units
    doc["ocr_pages"] = ocr_pages
    doc["no_text_pages"] = no_text_pages
    if no_text_pages:
        doc["issues"].append({"code": "no_text_layer", "pages": no_text_pages,
                              "message": "no readable text on page(s) %s" % compact_ranges(no_text_pages),
                              "hint": "install tesseract (+ PyMuPDF or poppler) for OCR, or supply a text version; "
                                      "claims from these pages must be marked unreadable"})
    if ocr_pages:
        doc["issues"].append({"code": "ocr_used", "pages": ocr_pages,
                              "message": "page(s) %s read by OCR; quotes from them may contain recognition errors" % compact_ranges(ocr_pages)})
    total = len(pages)
    doc["text_layer"] = "none" if len(no_text_pages) == total else (
        "ocr" if len(ocr_pages) == total else ("partial" if (no_text_pages or ocr_pages) else "ok"))
    doc["pdf_info"] = info or {}
    return doc


def pdf_table_units(path, backend, extra, doc):
    units = []
    try:
        if backend == "pymupdf" and extra and extra.get("doc") is not None:
            pdoc = extra["doc"]
            t0 = time.time()
            table_pages = set(u["page"] for u in doc.get("_pending_units", []) if u["kind"] == "caption"
                              and re.match(r"^\s*(?:Table|Tab\.|Supplementary\s+Table|Extended\s+Data\s+Table|\u8868)", u["text"], re.I))
            for pno, page in enumerate(pdoc, 1):
                if pno not in table_pages:
                    continue
                if time.time() - t0 > 60:
                    doc["issues"].append({"code": "table_timeout", "message": "table detection stopped after 60 s"})
                    break
                if not hasattr(page, "find_tables"):
                    break
                try:
                    tabs = page.find_tables()
                except Exception:
                    continue
                for ti, t in enumerate(getattr(tabs, "tables", []) or [], 1):
                    rows = t.extract() or []
                    units.extend(table_rows_to_units(rows, "p%d.t%d" % (pno, ti), pno))
        elif backend == "pdfplumber":
            pl = get_module("pdfplumber")
            with pl.open(path) as pdfp:
                for pno, page in enumerate(pdfp.pages, 1):
                    for ti, rows in enumerate(page.extract_tables() or [], 1):
                        units.extend(table_rows_to_units(rows, "p%d.t%d" % (pno, ti), pno))
    except Exception as e:
        doc["issues"].append({"code": "table_error", "message": "table extraction failed: %s" % clip(repr(e), 120)})
    return units


def table_rows_to_units(rows, prefix, page=None, sheet=None):
    rows = [[("" if c is None else re.sub(r"\s+", " ", str(c)).strip()) for c in r] for r in rows if r is not None]
    rows = [r for r in rows if any(c for c in r)]
    if len(rows) < 2:
        return []
    header = rows[0]
    units = []
    for ri, r in enumerate(rows, 1):
        row_label = r[0] if r else ""
        for ci, c in enumerate(r, 1):
            if not c:
                continue
            h = header[ci - 1] if ci - 1 < len(header) else ""
            units.append(new_unit("%s.r%dc%d" % (prefix, ri, ci), "cell", c, page=page,
                                  table={"id": prefix, "row": ri, "col": ci, "header": h if ri > 1 else None,
                                         "row_label": row_label if ci > 1 else None, "sheet": sheet}))
    return units


def compact_ranges(nums):
    nums = sorted(set(nums))
    outp, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        outp.append(str(nums[i]) if i == j else "%d-%d" % (nums[i], nums[j]))
        i = j + 1
    return ",".join(outp)


# ---- other formats -----------------------------------------------------------------
def read_text_file(path, doc, opts):
    raw = open(path, "rb").read()
    if not raw.strip():
        doc["issues"].append({"code": "empty_file", "message": "file is empty"})
        doc["text_layer"] = "none"
        return doc
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
        doc["issues"].append({"code": "encoding", "message": "not UTF-8; decoded as Latin-1"})
    pages = text.split("\f") if "\f" in text else [text]
    units = []
    ext = os.path.splitext(path)[1].lower()
    for pno, ptxt in enumerate(pages, 1):
        page = pno if len(pages) > 1 else None
        if ext in (".md", ".markdown"):
            paras = markdown_paragraphs(ptxt)
        else:
            paras = text_to_paragraphs(ptxt)
        k = 0
        for p in paras:
            if p.get("table"):
                units.extend(table_rows_to_units(p["table"], ("p%d.t%d" % (pno, p["tno"])) if page else "t%d" % p["tno"], page))
                continue
            k += 1
            uid = ("p%d.para%d" % (pno, k)) if page else "para%d" % k
            units.append(new_unit(uid, p["kind"], p["text"], page=page, para=k))
    doc["units"] = units
    doc["pages"] = len(pages) if len(pages) > 1 else None
    doc["text_layer"] = "ok" if units else "none"
    return doc


def markdown_paragraphs(text):
    outp, cur, tno = [], [], 0
    lines = text.replace("\r\n", "\n").split("\n")
    i = 0
    in_code = False

    def flush():
        if cur:
            t = join_lines(cur)
            outp.append({"text": t, "kind": classify_para(t)})
            del cur[:]
    while i < len(lines):
        l = lines[i]
        s = l.strip()
        if s.startswith("```"):
            flush()
            in_code = not in_code
            i += 1
            continue
        if in_code:
            i += 1
            continue
        if s.startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|?\s*:?-{2,}", lines[i + 1]):
            flush()
            rows = [[c.strip() for c in s.strip("|").split("|")]]
            j = i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                rows.append([c.strip() for c in lines[j].strip().strip("|").split("|")])
                j += 1
            tno += 1
            outp.append({"table": rows, "tno": tno})
            i = j
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", s)
        if m:
            flush()
            outp.append({"text": m.group(2).strip(), "kind": "heading"})
        elif not s:
            flush()
        elif re.match(r"^([-*+]|\d+[.)])\s+", s):
            flush()
            cur.append(re.sub(r"^([-*+]|\d+[.)])\s+", "", s))
            flush()
        else:
            cur.append(s)
        i += 1
    flush()
    return outp


class _HTMLBlocks(object):
    BLOCK = ("p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "caption", "figcaption", "title", "blockquote", "dd", "dt")

    def __init__(self):
        from html.parser import HTMLParser
        outer = self

        class P(HTMLParser):
            def handle_starttag(self, tag, attrs):
                outer.start(tag)

            def handle_endtag(self, tag):
                outer.end(tag)

            def handle_data(self, data):
                outer.data(data)
        self.parser = P(convert_charrefs=True)
        self.items, self.cur, self.tag, self.skip = [], [], None, 0
        self.tables, self.row, self.rows, self.cell, self.in_cell = [], None, None, [], False

    def start(self, tag):
        if tag in ("script", "style", "noscript"):
            self.skip += 1
        elif tag == "table":
            self.rows = []
        elif tag == "tr" and self.rows is not None:
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.in_cell, self.cell = True, []
        elif tag in self.BLOCK and not self.in_cell:
            self.flush()
            self.tag = tag

    def end(self, tag):
        if tag in ("script", "style", "noscript"):
            self.skip = max(0, self.skip - 1)
        elif tag in ("td", "th") and self.in_cell:
            self.row.append(re.sub(r"\s+", " ", "".join(self.cell)).strip())
            self.in_cell = False
        elif tag == "tr" and self.row is not None and self.rows is not None:
            self.rows.append(self.row)
            self.row = None
        elif tag == "table" and self.rows is not None:
            self.flush()
            self.items.append(("table", self.rows))
            self.rows = None
        elif tag == self.tag:
            self.flush()

    def data(self, d):
        if self.skip:
            return
        if self.in_cell:
            self.cell.append(d)
        elif self.tag:
            self.cur.append(d)

    def flush(self):
        t = re.sub(r"\s+", " ", "".join(self.cur)).strip()
        if t and self.tag:
            self.items.append((self.tag, t))
        self.cur, self.tag = [], None


def read_html(path, doc, opts):
    raw = open(path, "rb").read().decode("utf-8", "replace")
    hb = _HTMLBlocks()
    hb.parser.feed(raw)
    hb.flush()
    units, k, tno = [], 0, 0
    for tag, val in hb.items:
        if tag == "table":
            tno += 1
            units.extend(table_rows_to_units(val, "t%d" % tno))
            continue
        k += 1
        kind = "heading" if tag in ("h1", "h2", "h3", "h4", "h5", "h6", "title") else (
            "caption" if tag in ("caption", "figcaption") else classify_para(val))
        units.append(new_unit("para%d" % k, kind, val, para=k, html_tag=tag))
    doc["units"] = units
    doc["text_layer"] = "ok" if units else "none"
    return doc


def _xml_text(el):
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip()


def _strip_ns(tag):
    return tag.split("}", 1)[-1] if isinstance(tag, str) else ""


def read_xml(path, doc, opts):
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as e:
        doc["issues"].append({"code": "xml_error", "message": "XML parse error: %s" % e,
                              "hint": "fix the XML or supply the PDF/text version"})
        doc["text_layer"] = "none"
        return doc
    units, k, tno = [], 0, 0
    if _strip_ns(root.tag) == "article":  # JATS
        meta = doc.setdefault("jats_meta", {})
        for el in root.iter():
            t = _strip_ns(el.tag)
            if t == "article-title" and "title" not in meta:
                meta["title"] = _xml_text(el)
            elif t == "article-id" and el.get("pub-id-type") in ("doi", "pmid", "pmcid", "arxiv"):
                meta[el.get("pub-id-type")] = _xml_text(el)
            elif t == "contrib" and el.get("contrib-type") in (None, "author"):
                sn = [x for x in el.iter() if _strip_ns(x.tag) == "surname"]
                gn = [x for x in el.iter() if _strip_ns(x.tag) == "given-names"]
                if sn:
                    meta.setdefault("authors", []).append((_xml_text(gn[0]) + " " if gn else "") + _xml_text(sn[0]))
            elif t == "pub-date" and "year" not in meta:
                y = [x for x in el.iter() if _strip_ns(x.tag) == "year"]
                if y:
                    meta["year"] = _xml_text(y[0])
        body_tags = ("title", "p", "caption")
        for el in root.iter():
            t = _strip_ns(el.tag)
            if t == "table":
                rows = []
                for tr in el.iter():
                    if _strip_ns(tr.tag) == "tr":
                        rows.append([_xml_text(c) for c in tr if _strip_ns(c.tag) in ("td", "th")])
                tno += 1
                units.extend(table_rows_to_units(rows, "t%d" % tno))
            elif t in body_tags:
                txt = _xml_text(el)
                if not txt or any(_strip_ns(c.tag) == "p" for c in el):
                    continue
                k += 1
                kind = "heading" if t == "title" else ("caption" if t == "caption" else "para")
                units.append(new_unit("para%d" % k, kind, txt, para=k, xml_tag=t))
    else:
        for el in root.iter():
            if len(el) == 0 and (el.text or "").strip():
                k += 1
                units.append(new_unit("para%d" % k, classify_para(el.text), el.text.strip(), para=k, xml_tag=_strip_ns(el.tag)))
    doc["units"] = units
    doc["text_layer"] = "ok" if units else "none"
    return doc


def read_docx(path, doc, opts):
    W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    try:
        z = zipfile.ZipFile(path)
        root = ET.fromstring(z.read("word/document.xml"))
    except (zipfile.BadZipFile, KeyError, ET.ParseError) as e:
        doc["issues"].append({"code": "docx_error", "message": "not a readable .docx (%s)" % type(e).__name__})
        doc["text_layer"] = "none"
        return doc
    body = root.find(W + "body")
    units, k, tno = [], 0, 0

    def ptext(p):
        return "".join(t.text or "" for t in p.iter(W + "t")).strip()
    for child in (list(body) if body is not None else []):
        if child.tag == W + "p":
            t = ptext(child)
            if not t:
                continue
            st = child.find("%spPr/%spStyle" % (W, W))
            style = (st.get(W + "val") if st is not None else "") or ""
            k += 1
            kind = "heading" if style.lower().startswith(("heading", "title")) else classify_para(t)
            units.append(new_unit("para%d" % k, kind, t, para=k, style=style or None))
        elif child.tag == W + "tbl":
            rows = []
            for tr in child.iter(W + "tr"):
                rows.append([" ".join(ptext(p) for p in tc.iter(W + "p")).strip() for tc in tr.iter(W + "tc")])
            tno += 1
            units.extend(table_rows_to_units(rows, "t%d" % tno))
    doc["units"] = units
    doc["text_layer"] = "ok" if units else "none"
    return doc


def _xlsx_col(ref):
    m = re.match(r"([A-Z]+)(\d+)", ref or "")
    if not m:
        return None, None
    col = 0
    for ch in m.group(1):
        col = col * 26 + ord(ch) - 64
    return int(m.group(2)), col


def read_xlsx(path, doc, opts):
    S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    try:
        z = zipfile.ZipFile(path)
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
    except (zipfile.BadZipFile, KeyError, ET.ParseError) as e:
        doc["issues"].append({"code": "xlsx_error", "message": "not a readable .xlsx (%s)" % type(e).__name__})
        doc["text_layer"] = "none"
        return doc
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        ss = ET.fromstring(z.read("xl/sharedStrings.xml"))
        for si in ss.iter(S + "si"):
            shared.append("".join(t.text or "" for t in si.iter(S + "t")))
    target = {}
    for r in rels:
        target[r.get("Id")] = r.get("Target")
    units = []
    for sh in wb.iter(S + "sheet"):
        name = sh.get("name") or "Sheet"
        tgt = target.get(sh.get(R + "id"), "")
        p = "xl/" + tgt.lstrip("/") if not tgt.startswith("xl/") else tgt
        p = p.replace("xl//", "xl/")
        if p not in z.namelist():
            continue
        ws = ET.fromstring(z.read(p))
        grid = {}
        for c in ws.iter(S + "c"):
            r_, col = _xlsx_col(c.get("r"))
            if r_ is None:
                continue
            t = c.get("t")
            v = c.find(S + "v")
            if t == "s" and v is not None:
                try:
                    val = shared[int(v.text)]
                except (ValueError, IndexError):
                    val = ""
            elif t == "inlineStr":
                val = "".join(x.text or "" for x in c.iter(S + "t"))
            else:
                val = v.text if v is not None else ""
            grid[(r_, col)] = val or ""
        if not grid:
            continue
        nr = max(r for r, _ in grid)
        nc = max(c for _, c in grid)
        rows = [[grid.get((r, c), "") for c in range(1, nc + 1)] for r in range(1, nr + 1)]
        units.extend(table_rows_to_units(rows, "%s" % slug(name, 24), sheet=name))
    doc["units"] = units
    doc["text_layer"] = "ok" if units else "none"
    return doc


def read_csv(path, doc, opts):
    raw = open(path, "rb").read().decode("utf-8-sig", "replace")
    if not raw.strip():
        doc["issues"].append({"code": "empty_file", "message": "file is empty"})
        doc["text_layer"] = "none"
        return doc
    delim = "\t" if path.lower().endswith(".tsv") else None
    if delim is None:
        try:
            delim = csv.Sniffer().sniff(raw[:4096], delimiters=",;\t|").delimiter
        except csv.Error:
            delim = ","
    rows = list(csv.reader(io.StringIO(raw), delimiter=delim))
    doc["units"] = table_rows_to_units(rows, "t1")
    doc["text_layer"] = "ok" if doc["units"] else "none"
    return doc


def json_pointer_escape(k):
    return str(k).replace("~", "~0").replace("/", "~1")


def read_json_material(path, doc, opts):
    try:
        data = json.loads(open(path, "rb").read().decode("utf-8-sig"))
    except ValueError as e:
        doc["issues"].append({"code": "json_error", "message": "invalid JSON: %s" % e})
        doc["text_layer"] = "none"
        return doc
    units = []

    def walk(o, ptr):
        if isinstance(o, dict):
            for k2, v in o.items():
                walk(v, ptr + "/" + json_pointer_escape(k2))
        elif isinstance(o, list):
            for i2, v in enumerate(o):
                walk(v, ptr + "/" + str(i2))
        elif o is not None:
            txt = o if isinstance(o, str) else json.dumps(o)
            key = ptr.rsplit("/", 1)[-1]
            units.append(new_unit(ptr or "/", "field", str(txt), pointer=ptr or "/", field=key))
    walk(data, "")
    doc["units"] = units
    doc["text_layer"] = "ok" if units else "none"
    return doc


def parse_bibtex(raw):
    """Balanced-brace BibTeX parser (entries on one line or many; {nested {braces}}, "quotes", bare numbers/macros)."""
    entries = []
    i = 0
    n = len(raw)
    while True:
        m = re.compile(r"@(\w+)\s*([{(])").search(raw, i)
        if not m:
            break
        typ = m.group(1).lower()
        j, depth = m.end(), 1
        while j < n and depth:
            ch = raw[j]
            if ch in "{(":
                depth += 1
            elif ch in "})":
                depth -= 1
            j += 1
        body = raw[m.end():j - 1] if depth == 0 else raw[m.end():]
        i = j
        if typ in ("comment", "preamble", "string"):
            continue
        key, _, rest = body.partition(",")
        e = {"type": typ, "key": key.strip()}
        k = 0
        while k < len(rest):
            fm = re.compile(r"\s*([\w\-]+)\s*=\s*").match(rest, k)
            if not fm:
                k += 1
                continue
            name, k = fm.group(1).lower(), fm.end()
            if k < len(rest) and rest[k] == "{":
                d2, s0 = 0, k
                while k < len(rest):
                    if rest[k] == "{":
                        d2 += 1
                    elif rest[k] == "}":
                        d2 -= 1
                        if d2 == 0:
                            k += 1
                            break
                    k += 1
                val = rest[s0 + 1:k - 1]
            elif k < len(rest) and rest[k] == '"':
                e2 = rest.find('"', k + 1)
                e2 = len(rest) if e2 == -1 else e2
                val, k = rest[k + 1:e2], e2 + 1
            else:
                vm = re.compile(r"[^,]*").match(rest, k)
                val, k = vm.group(0).strip(), vm.end()
            e[name] = re.sub(r"\s+", " ", re.sub(r"[{}]", "", val)).strip()
            cm = re.compile(r"\s*,").match(rest, k)
            if cm:
                k = cm.end()
        if "author" in e:
            e["author"] = [a.strip() for a in re.split(r"\s+and\s+", e["author"]) if a.strip()]
        entries.append(e)
    return entries


def read_bib(path, doc, opts):
    raw = open(path, "rb").read().decode("utf-8", "replace")
    entries = []
    if path.lower().endswith(".ris"):
        cur = {}
        for line in raw.splitlines():
            m = re.match(r"^([A-Z][A-Z0-9])\s+-\s?(.*)$", line)
            if not m:
                continue
            tag, val = m.group(1), m.group(2).strip()
            if tag == "ER":
                entries.append(cur)
                cur = {}
                continue
            key = {"TI": "title", "T1": "title", "AU": "author", "A1": "author", "PY": "year", "Y1": "year", "DO": "doi",
                   "JO": "journal", "JF": "journal", "T2": "journal", "UR": "url"}.get(tag)
            if key == "author":
                cur.setdefault("author", []).append(val)
            elif key:
                cur.setdefault(key, val)
        if cur:
            entries.append(cur)
    else:
        entries = parse_bibtex(raw)
    units = []
    for i2, e in enumerate(entries, 1):
        for k2, v in e.items():
            vv = "; ".join(v) if isinstance(v, list) else str(v)
            units.append(new_unit("entry%d/%s" % (i2, k2), "field", vv, pointer="entry%d/%s" % (i2, k2), field=k2))
    doc["bib_entries"] = entries
    doc["units"] = units
    doc["text_layer"] = "ok" if units else "none"
    return doc


def read_image(path, doc, opts):
    res, err = (None, "OCR disabled") if opts.get("ocr") == "off" else ocr_image_tsv(path, opts.get("lang") or "eng")
    if res:
        doc["units"] = [new_unit("para%d" % k, p["kind"], p["text"], para=k, ocr=True, conf=p.get("conf"))
                        for k, p in enumerate(res, 1)]
        doc["text_layer"] = "partial"
        doc["issues"].append({"code": "ocr_used", "message": "image read by OCR; verify quotes against the image"})
    else:
        doc["units"] = []
        doc["text_layer"] = "none"
        doc["issues"].append({"code": "image_unreadable", "message": "image could not be read: %s" % err,
                              "hint": "install tesseract for OCR, or treat claims from this image as unreadable"})
    return doc


READERS = {".pdf": read_pdf, ".txt": read_text_file, ".md": read_text_file, ".markdown": read_text_file,
           ".rst": read_text_file, ".tex": read_text_file, ".html": read_html, ".htm": read_html, ".xml": read_xml,
           ".nxml": read_xml, ".docx": read_docx, ".xlsx": read_xlsx, ".csv": read_csv, ".tsv": read_csv,
           ".json": read_json_material, ".bib": read_bib, ".ris": read_bib, ".png": read_image, ".jpg": read_image,
           ".jpeg": read_image, ".tif": read_image, ".tiff": read_image}


def is_fragment(u):
    t = u["text"]
    if u["kind"] != "para":
        return False
    letters = sum(1 for c in t if c.isalpha())
    if len(t) < 30 and not re.search(r"[.!?:;\u3002]$", t):
        return True
    return letters < 0.4 * max(1, len(t)) and len(t) < 120


def is_table_text(u):
    toks = u["text"].split()
    if len(toks) < 6:
        return False
    nums = sum(1 for t in toks if re.match(r"^[-+\u2212(]?\d[\d.,%\u00d7x)]*$", t))
    return nums >= 0.35 * len(toks)


def finalize_units(doc):
    """Mark figure-label fragments / table text and link paragraphs continuing across columns/pages."""
    units = doc.get("units") or []
    short_per_page = collections.Counter(u.get("page") for u in units if len(u["text"].split()) <= 3)
    laid_out = doc.get("kind") in ("pdf", "png", "jpg", "jpeg", "tif", "tiff") or doc.get("pages")
    for u in units:
        if not laid_out:
            if u["kind"] == "para" and u is units[0] and len(u["text"]) < 160 and not re.search(r"[.!?:;\u3002\uff01\uff1f]$", u["text"]):
                u["kind"] = "heading"       # first short line of a text file is its title
            continue                        # figure-label fragments only exist in laid-out pages
        if is_fragment(u):
            u["kind"] = "fragment"
        elif u["kind"] == "para" and is_table_text(u):
            u["kind"] = "table_text"
        elif u["kind"] == "heading" and short_per_page[u.get("page")] >= 20 and len(u["text"].split()) <= 3 \
                and not RE_KNOWN_HEAD.match(u["text"]) and not RE_SECTION_HEAD.match(u["text"]):
            u["kind"] = "fragment"          # words of a figure, not section headings
    body = [u for u in units if u["kind"] == "para"]
    for u in units:
        if u["kind"] == "para" and re.match(r"^\s*(?:[\u2217*\u2020\u2021\u00a7]|\d{1,2}(?=[A-Za-z(]))\S", u["text"]) \
                and len(u["text"]) < 400 and u.get("bbox") and u["bbox"][1] > 500:
            u["kind"] = "footnote"
    body = [u for u in units if u["kind"] == "para"]

    def tabular(u):
        t = u["text"]
        return len(re.findall(r"(?<![\w.])\d+\.\d+(?![\w.])", t)) >= 3 and not re.search(r"[a-z]{3,}[.!?](?:\s|$)", t)
    for i, prev in enumerate(body):
        if re.search(r"[.!?:\u3002]\s*$", prev["text"]) or prev.get("cont_to"):
            continue
        for cur in body[i + 1:i + 5]:       # skip table text that sits between two halves of a sentence
            t = cur["text"]
            if prev.get("page") is not None and cur.get("page") is not None and cur["page"] - prev["page"] > 1:
                break
            if tabular(cur) or cur.get("cont_of"):
                continue
            if t and (t[0].islower() or t[0] in ",;)"):
                prev["cont_to"] = cur["uid"]
                cur["cont_of"] = prev["uid"]
            break
    return doc


def read_material(path, key, name, opts):
    doc = {"key": key, "name": name, "path": os.path.abspath(path), "kind": os.path.splitext(path)[1].lower().lstrip(".") or "file",
           "sha256": None, "size": None, "pages": None, "backend": None, "text_layer": "unknown",
           "issues": [], "units": []}
    try:
        doc["size"] = os.path.getsize(path)
        doc["sha256"] = sha256_file(path)
    except OSError as e:
        doc["issues"].append({"code": "unreadable_file", "message": "cannot open: %s" % e})
        doc["text_layer"] = "none"
        return doc
    ext = os.path.splitext(path)[1].lower()
    fn = READERS.get(ext)
    if fn is None:
        with open(path, "rb") as f:
            head = f.read(1024)
        if b"%PDF" in head:
            fn = read_pdf
        elif head[:2] == b"PK":
            fn = read_docx
        else:
            try:
                head.decode("utf-8")
                fn = read_text_file
            except UnicodeDecodeError:
                doc["issues"].append({"code": "unsupported", "message": "unsupported binary format"})
                doc["text_layer"] = "none"
                return doc
    try:
        fn(path, doc, opts)
    except NpError:
        raise
    except Exception as e:
        doc["issues"].append({"code": "reader_error", "message": "%s while reading: %s" % (type(e).__name__, clip(str(e), 160)),
                              "hint": "the file may be damaged; other materials are still processed"})
        doc["text_layer"] = "none"
        doc["units"] = doc.get("units") or []
    finalize_units(doc)
    for u in doc["units"]:
        u["mf"] = match_form(u["text"])[0]
    return doc


# =============================================================================
#  INDEX: locators, search, quote location, numbers, entities, cue lexicons
# =============================================================================
RE_LOC_UID = re.compile(r"^(?:p(\d+)\.)?(para\d+|t\d+\.r\d+c\d+|[a-z0-9\-]+\.r\d+c\d+|entry\d+/\w+)(?:\.s(\d+))?$")
RE_LOC_PAGE = re.compile(r"^(?:p|page|pg|p\.)\s*(\d+)$", re.I)
RE_HUMAN_LOC = re.compile(r"(?:p\.?|page|pg\.?)\s*(\d+)(?:\D{0,12}?(?:¶|para(?:graph)?\.?|par\.?)\s*(\d+))?", re.I)


class Index(object):
    def __init__(self, docs):
        self.docs = [d for d in docs]
        self.by_key = dict((d["key"], d) for d in self.docs)
        self.by_name = {}
        for d in self.docs:
            self.by_name.setdefault(d["name"], d)
            self.by_name.setdefault(os.path.basename(d["name"]), d)
            self.by_name.setdefault(d["key"], d)
        self.pos = {}
        self.order = []
        for di, d in enumerate(self.docs):
            for ui, u in enumerate(d.get("units") or []):
                self.pos[(d["key"], u["uid"])] = (di, ui)
                self.order.append((d, u))
        self._abbrev = {}
        self._tok = None
        self._mapping_cache = {}

    # ---- locators ----------------------------------------------------------------
    def unit(self, doc_key, uid):
        p = self.pos.get((doc_key, uid))
        if p is None:
            return None
        return self.docs[p[0]]["units"][p[1]]

    def locator(self, doc, unit, sent=None):
        return "%s#%s%s" % (doc["name"], unit["uid"], (".s%d" % sent) if sent else "")

    def find_doc(self, name):
        if not name:
            return None
        name = str(name).strip()
        if name in self.by_name:
            return self.by_name[name]
        low = name.lower()
        for d in self.docs:
            if d["name"].lower() == low or os.path.basename(d["name"]).lower() == low or d["key"].lower() == low:
                return d
            if os.path.splitext(os.path.basename(d["name"]))[0].lower() == low:
                return d
        return None

    def parse_locator(self, loc, default_doc=None):
        """-> dict(doc, uid, page, sent, raw, error). Accepts 'file#p3.para2.s1', 'p3.para2', 'p.3 ¶2', dicts, JSON pointers."""
        res = {"doc": None, "uid": None, "page": None, "sent": None, "raw": loc, "error": None}
        if loc is None or (isinstance(loc, str) and not loc.strip()):
            res["error"] = "empty locator"
            return res
        if isinstance(loc, dict):
            d = self.find_doc(loc.get("file") or loc.get("doc") or loc.get("document") or loc.get("source")) or default_doc
            res["doc"] = d
            uid = loc.get("uid") or loc.get("unit") or loc.get("id")
            page = loc.get("page")
            para = loc.get("paragraph") or loc.get("para")
            ptr = loc.get("pointer") or loc.get("json_pointer") or loc.get("field")
            cell = loc.get("cell")
            if uid:
                res["uid"] = str(uid)
            elif ptr and str(ptr).startswith("/"):
                res["uid"] = str(ptr)
            elif cell:
                res["uid"] = str(cell)
            elif page is not None and para is not None:
                res["uid"] = "p%d.para%d" % (int(page), int(para)) if d and d.get("pages") else "para%d" % int(para)
            elif para is not None:
                res["uid"] = "para%d" % int(para)
            if page is not None:
                try:
                    res["page"] = int(page)
                except (TypeError, ValueError):
                    res["error"] = "page is not a number: %r" % (page,)
            s = loc.get("sentence")
            if isinstance(s, int):
                res["sent"] = s
            return self._check_loc(res, default_doc)
        s = str(loc).strip()
        docpart, frag = (s.split("#", 1) + [""])[:2] if "#" in s else ("", s)
        d = self.find_doc(docpart) if docpart else None
        if docpart and d is None:
            # maybe "p3.para2" without '#', or unknown file
            res["error"] = "unknown file %r (materials: %s)" % (docpart, ", ".join(x["name"] for x in self.docs))
            return res
        res["doc"] = d or default_doc
        frag = frag.strip()
        if frag.startswith("/"):
            res["uid"] = frag
            dd = res["doc"] or (self.docs[0] if len(self.docs) == 1 else None)
            m = re.match(r"^(.*)\.s(\d+)$", frag)
            if m and dd is not None and self.unit(dd["key"], frag) is None and self.unit(dd["key"], m.group(1)) is not None:
                res["uid"], res["sent"] = m.group(1), int(m.group(2))     # '/a/b.s1' written by older exports
            return self._check_loc(res, default_doc)
        m = RE_LOC_UID.match(frag)
        if m:
            page, uid, sent = m.group(1), m.group(2), m.group(3)
            res["uid"] = ("p%s.%s" % (page, uid)) if page else uid
            res["page"] = int(page) if page else None
            res["sent"] = int(sent) if sent else None
            return self._check_loc(res, default_doc)
        m = RE_LOC_PAGE.match(frag)
        if m:
            res["page"] = int(m.group(1))
            return self._check_loc(res, default_doc)
        m = RE_HUMAN_LOC.search(frag)
        if m:
            res["page"] = int(m.group(1))
            if m.group(2):
                res["uid"] = "p%d.para%d" % (res["page"], int(m.group(2)))
            return self._check_loc(res, default_doc)
        if frag and self.find_doc(frag):
            res["doc"] = self.find_doc(frag)
            return self._check_loc(res, default_doc)
        res["error"] = "cannot parse locator %r (use e.g. %s#p3.para2)" % (s, self.docs[0]["name"] if self.docs else "file.pdf")
        return res

    def _check_loc(self, res, default_doc):
        d = res["doc"]
        if d is None:
            if len(self.docs) == 1:
                d = res["doc"] = self.docs[0]
            else:
                res["error"] = "locator does not name a file and there are %d materials" % len(self.docs)
                return res
        if res["uid"]:
            u = self.unit(d["key"], res["uid"])
            if u is None:
                res["error"] = "no unit %s in %s (dangling locator)" % (res["uid"], d["name"])
                return res
            if res["page"] is None:
                res["page"] = u.get("page")
            if res["sent"] and res["sent"] > len(u.get("sents") or []):
                res["error"] = "sentence %d does not exist in %s#%s" % (res["sent"], d["name"], res["uid"])
        elif res["page"] is not None:
            if d.get("pages") and not (1 <= res["page"] <= d["pages"]):
                res["error"] = "page %d does not exist in %s (%s pages)" % (res["page"], d["name"], d.get("pages"))
            elif not any(u.get("page") == res["page"] for u in d.get("units") or []):
                res["error"] = "page %d of %s has no readable text" % (res["page"], d["name"])
        return res

    def units_of(self, doc=None, page=None, kinds=None):
        for d in ([doc] if doc else self.docs):
            for u in d.get("units") or []:
                if page is not None and u.get("page") != page:
                    continue
                if kinds and u["kind"] not in kinds:
                    continue
                yield d, u

    def neighbor(self, doc, unit, step=1):
        p = self.pos.get((doc["key"], unit["uid"]))
        if p is None:
            return None
        units = doc["units"]
        j = p[1] + step
        while 0 <= j < len(units):
            if units[j]["kind"] in ("para", "heading", "caption", "footnote", "table_text"):
                return units[j]
            j += step
        return None

    def mapping(self, doc, unit):
        key = (doc["key"], unit["uid"])
        if key not in self._mapping_cache:
            self._mapping_cache[key] = match_form(unit["text"])
        return self._mapping_cache[key]

    # ---- search ------------------------------------------------------------------
    @staticmethod
    def tokens(text):
        t = match_form(text)[0]
        toks = re.findall(r"[a-z0-9]+(?:\.[0-9]+)?|[一-鿿]", t)
        outp = []
        for i, tk in enumerate(toks):
            cj = len(tk) == 1 and is_cjk(tk)
            if cj and i + 1 < len(toks) and len(toks[i + 1]) == 1 and is_cjk(toks[i + 1]):
                outp.append(tk + toks[i + 1])
            elif not cj:
                outp.append(tk)
        return outp

    def _build_tokens(self):
        if self._tok is not None:
            return
        self._tok = []
        df = collections.Counter()
        for d, u in self.order:
            st = u["text"]
            if u.get("table"):
                st = "%s %s %s" % (u["table"].get("header") or "", u["table"].get("row_label") or "", st)
            if u.get("field"):
                st = "%s %s" % (u.get("pointer", ""), st)
            c = collections.Counter(self.tokens(st))
            self._tok.append(c)
            for k in c:
                df[k] += 1
        self._df = df
        self._avg = sum(sum(c.values()) for c in self._tok) / max(1, len(self._tok))

    def search(self, query, doc=None, top=8, kinds=None):
        self._build_tokens()
        q = [t for t in self.tokens(query) if t not in STOP]
        qmf = match_form(query)[0]
        n = max(1, len(self._tok))
        scored = []
        for i, (d, u) in enumerate(self.order):
            if doc is not None and d is not doc:
                continue
            if kinds and u["kind"] not in kinds:
                continue
            c = self._tok[i]
            L = sum(c.values()) or 1
            sc = 0.0
            for t in q:
                f = c.get(t, 0)
                if not f:
                    continue
                idf = math.log(1 + (n - self._df[t] + 0.5) / (self._df[t] + 0.5))
                sc += idf * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * L / self._avg))
            if len(qmf) >= 4 and qmf in u["mf"]:
                sc += 6.0
            if sc > 0:
                if u["kind"] in ("fragment",):
                    sc *= 0.5
                scored.append((sc, d, u))
        scored.sort(key=lambda x: -x[0])
        return scored[:top]

    def snippet(self, unit, query, width=110):
        text = unit["text"]
        qmf = match_form(query)[0]
        mf, mp = match_form(text)
        k = mf.find(qmf) if qmf else -1
        if k == -1:
            for t in self.tokens(query):
                if t in STOP or len(t) < 3:
                    continue
                k = mf.find(t)
                if k != -1:
                    qmf = t
                    break
        if k == -1 or not mp:
            return clip(text, 2 * width)
        a, b = mp[k], mp[min(len(mp) - 1, k + len(qmf) - 1)] + 1
        s0, s1 = max(0, a - width), min(len(text), b + width)
        return ("…" if s0 > 0 else "") + text[s0:a] + "[[" + text[a:b] + "]]" + text[b:s1] + ("…" if s1 < len(text) else "")

    # ---- quotes --------------------------------------------------------------------
    def locate(self, quote, doc=None, page=None, uid=None):
        """All exact (normalised) occurrences of quote -> [{doc, uids, start, end, text, cross}]"""
        q = match_form(quote)[0]
        if not q or (len(q) < 3 and uid is None):
            return []
        hits = []
        for d, u in self.units_of(doc, page if uid is None else None):
            if uid is not None and u["uid"] != uid and doc is not None:
                continue
            mf = u["mf"]
            k = mf.find(q)
            while k != -1:
                if len(q) < 3 and ((k > 0 and mf[k - 1].isalnum()) or (k + len(q) < len(mf) and mf[k + len(q)].isalnum())):
                    k = mf.find(q, k + 1)     # short quotes (table values) must be whole tokens
                    continue
                mp = self.mapping(d, u)[1]
                a = mp[k] if k < len(mp) else 0
                b = (mp[k + len(q) - 1] + 1) if k + len(q) - 1 < len(mp) else len(u["text"])
                hits.append({"doc": d, "uids": [u["uid"]], "start": a, "end": b, "text": u["text"][a:b], "cross": False})
                k = mf.find(q, k + 1)
        if hits or uid is not None:
            return hits
        # quotes running across a paragraph break (column/page continuation or adjacent units)
        for d, u in self.units_of(doc, page):
            nxt = None
            if u.get("cont_to"):
                nxt = self.unit(d["key"], u["cont_to"])
            if nxt is None:
                nxt = self.neighbor(d, u, 1)
            if nxt is None:
                continue
            comb = u["mf"] + " " + nxt["mf"]
            k = comb.find(q)
            if k != -1 and k < len(u["mf"]) < k + len(q):
                hits.append({"doc": d, "uids": [u["uid"], nxt["uid"]], "start": None, "end": None,
                             "text": quote, "cross": True})
        return hits

    def fuzzy(self, quote, doc=None, page=None, top=2):
        """Closest spans for a quote that is not found exactly -> [(similarity, doc, unit, span_text)]"""
        q = match_form(quote)[0]
        if len(q) < 8:
            return []
        qs = set(q[i:i + 5] for i in range(0, max(1, len(q) - 4)))
        cands = []
        for d, u in self.units_of(doc, page):
            mf = u["mf"]
            if not mf:
                continue
            hit = sum(1 for g in qs if g in mf)
            if hit:
                cands.append((hit, d, u))
        cands.sort(key=lambda x: -x[0])
        res = []
        for _, d, u in cands[:12]:
            mf = u["mf"]
            sm = difflib.SequenceMatcher(None, mf, q, autojunk=False)
            blocks = [b for b in sm.get_matching_blocks() if b.size >= 3]
            if not blocks:
                continue
            a = blocks[0].a
            b = blocks[-1].a + blocks[-1].size
            matched = sum(bl.size for bl in blocks)
            sim = 2.0 * matched / (len(q) + (b - a))
            mp = self.mapping(d, u)[1]
            oa = mp[a] if a < len(mp) else 0
            ob = (mp[b - 1] + 1) if 0 < b <= len(mp) else len(u["text"])
            res.append((round(sim, 3), d, u, u["text"][oa:ob]))
        res.sort(key=lambda x: -x[0])
        return res[:top]

    # ---- abbreviations -----------------------------------------------------------------
    def abbreviations(self, doc):
        if doc is None:
            return {}
        if doc["key"] in self._abbrev:
            return self._abbrev[doc["key"]]
        amap = {}
        for u in doc.get("units") or []:
            for m in re.finditer(r"((?:[A-Za-z][\w\-]*\s+){1,8}?)\(([A-Z][A-Za-z0-9\-]{1,10}?)s?\)", u["text"]):
                words = m.group(1).split()
                ab = m.group(2)
                letters = [c.lower() for c in ab if c.isalpha()]
                if len(letters) < 2:
                    continue
                for k in range(1, min(8, len(words)) + 1):
                    cand = words[-k:]
                    inits = "".join(w[0].lower() for w in cand)
                    if inits.startswith(letters[0]) and _subseq(letters, "".join(w.lower() for w in cand)) and \
                            len(cand) >= max(1, len(letters) - 2):
                        amap.setdefault(norm_key(ab), norm_key(" ".join(cand)))
                        break
        self._abbrev[doc["key"]] = amap
        return amap


def _subseq(letters, text):
    it = iter(text)
    return all(ch in it for ch in letters)


STOP = set("""a an the of in on for to and or with by from as at is are was were be been being this that these those it its
we our us they their them which who whom whose what when where how why can could may might will would shall should has
have had do does did not no nor than then such also both each more most less least very into onto over under between
among via per using used use based show shows shown showed table figure fig section et al eg ie if so but however while
although because since there here thus hence therefore only all any some other another""".split())


# ---- numbers ---------------------------------------------------------------------------
UNIT_ALIASES = [
    (r"%|percent|per\s?cent|‰", "%"), (r"percentage\s+points?|pp\b|p\.p\.", "pp"),
    (r"°\s?C|degrees?\s+C(?:elsius)?|degC", "°C"), (r"°\s?F", "°F"), (r"°(?!\s?[CF])", "°"),
    (r"(?:µ|μ|u)g", "μg"), (r"ng", "ng"), (r"mg", "mg"), (r"kg", "kg"), (r"g", "g"),
    (r"(?:µ|μ|u)L", "μL"), (r"mL|ml", "mL"), (r"L|l(?=\b)", "L"),
    (r"(?:µ|μ|u)M", "μM"), (r"nM", "nM"), (r"mM", "mM"), (r"M(?=\b)", "M"),
    (r"(?:µ|μ|u)mol", "μmol"), (r"mmol", "mmol"), (r"mol", "mol"),
    (r"(?:µ|μ|u)m", "μm"), (r"nm", "nm"), (r"mm", "mm"), (r"cm", "cm"), (r"km", "km"), (r"m(?=\b)", "m"),
    (r"ms", "ms"), (r"(?:s|sec|seconds?)(?=\b)", "s"), (r"min(?:utes?)?(?=\b)", "min"), (r"(?:h|hr|hrs|hours?)(?=\b)", "h"),
    (r"(?:d|days?)(?=\b)", "d"), (r"(?:wk|weeks?)(?=\b)", "wk"), (r"months?(?=\b)", "month"), (r"(?:yr|years?)(?=\b)", "yr"),
    (r"kHz", "kHz"), (r"MHz", "MHz"), (r"GHz", "GHz"), (r"Hz", "Hz"), (r"kPa", "kPa"), (r"MPa", "MPa"), (r"Pa", "Pa"),
    (r"mmHg", "mmHg"), (r"bpm", "bpm"), (r"ppm", "ppm"), (r"ppb", "ppb"), (r"(?:-\s?)?fold", "fold"), (r"K(?=\b)", "K"),
    (r"kDa", "kDa"), (r"Da", "Da"), (r"bp", "bp"), (r"kb", "kb"), (r"Mb", "Mb"), (r"Gb", "Gb"), (r"GB", "GB"), (r"MB", "MB"),
    (r"kcal", "kcal"), (r"cal", "cal"), (r"kJ", "kJ"), (r"J", "J"), (r"W", "W"), (r"kW", "kW"), (r"V", "V"), (r"mV", "mV"),
]
RE_UNIT = re.compile(r"\s?(%s)(?![A-Za-z])(?:\s?(?:/|per\s)\s?(?:%s)(?![A-Za-z]))?(?:\s?(?:m|cm|ha|L|kg|g)\s?[-−⁻]?\s?[\d²¹³⁰-⁹]?)?"
                     % ("|".join("(?:%s)" % a for a, _ in UNIT_ALIASES), "|".join("(?:%s)" % a for a, _ in UNIT_ALIASES)))
RE_NUM = re.compile(r"(?<![A-Za-z0-9_.\-])(?:([<>≤≥=~≈]|±)\s?)?([-+−]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|[-+−]?\.\d+)"
                    r"(\s?(?:×|x)\s?10\s?\^?\s?[-−]?\d+|[eE][-−]?\d+)?")


def unit_norm(raw):
    if not raw:
        return None
    r = raw.strip()
    head = re.split(r"\s?(?:/|per\s)\s?", r)[0].strip()
    for pat, norm in UNIT_ALIASES:
        if re.fullmatch(pat, head):
            rest = r[len(head):].strip()
            rest = re.sub(r"\s+", "", rest).replace("−", "-").replace("⁻", "-").replace("²", "2").replace("¹", "1")
            return norm + (rest if rest else "")
    return re.sub(r"\s+", "", r)


def parse_numbers(text, with_units=True):
    """-> [{raw, value, unit, cmp, start, end}] ; skips identifiers (CIFAR-10, ResNet-50) and figure/table refs."""
    outp = []
    t = text or ""
    for m in RE_NUM.finditer(t):
        s, e = m.start(2), m.end(3) if m.group(3) else m.end(2)
        pre = t[max(0, s - 12):s]
        if re.search(r"[A-Za-z][-_]?$", pre) and not re.search(r"(?:^|\s)[nNpPrRtTFdD]\s?[=<>]?\s?$|\b(?:n|p|r|t|F|d|df|OR|RR|HR|CI|SD|SE|R2)\s?[=<>]?\s?$", pre):
            continue
        if re.search(r"(?:Fig(?:ure)?s?\.?|Tables?|Eqs?\.?|Sec(?:tion)?s?\.?|Refs?\.?|Supplementary|Algorithm|Appendix)\s*$", pre, re.I):
            continue
        raw_num = m.group(2).replace("−", "-").replace(",", "")
        try:
            val = float(raw_num)
        except ValueError:
            continue
        if m.group(3):
            ex = re.search(r"([-−]?\d+)$", m.group(3))
            if ex:
                val = val * (10 ** int(ex.group(1).replace("−", "-")))
        unit = None
        end = e
        if with_units:
            um = RE_UNIT.match(t, e)
            if um and um.group(0).strip():
                unit = unit_norm(um.group(0))
                end = um.end()
        outp.append({"raw": t[s:end].strip(), "value": val, "unit": unit, "cmp": m.group(1), "start": s, "end": end})
    return outp


def same_number(a, b):
    if a == b:
        return True
    if a == 0 or b == 0:
        return abs(a - b) < 1e-12
    return abs(a - b) / max(abs(a), abs(b)) < 1e-9


def unit_compatible(ua, ub):
    if not ua or not ub:
        return True
    na, nb = ua.replace(" ", "").lower(), ub.replace(" ", "").lower()
    if na == nb:
        return True
    return na.split("-")[0] == nb.split("-")[0] and (na.startswith(nb) or nb.startswith(na))


# ---- entities --------------------------------------------------------------------------
def _stem(w):
    for suf in ("ies", "es", "s"):
        if w.endswith(suf) and len(w) > len(suf) + 2:
            return w[:-len(suf)] + ("y" if suf == "ies" else "")
    return w


def _morph_eq(a, b):
    """measure~measurement, direct~directly, fertilized~fertilization (shared stem of 5+ letters)."""
    if len(a) < 5 or len(b) < 5:
        return False
    if a.startswith(b) or b.startswith(a):
        return True
    k = 0
    for x, y in zip(a, b):
        if x != y:
            break
        k += 1
    return k >= 7


def _lemma(w):
    for suf, mn in (("ing", 6), ("ed", 5), ("ly", 6)):
        if w.endswith(suf) and len(w) >= mn:
            return w[:-len(suf)]
    return _stem(w)


def term_coverage(term, text, abbrev=None):
    """Share of the term's content words found in text (after stemming)."""
    words = [w for w in norm_key(term).split() if w not in STOP and len(w) > 1]
    if not words:
        return 1.0
    txw = set(_lemma(w) for w in norm_key(text).split())
    hit = sum(1 for w in words if _lemma(w) in txw or any(_morph_eq(_lemma(w), t) for t in txw))
    return hit / float(len(words))


def term_present(term, text, abbrev=None):
    """Is an entity/term mentioned in text (plural, hyphen, case and abbreviation tolerant)?"""
    if not term or not str(term).strip():
        return True
    tk = norm_key(term)
    tx = norm_key(text)
    if not tk:
        return True
    if tk in tx:
        return True
    words = [w for w in tk.split() if w not in STOP and len(w) > 1]
    if not words:
        return True
    txw = set(_lemma(w) for w in tx.split())
    if all(_lemma(w) in txw or any(_morph_eq(_lemma(w), t) for t in txw) for w in words):
        return True
    if set(words) <= set(["authors", "author", "investigators", "researchers", "study", "team"]) and \
            re.search(r"\b(?:we|our|us)\b", tx):
        return True
    if abbrev:
        for ab, long_ in abbrev.items():
            if tk == ab and long_ in tx:
                return True
            if tk == long_ and re.search(r"\b%s\b" % re.escape(ab), tx):
                return True
            if ab in tk.split() and re.search(r"\b%s\b" % re.escape(ab), tx) is None and long_ in tx:
                return True
    return False


# ---- cue lexicons ------------------------------------------------------------------------
CUES = {
    "negation": r"\b(?:not|no|never|none|neither|nor|without|cannot|can't|don't|doesn't|didn't|isn't|aren't|wasn't|weren't|"
                r"failed to|fail to|lack(?:s|ed|ing)? of|absence of|absent|unchanged|unaffected)\b",
    "hedge": r"\b(?:may|might|could|possibly|potentially|likely|unlikely|suggests?|suggested|suggesting|appears? to|appeared to|"
             r"seems? to|seemed to|we (?:hypothesi[sz]e|speculate|propose|believe)|presumably|putative(?:ly)?|perhaps|indicat(?:e|es|ed|ing) that)\b",
    "causal": r"\b(?:caus(?:e|es|ed|ing)|lead(?:s|ing)? to|led to|result(?:s|ed|ing)? in|induc(?:e|es|ed|ing)|driv(?:e|es|en|ing)|"
              r"due to|because of|attributable to|effect of|effects of|reduc(?:e|es|ed|ing)|increas(?:e|es|ed|ing)|decreas(?:e|es|ed|ing)|"
              r"improv(?:e|es|ed|ing)|inhibit(?:s|ed|ing)?|activat(?:e|es|ed|ing)|prevent(?:s|ed|ing)?|enhanc(?:e|es|ed|ing)|"
              r"suppress(?:es|ed|ing)?|abolish(?:es|ed)?|block(?:s|ed)?|knock(?:ed)?[- ]?(?:down|out)|treat(?:ed|ment) with)\b",
    "association": r"\b(?:associat(?:ed|ion|ions)|correlat(?:ed|es|ion|ions)|linked|link|related to|relationship|co-?occur\w*|"
                   r"predict(?:or|ors|ive|ed)|risk factor|covar\w+|r\s?=|rho|spearman|pearson|odds ratio)\b",
    "observational": r"\b(?:observational|cross-sectional|cohort|retrospective|case-control|survey|registry|ecological study)\b",
    "nonsig": r"\b(?:not (?:statistically )?significant(?:ly)?|non-?significant(?:ly)?|n\.s\.|no (?:statistically )?significant|"
              r"did not (?:significantly )?differ|not (?:significantly )?differ\w*|p\s?[>≥]\s?0?\.05)\b",
    "equivalence": r"\b(?:equivalen(?:t|ce)|non-?inferior\w*|tost|two one-sided|equivalence margin|bioequivalen\w*)\b",
    "pronoun_start": r"^\s*(?:it|this|these|those|they|their|its|such|the latter|the former|both|he|she)\b",
}
CUES_ZH = {   # Chinese cue words (no word boundaries in CJK text)
    "negation": r"\u4e0d(?!\u540c|\u65ad|\u4ec5|\u4e45)|\u6ca1\u6709|\u672a(?!\u6765)|\u65e0(?!\u8bba)|\u5e76\u975e|\u7f3a\u4e4f|\u65e0\u6cd5",
    "hedge": r"\u53ef\u80fd|\u6216\u8bb8|\u4e5f\u8bb8|\u5927\u6982|\u63a8\u6d4b|\u63d0\u793a|\u4f3c\u4e4e|\u7591\u4f3c|\u6709\u5f85|\u6f5c\u5728",
    "causal": r"\u5bfc\u81f4|\u5f15\u8d77|\u9020\u6210|\u81f4\u4f7f|\u4f7f\u5f97|\u4fc3\u8fdb|\u6291\u5236|\u8bf1\u5bfc|"
              r"\u964d\u4f4e\u4e86|\u63d0\u9ad8\u4e86|\u589e\u52a0\u4e86|\u51cf\u5c11\u4e86",
    "association": r"\u76f8\u5173|\u5173\u8054|\u6709\u5173|\u8054\u7cfb",
    "observational": r"\u89c2\u5bdf\u6027\u7814\u7a76|\u6a2a\u65ad\u9762|\u961f\u5217\u7814\u7a76|\u56de\u987e\u6027|\u75c5\u4f8b\u5bf9\u7167",
    "nonsig": r"\u65e0\u663e\u8457\u5dee\u5f02|\u6ca1\u6709\u663e\u8457\u5dee\u5f02|\u5dee\u5f02\u4e0d\u663e\u8457|"
              r"\u65e0\u7edf\u8ba1\u5b66\u610f\u4e49|\u5dee\u5f02\u65e0\u7edf\u8ba1\u5b66|\u4e0d\u663e\u8457",
    "equivalence": r"\u7b49\u6548|\u975e\u52a3\u6548|\u7b49\u4ef7\u6027\u68c0\u9a8c",
    "pronoun_start": r"^\s*(?:\u5176|\u8be5|\u8fd9|\u6b64|\u5b83|\u4ed6\u4eec|\u5b83\u4eec|\u4e0a\u8ff0)",
}
CUE_RX = dict((k, re.compile(v, re.I)) for k, v in CUES.items())
CUE_RX_ZH = dict((k, re.compile(v)) for k, v in CUES_ZH.items())


class _CueRx(object):
    """English and Chinese cue patterns behind one search() interface."""

    def __init__(self, *rxs):
        self.rxs = [r for r in rxs if r is not None]

    def search(self, text):
        for r in self.rxs:
            m = r.search(text or "")
            if m:
                return m
        return None

    def finditer(self, text):
        for r in self.rxs:
            for m in r.finditer(text or ""):
                yield m


CUE_RX = dict((k, _CueRx(rx, CUE_RX_ZH.get(k))) for k, rx in CUE_RX.items())


def cues(text):
    return dict((k, [m.group(0) for m in rx.finditer(text or "")]) for k, rx in CUE_RX.items() if rx.search(text or ""))


# =============================================================================
#  CONTRACT: parse output_contract, questions, claims, required files; map; validate
# =============================================================================
JSON_TYPES = ("string", "number", "integer", "boolean", "array", "object", "null")


def _field(name, path, ftype="any", desc="", enum=None, required=False, children=None, item=None, additional=None,
           types=None, fmt=None):
    return {"name": name, "path": path, "type": ftype, "types": types or [ftype], "desc": desc or "", "enum": enum,
            "required": required, "children": children, "item": item, "additional": additional, "format": fmt}


def infer_from_desc(desc):
    """Type / enum hints from a free-text field description."""
    d = (desc or "").strip()
    low = d.lower()
    enum = None
    m = re.search(r"(?:one of|enum|either|取值|枚举)\s*[:：]?\s*\[?([A-Za-z_][\w\-]*(?:\s*(?:[|/,]|or)\s*[A-Za-z_][\w\-]*)+)\]?", d, re.I)
    if not m:
        m = re.search(r"^\s*\"?([A-Za-z_][\w\-]*(?:\s*\|\s*[A-Za-z_][\w\-]*)+)\"?\s*$", d)
    if not m:
        m = re.search(r"\(\s*([A-Za-z_][\w\-]*(?:\s*[|/]\s*[A-Za-z_][\w\-]*)+)\s*\)", d)
    if m:
        vals = [v.strip() for v in re.split(r"\s*(?:\||/|,|\bor\b)\s*", m.group(1)) if v.strip()]
        if 2 <= len(vals) <= 12 and all(re.match(r"^[A-Za-z_][\w\-]*$", v) for v in vals):
            enum = vals
    if re.search(r"^\s*(?:list|array|\[)|\blist of\b|\barray of\b|\bjsonl\b|列表|数组|逐条|\beach\b.*\bwith\b", low):
        return "array", enum
    if re.search(r"^\s*(?:object|dict|map|\{)|\bobject with\b|\bmapping\b|对象|字典", low):
        return "object", enum
    if re.search(r"^\s*(?:integer|int)\b|\binteger\b|\bnumber of\b|\bcount\b|整数", low):
        return "integer", enum
    if re.search(r"^\s*(?:number|float|double|decimal)\b|\bscore\b(?!.*\btext\b)|数值|得分", low):
        return "number", enum
    if re.search(r"^\s*(?:bool|boolean)\b|\btrue/false\b|\btrue or false\b", low):
        return "boolean", enum
    if re.search(r"\bstring\b|\btext\b|\bpath\b|\bfile\b|\burl\b|\bid\b|字符串|文本", low) or enum:
        return "string", enum
    return "any", enum


def _resolve_ref(node, root_schema, depth=0):
    while isinstance(node, dict) and "$ref" in node and depth < 20:
        ref = node["$ref"]
        if not isinstance(ref, str) or not ref.startswith("#/"):
            break
        tgt = root_schema
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if isinstance(tgt, dict) and part in tgt:
                tgt = tgt[part]
            else:
                tgt = None
                break
        if tgt is None:
            break
        merged = dict(tgt)
        for k, v in node.items():
            if k != "$ref":
                merged[k] = v
        node = merged
        depth += 1
    return node


def is_json_schema(node):
    return isinstance(node, dict) and (
        node.get("type") in JSON_TYPES or isinstance(node.get("type"), list) or "properties" in node or
        "$schema" in node or ("items" in node and isinstance(node.get("items"), (dict, list))) or "$ref" in node or
        "enum" in node or "anyOf" in node or "oneOf" in node)


def from_json_schema(node, name, path, root_schema, required=False, depth=0):
    node = _resolve_ref(node, root_schema)
    if not isinstance(node, dict) or depth > 12:
        return _field(name, path, "any", required=required)
    for comb in ("allOf", "anyOf", "oneOf"):
        if comb in node and isinstance(node[comb], list):
            subs = [_resolve_ref(s, root_schema) for s in node[comb] if isinstance(s, dict)]
            nonnull = [s for s in subs if s.get("type") != "null"]
            if comb == "allOf":
                merged = {}
                for s in subs:
                    for k, v in s.items():
                        if k == "properties":
                            merged.setdefault("properties", {}).update(v)
                        elif k == "required":
                            merged.setdefault("required", []).extend(v)
                        else:
                            merged.setdefault(k, v)
                node = dict(node, **merged)
            elif nonnull:
                f = from_json_schema(nonnull[0], name, path, root_schema, required, depth + 1)
                if len(nonnull) < len(subs):
                    f["types"] = list(dict.fromkeys(f["types"] + ["null"]))
                if node.get("description"):
                    f["desc"] = node["description"]
                return f
    t = node.get("type")
    types = t if isinstance(t, list) else ([t] if isinstance(t, str) else [])
    main = next((x for x in types if x != "null"), None)
    if main is None:
        main = "object" if "properties" in node else ("array" if "items" in node else ("string" if "enum" in node else "any"))
        types = [main] + types
    f = _field(name, path, main, node.get("description") or node.get("title") or "", node.get("enum"), required,
               types=types, fmt=node.get("format"))
    if "const" in node:
        f["enum"] = [node["const"]]
    if main == "object":
        req = set(node.get("required") or [])
        props = node.get("properties") or {}
        f["children"] = [from_json_schema(v, k, path + "/" + k, root_schema, k in req, depth + 1) for k, v in props.items()]
        ap = node.get("additionalProperties")
        f["additional"] = False if ap is False else (True if ap is True or isinstance(ap, dict) else None)
        f["required_names"] = list(node.get("required") or [])
    elif main == "array":
        it = node.get("items")
        if isinstance(it, list):
            it = it[0] if it else {}
        f["item"] = from_json_schema(it if isinstance(it, dict) else {}, name + "[]", path + "/[]", root_schema, False, depth + 1)
        f["min_items"] = node.get("minItems")
    return f


def _brace_members(s):
    parts, depth, cur = [], 0, ""
    for ch in s:
        if ch in "[{(":
            depth += 1
        elif ch in "]})":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
            continue
        cur += ch
    parts.append(cur)
    return [p.strip() for p in parts if p.strip()]


def parse_brace_spec(v, name, path, depth=0):
    """Inline notation used in many task specs: 'list of {id, answer, evidence: [{page, quote}], confidence}'
    -> array<object{id, answer, evidence: array<object{page, quote}>, confidence}>. None if v is not such a spec."""
    if depth > 6:
        return None
    m = re.search(r"\{(.*)\}", v, re.S)
    if not m or not re.search(r"[A-Za-z_]", m.group(1)):
        return None
    pre = v[:m.start()].lower()
    is_list = bool(re.search(r"\b(?:list|array|sequence|multiple)\b|\[\s*$", pre))
    obj = _field(name + ("[]" if is_list else ""), path + ("/[]" if is_list else ""), "object", v, required=True)
    obj["children"] = []
    for mem in _brace_members(m.group(1)):
        k, _, t = mem.partition(":")
        k = k.strip().strip("'\"`")
        if not re.match(r"^[A-Za-z_][\w\- ]*$", k):
            return None
        k = k.replace(" ", "_")
        cp = obj["path"] + "/" + k
        t = t.strip()
        if t:
            sub = parse_brace_spec(t, k, cp, depth + 1)
            if sub is None:
                tt, en = infer_from_desc(t)
                sub = _field(k, cp, tt, t, en, required=True)
                if tt == "array":
                    sub["item"] = _field(k + "[]", cp + "/[]", "any")
        else:
            sub = _field(k, cp, "any", "", None, required=True)
        sub["origin"] = "example"
        obj["children"].append(sub)
    obj["origin"] = "example"
    if not obj["children"]:
        return None
    if is_list:
        arr = _field(name, path, "array", v, required=True)
        arr["item"] = obj
        arr["origin"] = "example"
        return arr
    return obj


def from_example(value, name, path, depth=0):
    """Plain-dict contracts: {field: 'description' | {...} | [...] | type-name}"""
    f = _from_example(value, name, path, depth)
    if isinstance(value, dict) and depth > 0 and is_json_schema(value):
        return f
    if isinstance(f, dict) and not f.get("origin"):
        f["origin"] = "example"
    return f


def _from_example(value, name, path, depth=0):
    if depth > 12:
        return _field(name, path, "any")
    if isinstance(value, dict):
        if is_json_schema(value) and depth > 0:
            return from_json_schema(value, name, path, value)
        f = _field(name, path, "object", required=True)
        f["children"] = [from_example(v, k, path + "/" + k, depth + 1) for k, v in value.items()]
        for c in f["children"]:
            c["required"] = True
        return f
    if isinstance(value, list):
        f = _field(name, path, "array", required=True)
        if value and isinstance(value[0], dict):
            f["item"] = from_example(value[0], name + "[]", path + "/[]", depth + 1)
        elif value and all(isinstance(v, str) for v in value) and depth > 0:
            short = all(re.match(r"^[A-Za-z_][\w\-]*$", v) for v in value)
            if short and 2 <= len(value) <= 12:
                f = _field(name, path, "string", enum=list(value), required=True)
            else:
                f["item"] = _field(name + "[]", path + "/[]", "string")
        else:
            f["item"] = _field(name + "[]", path + "/[]", "any")
        return f
    if isinstance(value, str):
        v = value.strip()
        bf = parse_brace_spec(v, name, path)
        if bf is not None:
            return bf
        if v.lower() in JSON_TYPES:
            return _field(name, path, v.lower(), required=True)
        if v.lower() in ("str", "text"):
            return _field(name, path, "string", v, required=True)
        if v.lower() in ("int", "float", "bool", "list", "dict"):
            mp = {"int": "integer", "float": "number", "bool": "boolean", "list": "array", "dict": "object"}
            return _field(name, path, mp[v.lower()], required=True)
        t, enum = infer_from_desc(v)
        f = _field(name, path, t, v, enum, required=True)
        if t == "array":
            f["item"] = _field(name + "[]", path + "/[]", "any")
        return f
    if isinstance(value, bool):
        return _field(name, path, "boolean", required=True)
    if isinstance(value, (int, float)):
        return _field(name, path, "number" if isinstance(value, float) else "integer", required=True)
    return _field(name, path, "any", required=True)


def _split_top(s):
    """Split at commas / ' and ' / ';' that are not inside parentheses or brackets."""
    parts, depth, cur, i = [], 0, "", 0
    while i < len(s):
        ch = s[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        if depth == 0 and (ch in ",;" or s.startswith(" and ", i)):
            parts.append(cur)
            cur = ""
            i += 5 if s.startswith(" and ", i) else 1
            continue
        cur += ch
        i += 1
    parts.append(cur)
    return [p.strip(" .") for p in parts if p.strip(" .")]


def _fname(t):
    t = re.sub(r"^(?:an?|the|one|its|their)\s+", "", t.strip(), flags=re.I)
    t = re.sub(r"[^A-Za-z0-9_ ]+", " ", t).strip()
    w = t.split()
    return "_".join(x.lower() for x in w[:4]) if w else None


def parse_free_text_contract(s):
    """'Return JSON with case_id, findings (a list of objects with statement, evidence quote and page) and status
    (success/partial/failed)' -> object{case_id, findings: array<object{statement, evidence_quote, page}>, status: enum}."""
    names = re.findall(r"`([A-Za-z_][\w]*)`", s) or re.findall(r"^\s*[-*]?\s*([A-Za-z_][\w]*)\s*[:\uff1a]", s, re.M)
    root = _field("result", "", "object", required=True)
    if names:
        root["children"] = [_field(n, "/" + n, "any", required=True) for n in dict.fromkeys(names)]
        return root
    m = re.search(r"\b(?:with|containing|contains|including|includes|fields?|keys?|properties)\b[:\s]+(.+)$", s, re.I | re.S)
    seg = m.group(1) if m else s
    kids = []
    for part in _split_top(seg):
        pm = re.match(r"^(.*?)\s*\((.*)\)\s*$", part, re.S)
        name_txt, inner = (pm.group(1), pm.group(2)) if pm else (part, "")
        nm = _fname(name_txt)
        if not nm or len(nm) > 40:
            continue
        lm = re.search(r"list of (?:objects|items|records|entries|dicts)?\s*(?:with|having|containing|of)\s+(.+)$", inner, re.I | re.S)
        if lm:
            f = _field(nm, "/" + nm, "array", inner, required=True)
            item = _field(nm + "[]", "/" + nm + "/[]", "object", required=True)
            item["children"] = []
            for sub in _split_top(lm.group(1)):
                sn = _fname(sub)
                if sn:
                    t, en = infer_from_desc(sub)
                    item["children"].append(_field(sn, "/" + nm + "/[]/" + sn, t, sub, en, required=True))
            f["item"] = item
        else:
            t, en = infer_from_desc(inner) if inner else ("any", None)
            if inner and re.match(r"^\s*[\w\- ]+(?:\s*/\s*[\w\- ]+)+\s*$", inner):
                t, en = "string", [x.strip() for x in inner.split("/")]
            f = _field(nm, "/" + nm, t, inner, en, required=True)
        f["origin"] = "example"
        kids.append(f)
    if not kids:
        snake = re.findall(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", s)
        kids = [_field(n, "/" + n, "any", required=True) for n in dict.fromkeys(snake)]
    if not kids:
        return None
    root["children"] = kids
    return root


def parse_contract(raw):
    """-> (root_field or None, notes[])"""
    notes = []
    if raw is None:
        return None, ["no output_contract found in case.json or task.md"]
    if isinstance(raw, str):
        s = raw.strip()
        try:
            raw = json.loads(s)
        except ValueError:
            root = parse_free_text_contract(s)
            if root is None:
                return None, ["output_contract is free text and names no fields: %s" % clip(s, 120)]
            notes.append("output_contract given as text; structure inferred from it (check it, and supply a JSON contract with "
                         "`nanopub.py contract` if it is wrong): %s" % ", ".join(c["name"] for c in root["children"]))
            return root, notes
    if isinstance(raw, list):
        if all(isinstance(x, str) for x in raw):
            root = _field("result", "", "object", required=True)
            root["children"] = [_field(n, "/" + n, "any", required=True) for n in raw]
            notes.append("output_contract is a list of field names; types inferred as 'any'")
            return root, notes
        if raw and all(isinstance(x, (str, dict)) for x in raw):
            root = _field("result", "", "object", required=True)
            kids = []
            for x in raw:
                if isinstance(x, str):
                    x = {"name": x, "type": "any"}
                n = x.get("name") or x.get("field") or x.get("key") or x.get("field_name")
                if not isinstance(n, str) or not n.strip():
                    return None, ["output_contract list contains an unnamed field"]
                if x.get("type") == "any":
                    kids.append(_field(n, "/" + n, "any", required=bool(x.get("required", True))))
                    continue
                t, enum = infer_from_desc(str(x.get("type") or "") + " " + str(x.get("description") or ""))
                kids.append(_field(n, "/" + n, (x.get("type") if x.get("type") in JSON_TYPES else t), x.get("description") or "",
                                   x.get("enum") or enum, bool(x.get("required", True))))
            root["children"] = kids
            return root, notes
        return None, ["output_contract list form not understood"]
    if isinstance(raw, dict):
        if "properties" not in raw:
            key = next((k for k in ("required_fields", "output_fields", "required")
                        if isinstance(raw.get(k), list)), None)
            if key is not None:
                base, notes = parse_contract(raw.get("fields") or raw.get("schema") or raw[key])
                if base:
                    seen = {c["name"]: c for c in base.get("children") or []}
                    for part in (key, "optional_fields"):
                        entries = raw.get(part)
                        if not isinstance(entries, list) or not entries:
                            continue
                        group, warnings = parse_contract(entries)
                        notes.extend(warnings)
                        if group:
                            for child in group["children"]:
                                name = child["name"]
                                if name not in seen:
                                    base.setdefault("children", []).append(child)
                                    seen[name] = child
                                if part != "output_fields":
                                    seen[name]["required"] = part != "optional_fields"
                    return base, list(dict.fromkeys(notes))
            for key in ("result.json", "result_schema", "json_schema"):
                if isinstance(raw.get(key), (dict, list)) and len(raw) <= 3:
                    return parse_contract(raw[key])
        if is_json_schema(raw) and ("properties" in raw or raw.get("type") == "object"):
            root = from_json_schema(raw, "result", "", raw, True)
            return root, notes
        for key in ("fields", "schema", "properties"):
            if key in raw and isinstance(raw[key], (dict, list)) and len(raw) <= 3:
                notes.append("contract fields read from '%s'" % key)
                return parse_contract(raw[key])
        root = from_example(raw, "result", "")
        return root, notes
    return None, ["output_contract has unsupported type %s" % type(raw).__name__]


def contract_tree_lines(f, indent=0, max_lines=80, lines=None):
    lines = [] if lines is None else lines
    if f is None or len(lines) >= max_lines:
        return lines
    for c in f.get("children") or []:
        t = c["type"]
        if t == "array" and c.get("item"):
            t = "array<%s>" % c["item"]["type"]
        extra = []
        if c.get("enum"):
            extra.append("enum=" + "|".join(str(x) for x in c["enum"][:8]))
        if c.get("required"):
            extra.append("required")
        if c.get("additional") is False:
            extra.append("no-extra-fields")
        d = (" — " + clip(c["desc"], 70)) if c.get("desc") else ""
        lines.append("%s%s: %s%s%s" % ("  " * indent, c["name"], t, (" [" + ", ".join(extra) + "]") if extra else "", d))
        if len(lines) >= max_lines:
            lines.append("  …")
            return lines
        if c.get("children"):
            contract_tree_lines(c, indent + 1, max_lines, lines)
        elif c.get("item") and c["item"].get("children"):
            contract_tree_lines(c["item"], indent + 1, max_lines, lines)
    return lines


# ---- questions / claims / files -------------------------------------------------------
Q_KEYS = ("questions", "question_list", "queries", "qa", "tasks", "items_to_answer", "prompts", "问题")
C_KEYS = ("claims", "assertions", "statements", "hypotheses", "candidate_claims", "claims_to_verify", "candidates")


def _find_list(obj, keys, depth=0):
    if depth > 6:
        return None, None
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in keys and isinstance(v, list) and v:
                return k, v
        for k, v in obj.items():
            if k in ("output_contract", "outputContract", "output_schema"):
                continue
            r = _find_list(v, keys, depth + 1)
            if r[1]:
                return r
    return None, None


def find_questions(case, task_text):
    qs = []
    _, lst = _find_list(case, Q_KEYS)
    if lst:
        for i, q in enumerate(lst, 1):
            if isinstance(q, str):
                qs.append({"id": "Q%d" % i, "text": q, "source": "case.json"})
            elif isinstance(q, dict):
                qid = next((str(q[k]) for k in ("id", "question_id", "qid", "key", "number") if q.get(k) not in (None, "")), "Q%d" % i)
                text = next((str(q[k]) for k in ("question", "text", "query", "prompt", "content") if q.get(k)), "")
                qs.append({"id": qid, "text": text, "source": "case.json",
                           "extra": dict((k, v) for k, v in q.items() if k not in ("id", "question_id", "qid", "question", "text"))})
    if not qs and task_text:
        for m in re.finditer(r"(?m)^\s*(?:[-*]\s*)?\**\s*(Q\d+[a-z]?|问题\s*\d+)\s*\**\s*[:.：)\]]\s*(.+)$", task_text):
            qs.append({"id": re.sub(r"\s+", "", m.group(1)), "text": m.group(2).strip(), "source": "task.md"})
    seen, outq = collections.Counter(), []
    for q in qs:
        seen[q["id"]] += 1
        if seen[q["id"]] > 1:
            q["duplicate_id"] = True
            q["key"] = "%s#%d" % (q["id"], seen[q["id"]])     # answer it with question_id "Q1#2"; exported as "Q1"
        outq.append(q)
    return outq


def find_claims(case):
    _, lst = _find_list(case, C_KEYS)
    cl = []
    for i, c in enumerate(lst or [], 1):
        if isinstance(c, str):
            cl.append({"id": "C%d" % i, "text": c})
        elif isinstance(c, dict):
            cid = next((str(c[k]) for k in ("id", "claim_id", "assertion_id", "key") if c.get(k) not in (None, "")), "C%d" % i)
            text = next((str(c[k]) for k in ("claim", "text", "statement", "assertion", "content") if c.get(k)), "")
            cl.append({"id": cid, "text": text, "extra": dict((k, v) for k, v in c.items() if k not in ("id", "claim", "text"))})
    return cl


FILE_EXT = r"(?:json|jsonl|trig|nq|nquads|ttl|csv|tsv|md|txt|xml|rdf|html)"


def find_required_files(root, task_text, case):
    files = collections.OrderedDict()

    def walk(f):
        if f is None:
            return
        for c in f.get("children") or []:
            d = (c.get("desc") or "")
            for m in re.finditer(r"([\w\-./]+\.%s)\b" % FILE_EXT, d):
                fn = os.path.basename(m.group(1))
                if fn.lower() != "result.json":
                    files.setdefault(fn, "contract field '%s'" % c["path"])
            if re.search(r"\b(?:trig)\b", c["name"] + " " + d, re.I) and not any(k.endswith(".trig") for k in files):
                if re.search(r"path|file|文件|路径", c["name"] + " " + d, re.I):
                    files.setdefault("nanopubs.trig", "contract field '%s'" % c["path"])
            if re.search(r"\b(?:n-?quads|nq)\b", c["name"] + " " + d, re.I) and re.search(r"path|file|文件", c["name"] + " " + d, re.I):
                files.setdefault("nanopubs.nq", "contract field '%s'" % c["path"])
            walk(c)
            if c.get("item"):
                walk(c["item"])
    walk(root)
    for m in re.finditer(r"(?:/app/output/|output/|输出|save as|write|文件)\s*`?([\w\-.]+\.%s)\b" % FILE_EXT, task_text or "", re.I):
        fn = m.group(1)
        if fn.lower() != "result.json":
            files.setdefault(fn, "task.md")
    for k in ("required_files", "output_files", "deliverables", "artifacts"):
        v = case.get(k) if isinstance(case, dict) else None
        if isinstance(v, list):
            for x in v:
                if isinstance(x, str) and re.search(r"\.%s$" % FILE_EXT, x):
                    if os.path.basename(x).lower() != "result.json":
                        files.setdefault(os.path.basename(x), "case.json:%s" % k)
    return files


# ---- concept matching ----------------------------------------------------------------
def name_tokens(name):
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(name or ""))
    toks = [t for t in re.split(r"[^A-Za-z0-9一-鿿]+", s.lower()) if t]
    return toks


SYN = {
    "top": collections.OrderedDict([
        ("case_id", ["case id", "caseid"]),
        ("assertions", ["assertions", "assertion", "claims", "claim", "statements", "nanopubs", "nanopublications", "nanopub",
                        "nanopublication", "findings", "facts", "triples", "propositions", "knowledge units", "extractions",
                        "assertion list", "claim list", "verified claims", "claim results", "claim verdicts",
                        "断言", "主张", "结论"]),
        ("answers", ["answers", "answer", "responses", "qa", "question answers", "qa pairs", "results per question", "replies",
                     "答案", "回答"]),
        ("evidence", ["evidence", "evidences", "citations", "quotes", "supporting evidence", "evidence spans", "snippets",
                      "passages", "证据"]),
        ("metadata", ["metadata", "meta", "provenance", "source metadata", "paper", "publication", "bibliographic",
                      "bibliography", "article", "paper metadata", "source", "document metadata", "citation info",
                      "publication info", "pubinfo", "来源", "元数据"]),
        ("sources", ["sources", "documents", "materials", "inputs", "papers", "source documents", "references"]),
        ("uncertainty", ["uncertainty", "uncertainties", "limitations", "limitation", "caveats", "unresolved", "unknowns",
                         "not reported", "gaps", "open questions", "missing", "unanswerable", "uncertain items",
                         "不确定", "未报告", "局限"]),
        ("conflicts", ["conflicts", "conflict", "contradictions", "inconsistencies", "discrepancies", "冲突"]),
        ("change_log", ["change log", "changelog", "changes", "revisions", "history", "edits", "modifications",
                        "变更", "修订"]),
        ("status", ["status", "state", "run status", "completion status", "task status", "状态"]),
        ("status_reason", ["status reason", "reason", "status detail", "status message", "explanation"]),
        ("summary", ["summary", "overview", "notes", "comments", "remarks", "摘要", "说明"]),
        ("artifacts", ["artifacts", "artifact", "files", "outputs", "attachments", "output files", "paths"]),
        ("trig", ["trig", "trig file", "trig path", "nanopub trig", "rdf", "rdf file", "serialization", "nanopub file"]),
        ("nquads", ["nquads", "n quads", "nq", "nq file", "nquads file"]),
        ("jsonl", ["jsonl", "jsonl file", "assertions jsonl"]),
        ("confidence", ["confidence", "overall confidence", "certainty"]),
        ("issues", ["issues", "warnings", "errors", "problems", "quality checks", "checks", "validation", "qa report", "quality"]),
        ("entities", ["entities", "entity list", "concepts", "terms"]),
        ("relations", ["relations", "predicates", "relation types", "vocabulary"]),
        ("questions", ["questions", "question list"]),
    ]),
    "assertion": collections.OrderedDict([
        ("id", ["id", "assertion id", "claim id", "aid", "identifier", "key", "label", "np id", "nanopub id", "statement id",
                "local id", "编号"]),
        ("iri", ["uri", "iri", "np uri", "nanopub uri", "nanopub iri", "assertion uri", "assertion iri"]),
        ("text", ["text", "assertion", "claim", "statement", "sentence", "content", "description", "proposition",
                  "natural language", "nl", "claim text", "assertion text", "statement text", "断言", "内容"]),
        ("subject", ["subject", "entity", "head", "source entity", "subject entity", "agent", "主体", "主语"]),
        ("relation", ["predicate", "relation", "relation type", "relationship", "verb", "property", "edge", "rel",
                      "relation label", "关系", "谓词"]),
        ("object", ["object", "target", "tail", "object entity", "target entity", "客体", "宾语"]),
        ("qualifiers", ["qualifiers", "qualifier", "conditions", "context", "constraints", "modifiers", "attributes",
                        "conditions and qualifiers", "scope", "限定", "条件"]),
        ("metric", ["metric", "measure", "endpoint", "outcome measure", "indicator", "variable", "指标"]),
        ("value", ["value", "estimate", "effect size", "number", "quantity", "magnitude", "result value", "数值"]),
        ("unit", ["unit", "units", "单位"]),
        ("sample", ["sample", "population", "n", "cohort", "subjects", "dataset", "sample size", "participants", "样本"]),
        ("time", ["time", "timepoint", "time point", "duration", "period", "follow up", "date", "时间"]),
        ("group", ["group", "arm", "treatment group", "exposure group", "condition group", "组别"]),
        ("baseline", ["baseline", "comparator", "control", "reference", "comparison", "reference group", "control group",
                      "对照", "基线"]),
        ("condition", ["condition", "setting", "circumstance", "条件"]),
        ("direction", ["direction", "effect direction", "方向"]),
        ("statistic", ["statistic", "statistics", "p value", "pvalue", "ci", "confidence interval", "significance", "test"]),
        ("polarity", ["polarity", "negated", "negation", "is negated", "sign", "极性", "否定"]),
        ("modality", ["modality", "certainty", "hedging", "hedge", "epistemic status", "speculation", "hedged",
                      "确定性", "情态"]),
        ("evidence_type", ["evidence type", "claim type", "assertion type", "support type", "evidence category",
                           "type", "kind", "category", "basis type", "evidence kind", "observation type",
                           "证据类型", "类型"]),
        ("verdict", ["verdict", "support", "support status", "label", "judgment", "judgement", "assessment", "supported",
                     "entailment", "verification", "verification result", "判定", "结论"]),
        ("evidence", ["evidence", "evidences", "supporting evidence", "quotes", "citations", "spans", "passages", "excerpts",
                      "fragments", "evidence spans", "support evidence", "证据"]),
        ("confidence", ["confidence", "confidence score", "score", "certainty score", "probability", "confidence level",
                        "置信度"]),
        ("confidence_basis", ["confidence basis", "rationale", "justification", "reason", "explanation", "reasoning", "basis",
                              "why", "confidence rationale", "依据", "理由"]),
        ("question_id", ["question id", "qid", "question"]),
        ("source", ["source", "paper", "publication", "reference", "citation", "source paper", "document", "article",
                    "source document", "来源"]),
        ("doc", ["file", "source file", "doc", "document name", "filename", "material"]),
        ("page", ["page", "page number", "pageno", "pages"]),
        ("locator", ["location", "locator", "position", "anchor", "evidence location", "loc", "位置", "定位"]),
        ("quote", ["quote", "evidence quote", "quote text", "quoted text", "snippet", "excerpt", "span", "evidence text", "supporting text", "passage", "原文"]),
        ("notes", ["notes", "note", "comment", "comments", "remarks", "备注"]),
        ("check_status", ["status", "check", "check status", "verification status", "validation", "validation status"]),
        ("triple", ["triple", "spo", "triplet"]),
        ("provenance", ["provenance", "prov"]),
        ("pubinfo", ["pubinfo", "publication info", "publication information", "publicationinfo"]),
        ("head", ["head"]),
        ("np_assertion", ["assertion graph"]),
        ("warnings", ["warnings", "issues", "flags", "problems", "checks"]),
        ("uncertainty", ["uncertainty", "uncertainties", "caveats", "caveat", "limitations", "limitation", "open questions",
                         "uncertainty note", "uncertainty notes", "不确定性", "不确定"]),
        ("conflicts_with", ["conflicts with", "contradicts", "conflicting", "conflict"]),
        ("duplicates", ["duplicates", "duplicate of", "aliases", "merged"]),
        ("version", ["version", "source version"]),
    ]),
    "evidence": collections.OrderedDict([
        ("quote", ["quote", "text", "snippet", "excerpt", "span", "passage", "sentence", "content", "evidence text",
                   "evidence", "supporting text", "原文"]),
        ("doc", ["file", "document", "doc", "source", "source file", "filename", "material", "paper"]),
        ("page", ["page", "page number", "pageno", "pg"]),
        ("paragraph", ["paragraph", "para", "paragraph index", "paragraph number", "para no", "paragraph id"]),
        ("sentence", ["sentence", "sentence index", "sentence number"]),
        ("section", ["section", "heading", "section title"]),
        ("locator", ["locator", "location", "loc", "position", "anchor", "pointer", "ref", "span id", "uri", "id",
                     "位置", "定位"]),
        ("char_start", ["start", "char start", "offset", "begin", "start char", "start offset"]),
        ("char_end", ["end", "char end", "end char", "end offset"]),
        ("role", ["role", "type", "function", "purpose", "relation", "evidence role", "kind", "support type", "作用"]),
        ("note", ["note", "explanation", "rationale", "why", "comment", "reason", "notes", "说明"]),
        ("occurrence", ["occurrence", "occurrence index", "instance"]),
        ("table", ["table", "table id"]),
        ("row", ["row", "row index"]),
        ("col", ["column", "col", "column index"]),
        ("header", ["header", "column header", "header text"]),
        ("cell", ["cell", "cell id"]),
        ("verified", ["verified", "check", "status", "match", "matched", "verification"]),
        ("context", ["context", "context before", "surrounding", "surrounding text"]),
        ("evidence_type", ["evidence type", "directness"]),
    ]),
    "meta": collections.OrderedDict([
        ("title", ["title", "paper title", "article title", "标题"]),
        ("authors", ["authors", "author", "creators", "creator", "author list", "作者"]),
        ("year", ["year", "publication year", "pub year", "date", "publication date", "published", "年份"]),
        ("doi", ["doi"]),
        ("arxiv", ["arxiv", "arxiv id", "arxiv identifier"]),
        ("pmid", ["pmid", "pubmed id"]),
        ("pmcid", ["pmcid"]),
        ("version", ["version", "paper version", "版本"]),
        ("journal", ["journal", "venue", "conference", "container", "publisher", "source title", "期刊"]),
        ("url", ["url", "link", "landing page"]),
        ("identifiers", ["identifiers", "ids", "identifier", "标识符"]),
        ("data_sources", ["data sources", "datasets", "data", "data availability", "code", "repositories", "data source",
                          "数据来源"]),
        ("license", ["license", "licence", "rights"]),
        ("missing", ["missing", "missing fields", "unknown fields", "缺失"]),
        ("file", ["file", "filename", "source file", "path"]),
        ("sha256", ["sha256", "checksum", "hash"]),
        ("pages", ["pages", "page count", "num pages"]),
    ]),
    "answer": collections.OrderedDict([
        ("question_id", ["question id", "qid", "id", "question number", "q id", "问题编号"]),
        ("question", ["question", "query", "prompt", "问题"]),
        ("answer", ["answer", "response", "value", "result", "text", "conclusion", "reply", "答案"]),
        ("status", ["status", "answer status", "answerability", "state", "状态"]),
        ("evidence", ["evidence", "evidences", "citations", "quotes", "supporting evidence", "support", "证据"]),
        ("assertion_ids", ["assertion ids", "claim ids", "supporting assertions", "assertions", "claims", "nanopubs"]),
        ("confidence", ["confidence", "score", "certainty"]),
        ("rationale", ["rationale", "reasoning", "explanation", "justification", "basis", "why"]),
        ("notes", ["notes", "note", "comment", "remarks"]),
        ("locator", ["location", "locator", "position"]),
        ("page", ["page", "page number"]),
        ("quote", ["quote", "evidence quote", "quote text", "snippet", "excerpt", "evidence text"]),
    ]),
    "doc": collections.OrderedDict([
        ("file", ["file", "name", "filename", "path", "document", "source"]),
        ("sha256", ["sha256", "checksum", "hash"]),
        ("pages", ["pages", "page count"]),
        ("kind", ["kind", "type", "format"]),
        ("backend", ["backend", "parser", "extractor"]),
        ("text_layer", ["text layer", "readable", "readability"]),
        ("issues", ["issues", "problems", "warnings"]),
        ("metadata", ["metadata", "meta", "bibliographic"]),
        ("title", ["title"]), ("authors", ["authors", "author"]), ("year", ["year"]), ("doi", ["doi"]),
        ("version", ["version"]),
    ]),
}


def match_concept(name, desc, table):
    """Best concept for a field name within a synonym table -> (concept, score)."""
    toks = name_tokens(name)
    joined = " ".join(toks)
    compact = "".join(toks)
    best, best_sc = None, 0
    for concept, syns in SYN[table].items():
        for syn in syns:
            st = syn.split()
            sc = 0
            if joined == syn or compact == syn.replace(" ", ""):
                sc = 10 + len(st)
            elif st and all(any(t == s or t == s + "s" or s == t + "s" for t in toks) for s in st):
                sc = 5 + len(st) - 0.5 * max(0, len(toks) - len(st))
            if sc > best_sc:
                best, best_sc = concept, sc
    if best is None and desc:
        dl = desc.lower()
        for concept, syns in SYN[table].items():
            for syn in syns:
                if len(syn) >= 5 and re.search(r"\b%s\b" % re.escape(syn), dl):
                    return concept, 1
    return best, best_sc


# ---- enum mapping -------------------------------------------------------------------------
ENUM_SYNONYMS = {
    "success": ["success", "succeeded", "completed", "complete", "done", "ok", "finished", "full"],
    "partial": ["partial", "partially_completed", "partial_success", "incomplete", "partially"],
    "failed": ["failed", "failure", "error", "fail", "failed_run"],
    "cannot_determine": ["cannot_determine", "undetermined", "unknown", "indeterminate", "unable_to_determine", "not_determinable",
                         "insufficient", "inconclusive"],
    "refused": ["refused", "declined", "rejected", "refuse"],
    "positive": ["positive", "affirmative", "asserted", "true", "yes", "affirmed"],
    "negative": ["negative", "negated", "false", "no", "denied"],
    "asserted": ["asserted", "certain", "definite", "factual", "high", "stated"],
    "hedged": ["hedged", "uncertain", "tentative", "possible", "probable", "medium", "speculative_hedged", "suggestive"],
    "speculative": ["speculative", "hypothesis", "hypothetical", "low", "conjecture"],
    "direct_observation": ["direct_observation", "direct", "observation", "observed", "measured", "result", "empirical",
                           "experimental", "reported_result", "direct_evidence", "explicit"],
    "author_interpretation": ["author_interpretation", "interpretation", "author_claim", "claim", "discussion", "authors_claim",
                              "conclusion", "interpretive"],
    "inference": ["inference", "inferred", "derived", "indirect", "calculation", "computed", "implied", "indirect_evidence",
                  "implicit", "reasoning"],
    "conflicting": ["conflicting", "conflict", "contradictory", "contradiction", "disputed", "inconsistent"],
    "not_reported": ["not_reported", "notreported", "unreported", "missing", "absent", "not_found", "not_stated",
                     "not_mentioned", "no_evidence", "nr", "not_available"],
    "unreadable": ["unreadable", "illegible", "unavailable", "cannot_read", "inaccessible", "unparseable"],
    "supported": ["supported", "support", "supports", "entailed", "true", "correct", "confirmed", "verified", "yes"],
    "partially_supported": ["partially_supported", "partial", "partly_supported", "mixed", "partially_correct"],
    "contradicted": ["contradicted", "refuted", "false", "incorrect", "contradicts", "not_supported", "unsupported", "no"],
    "answered": ["answered", "answer", "complete", "resolved", "found"],
}


def enum_match(value, enum):
    if enum is None or value is None:
        return value
    if value in enum:
        return value
    sv = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    for e in enum:
        if str(e).lower().replace("-", "_").replace(" ", "_") == sv:
            return e
    alts = ENUM_SYNONYMS.get(sv, [sv])
    for alt in alts:
        for e in enum:
            if str(e).lower().replace("-", "_").replace(" ", "_") == alt:
                return e
    for canon, syns in ENUM_SYNONYMS.items():
        if sv in syns:
            for e in enum:
                el = str(e).lower().replace("-", "_").replace(" ", "_")
                if el == canon or el in syns:
                    return e
    return value


# ---- coercion ------------------------------------------------------------------------------
def coerce(value, f, issues=None, path=""):
    if value is None or f is None:
        return value
    t = f.get("type") or "any"
    try:
        if t == "string":
            if isinstance(value, list):
                value = "; ".join(json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v) for v in value)
            elif isinstance(value, dict):
                value = json.dumps(value, ensure_ascii=False)
            elif isinstance(value, bool):
                value = "true" if value else "false"
            elif not isinstance(value, str):
                value = str(value)
        elif t == "integer":
            if isinstance(value, bool):
                value = int(value)
            elif isinstance(value, (int, float)):
                value = int(value)
            elif isinstance(value, str) and re.match(r"^-?\d+$", value.strip()):
                value = int(value.strip())
            elif isinstance(value, list):
                value = len(value) if re.search(r"count|number|num|total", f["name"], re.I) else value
        elif t == "number":
            if isinstance(value, bool):
                value = float(value)
            elif isinstance(value, str):
                m = re.match(r"^\s*[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?\s*$", value)
                if m:
                    value = float(value)
                else:
                    conf_map = {"high": 0.9, "medium": 0.6, "low": 0.3}
                    if value.lower() in conf_map and re.search(r"confidence|certainty|score", f["name"], re.I):
                        value = conf_map[value.lower()]
        elif t == "boolean":
            if isinstance(value, str):
                v = value.strip().lower()
                if v in ("true", "yes", "1", "negative", "negated"):
                    value = True
                elif v in ("false", "no", "0", "positive", "affirmative"):
                    value = False
        elif t == "array":
            if not isinstance(value, list):
                value = [value]
        elif t == "object":
            if isinstance(value, str):
                value = {"text": value}
    except (TypeError, ValueError):
        pass
    if f.get("enum"):
        value = enum_match(value, f["enum"])
    return value


def type_ok(value, f):
    types = f.get("types") or [f.get("type") or "any"]
    if "any" in types:
        return True
    for t in types:
        if t == "null" and value is None:
            return True
        if t == "string" and isinstance(value, str):
            return True
        if t == "integer" and isinstance(value, int) and not isinstance(value, bool):
            return True
        if t == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
            return True
        if t == "boolean" and isinstance(value, bool):
            return True
        if t == "array" and isinstance(value, list):
            return True
        if t == "object" and isinstance(value, dict):
            return True
    return False


# ---- validation -----------------------------------------------------------------------------
def validate_against(value, f, path, issues, sample=50):
    if f is None:
        return
    if value is None:
        if f.get("required") and "null" not in (f.get("types") or []):
            if f.get("origin") == "example" and (path or "/").count("/") > 1:
                # example-style contracts do not say whether a nested value may be null (e.g. page of a CSV cell,
                # answer of a not-reported question): reported, but not counted as a contract violation
                issues.append({"path": path, "code": "null_value", "severity": "warn",
                               "message": "field is null (no value in the materials or not applicable)"})
            else:
                issues.append({"path": path or "/", "code": "null_required", "severity": "error",
                               "message": "required field is null/unfilled"})
        return
    if not type_ok(value, f):
        issues.append({"path": path or "/", "code": "type_mismatch", "severity": "error",
                       "message": "expected %s, got %s" % ("|".join(f.get("types") or [f["type"]]), type(value).__name__)})
        return
    if f.get("enum") and value not in f["enum"]:
        issues.append({"path": path, "code": "enum_violation", "severity": "error",
                       "message": "value %r not in %s" % (value, f["enum"])})
    if isinstance(value, dict) and f.get("children") is not None:
        names = [c["name"] for c in f["children"]]
        for c in f["children"]:
            p = path + "/" + c["name"]
            if c["name"] not in value:
                if c.get("required"):
                    issues.append({"path": p, "code": "missing_field", "severity": "error", "message": "required field missing"})
                continue
            validate_against(value[c["name"]], c, p, issues, sample)
        if f.get("additional") is False:
            for k in value:
                if k not in names:
                    issues.append({"path": path + "/" + k, "code": "additional_property", "severity": "error",
                                   "message": "field not allowed by the contract (additionalProperties: false)"})
    if isinstance(value, list) and f.get("item") is not None:
        for i, v in enumerate(value[:sample]):
            validate_against(v, f["item"], "%s/%d" % (path, i), issues, sample)
        if f.get("min_items") and len(value) < f["min_items"]:
            issues.append({"path": path, "code": "min_items", "severity": "error",
                           "message": "needs at least %s items, has %d" % (f["min_items"], len(value))})
        if f.get("required") and not value:
            issues.append({"path": path, "code": "empty_array", "severity": "warn", "message": "required list is empty"})


# =============================================================================
#  RECORDS: vocabulary, input parsing, stable IDs, checks, duplicates/conflicts
# =============================================================================
# relation vocabulary: key -> (family, negative, closeMatch notes)
REL_VOCAB = collections.OrderedDict([
    ("causes", ("causal", False, "biolink:causes; RO:0002411 causally upstream of")),
    ("contributes_to", ("causal", False, "biolink:contributes_to")),
    ("increases", ("causal", False, "biolink:affects + object_direction_qualifier=increased; RO:0002213")),
    ("decreases", ("causal", False, "biolink:affects + object_direction_qualifier=decreased; RO:0002212")),
    ("inhibits", ("causal", False, "biolink:affects (decreased activity); RO:0002212 negatively regulates")),
    ("activates", ("causal", False, "biolink:affects (increased activity); RO:0002213 positively regulates")),
    ("prevents", ("causal", False, "biolink:affects (decreased occurrence)")),
    ("improves", ("causal", False, "biolink:affects (direction defined by the metric)")),
    ("worsens", ("causal", False, "biolink:affects (direction defined by the metric)")),
    ("regulates", ("causal", False, "biolink:regulates")),
    ("treats", ("causal", False, "biolink:treats")),
    ("associated_with", ("associative", False, "biolink:associated_with")),
    ("correlated_with", ("associative", False, "biolink:correlated_with; RO:0002610")),
    ("positively_correlated_with", ("associative", False, "biolink:positively_correlated_with")),
    ("negatively_correlated_with", ("associative", False, "biolink:negatively_correlated_with")),
    ("not_associated_with", ("associative", True, "negated biolink:associated_with (no association observed)")),
    ("predicts", ("associative", False, "biolink:associated_with (predictive)")),
    ("higher_than", ("comparative", False, "comparison of a metric between groups")),
    ("lower_than", ("comparative", False, "comparison of a metric between groups")),
    ("outperforms", ("comparative", False, "comparison on a stated metric")),
    ("no_significant_difference", ("comparative", True, "observed non-significance; NOT equivalence")),
    ("equivalent_to", ("comparative", False, "demonstrated equivalence / non-inferiority (needs equivalence test)")),
    ("similar_to", ("comparative", False, "qualitative similarity")),
    ("has_value", ("measurement", False, "biolink:has_attribute (quantitative value)")),
    ("has_property", ("measurement", False, "biolink:has_attribute")),
    ("part_of", ("structural", False, "biolink:part_of; BFO:0000050")),
    ("has_part", ("structural", False, "biolink:has_part; BFO:0000051")),
    ("located_in", ("structural", False, "biolink:located_in; RO:0001025")),
    ("expressed_in", ("structural", False, "biolink:expressed_in; RO:0002206")),
    ("interacts_with", ("molecular", False, "biolink:interacts_with; RO:0002434")),
    ("binds", ("molecular", False, "biolink:physically_interacts_with")),
    ("produces", ("molecular", False, "biolink:produces")),
    ("derived_from", ("provenance", False, "biolink:derives_from")),
    ("uses", ("method", False, "uses a method / resource")),
    ("is_a", ("taxonomic", False, "biolink:subclass_of / rdf:type")),
    ("same_as", ("identity", False, "biolink:same_as")),
    ("precedes", ("temporal", False, "biolink:precedes")),
    ("related_to", ("general", False, "biolink:related_to (fallback when nothing else fits)")),
])
REL_ALIASES = {
    "cause": "causes", "caused": "causes", "leads_to": "causes", "lead_to": "causes", "results_in": "causes", "induces": "causes",
    "contributes": "contributes_to", "increase": "increases", "increased": "increases", "raises": "increases",
    "elevates": "increases", "upregulates": "increases", "enhances": "increases", "promotes": "increases",
    "decrease": "decreases", "decreased": "decreases", "reduces": "decreases", "reduced": "decreases", "lowers": "decreases",
    "downregulates": "decreases", "diminishes": "decreases", "suppresses": "inhibits", "blocks": "inhibits",
    "inhibit": "inhibits", "activate": "activates", "stimulates": "activates", "prevent": "prevents", "protects_against": "prevents",
    "improve": "improves", "worsen": "worsens", "regulate": "regulates", "treat": "treats",
    "associated": "associated_with", "is_associated_with": "associated_with", "association": "associated_with",
    "linked_to": "associated_with", "related": "related_to", "correlates_with": "correlated_with",
    "correlated": "correlated_with", "positively_correlated": "positively_correlated_with",
    "negatively_correlated": "negatively_correlated_with", "inversely_correlated_with": "negatively_correlated_with",
    "not_associated": "not_associated_with", "no_association": "not_associated_with", "predictive_of": "predicts",
    "greater_than": "higher_than", "more_than": "higher_than", "exceeds": "higher_than", "less_than": "lower_than",
    "smaller_than": "lower_than", "better_than": "outperforms", "superior_to": "outperforms",
    "not_significantly_different": "no_significant_difference", "no_difference": "no_significant_difference",
    "not_different_from": "no_significant_difference", "equivalent": "equivalent_to", "non_inferior_to": "equivalent_to",
    "similar": "similar_to", "has_measurement": "has_value", "measured_as": "has_value", "equals": "has_value", "value": "has_value",
    "has_attribute": "has_property", "partof": "part_of", "contains": "has_part", "located": "located_in",
    "interacts": "interacts_with", "bind": "binds", "produce": "produces", "derives_from": "derived_from",
    "uses_method": "uses", "used": "uses", "instance_of": "is_a", "type_of": "is_a", "subclass_of": "is_a",
    "identical_to": "same_as",
}
# passive / inverse forms: stored with the canonical relation and subject/object swapped
REL_INVERSE_ALIASES = {
    "caused_by": "causes", "is_caused_by": "causes", "due_to": "causes", "result_of": "causes", "results_from": "causes",
    "induced_by": "causes", "increased_by": "increases", "decreased_by": "decreases", "reduced_by": "decreases",
    "inhibited_by": "inhibits", "suppressed_by": "inhibits", "activated_by": "activates", "regulated_by": "regulates",
    "treated_by": "treats", "prevented_by": "prevents", "produced_by": "produces", "outperformed_by": "outperforms",
    "contained_in": "part_of", "included_in": "part_of", "predicted_by": "predicts", "used_by": "uses", "preceded_by": "precedes",
}
EVIDENCE_TYPES = ("direct_observation", "author_interpretation", "inference", "conflicting", "not_reported", "unreadable")
EVTYPE_ALIASES = {"direct": "direct_observation", "observation": "direct_observation", "observed": "direct_observation",
                  "result": "direct_observation", "measured": "direct_observation", "empirical": "direct_observation",
                  "interpretation": "author_interpretation", "author_claim": "author_interpretation",
                  "discussion": "author_interpretation", "authors_interpretation": "author_interpretation",
                  "inferred": "inference", "derived": "inference", "calculation": "inference", "indirect": "inference",
                  "conflict": "conflicting", "contradictory": "conflicting", "notreported": "not_reported",
                  "unreported": "not_reported", "missing": "not_reported", "nr": "not_reported", "not_found": "not_reported",
                  "illegible": "unreadable", "unavailable": "unreadable"}
MODALITIES = ("asserted", "hedged", "speculative")
VERDICTS = ("supported", "partially_supported", "contradicted", "not_reported", "cannot_determine")
EV_ROLES = ("supports", "qualifies", "antecedent", "header", "row_label", "value", "continuation", "definition", "method",
            "contradicts", "context")
QUAL_KEYS = ("metric", "value", "unit", "sample", "time", "group", "baseline", "condition", "direction", "statistic",
             "population", "dataset", "location", "dose", "method")
ANSWER_STATUSES = ("answered", "not_reported", "cannot_determine", "conflicting", "unreadable")
GENERIC_SUBJECTS = set("it they this these that those we results result the study study the method method the model model "
                       "the approach approach the authors authors data findings effect it was".split())


def norm_relation(r):
    rel, msg, _inv = norm_relation_ex(r)
    return rel, msg


def norm_relation_ex(r):
    """-> (relation, message, inverse). inverse=True means subject and object must be swapped."""
    if r is None:
        return None, None, False
    raw = str(r).strip()
    k = re.sub(r"[^a-z0-9]+", "_", raw.lower()).strip("_")
    if k in REL_VOCAB:
        return k, None, False
    if k in REL_ALIASES:
        return REL_ALIASES[k], None, False
    if k in REL_INVERSE_ALIASES:
        return REL_INVERSE_ALIASES[k], None, True
    if re.search(r"(?:^|_)(?:by|of|from|not|no|non|un)(?:_|$)", k) or k.startswith(("not", "no_", "non", "un")):
        # passive, inverse or negated wording: a near-miss spelling could reverse the meaning, so no fuzzy guess
        return None, "relation '%s' is not in the controlled vocabulary and was not guessed (passive/negated form); " \
                     "use a listed relation, swap subject/object or set polarity (see `nanopub.py vocab`)" % raw, False
    close = difflib.get_close_matches(k, list(REL_VOCAB) + list(REL_ALIASES), n=2, cutoff=0.85)
    if close:
        c = REL_ALIASES.get(close[0], close[0])
        return c, "relation '%s' normalised to '%s'" % (raw, c), False
    return None, "relation '%s' is not in the controlled vocabulary (see `nanopub.py vocab`)" % raw, False


def norm_choice(v, allowed, aliases=None, default=None):
    if v is None or v == "":
        return default
    k = re.sub(r"[^a-z0-9]+", "_", str(v).lower()).strip("_")
    if k in allowed:
        return k
    if aliases and k in aliases:
        return aliases[k]
    return None


# ---- input parsing ----------------------------------------------------------------------
def parse_input_records(text):
    """JSON array/object, JSON Lines or fenced blocks -> ([(lineno, obj)], [errors])"""
    t = (text or "").strip()
    errs, recs = [], []
    if not t:
        return recs, ["no input received (pipe JSON Lines on stdin or use --file)"]
    t = re.sub(r"^```(?:json|jsonl)?\s*|\s*```$", "", t, flags=re.M).strip()
    try:
        obj = json.loads(t)
        if isinstance(obj, list):
            return [(i + 1, o) for i, o in enumerate(obj)], errs
        if isinstance(obj, dict):
            for key in ("assertions", "records", "items", "claims", "answers"):
                if isinstance(obj.get(key), list) and len(obj) <= 3:
                    return [(i + 1, o) for i, o in enumerate(obj[key])], errs
            return [(1, obj)], errs
    except ValueError:
        pass
    for ln, line in enumerate(t.splitlines(), 1):
        s = line.strip().rstrip(",")
        if not s or s.startswith("#") or s.startswith("//"):
            continue
        try:
            recs.append((ln, json.loads(s)))
        except ValueError as e:
            errs.append("line %d: invalid JSON (%s): %s" % (ln, e, clip(s, 80)))
    return recs, errs


ASSERTION_ALIASES = {
    "label": ("id", "label", "assertion_id", "claim_id", "aid", "local_id"),
    "text": ("text", "assertion", "claim", "statement", "sentence", "assertion_text", "claim_text"),
    "subject": ("subject", "s", "subj"),
    "relation": ("relation", "predicate", "p", "rel", "relationship", "relation_type"),
    "object": ("object", "o", "obj", "target"),
    "polarity": ("polarity",),
    "negated": ("negated", "is_negated", "negation"),
    "modality": ("modality", "certainty", "hedging"),
    "evidence_type": ("evidence_type", "claim_type", "evidence_kind", "type"),
    "verdict": ("verdict", "support_status", "support"),
    "evidence": ("evidence", "evidences", "quotes", "citations", "supporting_evidence"),
    "doc": ("doc", "file", "source_file", "document"),
    "question_id": ("question_id", "qid"),
    "confidence": ("confidence", "confidence_level", "score"),
    "confidence_basis": ("confidence_basis", "rationale", "justification", "basis"),
    "notes": ("notes", "note", "comment"),
    "searched": ("searched", "search_terms", "searched_terms", "search"),
    "qualifiers": ("qualifiers", "conditions", "context_qualifiers"),
    "answer": ("answer", "response"),
    "assertion_ids": ("assertion_ids", "claims_used", "supporting_assertions"),
    "status": ("status", "answer_status"),
    "kind": ("kind", "record_type"),
}


def normalize_evidence_item(e, default_doc_name=None):
    if isinstance(e, str):
        parts = [p.strip() for p in re.split(r"\s*::\s*|\s+\|\|\s+", e)]
        if len(parts) >= 2 and (("#" in parts[0]) or re.match(r"^(?:p\d|para\d|t\d|/)", parts[0])):
            item = {"locator": parts[0], "quote": parts[1]}
            if len(parts) > 2:
                item["role"] = parts[2]
            if len(parts) > 3:
                item["note"] = parts[3]
        else:
            item = {"locator": None, "quote": e}
        e = item
    if not isinstance(e, dict):
        return None
    loc = e.get("locator") or e.get("loc") or e.get("location") or e.get("cell") or e.get("pointer")
    if loc is None and any(k in e for k in ("page", "paragraph", "para", "uid", "file")):
        loc = dict((k, e[k]) for k in ("file", "doc", "page", "paragraph", "para", "uid", "sentence") if k in e)
    quote = e.get("quote") if e.get("quote") is not None else (e.get("text") if e.get("text") is not None else e.get("snippet"))
    role = norm_choice(e.get("role"), EV_ROLES, {"support": "supports", "supporting": "supports", "evidence": "supports",
                                                  "direct": "supports", "counter": "contradicts", "counterevidence": "contradicts",
                                                  "contradiction": "contradicts", "refutes": "contradicts", "ante": "antecedent",
                                                  "coreference": "antecedent", "column_header": "header", "cell": "value",
                                                  "row": "row_label", "continued": "continuation", "defines": "definition",
                                                  "condition": "qualifies", "qualifier": "qualifies", "methods": "method"},
                       "supports")
    item = {"locator": loc, "quote": (str(quote) if quote is not None else ""), "role": role or "supports",
            "role_raw": e.get("role") if role is None else None, "note": e.get("note") or e.get("why") or e.get("explanation") or "",
            "occurrence": e.get("occurrence") if isinstance(e.get("occurrence"), int) else None}
    if isinstance(loc, str) and "#" not in loc and default_doc_name and re.match(r"^(?:p\d|para\d|t\d|/|[a-z0-9\-]+\.r\d)", loc):
        item["locator"] = default_doc_name + "#" + loc
    return item


def normalize_record(raw):
    """-> (kind, record, problems[]) ; unknown keys are preserved in record['extra'] for contract mapping"""
    probs = []
    if not isinstance(raw, dict):
        return None, None, ["record is not a JSON object"]
    used = set()

    def pick(name):
        for k in ASSERTION_ALIASES[name]:
            if k in raw and raw[k] not in (None, ""):
                used.add(k)
                return raw[k]
        for k in ASSERTION_ALIASES[name]:
            if k in raw:
                used.add(k)
        return None
    kind = str(pick("kind") or "").lower()
    answer = pick("answer")
    qid = pick("question_id")
    if not kind:
        kind = "answer" if (answer is not None and pick("subject") is None) else "assertion"
        used.discard("subject")
    rec = {"label": None, "extra": {}}
    lab = pick("label")
    rec["label"] = str(lab).strip() if lab not in (None, "") else None
    rec["question_id"] = str(qid).strip() if qid not in (None, "") else None
    rec["doc"] = pick("doc")
    rec["confidence"] = pick("confidence")
    rec["confidence_basis"] = pick("confidence_basis") or ""
    rec["notes"] = pick("notes") or ""
    ev = pick("evidence")
    evl = ev if isinstance(ev, list) else ([ev] if ev not in (None, "") else [])
    rec["evidence_raw"] = evl
    if kind == "answer":
        rec["answer"] = answer
        st = pick("status")
        rec["status"] = norm_choice(st, ANSWER_STATUSES, {"ok": "answered", "complete": "answered", "unknown": "cannot_determine",
                                                          "undetermined": "cannot_determine", "nr": "not_reported",
                                                          "missing": "not_reported", "conflict": "conflicting"}, "answered")
        if st not in (None, "") and rec["status"] is None:
            probs.append(("reject", "bad_status", "answer status %r not in %s" % (st, "/".join(ANSWER_STATUSES))))
        aids = pick("assertion_ids") or []
        rec["assertion_ids"] = [str(x) for x in (aids if isinstance(aids, list) else [aids])]
        rec["evidence_type"] = norm_choice(pick("evidence_type"), EVIDENCE_TYPES, EVTYPE_ALIASES, None)
        rec["searched"] = pick("searched") or []
    else:
        rec["text"] = str(pick("text") or "").strip()
        rec["subject"] = str(pick("subject") or "").strip()
        rec["object"] = str(pick("object") or "").strip()
        rel_raw = pick("relation")
        rec["relation_raw"] = str(rel_raw).strip() if rel_raw is not None else ""
        rel, msg, inverse = norm_relation_ex(rel_raw) if rel_raw not in (None, "") else (None, None, False)
        rec["relation"] = rel or ("related_to" if rel_raw else None)
        if msg:
            probs.append(("warn", "relation_vocab", msg + ("" if rel else "; exported as related_to")))
        if inverse:
            rec["subject"], rec["object"] = rec["object"], rec["subject"]
            probs.append(("info", "relation_inverted", "relation '%s' stored as '%s' with subject and object swapped "
                          "(subject='%s', object='%s')" % (rel_raw, rel, clip(rec["subject"], 40), clip(rec["object"], 40))))
        pol = pick("polarity")
        neg = pick("negated")
        if neg is not None and pol is None:
            pol = "negative" if (neg is True or str(neg).lower() in ("true", "yes", "1")) else "positive"
        rec["polarity"] = norm_choice(pol, ("positive", "negative"), {"affirmative": "positive", "negated": "negative",
                                                                      "true": "positive", "false": "negative"}, "positive")
        if pol not in (None, "") and rec["polarity"] is None:
            probs.append(("reject", "bad_polarity", "polarity %r must be positive or negative" % pol))
        mod = pick("modality")
        rec["modality"] = norm_choice(mod, MODALITIES, {"certain": "asserted", "definite": "asserted", "high": "asserted",
                                                        "uncertain": "hedged", "tentative": "hedged", "medium": "hedged",
                                                        "possible": "hedged", "hypothesis": "speculative", "low": "speculative"},
                                      "asserted")
        if mod not in (None, "") and rec["modality"] is None:
            probs.append(("reject", "bad_modality", "modality %r not in %s" % (mod, "/".join(MODALITIES))))
        et = pick("evidence_type")
        rec["evidence_type"] = norm_choice(et, EVIDENCE_TYPES, EVTYPE_ALIASES, "direct_observation")
        if et not in (None, "") and rec["evidence_type"] is None:
            probs.append(("reject", "bad_evidence_type", "evidence_type %r not in %s" % (et, "/".join(EVIDENCE_TYPES))))
        vd = pick("verdict")
        rec["verdict"] = norm_choice(vd, VERDICTS, {"true": "supported", "false": "contradicted", "partial": "partially_supported",
                                                    "refuted": "contradicted", "unknown": "cannot_determine"}, None)
        q = pick("qualifiers")
        quals = dict(q) if isinstance(q, dict) else {}
        for k in QUAL_KEYS:
            if k in raw and k not in quals and raw[k] not in (None, ""):
                quals[k] = raw[k]
                used.add(k)
        rec["qualifiers"] = dict((k, (v if isinstance(v, (str, int, float, bool)) else json.dumps(v, ensure_ascii=False)))
                                 for k, v in quals.items() if v not in (None, ""))
        rec["searched"] = pick("searched") or []
    for k, v in raw.items():
        if k not in used:
            rec["extra"][k] = v
    return kind, rec, probs


# ---- stable identifiers ---------------------------------------------------------------------
def prop_key(rec):
    q = rec.get("qualifiers") or {}
    parts = [norm_key(rec.get("subject")), rec.get("relation") or "", norm_key(rec.get("object")),
             norm_key(q.get("group")), norm_key(q.get("metric")), norm_key(q.get("condition")), norm_key(q.get("time")),
             norm_key(q.get("baseline"))]
    return "|".join(parts)


def value_key(rec):
    q = rec.get("qualifiers") or {}
    nums = sorted(str(round(n["value"], 9)) + (n["unit"] or "") for n in parse_numbers(str(q.get("value") or "")))
    if not nums:
        nums = sorted(str(round(n["value"], 9)) + (n["unit"] or "") for n in parse_numbers(rec.get("text") or ""))
    return ",".join(nums) + "|" + (rec.get("polarity") or "positive") + "|" + (rec.get("modality") or "")


def assertion_id(rec, doc_key):
    if rec.get("evidence_type") in ("not_reported", "unreadable") and not rec.get("subject"):
        return "A_" + b32id("NR|" + doc_key + "|" + norm_key(rec.get("text")))
    return "A_" + b32id(doc_key + "|" + prop_key(rec) + "|" + value_key(rec))


def evidence_id(ev):
    return "E_" + b32id("%s|%s" % (ev.get("locator") or "", match_form(ev.get("quote") or "")[0]), 8)


# ---- checks -----------------------------------------------------------------------------------
class Checker(object):
    def __init__(self, idx, state):
        self.idx = idx
        self.state = state
        names = set()

        def walk(f):
            if not f:
                return
            for c in f.get("children") or []:
                names.add(c["name"].lower())
                walk(c)
                if c.get("item"):
                    walk(c["item"])
        walk(state.get("contract"))
        self.reserved = names | set(["case_id", "status", "result", "assertions", "answers", "evidence", "metadata", "null", "none"])

    def default_doc(self, rec):
        d = self.idx.find_doc(rec.get("doc")) if rec.get("doc") else None
        if d is None and len(self.idx.docs) == 1:
            d = self.idx.docs[0]
        return d

    def resolve_evidence(self, rec, ev, out):
        """Locate one evidence fragment; mutates ev with resolved fields; appends findings to out."""
        idx = self.idx
        ddoc = self.default_doc(rec)
        q = (ev.get("quote") or "").strip()
        loc = ev.get("locator")
        if (loc is None or (isinstance(loc, str) and not loc.strip())) and not q:
            out.append(("reject", "empty_evidence", "evidence item has neither locator nor quote"))
            ev["resolved"] = False
            return
        parsed = idx.parse_locator(loc, ddoc) if loc not in (None, "") else None
        doc = parsed["doc"] if parsed and parsed["doc"] else ddoc
        unit = None
        if parsed and not parsed["error"] and parsed["uid"]:
            unit = idx.unit(doc["key"], parsed["uid"])
        if parsed and parsed["error"]:
            if not q:
                out.append(("reject", "bad_locator", "%s (no quote given to recover it)" % parsed["error"]))
                ev["resolved"] = False
                return
            out.append(("info", "locator_unusable", parsed["error"] + "; trying to locate the quote instead"))
            parsed = None
        if not q:
            if unit is not None and unit["kind"] in ("cell", "field"):
                q = unit["text"]
                ev["quote"] = q
            elif unit is not None:
                out.append(("reject", "quote_missing", "give the minimal quote from %s (the unit has %d words)"
                            % (idx.locator(doc, unit), len(unit["text"].split()))))
                ev["resolved"] = False
                return
            else:
                out.append(("reject", "quote_missing", "evidence needs a quote"))
                ev["resolved"] = False
                return
        hits = []
        if unit is not None:
            hits = idx.locate(q, doc, uid=unit["uid"])
            if not hits:
                nb = idx.unit(doc["key"], unit.get("cont_to")) if unit.get("cont_to") else idx.neighbor(doc, unit, 1)
                if nb is not None:
                    comb = unit["mf"] + " " + nb["mf"]
                    qq = match_form(q)[0]
                    k = comb.find(qq)
                    if k != -1 and k < len(unit["mf"]) < k + len(qq):
                        hits = [{"doc": doc, "uids": [unit["uid"], nb["uid"]], "start": None, "end": None, "text": q, "cross": True}]
        if not hits and parsed and parsed["page"] is not None and unit is None:
            hits = idx.locate(q, doc, page=parsed["page"])
            if not hits:  # quote across a page break
                hits = [h for h in idx.locate(q, doc) if self._page_of(doc, h) in (parsed["page"], parsed["page"] + 1)]
        all_doc_hits = idx.locate(q, doc) if doc is not None else []
        all_hits = all_doc_hits if all_doc_hits else ([] if parsed and parsed.get("doc") else idx.locate(q, None))
        if not hits:
            if len(all_hits) == 1:
                h = all_hits[0]
                newloc = idx.locator(h["doc"], idx.unit(h["doc"]["key"], h["uids"][0]))
                out.append(("warn", "locator_corrected", "quote not at %s; found once at %s (locator corrected)"
                            % (self._loc_str(loc), newloc)))
                hits = [h]
            elif len(all_hits) > 1 and ev.get("occurrence") and 1 <= ev["occurrence"] <= len(all_hits):
                hits = [all_hits[ev["occurrence"] - 1]]          # explicit occurrence index (document order)
                out.append(("info", "occurrence_used", "quote occurs %d times; occurrence %d chosen as requested"
                            % (len(all_hits), ev["occurrence"])))
            elif len(all_hits) > 1:
                cands = ", ".join(idx.locator(h["doc"], idx.unit(h["doc"]["key"], h["uids"][0])) for h in all_hits[:6])
                out.append(("reject", "ambiguous_quote", "quote occurs %d times (%s); give the locator of the intended "
                            "occurrence or a longer quote" % (len(all_hits), cands)))
                ev["resolved"] = False
                return
            else:
                fz = idx.fuzzy(q, doc) if doc is not None else idx.fuzzy(q)
                cosmetic = False
                if fz:
                    span0 = fz[0][3]
                    cosmetic = (sorted(round(n["value"], 9) for n in parse_numbers(q)) ==
                                sorted(round(n["value"], 9) for n in parse_numbers(span0)) and
                                bool(CUE_RX["negation"].search(q)) == bool(CUE_RX["negation"].search(span0)) and
                                bool(CUE_RX["hedge"].search(q)) == bool(CUE_RX["hedge"].search(span0)))
                if fz and cosmetic and fz[0][0] >= 0.97 and abs(len(fz[0][3]) - len(q)) <= max(3, 0.05 * len(q)):
                    sim, d2, u2, span = fz[0]
                    out.append(("warn", "quote_corrected", "quote differs slightly from the source (similarity %.2f); "
                                "replaced by the exact source text" % sim))
                    ev["quote_submitted"] = q
                    q = span
                    ev["quote"] = span
                    hits = idx.locate(span, d2, uid=u2["uid"]) or [{"doc": d2, "uids": [u2["uid"]], "start": None, "end": None,
                                                                    "text": span, "cross": False}]
                else:
                    sug = ""
                    if fz and fz[0][0] >= 0.6:
                        sug = " Closest source text (similarity %.2f%s) at %s: \"%s\"" % (
                            fz[0][0], "" if cosmetic else "; numbers, negation or hedging differ, so it was not auto-corrected",
                            idx.locator(fz[0][1], fz[0][2]), clip(fz[0][3], 160))
                    out.append(("reject", "quote_not_found", "quote not found in the materials (misquote or paraphrase)." + sug))
                    ev["resolved"] = False
                    return
        h = hits[0]
        if len(hits) > 1 and ev.get("occurrence") and 1 <= ev["occurrence"] <= len(hits):
            h = hits[ev["occurrence"] - 1]                       # repeated within the cited unit
        hdoc = h["doc"]
        u0 = idx.unit(hdoc["key"], h["uids"][0])
        ev["doc"] = hdoc["name"]
        ev["doc_key"] = hdoc["key"]
        ev["uid"] = u0["uid"]
        ev["uids"] = h["uids"]
        ev["page"] = u0.get("page")
        ev["paragraph"] = u0.get("para")
        ev["kind"] = u0["kind"]
        ev["cross_unit"] = bool(h.get("cross"))
        if u0.get("table"):
            ev["table"] = u0["table"]
        if u0.get("pointer"):
            ev["pointer"] = u0["pointer"]
        if u0.get("ocr"):
            ev["ocr"] = True
            ev["ocr_conf"] = u0.get("conf")
            out.append(("warn", "ocr_source", "evidence comes from OCR text (confidence %s); verify against the page image"
                        % (u0.get("conf"),)))
        if h.get("start") is not None:
            ev["char_start"], ev["char_end"] = h["start"], h["end"]
            sents = [k + 1 for k, (a, b) in enumerate(u0.get("sents") or []) if a < h["end"] and b > h["start"]]
            ev["sentences"] = sents
            ev["context_before"] = u0["text"][max(0, h["start"] - 50):h["start"]]
            ev["context_after"] = u0["text"][h["end"]:h["end"] + 50]
        multi = len(u0.get("sents") or []) > 1 and u0["kind"] not in ("cell", "field")
        ev["locator_resolved"] = idx.locator(hdoc, u0) + ((".s%d" % ev["sentences"][0]) if multi and ev.get("sentences") and len(ev["sentences"]) == 1 else "")
        if ev.get("cross_unit"):
            ev["locator_resolved"] = idx.locator(hdoc, u0) + "+" + h["uids"][1]
            if (idx.unit(hdoc["key"], h["uids"][1]) or {}).get("page") != u0.get("page"):
                ev["cross_page"] = True
        occ_total = len(all_doc_hits) if all_doc_hits else 1
        ev["occurrences_in_doc"] = occ_total
        if occ_total > 1:
            order = [(x["uids"][0], x.get("start")) for x in all_doc_hits]
            try:
                ev["occurrence"] = order.index((h["uids"][0], h.get("start"))) + 1
            except ValueError:
                ev["occurrence"] = None
            out.append(("info", "repeated_quote", "quote occurs %d times in %s; bound to occurrence %s at %s (context kept)"
                        % (occ_total, hdoc["name"], ev.get("occurrence"), ev["locator_resolved"])))
        sec = None
        for d2, u2 in idx.units_of(hdoc):
            if u2["uid"] == u0["uid"]:
                break
            if u2["kind"] == "heading":
                sec = u2["text"]
        ev["section"] = clip(sec, 80) if sec else None
        ev["resolved"] = True
        ev["id"] = evidence_id({"locator": ev["locator_resolved"], "quote": ev["quote"]})

    def _page_of(self, doc, hit):
        u = self.idx.unit(doc["key"], hit["uids"][0])
        return u.get("page") if u else None

    @staticmethod
    def _loc_str(loc):
        return json.dumps(loc, ensure_ascii=False) if isinstance(loc, dict) else str(loc)

    # ---------------------------------------------------------------------------------------
    def check_assertion(self, rec):
        out = []
        et = rec.get("evidence_type")
        if not rec.get("text"):
            out.append(("reject", "no_text", "assertion text is empty"))
        if et not in ("not_reported", "unreadable"):
            for f in ("subject", "relation", "object"):
                if not rec.get(f):
                    out.append(("reject", "missing_" + f, "assertion needs a %s (atomic subject-relation-object)" % f))
        lab = rec.get("label")
        if lab and lab.lower() in self.reserved:
            out.append(("reject", "id_is_field_name", "id %r equals an output field name; choose another id" % lab))
        evs = [normalize_evidence_item(e, (self.default_doc(rec) or {}).get("name")) for e in rec.get("evidence_raw") or []]
        evs = [e for e in evs if e is not None]
        rec["evidence"] = evs
        for e in evs:
            if e.get("role_raw"):
                out.append(("warn", "unknown_role", "evidence role %r not in %s; treated as supports" % (e["role_raw"], "/".join(EV_ROLES))))
        needs_ev = et in ("direct_observation", "author_interpretation", "inference", "conflicting")
        if needs_ev and not evs:
            out.append(("reject", "no_evidence", "evidence_type %s needs at least one evidence fragment" % et))
        for e in evs:
            self.resolve_evidence(rec, e, out)
        good = [e for e in evs if e.get("resolved")]
        sup_roles = ("supports", "value", "header", "row_label", "continuation", "antecedent", "definition", "qualifies", "method")
        sup = [e for e in good if e["role"] in sup_roles]
        contra = [e for e in good if e["role"] == "contradicts"]
        if needs_ev and evs and not sup and not (et == "conflicting" and contra):
            out.append(("reject", "no_supporting_evidence", "no evidence fragment with a supporting role was verified"))
        sup_text = " ".join(e["quote"] for e in sup)
        main_text = " ".join(e["quote"] for e in sup if e["role"] in ("supports", "value", "continuation"))
        doc = None
        if good:
            doc = self.idx.by_key.get(good[0]["doc_key"])
        abbrev = self.idx.abbreviations(doc) if doc else {}
        # numbers
        q = rec.get("qualifiers") or {}
        claim_nums = claim_numbers(rec.get("text") or "", rec)
        for k in ("value", "sample", "time", "statistic", "dose"):
            if q.get(k) not in (None, ""):
                claim_nums += parse_numbers(str(q[k]))
        ev_nums = parse_numbers(sup_text)
        if sup and et not in ("not_reported", "unreadable"):
            seen = set()
            for n in claim_nums:
                key = (round(n["value"], 9), n["unit"])
                if key in seen:
                    continue
                seen.add(key)
                same = [m for m in ev_nums if same_number(m["value"], n["value"])]
                if not same:
                    if et == "inference":
                        out.append(("warn", "derived_value", "value %s is not in the evidence; for an inferred value state the "
                                    "calculation in confidence_basis" % n["raw"]))
                    else:
                        out.append(("reject", "value_not_in_evidence", "value %s not found in the cited evidence (evidence numbers: %s)"
                                    % (n["raw"], ", ".join(m["raw"] for m in ev_nums[:8]) or "none")))
                    continue
                if n["unit"] and all(m["unit"] and not unit_compatible(n["unit"], m["unit"]) for m in same):
                    out.append(("reject", "unit_mismatch", "value %s: unit '%s' but the evidence has %s" % (
                        n["raw"], n["unit"], ", ".join(m["raw"] for m in same[:4]))))
        # table structure
        self.check_table_roles(good, out)
        # entities (table cells and JSON fields carry their header / row label / pointer as context)
        if sup and et not in ("not_reported", "unreadable"):
            ctx_bits = [sup_text]
            for e in sup:
                if e.get("table"):
                    ctx_bits += [str(e["table"].get("header") or ""), str(e["table"].get("row_label") or "")]
                if e.get("pointer"):
                    ctx_bits.append(re.sub(r"[/_~]+", " ", str(e["pointer"])))
            ante_text = " ".join(ctx_bits)
            missing = collections.OrderedDict()
            for role, val in (("subject", rec.get("subject")), ("object", rec.get("object")), ("group", q.get("group")),
                              ("baseline", q.get("baseline"))):
                if val and not term_present(str(val), ante_text, abbrev) and not self._numeric_entity(val):
                    missing[role] = val
            pron = any(CUE_RX["pronoun_start"].search(e["quote"]) for e in sup if e["role"] in ("supports", "value")) and \
                not any(e["role"] in ("antecedent", "definition") for e in good)
            if pron and ("subject" in missing or "object" in missing):
                who = missing.get("subject") or missing.get("object")
                out.append(("warn", "pronoun_without_antecedent", "evidence starts with a pronoun and '%s' is not named in it; "
                            "add the fragment the pronoun refers to (role antecedent)" % clip(str(who), 50)))
                missing.pop("subject", None)
                missing.pop("object", None)
            for role, val in missing.items():
                cov = term_coverage(str(val), ante_text, abbrev)
                sev = "warn" if role in ("subject", "object") and cov < 0.5 else "info"
                out.append((sev, "entity_not_in_evidence", "%s '%s' is not mentioned in the cited evidence "
                            "(add the fragment that names it, e.g. role antecedent/definition)" % (role, clip(str(val), 50))))
            if norm_key(rec.get("subject")) in GENERIC_SUBJECTS:
                out.append(("warn", "vague_subject", "subject '%s' is vague; name the entity" % rec.get("subject")))
        # minimality
        for e in sup:
            nw = len(e["quote"].split())
            ns = len(sentence_spans(e["quote"]))
            if nw > 70 or ns > 3:
                out.append(("warn", "not_minimal", "evidence %s is long (%d words, %d sentences); cite only the sentence(s) "
                            "that carry the claim" % (e.get("locator_resolved") or "", nw, ns)))
        # semantics: polarity, hedging, causality, significance, compound
        if main_text and et not in ("not_reported", "unreadable"):
            cs = cues(main_text)
            neg_rel = REL_VOCAB.get(rec.get("relation") or "", ("", False, ""))[1]
            negative = rec.get("polarity") == "negative" or neg_rel
            if cs.get("negation") and not negative and not cs.get("nonsig"):
                out.append(("warn", "polarity_check", "evidence contains negation (%s) but the assertion is positive"
                            % ", ".join(sorted(set(x.lower() for x in cs["negation"]))[:3])))
            if negative and not (cs.get("negation") or cs.get("nonsig")):
                out.append(("warn", "polarity_check", "assertion is negative but the evidence has no negation cue"))
            if cs.get("hedge") and rec.get("modality") == "asserted":
                out.append(("warn", "hedge_dropped", "evidence is hedged (%s) but modality is 'asserted'; use hedged/speculative "
                            "or cite a direct result" % ", ".join(sorted(set(x.lower() for x in cs["hedge"]))[:3])))
            fam = REL_VOCAB.get(rec.get("relation") or "", ("", False, ""))[0]
            if fam == "causal" and cs.get("association") and not cs.get("causal"):
                design = ""
                if doc and any(CUE_RX["observational"].search(u["text"]) for u in (doc.get("units") or [])[:400]):
                    design = " (the source also describes an observational design)"
                out.append(("warn", "causal_from_correlation", "relation '%s' is causal but the evidence is correlational (%s)%s; "
                            "use associated_with / correlated_with" % (rec["relation"], ", ".join(sorted(set(
                                x.lower() for x in cs["association"]))[:3]), design)))
            if rec.get("relation") in ("equivalent_to", "similar_to") and cs.get("nonsig") and not cs.get("equivalence"):
                out.append(("warn", "nonsig_as_equivalence", "evidence reports non-significance, which is not equivalence; use "
                            "no_significant_difference (and keep the p-value)"))
            if rec.get("relation") == "equivalent_to" and not cs.get("equivalence"):
                out.append(("warn", "equivalence_unsupported", "equivalent_to needs an equivalence/non-inferiority test in the evidence"))
            if rec.get("relation") == "no_significant_difference" and not cs.get("nonsig"):
                out.append(("warn", "nonsig_unsupported", "no_significant_difference but the evidence has no non-significance wording"))
            if et == "direct_observation" and cs.get("hedge") and rec.get("modality") != "asserted":
                out.append(("info", "maybe_interpretation", "hedged evidence: consider evidence_type author_interpretation"))
        if contra and et != "conflicting" and rec.get("verdict") not in ("contradicted", "partially_supported"):
            out.append(("warn", "counter_evidence", "a contradicting fragment is cited but evidence_type is not 'conflicting' "
                        "and verdict is not 'contradicted'"))
        self.check_group_values(rec, sup, out)
        self.check_compound(rec, out)
        if et == "not_reported":
            self.check_not_reported(rec, out)
        if et == "unreadable":
            self.check_unreadable(rec, good, out)
        rec["evidence"] = evs
        return out

    @staticmethod
    def _numeric_entity(val):
        return bool(re.match(r"^\s*[-+\d.,%\s]+\s*$", str(val)))

    def check_table_roles(self, good, out):
        cells = [e for e in good if e.get("table")]
        vals = [e for e in cells if e["role"] in ("value", "supports")]
        for h in [e for e in cells if e["role"] == "header"]:
            for v in vals:
                if h["table"]["id"] != v["table"]["id"]:
                    out.append(("reject", "header_other_table", "header cell %s is from another table than value cell %s"
                                % (h["locator_resolved"], v["locator_resolved"])))
                elif h["table"]["col"] != v["table"]["col"]:
                    out.append(("reject", "header_value_misaligned", "header cell %s (column %d) is not the column of value "
                                "cell %s (column %d)" % (h["locator_resolved"], h["table"]["col"], v["locator_resolved"],
                                                          v["table"]["col"])))
        for r in [e for e in cells if e["role"] == "row_label"]:
            for v in vals:
                if r["table"]["id"] == v["table"]["id"] and r["table"]["row"] != v["table"]["row"]:
                    out.append(("reject", "row_value_misaligned", "row label %s (row %d) is not the row of value cell %s (row %d)"
                                % (r["locator_resolved"], r["table"]["row"], v["locator_resolved"], v["table"]["row"])))

    def check_group_values(self, rec, sup, out):
        """Within the cited sentence, is each number closer to the assertion's group than to its baseline group?"""
        q = rec.get("qualifiers") or {}
        g, b = q.get("group"), q.get("baseline")
        if not g or not b:
            return
        nums = parse_numbers(str(q.get("value") or "")) or claim_numbers(rec.get("text") or "", rec)
        if not nums:
            return
        gk, bk = norm_key(str(g)), norm_key(str(b))
        for e in sup:
            if e.get("table"):
                rl = norm_key(e["table"].get("row_label") or "")
                hd = norm_key(e["table"].get("header") or "")
                for n in nums:
                    if any(same_number(n["value"], m["value"]) for m in parse_numbers(e["quote"])):
                        if (bk and (bk in rl or bk in hd)) and not (gk in rl or gk in hd):
                            out.append(("warn", "group_value_mismatch", "value %s sits in the '%s' row/column, not '%s'"
                                        % (n["raw"], b, g)))
                continue
            txt = e["quote"]
            ev_nums = parse_numbers(txt)
            gh, bh = _group_head(gk), _group_head(bk)
            if not gh or not bh or gh == bh:
                continue
            for n in nums:
                for m in ev_nums:
                    if not same_number(n["value"], m["value"]):
                        continue
                    side = _value_side(txt, m["start"], gh, bh)
                    if side == "baseline":
                        out.append(("warn", "group_value_mismatch", "value %s in the evidence belongs to the clause about '%s' "
                                    "(baseline), not '%s' (group); check that the value belongs to the stated group" % (n["raw"], b, g)))
                    break

    def check_compound(self, rec, out):
        t = rec.get("text") or ""
        parts = re.split(r";|,?\s+(?:and|while|whereas|but|as well as|and also)\s+|；|，而|同时|并且", t)
        parts = [p for p in parts if len(p.split()) >= 3 or (len(p) >= 4 and any(is_cjk(c) for c in p))]
        if len(parts) < 2:
            return
        verbs = re.compile(r"\b(?:increas\w*|decreas\w*|reduc\w*|improv\w*|rais\w*|lower\w*|caus\w*|show\w*|was|were|is|are|had|has|"
                           r"exhibit\w*|outperform\w*|correlat\w*|associat\w*|inhibit\w*|activat\w*|differ\w*|achiev\w*|reach\w*|"
                           r"yield\w*|led|leads)\b", re.I)
        with_pred = [p for p in parts if verbs.search(p) or parse_numbers(p)]
        nums = parse_numbers(t)
        if len(with_pred) >= 2 and (len(nums) >= 2 or len(set(verbs.findall(t))) >= 2):
            out.append(("warn", "compound_assertion", "the assertion seems to contain %d independently checkable parts; split "
                        "it if one part could be false while the other is true" % len(with_pred)))

    def check_not_reported(self, rec, out):
        terms = rec.get("searched") or []
        if isinstance(terms, str):
            terms = [t.strip() for t in re.split(r"[;,]", terms) if t.strip()]
        if not terms:
            out.append(("warn", "not_reported_unsearched", "not_reported needs the search terms you checked (field 'searched')"))
            return
        found = []
        for t in terms:
            hits = self.idx.search(str(t), top=3)
            strong = [h for h in hits if match_form(str(t))[0] in h[2]["mf"]]
            if strong:
                found.append("'%s' at %s" % (t, ", ".join(self.idx.locator(h[1], h[2]) for h in strong[:3])))
        if found:
            out.append(("warn", "not_reported_but_found", "search terms do occur in the materials (%s); confirm before "
                        "declaring not reported" % "; ".join(found)))
        rec["search_record"] = {"terms": terms, "hits": found}

    def check_unreadable(self, rec, good, out):
        pages = []
        for e in rec.get("evidence") or []:
            p = self.idx.parse_locator(e.get("locator"), self.default_doc(rec)) if e.get("locator") else None
            if p and p.get("page") and p.get("doc"):
                pages.append((p["doc"], p["page"]))
        bad = []
        for d, pg in pages:
            if pg not in (d.get("no_text_pages") or []) and pg not in (d.get("ocr_pages") or []):
                bad.append("%s p.%d" % (d["name"], pg))
        if bad:
            out.append(("warn", "unreadable_but_text", "marked unreadable, but %s has a text layer" % ", ".join(bad)))
        if not pages and not any((d.get("no_text_pages") or d.get("text_layer") == "none") for d in self.idx.docs):
            out.append(("warn", "unreadable_unlocated", "unreadable claim without the page/file that could not be read"))

    # ---------------------------------------------------------------------------------------
    def check_answer(self, rec, known_assertions):
        out = []
        qids = [qq.get("key") or qq["id"] for qq in self.state.get("questions") or []]
        if not rec.get("question_id"):
            out.append(("reject", "no_question_id", "answer needs question_id"))
        elif qids and rec["question_id"] not in qids:
            out.append(("reject", "unknown_question", "question_id %r is not one of %s" % (rec["question_id"], ", ".join(qids))))
        st = rec.get("status") or "answered"
        if st == "answered" and (rec.get("answer") in (None, "") or (isinstance(rec.get("answer"), str) and not rec["answer"].strip())):
            out.append(("reject", "empty_answer", "status answered but the answer is empty"))
        for aid in rec.get("assertion_ids") or []:
            if aid not in known_assertions:
                out.append(("reject", "dangling_assertion", "assertion_ids references unknown assertion %r" % aid))
        evs = [normalize_evidence_item(e, (self.default_doc(rec) or {}).get("name")) for e in rec.get("evidence_raw") or []]
        evs = [e for e in evs if e is not None]
        rec["evidence"] = evs
        if st == "answered" and not evs and not rec.get("assertion_ids"):
            out.append(("reject", "no_evidence", "an answer needs evidence or assertion_ids"))
        for e in evs:
            self.resolve_evidence(rec, e, out)
        good = [e for e in evs if e.get("resolved")]
        ref_quotes = []
        for r in (self.state.get("assertions") or {}).values():
            if set([r.get("label"), r.get("id")] + list(r.get("aliases") or [])) & set(rec.get("assertion_ids") or []):
                ref_quotes += [e["quote"] for e in r.get("evidence") or [] if e.get("resolved") and e.get("role") != "contradicts"]
        if st == "answered" and isinstance(rec.get("answer"), (str, int, float)) and (good or ref_quotes):
            ev_nums = parse_numbers(" ".join([e["quote"] for e in good if e["role"] != "contradicts"] + ref_quotes))
            for n in parse_numbers(str(rec["answer"])):
                if not any(same_number(n["value"], m["value"]) for m in ev_nums):
                    sev = "warn" if rec.get("evidence_type") == "inference" or rec.get("assertion_ids") else "reject"
                    out.append((sev, "value_not_in_evidence", "answer value %s not found in its evidence%s" % (
                        n["raw"], " (derived? explain the calculation in rationale)" if sev == "warn" else "")))
        if st == "not_reported":
            self.check_not_reported(rec, out)
        return out


def claim_numbers(text, rec):
    """Numbers stated in the assertion text, except those inside entity names ('152-layer ResNet', 'IL-6')."""
    q = rec.get("qualifiers") or {}
    names = [rec.get("subject"), rec.get("object"), q.get("group"), q.get("baseline"), q.get("dataset"), q.get("population")]
    spans = []
    for nm in [str(x) for x in names if x and len(str(x)) >= 3]:
        for m in re.finditer(re.escape(nm), text, re.I):
            spans.append((m.start(), m.end()))
    return [n for n in parse_numbers(text) if not any(a <= n["start"] and n["end"] <= b for a, b in spans)]


def _group_head(k):
    words = [w for w in k.split() if w not in STOP]
    return words[0] if words else k


RE_CLAUSE_MAIN = re.compile(r";|\s+(?:and|but|whereas|while|versus|vs\.?|compared (?:with|to)|relative to|than|respectively)\s+|\(|\)", re.I)
RE_CLAUSE_SUB = re.compile(r",|:", re.I)


def _value_side(text, pos, ghead, bhead):
    """Which group does the number at pos belong to? Looks at the clause around the number first
    ('14.2 in control plots and 11.6 in fertilized plots'), then at the comma segment, then at distance."""
    low = text.lower()

    def segment(rx, lo, hi):
        a, b = lo, hi
        for m in rx.finditer(low, lo, hi):
            if m.end() <= pos:
                a = m.end()
            elif m.start() >= pos:
                b = m.start()
                break
        return a, b

    def has(word, a, b):
        return re.search(r"\b%s" % re.escape(word), low[a:b]) is not None
    a, b = segment(RE_CLAUSE_MAIN, 0, len(low))
    g_in, b_in = has(ghead, a, b), has(bhead, a, b)
    if g_in != b_in:
        return "group" if g_in else "baseline"
    if g_in and b_in:
        a2, b2 = segment(RE_CLAUSE_SUB, a, b)
        g2, b2_ = has(ghead, a2, b2), has(bhead, a2, b2)
        if g2 != b2_:
            return "group" if g2 else "baseline"
        gp = [mm.start() for mm in re.finditer(r"\b%s" % re.escape(ghead), low[a:b])]
        bp = [mm.start() for mm in re.finditer(r"\b%s" % re.escape(bhead), low[a:b])]
        dg = min(abs(pos - a - x) for x in gp)
        db = min(abs(pos - a - x) for x in bp)
        return "baseline" if db + 3 < dg else ("group" if dg + 3 < db else None)
    return None


def verdict_of(findings):
    sev = set(f[0] for f in findings)
    return "rejected" if "reject" in sev else ("warning" if "warn" in sev else "ok")


# =============================================================================
#  EXPORT: contract mapping (views), status, review files, RDF (TriG/N-Quads), read-back
# =============================================================================
SYN.update({
    "prov": collections.OrderedDict([
        ("evidence", ["evidence", "evidences", "quotes", "citations", "supporting evidence", "spans", "fragments", "was quoted from"]),
        ("source", ["source", "paper", "publication", "document", "article", "reference", "was derived from", "derived from",
                    "source document", "citation"]),
        ("method", ["method", "activity", "generated by", "was generated by", "extraction method", "process", "tool"]),
        ("agent", ["agent", "attributed to", "was attributed to", "curator", "creator", "author"]),
        ("evidence_type", ["evidence type", "type", "support type"]),
        ("confidence_basis", ["confidence basis", "rationale", "justification", "basis"]),
        ("confidence", ["confidence", "score"]),
        ("checks", ["checks", "verification", "validation", "check status", "status"]),
        ("locator", ["location", "locator", "page"]),
    ]),
    "pubinfo": collections.OrderedDict([
        ("created", ["created", "date created", "creation date", "timestamp", "date", "time", "generated at"]),
        ("creator", ["creator", "author", "created by", "generator", "tool", "software", "agent"]),
        ("status", ["status", "publication status", "published", "signed"]),
        ("license", ["license", "licence", "rights"]),
        ("np_id", ["id", "uri", "iri", "nanopub", "nanopub uri", "np id", "identifier"]),
        ("case_id", ["case id", "case"]),
        ("version", ["version", "tool version"]),
        ("note", ["note", "notes", "comment", "description"]),
    ]),
    "head": collections.OrderedDict([
        ("np_id", ["id", "uri", "iri", "nanopub", "this", "np id", "nanopub uri", "identifier"]),
        ("assertion", ["assertion", "has assertion", "assertion graph"]),
        ("provenance", ["provenance", "has provenance", "provenance graph"]),
        ("pubinfo", ["pubinfo", "publication info", "has publication info", "pubinfo graph"]),
        ("type", ["type", "class"]),
    ]),
    "uncert": collections.OrderedDict([
        ("type", ["type", "kind", "category", "code", "class"]),
        ("id", ["id", "assertion id", "item", "target", "question id", "subject"]),
        ("location", ["location", "locator", "where", "page", "file"]),
        ("detail", ["detail", "description", "text", "message", "reason", "explanation", "note", "issue"]),
        ("action", ["action", "recommendation", "fix", "next step", "manual review", "handover"]),
    ]),
    "conflict": collections.OrderedDict([
        ("assertions", ["assertions", "ids", "assertion ids", "claims", "between", "sides", "items"]),
        ("type", ["type", "kind", "category"]),
        ("detail", ["detail", "description", "values", "difference", "text"]),
        ("resolution", ["resolution", "handling", "decision", "rationale", "reason", "status"]),
    ]),
    "change": collections.OrderedDict([
        ("time", ["time", "timestamp", "date", "when"]),
        ("action", ["action", "type", "change", "operation", "event"]),
        ("id", ["id", "target", "assertion id", "item"]),
        ("detail", ["detail", "description", "reason", "note", "message"]),
    ]),
})
REL_NS = NP_BASE + "vocab/rel/"
NPX = NP_BASE + "vocab#"
PREFIXES = collections.OrderedDict([
    ("np", "http://www.nanopub.org/nschema#"), ("prov", "http://www.w3.org/ns/prov#"), ("dct", "http://purl.org/dc/terms/"),
    ("rdf", "http://www.w3.org/1999/02/22-rdf-syntax-ns#"), ("rdfs", "http://www.w3.org/2000/01/rdf-schema#"),
    ("xsd", "http://www.w3.org/2001/XMLSchema#"), ("npx", NPX), ("rel", REL_NS),
])


class View(object):
    table = "top"

    def __init__(self, ctx, data=None):
        self.ctx, self.data = ctx, data

    def extras(self):
        return {}

    def get(self, concept, f):
        return None

    def default(self, f=None):
        return None


def _cf(f):
    return (f or {}).get("name", "").lower()


class EvidenceView(View):
    table = "evidence"

    def __init__(self, ctx, ev, parent):
        View.__init__(self, ctx, ev)
        self.parent = parent

    def extras(self):
        return self.data.get("extra") or {}

    def get(self, c, f):
        e = self.data
        if c == "quote":
            return e.get("quote")
        if c == "doc":
            return e.get("doc")
        if c == "page":
            return e.get("page")
        if c == "paragraph":
            return e.get("paragraph")
        if c == "sentence":
            s = e.get("sentences") or []
            return s[0] if len(s) == 1 else (s or None)
        if c == "section":
            return e.get("section")
        if c == "locator":
            return e.get("locator_resolved") or e.get("locator")
        if c == "char_start":
            return e.get("char_start")
        if c == "char_end":
            return e.get("char_end")
        if c == "role":
            return e.get("role")
        if c == "note":
            return e.get("note") or ROLE_NOTES.get(e.get("role"), "")
        if c == "occurrence":
            return e.get("occurrence") or 1
        if c == "table":
            return (e.get("table") or {}).get("id")
        if c == "row":
            return (e.get("table") or {}).get("row")
        if c == "col":
            return (e.get("table") or {}).get("col")
        if c == "header":
            return (e.get("table") or {}).get("header")
        if c == "cell":
            t = e.get("table")
            return ("%s.r%dc%d" % (t["id"], t["row"], t["col"])) if t else None
        if c == "verified":
            return bool(e.get("resolved"))
        if c == "context":
            if e.get("context_before") is None:
                return None
            return "%s[[%s]]%s" % (e.get("context_before", ""), e.get("quote", ""), e.get("context_after", ""))
        if c == "evidence_type":
            return "direct" if e.get("role") in ("supports", "value", "continuation") else "indirect"
        return None

    def default(self, f=None):
        return "\"%s\" (%s)" % (self.data.get("quote", ""), self.data.get("locator_resolved") or self.data.get("locator") or "")


ROLE_NOTES = {"supports": "states the claim directly", "qualifies": "gives a condition, population or scope of the claim",
              "antecedent": "names the entity a pronoun in the main fragment refers to",
              "header": "table header that defines what the value measures", "row_label": "table row label (group/condition)",
              "value": "table cell holding the value", "continuation": "continuation of the sentence across a break",
              "definition": "defines the term or abbreviation used", "method": "describes how the value was obtained",
              "contradicts": "counter-evidence against the claim", "context": "background context (not support)"}


class MetaView(View):
    table = "meta"

    def get(self, c, f):
        d = self.data or {}
        m = d.get("meta") or {}
        parent = None
        if m.get("part_of") and self.ctx:
            parent = (self.ctx.get("docs_by_key") or {}).get(m["part_of"].get("key"))
        pm = (parent or {}).get("meta") or {}
        if c in ("title", "year", "doi", "arxiv", "pmid", "pmcid", "version", "journal", "url", "license"):
            v = (m.get(c) or {}).get("value")
            if v is None and c in ("title", "year", "doi", "journal") and pm:
                v = (pm.get(c) or {}).get("value")       # supplement named in its parent document
            return v
        if c == "part_of":
            return (m.get("part_of") or {}).get("value")
        if c == "authors":
            v = (m.get("authors") or {}).get("value") or ((pm.get("authors") or {}).get("value") if pm else None)
            if isinstance(v, list) and (f or {}).get("type") == "string":
                return "; ".join(v)
            return v
        if c == "identifiers":
            ids = collections.OrderedDict()
            for k in ("doi", "arxiv", "pmid", "pmcid", "url"):
                if (m.get(k) or {}).get("value"):
                    ids[k] = m[k]["value"]
            ids["sha256"] = d.get("sha256")
            return ids
        if c == "data_sources":
            return [x["value"] for x in m.get("data_sources") or []] if isinstance(m.get("data_sources"), list) else None
        if c == "missing":
            return [k for k in ("title", "authors", "year", "doi", "version") if not (m.get(k) or {}).get("value")]
        if c == "file":
            return d.get("name")
        if c == "sha256":
            return d.get("sha256")
        if c == "pages":
            return d.get("pages")
        return None

    def default(self, f=None):
        d = self.data or {}
        t = ((d.get("meta") or {}).get("title") or {}).get("value")
        return t or d.get("name")


class DocView(View):
    table = "doc"

    def get(self, c, f):
        d = self.data
        if c == "file":
            return d.get("name")
        if c in ("sha256", "pages", "kind", "backend", "text_layer"):
            return d.get(c)
        if c == "issues":
            return [i.get("message") for i in d.get("issues") or []]
        if c == "metadata":
            return MetaView(self.ctx, d)
        if c in ("title", "authors", "year", "doi", "version"):
            return MetaView(self.ctx, d).get(c, f)
        return None

    def default(self, f=None):
        return self.data.get("name")


class ProvenanceView(View):
    table = "prov"

    def get(self, c, f):
        r = self.data
        if c == "evidence":
            return [EvidenceView(self.ctx, e, r) for e in r.get("evidence") or [] if e.get("resolved")]
        if c == "source":
            return MetaView(self.ctx, self.ctx["docs_by_key"].get(r.get("doc_key")))
        if c == "method":
            return "nanopub.py %s deterministic checks + agent extraction" % VERSION
        if c == "agent":
            return "agent-assisted extraction (nanopub.py %s)" % VERSION
        if c == "evidence_type":
            return r.get("evidence_type")
        if c == "confidence_basis":
            return r.get("confidence_basis") or None
        if c == "confidence":
            return r.get("confidence")
        if c == "checks":
            return r.get("check_status")
        if c == "locator":
            evs = [e for e in r.get("evidence") or [] if e.get("resolved")]
            return evs[0].get("locator_resolved") if evs else None
        return None

    def default(self, f=None):
        evs = [e for e in self.data.get("evidence") or [] if e.get("resolved")]
        return "; ".join("\"%s\" (%s)" % (e["quote"], e.get("locator_resolved")) for e in evs)


class PubInfoView(View):
    table = "pubinfo"

    def get(self, c, f):
        r = self.data
        if c == "created":
            return self.ctx["created"]
        if c == "creator":
            return "nanopub.py %s (agent-assisted)" % VERSION
        if c == "status":
            return "local, unpublished, unsigned"
        if c == "np_id":
            return r.get("np_iri")
        if c == "case_id":
            return self.ctx["case_id"]
        if c == "version":
            return VERSION
        if c == "license":
            return None
        if c == "note":
            return "generated for case %s; not registered in the nanopublication network" % self.ctx["case_id"]
        return None

    def default(self, f=None):
        return self.ctx["created"]


class HeadView(View):
    table = "head"

    def get(self, c, f):
        r = self.data
        base = r.get("np_iri")
        if c == "np_id":
            return base
        if c == "assertion":
            return base + "#assertion"
        if c == "provenance":
            return base + "#provenance"
        if c == "pubinfo":
            return base + "#pubinfo"
        if c == "type":
            return "np:Nanopublication"
        return None

    def default(self, f=None):
        return self.data.get("np_iri")


class AssertionView(View):
    table = "assertion"

    def extras(self):
        return self.data.get("extra") or {}

    def get(self, c, f):
        r = self.data
        q = r.get("qualifiers") or {}
        name = _cf(f)
        if c == "id":
            return r.get("label") or r["id"]
        if c == "iri":
            return r.get("np_iri")
        if c == "text":
            return r.get("text")
        if c in ("subject", "object"):
            return r.get(c) or None
        if c == "relation":
            return r.get("relation")
        if c == "qualifiers":
            return dict((k, v) for k, v in q.items() if v not in (None, "")) or {}
        if c in ("metric", "value", "unit", "sample", "time", "group", "baseline", "condition", "direction", "statistic"):
            return q.get(c)
        if c == "polarity":
            if (f or {}).get("type") == "boolean" or name.startswith("is_") or "negat" in name:
                return r.get("polarity") == "negative"
            return r.get("polarity")
        if c == "modality":
            if (f or {}).get("type") == "boolean":
                return r.get("modality") != "asserted"
            return r.get("modality")
        if c == "evidence_type":
            return r.get("evidence_type")
        if c == "verdict":
            return r.get("verdict") or derive_verdict(r)
        if c == "evidence":
            return [EvidenceView(self.ctx, e, r) for e in r.get("evidence") or [] if e.get("resolved") and _keep_role(e, f)]
        if c == "confidence":
            return r.get("confidence") if r.get("confidence") is not None else derive_confidence(r)
        if c == "confidence_basis":
            return r.get("confidence_basis") or derive_basis(r)
        if c == "question_id":
            return r.get("question_id")
        if c == "source":
            return MetaView(self.ctx, self.ctx["docs_by_key"].get(r.get("doc_key")))
        if c == "doc":
            return (self.ctx["docs_by_key"].get(r.get("doc_key")) or {}).get("name")
        evs = [e for e in r.get("evidence") or [] if e.get("resolved")]
        if c == "page":
            return evs[0].get("page") if evs else None
        if c == "locator":
            return evs[0].get("locator_resolved") if evs else None
        if c == "quote":
            return evs[0].get("quote") if evs else None
        if c == "notes":
            return r.get("notes") or None
        if c == "check_status":
            return r.get("check_status")
        if c == "triple":
            return "%s | %s | %s" % (r.get("subject"), r.get("relation"), r.get("object"))
        if c == "provenance":
            return ProvenanceView(self.ctx, r)
        if c == "pubinfo":
            return PubInfoView(self.ctx, r)
        if c == "head":
            return HeadView(self.ctx, r)
        if c == "np_assertion":
            return r.get("np_iri", "") + "#assertion"
        if c == "warnings":
            return [m for (s, code, m) in r.get("findings") or [] if s == "warn"]
        if c == "uncertainty":
            notes = assertion_uncertainty(r)
            if (f or {}).get("type") == "string":
                return "; ".join(notes) if notes else "none noted (evidence quoted verbatim and verified, no open check prompts)"
            return notes
        if c == "conflicts_with":
            return r.get("conflicts_with") or []
        if c == "duplicates":
            return r.get("aliases") or []
        if c == "version":
            d = self.ctx["docs_by_key"].get(r.get("doc_key")) or {}
            return ((d.get("meta") or {}).get("version") or {}).get("value")
        return None

    def default(self, f=None):
        return self.data.get("text")


def _keep_role(e, f):
    """Background fragments (role 'context') are left out of a contract evidence list whose items cannot say what a
    fragment is for (no role-like sub-field); they stay in assertions.jsonl, review.md and the TriG provenance."""
    if e.get("role") != "context":
        return True
    item = (f or {}).get("item") or {}
    kids = item.get("children")
    if not kids:
        return True
    return any(match_concept(k["name"], k.get("desc"), "evidence")[0] in ("role", "note") for k in kids)


def assertion_uncertainty(r):
    notes = []
    if r.get("modality") in ("hedged", "speculative"):
        notes.append("%s in the source wording" % r["modality"])
    if r.get("evidence_type") not in (None, "direct_observation"):
        notes.append("evidence type: %s" % r["evidence_type"])
    if r.get("polarity") == "negative":
        notes.append("negated claim (must not be read as the positive statement)")
    rv = r.get("reviewed") or {}
    for s, c, m in r.get("findings") or []:
        if s == "warn" and c not in rv:
            notes.append("open check %s: %s" % (c, clip(m, 160)))
        elif s == "warn":
            notes.append("reviewed %s: %s" % (c, clip(rv[c], 120)))
    for x in r.get("conflicts_with") or []:
        notes.append("conflicts with %s (both kept)" % x)
    if any(e.get("ocr") for e in r.get("evidence") or []):
        notes.append("evidence text from OCR")
    return notes


class AnswerView(View):
    table = "answer"

    def extras(self):
        return self.data.get("extra") or {}

    def get(self, c, f):
        a = self.data
        if c == "question_id":
            return a.get("question_id")
        if c == "question":
            return a.get("question_text")
        if c == "answer":
            return a.get("answer")
        if c == "status":
            return a.get("status")
        if c == "evidence":
            evs = [EvidenceView(self.ctx, e, a) for e in a.get("evidence") or [] if e.get("resolved") and _keep_role(e, f)]
            for aid in a.get("assertion_ids") or []:
                r = self.ctx["assertions_by_ref"].get(aid)
                if r:
                    evs += [EvidenceView(self.ctx, e, r) for e in r.get("evidence") or [] if e.get("resolved") and _keep_role(e, f)]
            seen, uniq = set(), []
            for v in evs:
                k = (v.data.get("locator_resolved"), v.data.get("quote"))
                if k not in seen:
                    seen.add(k)
                    uniq.append(v)
            return uniq
        if c == "assertion_ids":
            return a.get("assertion_ids") or []
        if c == "confidence":
            return a.get("confidence")
        if c == "rationale":
            return a.get("confidence_basis") or None
        if c == "notes":
            return a.get("notes") or None
        evs = [e for e in a.get("evidence") or [] if e.get("resolved")]
        if c == "locator":
            return evs[0].get("locator_resolved") if evs else None
        if c == "page":
            return evs[0].get("page") if evs else None
        if c == "quote":
            return evs[0].get("quote") if evs else None
        return None

    def default(self, f=None):
        return self.data.get("answer")


class DictView(View):
    """Uncertainty / conflict / change entries (plain dicts) mapped through a synonym table."""

    def __init__(self, ctx, data, table):
        View.__init__(self, ctx, data)
        self.table = table

    def get(self, c, f):
        return self.data.get(c)

    def default(self, f=None):
        d = self.data
        if self.table == "uncert":
            return "[%s] %s%s: %s" % (d.get("type"), d.get("id") or "", (" @" + d["location"]) if d.get("location") else "", d.get("detail"))
        if self.table == "conflict":
            return "%s: %s (%s)" % (d.get("type"), ", ".join(d.get("assertions") or []), d.get("detail"))
        return json.dumps(d, ensure_ascii=False)


class TopView(View):
    table = "top"

    def get(self, c, f):
        ctx = self.ctx
        if c == "case_id":
            return ctx["case_id"]
        if c == "assertions":
            return [AssertionView(ctx, r) for r in ctx["assertions"]]
        if c == "answers":
            return [AnswerView(ctx, a) for a in ctx["answers"]]
        if c == "evidence":
            answered = [a for a in ctx["answers"] if not a.get("unanswered")]
            if len(ctx["answers"]) == 1 and answered:
                return AnswerView(ctx, answered[0]).get("evidence", f)     # single-question case: the answer's evidence
            out_e = []
            for r in ctx["assertions"]:
                out_e += [EvidenceView(ctx, e, r) for e in r.get("evidence") or [] if e.get("resolved")]
            return out_e
        if c == "metadata":
            return MetaView(ctx, ctx["primary_doc"]) if ctx["primary_doc"] else None
        if c == "sources":
            return [DocView(ctx, d) for d in ctx["docs"]]
        if c == "uncertainty":
            return [DictView(ctx, u, "uncert") for u in ctx["uncertainty"]]
        if c == "conflicts":
            return [DictView(ctx, x, "conflict") for x in ctx["conflicts"]]
        if c == "change_log":
            return [DictView(ctx, x, "change") for x in ctx["change_log"]]
        if c == "status":
            return ctx["status"]
        if c == "status_reason":
            return ctx["status_reason"]
        if c == "summary":
            return ctx["summary"]
        # attachment paths are given relative to the output directory (result.json sits next to them)
        if c == "artifacts":
            return collections.OrderedDict((k, os.path.basename(v)) for k, v in ctx["artifacts"].items() if k != "result")
        if c == "trig":
            return os.path.basename(ctx["artifacts"]["trig"]) if ctx["artifacts"].get("trig") else None
        if c == "nquads":
            return os.path.basename(ctx["artifacts"]["nquads"]) if ctx["artifacts"].get("nquads") else None
        if c == "jsonl":
            return os.path.basename(ctx["artifacts"]["jsonl"]) if ctx["artifacts"].get("jsonl") else None
        if c == "confidence":
            answered = [a for a in ctx["answers"] if not a.get("unanswered")]
            if len(ctx["answers"]) == 1 and answered and answered[0].get("confidence") is not None:
                return answered[0]["confidence"]
            return ctx.get("overall_confidence")
        if c == "issues":
            return [DictView(ctx, u, "uncert") for u in ctx["uncertainty"] if u["type"] in ("check_warning", "rejected")]
        if c == "entities":
            seen = collections.OrderedDict()
            for r in ctx["assertions"]:
                for k in ("subject", "object"):
                    if r.get(k):
                        seen.setdefault(r[k], None)
            return list(seen)
        if c == "relations":
            return sorted(set(r.get("relation") for r in ctx["assertions"] if r.get("relation")))
        if c == "questions":
            return [q.get("text") for q in ctx["questions"]]
        return None


def guess_array_role(item):
    names = set(c["name"].lower() for c in item.get("children") or [])
    if names & set(["question_id", "qid", "answer", "question"]):
        return "answers"
    if names & set(["subject", "predicate", "relation", "object", "assertion", "claim", "statement", "head", "provenance",
                    "claim_id", "claimid", "verdict", "finding", "assertion_id", "nanopub_id", "np_id"]):
        return "assertions"
    if names & set(["quote", "snippet", "page", "locator"]):
        return "evidence"
    if names & set(["title", "doi", "authors", "file"]):
        return "sources"
    return None


def assemble(children, view, trace, path):
    """Fill an object's declared sub-fields. A JSON-Schema property that is optional and not nullable is left out
    when there is no value (writing null would violate its type); example-style fields are always written."""
    obj = collections.OrderedDict()
    for c in children:
        v = build_field(c, view, trace, path + "/" + c["name"])
        if v is None and c.get("origin") != "example" and not c.get("required") and "null" not in (c.get("types") or []) \
                and c.get("type") not in ("any",):
            trace.append((path + "/" + c["name"], "omitted (optional, no value)"))
            continue
        obj[c["name"]] = v
    return obj


def build_field(f, view, trace, path):
    ex = view.extras()
    if f["name"] in ex:
        trace.append((path, "agent field '%s'" % f["name"]))
        return materialize(ex[f["name"]], f, trace, path)
    concept, _ = match_concept(f["name"], f.get("desc"), view.table)
    val = view.get(concept, f) if concept else None
    if val is None and f["type"] == "array" and f.get("item") and f["item"].get("children") and view.table == "top":
        g = guess_array_role(f["item"])
        if g:
            concept, val = g, view.get(g, f)
    if f["type"] == "object" and f.get("children") and not isinstance(val, View):
        # an object with declared sub-fields is filled field by field from the same record, even when its
        # name also matches a scalar concept (e.g. "assertion": {subject, predicate, object})
        sub = assemble(f["children"], view, trace, path)
        if any(v is not None for v in sub.values()) or val is None:
            trace.append((path, "container (same record)" if any(v is not None for v in sub.values()) else "unmapped"))
            return sub if any(v is not None for v in sub.values()) else None
    if val is None:
        trace.append((path, "unmapped" if not concept else "%s (empty)" % concept))
        return None
    trace.append((path, concept))
    return materialize(val, f, trace, path)


def materialize(val, f, trace, path):
    if isinstance(val, View):
        if f.get("type") == "object" and f.get("children"):
            return assemble(f["children"], val, trace, path)
        if f.get("type") == "object":
            return plain_view(val)
        return coerce(val.default(f), f)
    if isinstance(val, list) and val and isinstance(val[0], View):
        item = f.get("item") if f.get("type") == "array" else None
        if item and item.get("type") == "object" and item.get("children"):
            return [assemble(item["children"], v, trace, "%s/%d" % (path, i)) for i, v in enumerate(val)]
        if item and item.get("type") == "object":
            return [plain_view(v) for v in val]
        if item:
            return [coerce(v.default(item), item) for v in val]
        if f.get("type") == "string":
            return "; ".join(str(v.default(None)) for v in val)
        if f.get("type") in ("any", None, "array"):
            return [plain_view(v) for v in val]
        return coerce([v.default(None) for v in val], f)
    if isinstance(val, list) and f.get("type") == "array" and f.get("item"):
        return [coerce(v, f["item"]) for v in val]
    return coerce(val, f)


def plain_view(v):
    """A View as a plain JSON object (used when the contract gives no sub-fields)."""
    if isinstance(v, AssertionView):
        r = v.data
        return collections.OrderedDict([
            ("id", r.get("label") or r["id"]), ("stable_id", r["id"]), ("text", r.get("text")), ("subject", r.get("subject")),
            ("relation", r.get("relation")), ("object", r.get("object")), ("qualifiers", r.get("qualifiers") or {}),
            ("polarity", r.get("polarity")), ("modality", r.get("modality")), ("evidence_type", r.get("evidence_type")),
            ("verdict", r.get("verdict") or derive_verdict(r)),
            ("evidence", [plain_view(EvidenceView(v.ctx, e, r)) for e in r.get("evidence") or [] if e.get("resolved")]),
            ("source", plain_view(MetaView(v.ctx, v.ctx["docs_by_key"].get(r.get("doc_key"))))),
            ("confidence", r.get("confidence") if r.get("confidence") is not None else derive_confidence(r)),
            ("confidence_basis", r.get("confidence_basis") or derive_basis(r)),
            ("check_status", r.get("check_status")), ("warnings", [m for s, c, m in r.get("findings") or [] if s == "warn"]),
            ("nanopub", r.get("np_iri"))])
    if isinstance(v, EvidenceView):
        e = v.data
        d = collections.OrderedDict([("quote", e.get("quote")), ("file", e.get("doc")), ("page", e.get("page")),
                                     ("paragraph", e.get("paragraph")), ("sentences", e.get("sentences")),
                                     ("locator", e.get("locator_resolved")), ("role", e.get("role")),
                                     ("note", e.get("note") or ROLE_NOTES.get(e.get("role"), ""))])
        if e.get("table"):
            d["table_cell"] = e["table"]
        if e.get("occurrences_in_doc", 1) > 1:
            d["occurrence"] = e.get("occurrence")
            d["context"] = EvidenceView(v.ctx, e, None).get("context", None)
        if e.get("char_start") is not None:
            d["char_span"] = [e["char_start"], e["char_end"]]
        return d
    if isinstance(v, MetaView):
        d = v.data or {}
        m = d.get("meta") or {}
        outm = collections.OrderedDict([("file", d.get("name")), ("sha256", d.get("sha256"))])
        for k in ("title", "authors", "year", "doi", "arxiv", "pmid", "version", "journal", "url"):
            ent = m.get(k) or {}
            outm[k] = ent.get("value")
        outm["metadata_sources"] = dict((k, (m.get(k) or {}).get("source")) for k in ("title", "authors", "year", "doi", "arxiv", "version")
                                        if (m.get(k) or {}).get("value"))
        outm["missing"] = dict((k, (m.get(k) or {}).get("reason") or "not found in the material")
                               for k in ("title", "authors", "year", "doi", "version") if not (m.get(k) or {}).get("value"))
        return outm
    if isinstance(v, DocView):
        d = v.data
        return collections.OrderedDict([("file", d.get("name")), ("kind", d.get("kind")), ("sha256", d.get("sha256")),
                                        ("pages", d.get("pages")), ("backend", d.get("backend")), ("text_layer", d.get("text_layer")),
                                        ("issues", [i.get("message") for i in d.get("issues") or []]),
                                        ("metadata", plain_view(MetaView(v.ctx, d)))])
    if isinstance(v, AnswerView):
        a = v.data
        return collections.OrderedDict([("question_id", a.get("question_id")), ("answer", a.get("answer")),
                                        ("status", a.get("status")), ("assertion_ids", a.get("assertion_ids") or []),
                                        ("evidence", [plain_view(x) for x in v.get("evidence", None) or []]),
                                        ("rationale", a.get("confidence_basis") or None)])
    if isinstance(v, DictView):
        return dict(v.data)
    if isinstance(v, (ProvenanceView, PubInfoView, HeadView)):
        table = SYN[v.table]
        return collections.OrderedDict((k, (plain_view(x) if isinstance(x, View) else
                                            ([plain_view(y) for y in x] if isinstance(x, list) and x and isinstance(x[0], View) else x)))
                                       for k in table for x in [v.get(k, None)] if x is not None)
    return v.default(None)


def derive_verdict(r):
    et = r.get("evidence_type")
    if et == "not_reported":
        return "not_reported"
    if et == "unreadable":
        return "cannot_determine"
    if et == "conflicting":
        return "partially_supported"
    if any(e.get("role") == "contradicts" for e in r.get("evidence") or [] if e.get("resolved")):
        return "partially_supported"
    return "supported"


def derive_confidence(r):
    if r.get("evidence_type") in ("not_reported", "unreadable", "conflicting"):
        return "low"
    rv = r.get("reviewed") or {}
    warns = [c for s, c, m in r.get("findings") or [] if s == "warn" and c not in rv]
    if r.get("evidence_type") == "direct_observation" and r.get("modality") == "asserted" and not warns:
        return "high"
    return "medium" if len(warns) <= 1 else "low"


def derive_basis(r):
    evs = [e for e in r.get("evidence") or [] if e.get("resolved")]
    bits = ["%s; %d verified fragment(s)" % (r.get("evidence_type"), len(evs))]
    if r.get("modality") != "asserted":
        bits.append("source wording is %s" % r.get("modality"))
    rv = r.get("reviewed") or {}
    w = [c for s, c, m in r.get("findings") or [] if s == "warn" and c not in rv]
    if w:
        bits.append("open checks: %s" % ", ".join(sorted(set(w))))
    if rv:
        bits.append("reviewed: %s" % ", ".join(sorted(rv)))
    return "; ".join(bits)


# ---- RDF terms ---------------------------------------------------------------------------
def iri_safe(s):
    from urllib.parse import quote
    return quote(s, safe=":/?#[]@!$&'()*+,;=-._~%")


def I(s):
    return ("I", iri_safe(s))


def L(v, dt=None, lang=None):
    if isinstance(v, bool):
        return ("L", "true" if v else "false", PREFIXES["xsd"] + "boolean", None)
    if isinstance(v, int):
        return ("L", str(v), PREFIXES["xsd"] + "integer", None)
    if isinstance(v, float):
        return ("L", repr(v), PREFIXES["xsd"] + "decimal", None)
    return ("L", str(v), dt, lang)


def nq_escape(s):
    out_s = []
    for ch in s:
        o = ord(ch)
        if ch == "\\":
            out_s.append("\\\\")
        elif ch == '"':
            out_s.append('\\"')
        elif ch == "\n":
            out_s.append("\\n")
        elif ch == "\r":
            out_s.append("\\r")
        elif ch == "\t":
            out_s.append("\\t")
        elif o < 0x20 or o == 0x7F:
            out_s.append("\\u%04X" % o)
        else:
            out_s.append(ch)
    return "".join(out_s)


def term_nq(t):
    if t[0] == "I":
        return "<%s>" % t[1]
    s = '"%s"' % nq_escape(t[1])
    if t[3]:
        return s + "@" + t[3]
    if t[2] and t[2] != PREFIXES["xsd"] + "string":
        return s + "^^<%s>" % t[2]
    return s


def term_trig(t):
    if t[0] == "I":
        for p, ns in PREFIXES.items():
            if t[1].startswith(ns):
                local = t[1][len(ns):]
                if re.match(r"^[A-Za-z_][A-Za-z0-9_\-]*$", local):
                    return "%s:%s" % (p, local)
        return "<%s>" % t[1]
    s = '"%s"' % nq_escape(t[1])
    if t[3]:
        return s + "@" + t[3]
    if t[2] and t[2] != PREFIXES["xsd"] + "string":
        return s + "^^" + term_trig(("I", t[2]))
    return s


def nanopub_quads(ctx, r):
    """One nanopublication (Head / assertion / provenance / pubinfo) for an accepted assertion."""
    base = r["np_iri"]
    G = dict((k, base + "#" + k) for k in ("Head", "assertion", "provenance", "pubinfo"))
    rdf, rdfs, np_, prov, dct, xsd = (PREFIXES[k] for k in ("rdf", "rdfs", "np", "prov", "dct", "xsd"))
    d = ctx["docs_by_key"].get(r.get("doc_key")) or {}
    doc_iri = ctx["doc_iris"].get(r.get("doc_key")) or ("urn:npskill:file:" + slug(d.get("name", "unknown")))
    scope = NP_BASE + slug(ctx["case_id"] or "case") + "/" + slug(r.get("doc_key") or "doc") + "/entity/"
    quads = []

    def add(s, p, o, g):
        quads.append((s, p, o, ("I", g)))
    this = I(base)
    add(this, I(rdf + "type"), I(np_ + "Nanopublication"), G["Head"])
    add(this, I(np_ + "hasAssertion"), I(G["assertion"]), G["Head"])
    add(this, I(np_ + "hasProvenance"), I(G["provenance"]), G["Head"])
    add(this, I(np_ + "hasPublicationInfo"), I(G["pubinfo"]), G["Head"])
    claim = I(base + "#claim")
    A = G["assertion"]
    add(claim, I(rdf + "type"), I(rdf + "Statement"), A)
    add(claim, I(rdf + "type"), I(NPX + "Claim"), A)
    if r.get("text"):
        add(claim, I(rdfs + "label"), L(r["text"]), A)
    subj = I(scope + slug(r.get("subject") or "unspecified-subject")) if r.get("subject") else None
    obj = I(scope + slug(r.get("object") or "unspecified-object")) if r.get("object") else None
    relk = r.get("relation") or "related_to"
    rel = I(REL_NS + relk)
    if subj is not None:
        add(claim, I(rdf + "subject"), subj, A)
        add(subj, I(rdfs + "label"), L(r["subject"]), A)
    add(claim, I(rdf + "predicate"), rel, A)
    if r.get("relation_raw") and r.get("relation_raw") != relk:
        add(claim, I(NPX + "relationAsWritten"), L(r["relation_raw"]), A)
    if obj is not None:
        add(claim, I(rdf + "object"), obj, A)
        add(obj, I(rdfs + "label"), L(r["object"]), A)
    add(claim, I(NPX + "polarity"), L(r.get("polarity") or "positive"), A)
    add(claim, I(NPX + "modality"), L(r.get("modality") or "asserted"), A)
    add(claim, I(NPX + "evidenceType"), L(r.get("evidence_type") or "direct_observation"), A)
    for k, v in sorted((r.get("qualifiers") or {}).items()):
        if v in (None, ""):
            continue
        val = v
        if k == "value" and isinstance(v, str) and re.match(r"^-?\d+(?:\.\d+)?$", v.strip()):
            val = ("L", v.strip(), xsd + "decimal", None)
        add(claim, I(NPX + re.sub(r"[^A-Za-z0-9_]", "_", k)), val if isinstance(val, tuple) else L(val), A)
    uncond = is_unconditional(r)
    add(claim, I(NPX + "unconditional"), L(uncond), A)
    if r.get("conflicts_with"):
        for other in r["conflicts_with"]:
            add(claim, I(NPX + "conflictsWith"), I(NP_BASE + slug(ctx["case_id"] or "case") + "/" + other + "#claim"), A)
    if uncond and subj is not None and obj is not None:
        add(subj, rel, obj, A)
    P = G["provenance"]
    act = I(base + "#extraction")
    add(I(A), I(prov + "wasGeneratedBy"), act, P)
    add(act, I(rdf + "type"), I(prov + "Activity"), P)
    add(act, I(prov + "used"), I(doc_iri), P)
    add(act, I(prov + "wasAssociatedWith"), I(TOOL_IRI), P)
    add(act, I(NPX + "checkStatus"), L(r.get("check_status") or "ok"), P)
    for (sev, code, msg) in r.get("findings") or []:
        if sev == "warn":
            add(act, I(NPX + "openCheck"), L("%s: %s" % (code, msg)), P)
    for e in r.get("evidence") or []:
        if not e.get("resolved"):
            continue
        ev = I(base + "#" + e["id"])
        add(I(A), I(prov + "wasDerivedFrom"), ev, P)
        add(ev, I(rdf + "type"), I(prov + "Entity"), P)
        add(ev, I(rdf + "type"), I(NPX + "EvidenceFragment"), P)
        add(ev, I(prov + "value"), L(e["quote"]), P)
        add(ev, I(NPX + "locator"), L(e.get("locator_resolved") or ""), P)
        if e.get("page") is not None:
            add(ev, I(NPX + "page"), L(int(e["page"])), P)
        if e.get("paragraph") is not None:
            add(ev, I(NPX + "paragraph"), L(int(e["paragraph"])), P)
        add(ev, I(NPX + "role"), L(e.get("role") or "supports"), P)
        if e.get("note"):
            add(ev, I(NPX + "note"), L(e["note"]), P)
        if (e.get("occurrences_in_doc") or 1) > 1 and e.get("occurrence"):
            add(ev, I(NPX + "occurrence"), L(int(e["occurrence"])), P)
        add(ev, I(prov + "wasQuotedFrom"), I(doc_iri), P)
    add(I(doc_iri), I(rdf + "type"), I(NPX + "SourceDocument"), P)
    m = d.get("meta") or {}
    if (m.get("title") or {}).get("value"):
        add(I(doc_iri), I(dct + "title"), L(m["title"]["value"]), P)
    for a in (m.get("authors") or {}).get("value") or []:
        add(I(doc_iri), I(dct + "creator"), L(a), P)
    if (m.get("year") or {}).get("value"):
        add(I(doc_iri), I(dct + "date"), L(str(m["year"]["value"])), P)
    for k in ("doi", "arxiv", "pmid"):
        if (m.get(k) or {}).get("value"):
            add(I(doc_iri), I(dct + "identifier"), L("%s:%s" % (k, m[k]["value"])), P)
    if (m.get("version") or {}).get("value"):
        add(I(doc_iri), I(NPX + "version"), L(str(m["version"]["value"])), P)
    if d.get("sha256"):
        add(I(doc_iri), I(NPX + "sha256"), L(d["sha256"]), P)
    add(I(doc_iri), I(NPX + "fileName"), L(d.get("name") or ""), P)
    Pi = G["pubinfo"]
    add(this, I(dct + "created"), L(ctx["created"], xsd + "dateTime"), Pi)
    add(this, I(dct + "creator"), I(TOOL_IRI), Pi)
    add(this, I(NPX + "publicationStatus"), L("local-unpublished-unsigned"), Pi)
    add(this, I(NPX + "caseId"), L(str(ctx["case_id"])), Pi)
    add(this, I(NPX + "assertionId"), L(r["id"]), Pi)
    if r.get("label"):
        add(this, I(NPX + "localLabel"), L(r["label"]), Pi)
    return quads


def is_unconditional(r):
    return (r.get("polarity") == "positive" and r.get("modality") == "asserted" and r.get("evidence_type") == "direct_observation"
            and not any(v not in (None, "") for v in (r.get("qualifiers") or {}).values()) and not r.get("conflicts_with")
            and not REL_VOCAB.get(r.get("relation") or "", ("", False, ""))[1])


def write_nquads(quads):
    return "".join("%s %s %s %s .\n" % (term_nq(s), term_nq(p), term_nq(o), term_nq(g)) for s, p, o, g in quads)


def write_trig(quads, header=""):
    lines = ["# " + l for l in header.splitlines() if l.strip()]
    for p, ns in PREFIXES.items():
        lines.append("@prefix %s: <%s> ." % (p, ns))
    lines.append("")
    by_g = collections.OrderedDict()
    for s, p, o, g in quads:
        by_g.setdefault(g, []).append((s, p, o))
    for g, triples in by_g.items():
        lines.append("%s {" % term_trig(g))
        for s, p, o in triples:
            ps = "a" if p == ("I", PREFIXES["rdf"] + "type") else term_trig(p)
            lines.append("  %s %s %s ." % (term_trig(s), ps, term_trig(o)))
        lines.append("}")
        lines.append("")
    return "\n".join(lines)


# ---- independent read-back parsers ----------------------------------------------------------------
RE_NQ_TERM = re.compile(r'\s*(<[^<>"{}|^`\\\x00-\x20]*>|_:[A-Za-z0-9_\-.]+|"(?:[^"\\\n\r]|\\.)*"(?:\^\^<[^<>]*>|@[A-Za-z]+(?:-[A-Za-z0-9]+)*)?)')


def _unescape(s):
    def rep(m):
        t = m.group(0)
        if t[1] in "uU":
            return chr(int(t[2:], 16))
        return {"t": "\t", "b": "\b", "n": "\n", "r": "\r", "f": "\f", '"': '"', "'": "'", "\\": "\\"}[t[1]]
    return re.sub(r'\\(?:u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|[tbnrf"\'\\])', rep, s)


def _parse_term_nq(tok):
    if tok.startswith("<"):
        return ("I", tok[1:-1])
    if tok.startswith("_:"):
        return ("B", tok[2:])
    m = re.match(r'^"((?:[^"\\]|\\.)*)"(?:\^\^<([^>]*)>|@([A-Za-z]+(?:-[A-Za-z0-9]+)*))?$', tok)
    if not m:
        raise ValueError("bad term %r" % tok)
    return ("L", _unescape(m.group(1)), m.group(2), m.group(3))


def parse_nquads_builtin(text):
    quads = []
    for ln, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        toks, pos = [], 0
        while True:
            m = RE_NQ_TERM.match(s, pos)
            if not m:
                break
            toks.append(m.group(1))
            pos = m.end()
        if not s[pos:].strip() == "." or len(toks) not in (3, 4):
            raise ValueError("N-Quads line %d not understood: %s" % (ln, clip(s, 100)))
        t = [_parse_term_nq(x) for x in toks]
        quads.append((t[0], t[1], t[2], t[3] if len(t) == 4 else None))
    return quads


def parse_trig_builtin(text):
    """Parser for the TriG subset written above (prefixes, graph blocks, one triple per line)."""
    prefixes = {}
    quads = []
    graph = None
    for ln, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^@prefix\s+([A-Za-z][\w\-]*)?:\s*<([^>]*)>\s*\.$", s) or re.match(r"^PREFIX\s+([A-Za-z][\w\-]*)?:\s*<([^>]*)>$", s, re.I)
        if m:
            prefixes[m.group(1) or ""] = m.group(2)
            continue
        if s.endswith("{") and graph is None:
            graph = _trig_term(s[:-1].strip(), prefixes)
            continue
        if s == "}":
            graph = None
            continue
        toks, pos = [], 0
        while pos < len(s):
            m = re.match(r'\s*("(?:[^"\\]|\\.)*"(?:\^\^(?:<[^>]*>|[A-Za-z][\w\-]*:[\w\-]*)|@[A-Za-z]+(?:-[A-Za-z0-9]+)*)?|<[^>]*>|[A-Za-z][\w\-]*:[\w\-.]*|a\b|\.)', s[pos:])
            if not m:
                raise ValueError("TriG line %d not understood: %s" % (ln, clip(s, 100)))
            toks.append(m.group(1))
            pos += m.end()
        if not toks or toks[-1] != "." or len(toks) != 4:
            raise ValueError("TriG line %d: expected 'subject predicate object .': %s" % (ln, clip(s, 100)))
        if graph is None:
            raise ValueError("TriG line %d: triple outside a graph block" % ln)
        sterm = _trig_term(toks[0], prefixes)
        pterm = ("I", PREFIXES["rdf"] + "type") if toks[1] == "a" else _trig_term(toks[1], prefixes)
        oterm = _trig_term(toks[2], prefixes)
        quads.append((sterm, pterm, oterm, graph))
    if graph is not None:
        raise ValueError("TriG: unterminated graph block")
    return quads


def _trig_term(tok, prefixes):
    if tok.startswith("<"):
        return ("I", tok[1:-1])
    if tok.startswith('"'):
        m = re.match(r'^"((?:[^"\\]|\\.)*)"(?:\^\^(<[^>]*>|[A-Za-z][\w\-]*:[\w\-]*)|@([A-Za-z]+(?:-[A-Za-z0-9]+)*))?$', tok)
        dt = None
        if m.group(2):
            dt = _trig_term(m.group(2), prefixes)[1]
        return ("L", _unescape(m.group(1)), dt, m.group(3))
    p, local = tok.split(":", 1)
    if p not in prefixes:
        raise ValueError("TriG: undefined prefix %r" % p)
    return ("I", prefixes[p] + local)


def _canon_lexical(v, dt):
    """Canonical lexical form, so that parsers that normalise typed literals (rdflib turns ...Z into ...+00:00) compare equal."""
    x = PREFIXES["xsd"]
    try:
        if dt == x + "dateTime":
            v = v.strip()
            if v.endswith("Z"):
                v = v[:-1] + "+00:00"
            return v
        if dt in (x + "integer", x + "int", x + "long", x + "nonNegativeInteger"):
            return str(int(v))
        if dt in (x + "decimal", x + "double", x + "float"):
            return repr(float(v))
        if dt == x + "boolean":
            return "true" if v.strip().lower() in ("true", "1") else "false"
    except ValueError:
        return v
    return v


def _canon_quad(q):
    def ct(t):
        if t is None:
            return None
        if t[0] == "L":
            dt = t[2] if t[2] and t[2] != PREFIXES["xsd"] + "string" else None
            return ("L", _canon_lexical(t[1], dt), dt, (t[3] or "").lower() or None)
        return (t[0], t[1])
    return tuple(ct(x) for x in q)


def rdflib_quads(text, fmt):
    rdflib = get_module("rdflib")
    if rdflib is None:
        return None
    ds = rdflib.Dataset()
    ds.parse(data=text, format=fmt)
    outq = []
    for s, p, o, g in ds.quads((None, None, None, None)):
        def conv(t):
            if isinstance(t, rdflib.URIRef):
                return ("I", str(t))
            if isinstance(t, rdflib.BNode):
                return ("B", str(t))
            if isinstance(t, rdflib.Literal):
                return ("L", str(t), str(t.datatype) if t.datatype else None, t.language)
            return ("I", str(getattr(t, "identifier", t)))
        gid = g.identifier if hasattr(g, "identifier") else g
        outq.append((conv(s), conv(p), conv(o), conv(gid) if gid is not None else None))
    return outq


def check_nanopub_structure(quads, expected_quotes=None):
    """Four-graph semantics on parsed quads -> (n_nanopubs, errors[])"""
    errs = []
    rdf_type = PREFIXES["rdf"] + "type"
    np_ = PREFIXES["np"]
    graphs = collections.defaultdict(list)
    for q in quads:
        graphs[q[3][1] if q[3] else None].append(q)
    if None in graphs:
        errs.append("%d triple(s) in the default graph" % len(graphs[None]))
    nps = [(q[0][1], q[3][1]) for q in quads if q[1] == ("I", rdf_type) and q[2] == ("I", np_ + "Nanopublication")]
    for npi, head in nps:
        h = graphs.get(head, [])
        links = dict((q[1][1], q[2][1]) for q in h if q[0] == ("I", npi))
        A, P, Pi = links.get(np_ + "hasAssertion"), links.get(np_ + "hasProvenance"), links.get(np_ + "hasPublicationInfo")
        if not (A and P and Pi):
            errs.append("%s: Head lacks hasAssertion/hasProvenance/hasPublicationInfo" % npi)
            continue
        if len(set([head, A, P, Pi])) != 4:
            errs.append("%s: the four graphs are not distinct" % npi)
        for name, g in (("assertion", A), ("provenance", P), ("pubinfo", Pi)):
            if not graphs.get(g):
                errs.append("%s: %s graph %s is empty or missing" % (npi, name, g))
        if not any(q[0] == ("I", A) for q in graphs.get(P, [])):
            errs.append("%s: provenance graph says nothing about the assertion graph" % npi)
        if not any(q[0] == ("I", npi) for q in graphs.get(Pi, [])):
            errs.append("%s: pubinfo graph says nothing about the nanopublication" % npi)
        claims = [q[0] for q in graphs.get(A, []) if q[1] == ("I", rdf_type) and q[2] == ("I", PREFIXES["rdf"] + "Statement")]
        for c in claims:
            props = collections.defaultdict(list)
            for q in graphs.get(A, []):
                if q[0] == c:
                    props[q[1][1]].append(q[2])
            s, p, o = props.get(PREFIXES["rdf"] + "subject"), props.get(PREFIXES["rdf"] + "predicate"), props.get(PREFIXES["rdf"] + "object")
            unc = props.get(NPX + "unconditional")
            unconditional = bool(unc) and unc[0][1] == "true"
            if s and p and o:
                direct = any(q[0] == s[0] and q[1] == p[0] and q[2] == o[0] for q in graphs.get(A, []))
                if direct and not unconditional:
                    errs.append("%s: a qualified/negated/hedged claim is also asserted as a plain triple" % npi)
    if expected_quotes is not None:
        got = set(q[2][1] for q in quads if q[1] == ("I", PREFIXES["prov"] + "value"))
        missing = [x for x in expected_quotes if x not in got]
        if missing:
            errs.append("%d evidence quote(s) did not survive serialisation exactly, e.g. %r" % (len(missing), clip(missing[0], 60)))
    return len(nps), errs


# =============================================================================
#  METADATA (found, never guessed)
# =============================================================================
RE_DOI = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9<>]+[A-Za-z0-9/])")
RE_ARXIV = re.compile(r"arXiv\s*:\s*(\d{4}\.\d{4,5})(v\d+)?(?:\s*\[([\w.\-]+)\])?(?:\s+(\d{1,2}\s+[A-Z][a-z]{2}\s+(\d{4})))?", re.I)
RE_ARXIV_OLD = re.compile(r"arXiv\s*:\s*([a-z\-]+(?:\.[A-Z]{2})?/\d{7})(v\d+)?", re.I)
DATA_PATTERNS = [
    ("url", r"https?://[^\s<>\"')\]]+[^\s<>\"')\].,;:]"), ("geo", r"\bGSE\d{3,8}\b"), ("sra", r"\b(?:SR[APRX]|ER[APRX]|DR[APRX])\d{5,9}\b"),
    ("bioproject", r"\bPRJ(?:NA|EB|DB)\d{3,9}\b"), ("arrayexpress", r"\bE-[A-Z]{4}-\d{1,6}\b"), ("dbgap", r"\bphs\d{6}(?:\.v\d+)?\b"),
    ("clinicaltrials", r"\bNCT\d{8}\b"), ("zenodo", r"\b10\.5281/zenodo\.\d+\b"), ("pdb", r"\bPDB(?:\s+(?:ID|entry|code))?:?\s+[0-9][A-Za-z0-9]{3}\b"),
    ("github", r"\bgithub\.com/[\w.\-]+/[\w.\-]+"),
]


RE_AFFIL = re.compile(r"\b(?:University|Universit\u00e4t|Universidad|Institut\w*|Department|Dept\.|Laborator\w*|Labs?|School|College|"
                      r"Cent(?:er|re)|Hospital|Academy|Research|Corporation|Company|Foundation|Journal|Proceedings|Conference|"
                      r"Press|Inc\.?|Ltd|GmbH|doi|arXiv|Abstract)\b|@|\u00a9|https?://", re.I)
RE_NAME_TOKEN = re.compile(r"^(?:[A-Z][a-z\u00c0-\u017f'\u2019]+(?:-[A-Z]?[a-z\u00c0-\u017f]+)*|[A-Z]\.(?:-?[A-Z]\.)*|"
                           r"(?:van|von|der|de|da|di|del|la|le|bin|al)|[A-Z][a-z]*[A-Z][a-z]+)$")
NAME_PARTICLES = ("van", "von", "der", "de", "da", "di", "del", "la", "le", "bin", "al")


def split_author_line(t):
    """'Kaiming He Xiangyu Zhang Shaoqing Ren Jian Sun' -> 4 names; 'A. Smith, B. Jones and C. Li' -> 3 names.
    Returns None when the line is not made of names only (so prose, titles and affiliations are skipped)."""
    t = re.sub(r"[\d*\u2020\u2021\u00a7\u00b6#\u2217\u22c6\u2660\u2663\u2665\u2666]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" ,;")
    if not t:
        return None
    parts = [p.strip() for p in re.split(r",|;|\band\b|&|\u00b7", t) if p.strip()]
    names = []
    for p in parts:
        toks = p.split()
        if not toks or not all(RE_NAME_TOKEN.match(x) for x in toks) or not any(len(x) > 2 and not x.endswith(".") for x in toks):
            return None
        if len(toks) < 2 and not is_cjk(toks[0]):
            return None                     # 'Rueschlikon, Switzerland' is a place, not two people
        if len(toks) <= 3:
            names.append(" ".join(toks))
            continue
        cur = []
        for x in toks:          # no separators: First [Initials] Last, repeated
            cur.append(x)
            full = [y for y in cur if not y.endswith(".") and y.lower() not in NAME_PARTICLES]
            if len(full) >= 2:
                names.append(" ".join(cur))
                cur = []
        if cur:
            names.append(" ".join(cur))
    return names or None


RE_NOTICE = re.compile(r"\b(?:permission|licen[cs]e[ds]?|copyright|all rights reserved|preprint|under review|accepted (?:for|at|in)|"
                       r"published (?:in|as)|to appear|proceedings of|conference on|workshop on|journal of|correspondence|"
                       r"equal contribution|work done|this paper|manuscript)\b", re.I)
RE_ORCID = re.compile(r"\d{4}[-\u2212]\d{4}[-\u2212]\d{4}[-\u2212]\d{3}[\dX]")
TITLE_TAIL = re.compile(r"(?:\b(?:for|of|and|the|in|on|with|to|a|an|via|from|by|towards?|through|using|under|at|as)|[:\-\u2013\u2014,])$", re.I)


def _title_like(t):
    t = t.strip()
    nwords = len(t.split()) + sum(1 for ch in t if is_cjk(ch)) // 2
    if nwords < 2 or nwords > 30 or not t[:1].strip():
        return False
    if t[:1].islower() or t[:1].isdigit() and RE_SECTION_HEAD.match(t):
        return False
    if RE_KNOWN_HEAD.match(t) or RE_SECTION_HEAD.match(t) or RE_AFFIL.search(t) or RE_NOTICE.search(t) or RE_ORCID.search(t):
        return False
    if re.search(r"[.!?]\s+\S", t) or (t.endswith(".") and nwords > 20):
        return False                         # a sentence, not a title
    names = split_author_line(t)
    if names and len(names) >= 2 and ("," in t or len(t.split()) % 2 == 0 and len(t.split()) >= 4):
        return False                         # an author line
    if re.search(r"\bet al\b", t):
        return False
    return True


def title_candidate(first):
    """First title-like unit on page 1 (headings and paragraphs, in reading order), joined with the next line when the
    title visibly continues ('... Dataset for' + 'Document-Layout Analysis') -> ([units], text) or (None, None)."""
    units = [u for u in first[:14] if u["kind"] in ("heading", "para", "fragment")]
    for i, u in enumerate(units):
        t = u["text"].strip()
        if not _title_like(t):
            continue
        parts = [u]
        text = t.rstrip(".")
        if TITLE_TAIL.search(text) and i + 1 < len(units):
            nxt = units[i + 1]["text"].strip()
            if 1 <= len(nxt.split()) <= 12 and not RE_AFFIL.search(nxt) and not RE_ORCID.search(nxt) and not nxt.endswith("@"):
                parts.append(units[i + 1])
                text = (text + " " + nxt.rstrip(".")).strip()
        return parts, text
    return None, None


def _meta_entry(value, source, method, **kw):
    e = {"value": value, "source": source, "method": method, "status": "found"}
    e.update(kw)
    return e


def extract_metadata(doc, case_meta=None):
    meta = collections.OrderedDict()
    units = doc.get("units") or []
    name = doc["name"]
    first = [u for u in units if (u.get("page") in (1, None)) and u["kind"] in ("heading", "para", "fragment", "footnote")][:40]
    info = doc.get("pdf_info") or {}
    jm = doc.get("jats_meta") or {}
    bib = (doc.get("bib_entries") or [None])[0]
    # title
    if jm.get("title"):
        meta["title"] = _meta_entry(jm["title"], name + ":JATS article-title", "jats")
    elif bib and bib.get("title"):
        meta["title"] = _meta_entry(bib["title"], name + ":bib title", "bibtex/ris")
    title_uids = []
    if not jm.get("title") and not (bib and bib.get("title")):
        cand, ctext = title_candidate(first)
        title_uids = [u["uid"] for u in cand] if cand else []
        it = (info.get("Title") or "").strip()
        it_ok = len(it) > 8 and not re.search(r"\.(?:dvi|tex|docx?|pdf)$|^untitled|^microsoft word|^slide \d", it, re.I)
        if cand is not None:
            src = "%s#%s" % (name, cand[0]["uid"]) + ("+" + "+".join(u["uid"] for u in cand[1:]) if len(cand) > 1 else "")
            meta["title"] = _meta_entry(ctext, src, "layout heuristic (first title-like line on page 1)")
            if it_ok and norm_key(it) != norm_key(ctext):
                if norm_key(it).startswith(norm_key(ctext)) and len(norm_key(ctext)) >= 12:
                    # layout gave the first line of a title that wraps; the PDF metadata has the whole title
                    meta["title"] = _meta_entry(it, src + " + " + name + ":pdf-info/Title", "layout first line completed by pdf info")
                else:
                    meta["title"]["alternatives"] = [{"value": it, "source": name + ":pdf-info/Title"}]
        elif it_ok:
            meta["title"] = _meta_entry(it, name + ":pdf-info/Title", "pdf info")
    # authors
    if jm.get("authors"):
        meta["authors"] = _meta_entry(jm["authors"], name + ":JATS contrib", "jats")
    elif bib and bib.get("author"):
        meta["authors"] = _meta_entry(bib["author"], name + ":bib author", "bibtex/ris")
    else:
        start = not title_uids
        names, srcs = [], []
        seen_units = 0
        for u in first:
            loc = "%s#%s" % (name, u["uid"])
            if u["uid"] in title_uids:
                start = True
                continue
            if not start:
                continue
            seen_units += 1
            t = re.sub(r"\[[\d\-\u2212X]{10,}\]", "", u["text"])          # ORCID iDs printed after names
            if RE_KNOWN_HEAD.match(t) or len(t.split()) > 40 or seen_units > 30:
                break
            if RE_AFFIL.search(t):
                # 'Ashish Vaswani* Google Brain avaswani@google.com': a name followed by a footnote mark, then affiliation
                mm = re.match(r"^\s*([A-Z\u00c0-\u017f][\w\u00c0-\u017f'\-]+(?:\s+(?:[A-Z]\.|[A-Z\u00c0-\u017f][\w\u00c0-\u017f'\-]+)){1,3})"
                              r"\s*[\u2217*\u2020\u2021\u00a7\d]", t)
                if mm and not RE_AFFIL.search(mm.group(1)):
                    names.append(mm.group(1))
                    srcs.append(loc)
                continue                    # affiliation / venue / identifier line, not an author line
            found = split_author_line(t)
            if found:
                names += found
                srcs.append(loc)
            if len(names) >= 40:
                break
        if not names:
            for u in first[:10]:
                mm = re.match(r"^\s*((?:[A-Z]\.\s*){0,3}[A-Z][\w\-\u00c0-\u017f']+)\s+et al\.?\s*\*?\s*(\([^)]{3,120}\))?", u["text"])
                if mm:
                    names = [mm.group(1).strip() + " et al." + ((" " + mm.group(2)) if mm.group(2) else "")]
                    srcs = ["%s#%s" % (name, u["uid"])]
                    break
        ia = (info.get("Author") or "").strip()
        if names:
            meta["authors"] = _meta_entry(list(dict.fromkeys(names)), ", ".join(srcs[:4]), "layout heuristic (name-like lines after the title)")
            if ia:
                meta["authors"]["alternatives"] = [{"value": ia, "source": name + ":pdf-info/Author"}]
        elif ia:
            meta["authors"] = _meta_entry([a.strip() for a in re.split(r";|,| and ", ia) if a.strip()], name + ":pdf-info/Author", "pdf info")
    # identifiers from page 1, margin text, pdf info
    margin = " ".join((doc.get("margin_text") or {}).values())
    page1 = [(u, "%s#%s" % (name, u["uid"])) for u in first]
    for blob, src in [(margin, name + ":margin text p1")] + [(u["text"], loc) for u, loc in page1] + \
            [(" ".join(str(v) for v in info.values()), name + ":pdf-info")]:
        if "arxiv" not in meta:
            m = RE_ARXIV.search(blob) or RE_ARXIV_OLD.search(blob)
            if m:
                meta["arxiv"] = _meta_entry(m.group(1), src, "regex arXiv identifier")
                if m.group(2):
                    meta.setdefault("version", _meta_entry(m.group(2), src, "arXiv version suffix"))
                if m.re is RE_ARXIV and m.group(5):
                    meta.setdefault("year", _meta_entry(int(m.group(5)), src, "date of this arXiv version%s (%s); the first version "
                                                        "may be older" % ((" " + m.group(2)) if m.group(2) else "", m.group(4))))
        if "doi" not in meta:
            m = RE_DOI.search(blob)
            if m and "arxiv" not in m.group(1).lower():
                meta["doi"] = _meta_entry(m.group(1).rstrip(".);,"), src, "regex DOI on page 1 / metadata")
    if jm.get("doi") and "doi" not in meta:
        meta["doi"] = _meta_entry(jm["doi"], name + ":JATS article-id", "jats")
    if bib and bib.get("doi") and "doi" not in meta:
        meta["doi"] = _meta_entry(bib["doi"], name + ":bib doi", "bibtex/ris")
    if "year" not in meta:
        yr = jm.get("year") or (bib or {}).get("year")
        if yr and re.match(r"^\d{4}$", str(yr)):
            meta["year"] = _meta_entry(int(yr), name + ":structured metadata", "jats/bib")
    if "year" not in meta:
        for u, loc in page1:
            m = re.search(r"(?:©|copyright|\(c\))\s*((?:19|20)\d{2})", u["text"], re.I) or \
                re.search(r"\bpublished(?: online)?:?\s+(?:\d{1,2}\s+)?[A-Z][a-z]+\.?\s+(?:\d{1,2},?\s+)?((?:19|20)\d{2})", u["text"]) or \
                re.search(r"\b(?:Conference|Proceedings|Journal|Transactions|Workshop|NeurIPS|NIPS|ICML|ICLR|CVPR|ICCV|ECCV|ACL|EMNLP|NAACL|AAAI|IJCAI|KDD)\b[^.]{0,60}?\b((?:19|20)\d{2})\b", u["text"])
            if m:
                meta["year"] = _meta_entry(int(m.group(1)), loc, "copyright/venue line on page 1")
                break
    if "journal" not in meta:
        for u, loc in page1:
            m = re.search(r"((?:\d+(?:st|nd|rd|th)\s+)?(?:Conference|Proceedings|Journal|Transactions|Workshop|Symposium)[^.\n]{3,100})", u["text"])
            if m and len(u["text"]) < 300:
                meta["journal"] = _meta_entry(clip(m.group(1), 120), loc, "venue line on page 1")
                break
    if "version" not in meta:
        m = re.search(r"(?:^|[_\-.])v(\d{1,2})(?:[_\-.]|$)", os.path.splitext(name)[0], re.I)
        if m:
            meta["version"] = _meta_entry("v" + m.group(1), name + ":file name", "file name pattern")
    # data / code sources anywhere in the document
    ds = []
    seen = set()
    for u in units:
        for kind, pat in DATA_PATTERNS:
            for m in re.finditer(pat, u["text"]):
                v = m.group(0).rstrip(".,;")
                if v in seen:
                    continue
                seen.add(v)
                ds.append({"type": kind, "value": v, "source": "%s#%s" % (name, u["uid"])})
                if len(ds) >= 60:
                    break
    if ds:
        meta["data_sources"] = ds
    # case-provided metadata (explicit, wins over heuristics, keeps the heuristic as alternative)
    for k, v in (case_meta or {}).items():
        if k in ("title", "authors", "year", "doi", "arxiv", "version", "journal", "url", "pmid") and v not in (None, "", []):
            prev = meta.get(k)
            meta[k] = _meta_entry(v, "case.json", "case-provided")
            if prev and norm_key(str(prev.get("value"))) != norm_key(str(v)):
                meta[k]["alternatives"] = [{"value": prev.get("value"), "source": prev.get("source")}]
                meta[k]["status"] = "conflict"
    for k in ("title", "authors", "year", "doi", "version"):
        if k not in meta:
            meta[k] = {"value": None, "status": "missing", "reason": "not found in the material (not guessed)"}
    return meta


def case_metadata(case):
    outm = {}
    if not isinstance(case, dict):
        return outm
    for container in ("paper", "source", "metadata", "publication", "article", "material", "document"):
        v = case.get(container)
        if isinstance(v, dict):
            for k in ("title", "authors", "year", "doi", "arxiv", "version", "journal", "url", "pmid"):
                if v.get(k) not in (None, ""):
                    outm[k] = v[k]
    for k in ("doi", "title", "year", "authors"):
        if case.get(k) not in (None, "") and k not in outm:
            outm[k] = case[k]
    return outm


def link_supplements(docs):
    """A material whose file name is mentioned in another document's text is recorded as part of that document
    (e.g. 'Table 1 in the supplementary file table1.csv'). Evidence-based only: no mention, no link."""
    prim = [d for d in docs if d["kind"] in ("pdf", "xml", "html", "htm", "docx", "txt", "md") and d["units"]]
    for d in docs:
        if (d.get("meta") or {}).get("title", {}).get("value"):
            continue
        stem = os.path.splitext(d["name"])[0].lower()
        for p in prim:
            if p is d:
                continue
            hit = None
            for u in p["units"]:
                low = u["text"].lower()
                if d["name"].lower() in low or (len(stem) >= 6 and re.search(r"\b%s\b" % re.escape(stem), low)):
                    hit = u
                    break
            if hit is not None:
                d["meta"]["part_of"] = {"value": p["name"], "key": p["key"], "source": "%s#%s" % (p["name"], hit["uid"]),
                                        "method": "file name mentioned in %s" % p["name"], "status": "found"}
                break


def same_work(a, b):
    """Two documents are versions of one work if a DOI, an arXiv id or the normalised title matches."""
    if a is None or b is None:
        return False
    ma, mb = a.get("meta") or {}, b.get("meta") or {}
    for k in ("doi", "arxiv", "title"):
        va, vb = (ma.get(k) or {}).get("value"), (mb.get(k) or {}).get("value")
        if va and vb and norm_key(str(va)) == norm_key(str(vb)):
            return True
    return False


def work_key(doc):
    m = doc.get("meta") or {}
    if (m.get("arxiv") or {}).get("value"):
        return "arxiv:" + str(m["arxiv"]["value"])
    if (m.get("doi") or {}).get("value"):
        return "doi:" + str(m["doi"]["value"]).lower()
    if (m.get("title") or {}).get("value"):
        return "title:" + norm_key(str(m["title"]["value"]))[:80]
    return "file:" + doc["key"]


# =============================================================================
#  WORKSPACE
# =============================================================================
def default_dir(env, preferred, tag):
    v = os.environ.get(env)
    if v:
        return os.path.abspath(v)
    if os.path.isdir(os.path.dirname(preferred)) and (os.path.isdir(preferred) or os.access(os.path.dirname(preferred), os.W_OK)):
        try:
            os.makedirs(preferred, exist_ok=True)
            if os.access(preferred, os.W_OK):
                return preferred
        except OSError:
            pass
    uid = getattr(os, "getuid", lambda: 0)()
    return os.path.join(tempfile.gettempdir(), "nanopub-%s-%s" % (tag, uid))


class Workspace(object):
    def __init__(self, work=None, outdir=None):
        self.work = os.path.abspath(work) if work else default_dir("NANOPUB_WORK", "/app/work/nanopub", "work")
        self.out = os.path.abspath(outdir) if outdir else default_dir("NANOPUB_OUT", "/app/output", "out")
        self.out_explicit = bool(outdir) or bool(os.environ.get("NANOPUB_OUT"))
        self.p_state = os.path.join(self.work, "state.json")
        self.p_index = os.path.join(self.work, "index.json")
        self.state = None
        self.docs = None
        self._idx = None

    def exists(self):
        return os.path.isfile(self.p_state)

    def load(self):
        if not self.exists():
            raise NpError("no_workspace", "no workspace at %s" % self.work,
                          "run `python3 nanopub.py init` first (or pass the same --work/--out as before)")
        self.state = load_json_file(self.p_state, "workspace state")
        if self.state.get("state_version") != STATE_VERSION:
            raise NpError("state_version", "workspace was written by another version of nanopub.py", "run `init --force`")
        try:
            self.docs = load_json_file(self.p_index, "material index")["docs"]
        except NpError as e:
            raise NpError("index_missing", "material index unreadable: %s" % e.message, "run `init --force` to rebuild it")
        if self.state.get("out_dir") and not self.out_explicit:
            self.out = self.state["out_dir"]          # same outputs as at init unless --out / NANOPUB_OUT says otherwise
        elif self.state.get("out_dir") != self.out:
            self.state["out_dir"] = self.out
        return self

    @property
    def idx(self):
        if self._idx is None:
            self._idx = Index(self.docs)
        return self._idx

    def save(self):
        os.makedirs(self.work, exist_ok=True)
        self.state["updated"] = now_iso()
        atomic_write_json(self.p_state, self.state, indent=1)

    def save_index(self):
        atomic_write_json(self.p_index, {"index_version": INDEX_VERSION, "docs": self.docs}, indent=None)
        self._idx = None

    def log(self, action, target=None, detail=None):
        self.state.setdefault("change_log", []).append({"time": now_iso(), "action": action, "id": target, "detail": detail})


# =============================================================================
#  INIT
# =============================================================================
CONTRACT_KEYS = ("output_contract", "outputContract", "output_schema", "result_schema", "expected_output", "output_format")


def find_contract(case, task_text):
    def walk(o, depth=0):
        if depth > 4 or not isinstance(o, dict):
            return None
        for k in CONTRACT_KEYS:
            if k in o:
                return o[k]
        for v in o.values():
            r = walk(v, depth + 1)
            if r is not None:
                return r
        return None
    c = walk(case)
    if c is not None:
        return c, "case.json"
    m = re.search(r"output_contract[^\n]*\n+```(?:json)?\s*\n(.*?)```", task_text or "", re.S | re.I)
    if m:
        try:
            return json.loads(m.group(1)), "task.md"
        except ValueError:
            return m.group(1), "task.md"
    return None, None


def discover_materials(case, case_dir, input_dir, extra):
    found = collections.OrderedDict()
    missing = []
    skip_names = set(["case.json", "task.md"])
    roots = [d for d in (case_dir, input_dir) if d]

    def consider(p, declared=None):
        rp = os.path.realpath(p)
        if os.path.isfile(rp) and os.path.basename(rp) not in skip_names and not os.path.basename(rp).startswith("."):
            found.setdefault(rp, declared or "found in input directory")

    def walk(o, path=""):
        if isinstance(o, dict):
            for k, v in o.items():
                if k in CONTRACT_KEYS:
                    continue
                walk(v, path + "/" + str(k))
        elif isinstance(o, list):
            for i, v in enumerate(o):
                walk(v, "%s/%d" % (path, i))
        elif isinstance(o, str) and len(o) < 500 and re.search(r"\.[A-Za-z0-9]{2,5}$", o.strip()) and "/" not in o.strip()[:1] + "x":
            s = o.strip()
            ok = False
            for c in ([s] if os.path.isabs(s) else [os.path.join(r, s) for r in roots]):
                if os.path.isfile(c):
                    consider(c, "case.json:%s" % path)
                    ok = True
                    break
            if not ok and re.search(r"\.(pdf|txt|md|csv|tsv|xlsx|docx|json|xml|html?|bib|ris|png|jpe?g|tiff?)$", s, re.I) \
                    and os.path.basename(s) not in skip_names:
                missing.append({"path": s, "declared": "case.json:%s" % path})
        elif isinstance(o, str) and os.path.isabs(o.strip()) and os.path.isfile(o.strip()):
            consider(o.strip(), "case.json:%s" % path)
    walk(case)
    for r in roots:
        if r and os.path.isdir(r):
            for dp, dn, fn in os.walk(r):
                dn[:] = [d for d in dn if not d.startswith(".") and d not in ("__pycache__",)]
                for f in sorted(fn):
                    consider(os.path.join(dp, f))
    for x in extra or []:
        if os.path.isfile(x):
            found[os.path.realpath(x)] = "--material"
        else:
            missing.append({"path": x, "declared": "--material"})
    return found, missing


def recover_case_fields(raw):
    """Best effort for a truncated/damaged case.json: decode the value of each known key on its own."""
    dec = json.JSONDecoder()
    got = collections.OrderedDict()
    for key in ("case_id",) + CONTRACT_KEYS + ("questions", "materials", "files", "inputs", "claims", "paper", "metadata"):
        m = re.search(r'"%s"\s*:\s*' % re.escape(key), raw)
        if not m:
            continue
        try:
            val, _ = dec.raw_decode(raw, m.end())
        except ValueError:
            continue
        got[key] = val
    if not any(k in got for k in ("materials", "files", "inputs")):
        names = re.findall(r'"([^"\\/]{1,200}\.(?:pdf|txt|md|csv|tsv|xlsx|docx|json|xml|html?|bib|ris|png|jpe?g|tiff?))"', raw, re.I)
        if names:
            got["materials"] = list(dict.fromkeys(names))
    return dict(got)


def cmd_init(a):
    ws = Workspace(a.work, a.out)
    if ws.exists() and not a.force:
        out("A workspace already exists at %s (use `status`, or `init --force` to rebuild it)." % ws.work)
        return 0
    case_path = a.case
    input_dir = a.input
    if case_path is None:
        cands = [os.path.join(input_dir, "case.json")] if input_dir else ["/input/case.json"]
        case_path = next((c for c in cands if os.path.isfile(c)), None)
    if input_dir is None:
        input_dir = os.path.dirname(os.path.abspath(case_path)) if case_path else ("/input" if os.path.isdir("/input") and not a.material else None)
    case, case_issues = {}, []
    if case_path:
        try:
            case = load_json_file(case_path, "case.json")
            if not isinstance(case, dict):
                case_issues.append("case.json is a %s, not an object; only materials are used" % type(case).__name__)
                case = {}
        except NpError as e:
            case_issues.append(e.message)
            raw = ""
            try:
                raw = open(case_path, "rb").read().decode("utf-8", "replace")
            except OSError:
                pass
            case = recover_case_fields(raw)
            if case:
                case_issues.append("recovered from the damaged case.json: %s (verify them)" % ", ".join(sorted(case)))
    elif not a.material:
        raise NpError("no_case", "no case.json found (looked at %s)" % ("/input/case.json" if not a.input else a.input),
                      "pass --case PATH, or --material FILE for a run without a case")
    case_id = case.get("case_id") if isinstance(case, dict) else None
    if case_id is None:
        case_id = a.case_id or (case.get("id") if isinstance(case, dict) else None)
        if case_id is None:
            case_issues.append("case_id not found in case.json")
    task_path = None
    for d in [os.path.dirname(os.path.abspath(case_path))] if case_path else []:
        for nm in ("task.md", "TASK.md", "task.txt"):
            if os.path.isfile(os.path.join(d, nm)):
                task_path = os.path.join(d, nm)
                break
    task_text = ""
    if task_path:
        task_text = open(task_path, "rb").read().decode("utf-8", "replace")
    contract_raw, contract_src = find_contract(case, task_text)
    root, cnotes = parse_contract(contract_raw)
    files, missing = discover_materials(case, os.path.dirname(os.path.abspath(case_path)) if case_path else None,
                                        input_dir if input_dir and os.path.isdir(input_dir) else None, a.material)
    opts = {"pdf_backend": a.pdf_backend, "ocr": a.ocr, "lang": a.lang, "work": ws.work, "tables": not a.no_tables}
    docs, used = [], set()
    t0 = time.time()
    for path, declared in files.items():
        base = os.path.basename(path)
        key = slug(os.path.splitext(base)[0], 32)
        k2, n = key, 2
        while k2 in used:
            k2, n = "%s-%d" % (key, n), n + 1
        used.add(k2)
        name = base if base not in [d["name"] for d in docs] else os.path.relpath(path, input_dir or os.path.dirname(path))
        d = read_material(path, k2, name, opts)
        d["declared"] = declared
        d["meta"] = extract_metadata(d, case_metadata(case))
        docs.append(d)
    for mi in missing:
        case_issues.append("material %s (%s) does not exist" % (mi["path"], mi["declared"]))
    qs_found = find_questions(case, task_text)
    for q in qs_found:
        if q.get("duplicate_id"):
            case_issues.append("question id %s is used more than once in the case; the repeated question (%s) is answered "
                               "with question_id %s and exported with the original id %s" % (q["id"], clip(q["text"], 50), q["key"], q["id"]))
    link_supplements(docs)
    for d in docs:
        d["work_key"] = work_key(d)
    ws.docs = docs
    req_files = find_required_files(root, task_text, case)
    ws.state = {"state_version": STATE_VERSION, "tool_version": VERSION, "created": now_iso(), "case_id": case_id,
                "case_path": os.path.abspath(case_path) if case_path else None, "task_path": task_path,
                "input_dir": os.path.abspath(input_dir) if input_dir else None, "out_dir": ws.out, "contract": root,
                "contract_source": contract_src, "contract_notes": cnotes, "contract_raw": contract_raw,
                "questions": qs_found, "claims": find_claims(case), "required_files": req_files,
                "case_issues": case_issues, "missing_materials": missing, "assertions": collections.OrderedDict(),
                "answers": collections.OrderedDict(), "rejected": [], "overlay": collections.OrderedDict(),
                "status_override": None, "change_log": [], "opts": opts, "backends": backend_inventory(),
                "index_files": dict((d["key"], d.get("sha256")) for d in docs), "read_seconds": round(time.time() - t0, 2)}
    ws.log("init", None, "%d material(s), %d question(s), contract from %s" % (len(docs), len(ws.state["questions"]), contract_src))
    ws.save_index()
    ws.save()
    rep = do_export(ws, quiet=True)
    # ---- summary for the Agent -------------------------------------------------------------
    out("nanopub.py %s | case_id: %s | workspace: %s | outputs: %s" % (VERSION, case_id, ws.work, ws.out))
    if os.path.isdir("/app") and not ws.out_explicit and os.path.abspath(ws.out) != "/app/output":
        out("  ! WARNING: /app/output is not writable here, so outputs go to %s; pass --out or copy result.json to the "
            "expected output directory" % ws.out)
    for ci in case_issues:
        out("  ! " + ci)
    if task_text:
        out("--- task.md (%d chars) ---" % len(task_text))
        out(clip(task_text, a.task_chars) if len(task_text) > a.task_chars else task_text.strip())
        out("---")
    out("Output contract (%s):" % (contract_src or "not found"))
    for l in contract_tree_lines(root) or ["  (none: result.json will use the default structure; see README)"]:
        out("  " + l)
    for n in cnotes:
        out("  note: " + n)
    if ws.state["questions"]:
        out("Questions (%d): %s" % (len(ws.state["questions"]), "; ".join("%s=%s" % (q.get("key") or q["id"], clip(q["text"], 60))
                                                                          for q in ws.state["questions"][:12])))
    if ws.state["claims"]:
        out("Claims to verify (%d): %s" % (len(ws.state["claims"]), "; ".join("%s=%s" % (c["id"], clip(c["text"], 60)) for c in ws.state["claims"][:12])))
    if req_files:
        out("Required files: %s" % ", ".join("%s (%s)" % (k, v) for k, v in req_files.items()))
    out("Materials (%d, read in %.1fs):" % (len(docs), time.time() - t0))
    for d in docs:
        kinds = collections.Counter(u["kind"] for u in d["units"])
        m = d["meta"]
        idbits = ["%s=%s" % (k, clip(str(m[k]["value"]), 40)) for k in ("title", "year", "doi", "arxiv", "version") if (m.get(k) or {}).get("value")]
        if isinstance((m.get("authors") or {}).get("value"), list):
            idbits.append("authors=%d (%s)" % (len(m["authors"]["value"]), m["authors"].get("method", "")))
        miss = [k for k in ("title", "authors", "year", "doi") if not (m.get(k) or {}).get("value")]
        if m.get("part_of"):
            idbits.append("part of %s (named at %s)" % (m["part_of"]["value"], m["part_of"]["source"]))
            miss = []
        out("  %s [%s, %s pages, backend=%s, text=%s] %d units (%s)" % (
            d["name"], d["kind"], d.get("pages") or "-", d.get("backend") or "-", d["text_layer"], len(d["units"]),
            ", ".join("%s %d" % kv for kv in kinds.most_common(6))))
        if idbits:
            out("     metadata found: " + "; ".join(idbits))
        if miss:
            out("     metadata missing: %s (do not guess)" % ", ".join(miss))
        for i in d["issues"]:
            out("     ! %s: %s" % (i["code"], i["message"]))
    out("result.json written now (status=%s). Next: outline/find/show to read; add assertions in batches; export." % rep["status"])
    return 0


# =============================================================================
#  EXPORT / STATUS
# =============================================================================
HIGH_RISK = ("value_not_in_evidence", "unit_mismatch", "group_value_mismatch", "causal_from_correlation", "nonsig_as_equivalence",
             "hedge_dropped", "polarity_check", "compound_assertion", "pronoun_without_antecedent", "entity_not_in_evidence",
             "equivalence_unsupported", "counter_evidence", "not_reported_but_found", "derived_value", "locator_corrected",
             "quote_corrected", "unreadable_but_text", "nonsig_unsupported")


def accepted_records(state):
    return [r for r in state["assertions"].values()]


def first_pos(idx, r):
    for e in r.get("evidence") or []:
        if e.get("resolved"):
            p = idx.pos.get((e["doc_key"], e["uid"]), (999, 99999))
            return (p[0], p[1], e.get("char_start") or 0)
    return (999, 99999, 0)


def open_findings(r):
    rv = r.get("reviewed") or {}
    return [(s, c, m) for (s, c, m) in r.get("findings") or [] if s == "warn" and c not in rv]


def build_ctx(ws):
    st, idx = ws.state, ws.idx
    docs = ws.docs
    by_key = dict((d["key"], d) for d in docs)
    doc_iris = {}
    for d in docs:
        m = d.get("meta") or {}
        if (m.get("doi") or {}).get("value"):
            doc_iris[d["key"]] = "https://doi.org/" + str(m["doi"]["value"])
        elif (m.get("arxiv") or {}).get("value"):
            v = (m.get("version") or {}).get("value") or ""
            doc_iris[d["key"]] = "https://arxiv.org/abs/%s%s" % (m["arxiv"]["value"], v if str(v).startswith("v") else "")
        elif d.get("sha256"):
            doc_iris[d["key"]] = "ni:///sha-256;" + base64.urlsafe_b64encode(bytes.fromhex(d["sha256"])).decode("ascii").rstrip("=")
    recs = sorted(accepted_records(st), key=lambda r: (first_pos(idx, r), r.get("label") or "", r["id"]))
    case_slug = slug(str(st.get("case_id") or "case"))
    for r in recs:
        r["np_iri"] = NP_BASE + case_slug + "/" + r["id"]
    by_ref = {}
    for r in recs:
        by_ref[r["id"]] = r
        if r.get("label"):
            by_ref[r["label"]] = r
    answers = []
    qmap = collections.OrderedDict((q.get("key") or q["id"], q) for q in st.get("questions") or [])
    for qkey, q in qmap.items():
        a = st["answers"].get(qkey)
        if a:
            a = dict(a)
            a["question_text"] = q.get("text")
            a["question_id"] = q["id"]          # 'Q1#2' (second question sharing a duplicated id) is exported as 'Q1'
            a["answer_key"] = qkey
            answers.append(a)
        else:
            answers.append({"question_id": q["id"], "answer_key": qkey, "question_text": q.get("text"), "answer": None,
                            "status": "cannot_determine", "evidence": [], "assertion_ids": [],
                            "confidence_basis": "no answer was submitted", "extra": {}, "unanswered": True})
    for qid, a in st["answers"].items():
        if qid not in qmap:
            answers.append(dict(a, question_text=None))
    primary = next((d for d in docs if d["kind"] == "pdf" and d["units"]), None) or next((d for d in docs if d["units"]), None)
    return {"case_id": st.get("case_id"), "created": st["created"], "docs": docs, "docs_by_key": by_key, "doc_iris": doc_iris,
            "assertions": recs, "assertions_by_ref": by_ref, "answers": answers, "questions": list(qmap.values()),
            "primary_doc": primary, "conflicts": st.get("conflicts") or [], "change_log": st.get("change_log") or [],
            "uncertainty": [], "artifacts": {}, "status": "partial", "status_reason": "", "summary": ""}


def unverified_claims(st, ctx):
    covered = set()
    for r in ctx["assertions"]:
        covered.update([r.get("label"), r.get("question_id"), r["id"]] + list(r.get("aliases") or []))
        ex = r.get("extra") or {}
        for k in ("claim_id", "claimid"):
            if ex.get(k):
                covered.add(str(ex[k]))
    return [c for c in st.get("claims") or [] if c["id"] not in covered]


def build_uncertainty(ws, ctx, validation):
    st = ws.state
    U = []
    live = set(r.get("label") or r["id"] for r in ctx["assertions"]) | set(r["id"] for r in ctx["assertions"])
    for rj in st.get("rejected") or []:
        if rj.get("label") and rj["label"] in live:
            continue
        if rj.get("superseded"):
            continue
        U.append({"type": "rejected", "id": rj.get("label") or rj.get("where"), "location": None,
                  "detail": "; ".join(m for s, c, m in rj["findings"] if s == "reject")[:400],
                  "action": "fix and re-submit with `add`, or leave out"})
    for r in ctx["assertions"]:
        for s, c, m in open_findings(r):
            loc = next((e.get("locator_resolved") for e in r.get("evidence") or [] if e.get("resolved")), None)
            U.append({"type": "check_warning", "id": r.get("label") or r["id"], "location": loc, "detail": "%s: %s" % (c, m),
                      "action": "verify against the source; fix the record or add reviewed:{%s: reason}" % c})
        if r.get("evidence_type") in ("not_reported", "unreadable", "conflicting"):
            U.append({"type": r["evidence_type"], "id": r.get("label") or r["id"], "location": None,
                      "detail": clip(r.get("text"), 200) + ((" (searched: %s)" % ", ".join(map(str, r.get("searched") or [])))
                                                            if r.get("searched") else ""), "action": None})
    for x in st.get("conflicts") or []:
        U.append({"type": "conflict", "id": ", ".join(x["assertions"]), "location": None, "detail": "%s: %s" % (x["type"], x["detail"]),
                  "action": "both sides kept; record the resolution in notes"})
    for a in ctx["answers"]:
        if not a.get("unanswered"):
            for s, c, m in open_findings(a):
                U.append({"type": "check_warning", "id": a["question_id"], "location": None, "detail": "%s: %s" % (c, m),
                          "action": "verify; fix the answer or add reviewed:{%s: reason}" % c})
    for c in unverified_claims(st, ctx):
        U.append({"type": "unverified_claim", "id": c["id"], "location": "case.json", "detail": clip(c.get("text"), 200),
                  "action": "add an assertion with this id (verdict supported/contradicted/... and evidence), or not_reported"})
    for a in ctx["answers"]:
        key = a.get("answer_key") or a["question_id"]
        if a.get("unanswered"):
            U.append({"type": "unanswered", "id": key, "location": None, "detail": clip(a.get("question_text"), 200),
                      "action": "answer with `add` (kind answer, question_id %s) or mark cannot_determine/not_reported" % key})
        elif a.get("status") in ("not_reported", "cannot_determine", "conflicting", "unreadable"):
            U.append({"type": a["status"], "id": key, "location": None,
                      "detail": clip(str(a.get("answer") or a.get("confidence_basis") or ""), 200), "action": None})
    for d in ws.docs:
        m = d.get("meta") or {}
        if m.get("part_of"):
            U.append({"type": "metadata_inherited", "id": d["name"], "location": m["part_of"]["source"],
                      "detail": "bibliographic fields taken from %s, which names this file" % m["part_of"]["value"], "action": None})
        miss = [k for k in ("title", "authors", "year", "doi") if not (m.get(k) or {}).get("value")]
        if miss and not m.get("part_of"):
            U.append({"type": "metadata_missing", "id": d["name"], "location": None,
                      "detail": "%s not found in the material (not guessed)" % ", ".join(miss),
                      "action": "`meta --set` only with a source locator"})
        for k in ("title", "authors", "year", "doi", "arxiv", "version", "journal"):
            if (m.get(k) or {}).get("status") == "conflict":
                U.append({"type": "metadata_conflict", "id": d["name"], "location": None,
                          "detail": "%s: case.json says %r, the material says %r" % (
                              k, clip(str(m[k].get("value")), 60), clip(str((m[k].get("alternatives") or [{}])[0].get("value")), 60)),
                          "action": "check which is right; both are kept"})
        for i in d.get("issues") or []:
            if i["code"] in ("furniture",):
                continue
            U.append({"type": "material_issue", "id": d["name"], "location": ("pages " + compact_ranges(i["pages"])) if i.get("pages") else None,
                      "detail": "%s: %s" % (i["code"], i["message"]), "action": i.get("hint")})
    for mi in st.get("missing_materials") or []:
        U.append({"type": "material_missing", "id": mi["path"], "location": mi["declared"], "detail": "declared material not found",
                  "action": "provide the file"})
    for ci in st.get("case_issues") or []:
        U.append({"type": "case_issue", "id": None, "location": "case.json", "detail": ci, "action": None})
    for v in validation or []:
        if v["severity"] == "error":
            U.append({"type": "contract_" + v["code"], "id": v["path"], "location": None, "detail": v["message"],
                      "action": "fill via record fields or `set`"})
    return U


def compute_status(ws, ctx, validation, readback):
    st = ws.state
    readable = [d for d in ws.docs if d["units"]]
    n_ok = len(ctx["assertions"]) + len([a for a in ctx["answers"] if not a.get("unanswered")])
    reasons, details = [], {"materials_missing": [], "unreadable": [], "cannot_determine": [], "errors": []}
    if not ws.docs:
        details["materials_missing"].append("no material files found")
    for d in ws.docs:
        if not d["units"]:
            details["materials_missing" if any(i["code"] in ("unreadable_file", "empty_file") for i in d["issues"]) else "unreadable"].append(
                "%s: %s" % (d["name"], "; ".join(i["message"] for i in d["issues"]) or "no text"))
        elif d.get("no_text_pages"):
            details["unreadable"].append("%s pages %s" % (d["name"], compact_ranges(d["no_text_pages"])))
    for mi in st.get("missing_materials") or []:
        details["materials_missing"].append(mi["path"])
    for a in ctx["answers"]:
        if a.get("status") in ("cannot_determine", "not_reported") or a.get("unanswered"):
            details["cannot_determine"].append(a["question_id"] + (" (unanswered)" if a.get("unanswered") else " (%s)" % a["status"]))
    pend = [rj for rj in st.get("rejected") or [] if not rj.get("superseded")]
    live = set(r.get("label") or r["id"] for r in ctx["assertions"])
    pend = [rj for rj in pend if not (rj.get("label") and rj["label"] in live)]
    risky = [(r.get("label") or r["id"], c) for r in ctx["assertions"] for s, c, m in open_findings(r)]
    risky += [(a["question_id"], c) for a in ctx["answers"] if not a.get("unanswered") for s, c, m in open_findings(a)]
    risky.sort(key=lambda x: 0 if x[1] in HIGH_RISK else 1)
    verr = [v for v in validation or [] if v["severity"] == "error"]
    if readback and readback.get("errors"):
        details["errors"] += readback["errors"]
    if not readable and n_ok == 0:
        status = "failed"
        reasons.append("no readable material" if ws.docs else "no material found")
    else:
        if pend:
            reasons.append("%d rejected submission(s) not fixed" % len(pend))
        if any(a.get("unanswered") for a in ctx["answers"]):
            reasons.append("%d question(s) unanswered" % sum(1 for a in ctx["answers"] if a.get("unanswered")))
        uc = unverified_claims(st, ctx)
        if uc:
            reasons.append("%d case claim(s) not addressed (%s)" % (len(uc), ", ".join(c["id"] for c in uc[:5])))
        if verr:
            reasons.append("%d contract problem(s) (e.g. %s %s)" % (len(verr), verr[0]["path"], verr[0]["code"]))
        if risky:
            reasons.append("%d unresolved review prompt(s) (e.g. %s %s)" % (len(risky), risky[0][0], risky[0][1]))
        if details["unreadable"] or details["materials_missing"]:
            reasons.append("material gaps: %s" % "; ".join((details["materials_missing"] + details["unreadable"])[:3]))
        if readback and readback.get("errors"):
            reasons.append("RDF read-back problems: %s" % readback["errors"][0])
        if n_ok == 0:
            reasons.append("no assertion or answer recorded yet")
        status = "partial" if reasons else "success"
    if details["cannot_determine"] and status == "success":
        reasons.append("answered with explicit not_reported/cannot_determine: %s" % ", ".join(details["cannot_determine"][:5]))
    ov = st.get("status_override")
    if ov:
        reasons.insert(0, "status set by agent: %s" % ov.get("reason"))
        status = ov["status"]
    return status, ("; ".join(reasons) if reasons else "all contract fields filled, all assertions verified, no open review prompts"), details


def default_result(ctx):
    tv = TopView(ctx)
    res = collections.OrderedDict()
    res["case_id"] = ctx["case_id"]
    res["assertions"] = [plain_view(v) for v in tv.get("assertions", None)]
    if ctx["answers"]:
        res["answers"] = [plain_view(v) for v in tv.get("answers", None)]
    res["sources"] = [plain_view(v) for v in tv.get("sources", None)]
    return res


def do_export(ws, quiet=False, formats=None):
    st = ws.state
    os.makedirs(ws.out, exist_ok=True)
    ctx = build_ctx(ws)
    arts = collections.OrderedDict()
    arts["result"] = os.path.join(ws.out, "result.json")
    arts["jsonl"] = os.path.join(ws.out, "assertions.jsonl")
    arts["review_md"] = os.path.join(ws.out, "review.md")
    arts["review_csv"] = os.path.join(ws.out, "review.csv")
    arts["trig"] = os.path.join(ws.out, "nanopubs.trig")
    arts["nquads"] = os.path.join(ws.out, "nanopubs.nq")
    arts["run_report"] = os.path.join(ws.out, "run_report.json")
    ctx["artifacts"] = arts
    # RDF + read-back
    quads = []
    for r in ctx["assertions"]:
        quads += nanopub_quads(ctx, r)
    header = "nanopub.py %s | case %s | local, unpublished, unsigned nanopublications" % (VERSION, ctx["case_id"])
    trig, nq = write_trig(quads, header), write_nquads(quads)
    atomic_write_text(arts["trig"], trig)
    atomic_write_text(arts["nquads"], nq)
    readback = readback_check(trig, nq, quads, ctx)
    # contract mapping (two passes: provisional status, then final)
    root = st.get("contract")
    result, trace, validation = None, [], []
    for _pass in (1, 2):
        ctx["uncertainty"] = build_uncertainty(ws, ctx, validation)
        status, reason, details = compute_status(ws, ctx, validation, readback)
        ctx["status"], ctx["status_reason"] = status, reason
        ctx["summary"] = "%d assertion(s), %d answer(s) from %d material(s); status %s: %s" % (
            len(ctx["assertions"]), len([a for a in ctx["answers"] if not a.get("unanswered")]), len(ws.docs), status, reason)
        trace = []
        if root and root.get("children") is not None:
            result = assemble(root["children"], TopView(ctx), trace, "")
            if "case_id" not in result:
                result = collections.OrderedDict([("case_id", ctx["case_id"])] + list(result.items()))
            result["case_id"] = ctx["case_id"]
            if root.get("additional") is not False:
                std = collections.OrderedDict([("status", status), ("status_reason", reason),
                                               ("sources", [plain_view(DocView(ctx, d)) for d in ws.docs]),
                                               ("uncertainty", ctx["uncertainty"]), ("change_log", st.get("change_log") or [])])
                for k, v in std.items():
                    if k not in result:
                        result[k] = v
        else:
            result = default_result(ctx)
            for k, v in (("status", status), ("status_reason", reason), ("uncertainty", ctx["uncertainty"]),
                         ("change_log", st.get("change_log") or [])):
                result[k] = v
        for path, value in (st.get("overlay") or {}).items():
            set_path(result, path, value)
        result["case_id"] = ctx["case_id"]
        validation = []
        if root:
            validate_against(result, root, "", validation)
            names = [c["name"] for c in root.get("children") or []]
            got = [k for k in result.keys() if k in names]
            if got != [n for n in names if n in result]:
                validation.append({"path": "/", "code": "order", "severity": "warn", "message": "field order differs from the contract"})
        if result.get("case_id") != ctx["case_id"]:
            validation.append({"path": "/case_id", "code": "case_id_mismatch", "severity": "error",
                               "message": "case_id %r differs from case.json %r" % (result.get("case_id"), ctx["case_id"])})
    # required files
    for fn, why in (st.get("required_files") or {}).items():
        p = os.path.join(ws.out, fn)
        alias = {"nanopubs.trig": arts["trig"], "nanopubs.nq": arts["nquads"], "assertions.jsonl": arts["jsonl"],
                 "review.md": arts["review_md"], "review.csv": arts["review_csv"]}
        low = fn.lower()
        src = alias.get(fn) or (arts["trig"] if low.endswith(".trig") else arts["nquads"] if low.endswith((".nq", ".nquads"))
                                else arts["jsonl"] if low.endswith(".jsonl") else None)
        if src and os.path.abspath(src) != os.path.abspath(p):
            arts[fn] = p
    ext_validation = jsonschema_check(result, st.get("contract_raw"))
    atomic_write_json(arts["result"], result)
    write_jsonl(arts["jsonl"], ctx)
    atomic_write_text(arts["review_md"], review_markdown(ws, ctx, status, reason))
    write_review_csv(arts["review_csv"], ctx)
    for fn in (st.get("required_files") or {}):
        p = os.path.join(ws.out, fn)
        low = fn.lower()
        src = arts["trig"] if low.endswith(".trig") else arts["nquads"] if low.endswith((".nq", ".nquads")) else \
            arts["jsonl"] if low.endswith(".jsonl") else arts["review_md"] if low == "review.md" else arts["review_csv"] if low == "review.csv" else None
        if src and os.path.abspath(src) != os.path.abspath(p):
            shutil.copyfile(src, p)
    missing_files = [fn for fn in (st.get("required_files") or {}) if not os.path.isfile(os.path.join(ws.out, fn))]
    for fn in missing_files:
        validation.append({"path": fn, "code": "required_file_missing", "severity": "error",
                           "message": "required file %s was not produced; create it under %s" % (fn, ws.out)})
    report = collections.OrderedDict([
        ("tool", "nanopub.py %s" % VERSION), ("case_id", ctx["case_id"]), ("generated", now_iso()), ("status", status),
        ("status_reason", reason), ("status_details", details),
        ("counts", {"assertions": len(ctx["assertions"]), "answers": len([a for a in ctx["answers"] if not a.get("unanswered")]),
                    "questions": len(ctx["questions"]), "rejected_pending": sum(1 for u in ctx["uncertainty"] if u["type"] == "rejected"),
                    "open_review_prompts": sum(1 for u in ctx["uncertainty"] if u["type"] == "check_warning"),
                    "nanopublications": readback.get("nanopubs"), "quads": len(quads)}),
        ("validation", validation), ("jsonschema_validation", ext_validation),
        ("uncertainty", ctx["uncertainty"]), ("conflicts", st.get("conflicts") or []), ("change_log", st.get("change_log") or []),
        ("mapping_trace", trace[:400]),
        ("rdf_readback", readback), ("materials", [dict((k, d.get(k)) for k in ("name", "kind", "sha256", "pages", "backend",
                                                                                  "backend_attempts", "text_layer", "issues", "ocr_pages",
                                                                                  "no_text_pages", "work_key")) for d in ws.docs]),
        ("environment", {"python": sys.version.split()[0], "backends": st.get("backends")}),
        ("artifacts", arts)])
    atomic_write_json(arts["run_report"], report)
    st["last_export"] = {"time": now_iso(), "status": status, "reason": reason, "validation_errors": sum(1 for v in validation if v["severity"] == "error")}
    ws.save()
    return {"status": status, "reason": reason, "validation": validation, "readback": readback, "result": result,
            "ext_validation": ext_validation, "trace": trace, "artifacts": arts}


def set_path(obj, path, value):
    parts = [p for p in re.split(r"[/.]", path.strip("/")) if p != ""]
    cur = obj
    for i, p in enumerate(parts):
        last = i == len(parts) - 1
        key = int(p) if isinstance(cur, list) and p.isdigit() else p
        if last:
            if isinstance(cur, list) and isinstance(key, int) and key < len(cur):
                cur[key] = value
            elif isinstance(cur, dict):
                cur[key] = value
            return
        if isinstance(cur, dict):
            if cur.get(key) is None:
                cur[key] = collections.OrderedDict()
            cur = cur[key]
        elif isinstance(cur, list) and isinstance(key, int) and key < len(cur):
            cur = cur[key]
        else:
            return


def readback_check(trig, nq, quads, ctx):
    rep = collections.OrderedDict([("nanopubs", 0), ("quads", len(quads)), ("rdflib", None), ("builtin", None), ("errors", [])])
    expected = set(_canon_quad(q) for q in quads)
    quotes = [e["quote"] for r in ctx["assertions"] for e in r.get("evidence") or [] if e.get("resolved")]
    parsed_for_structure = None
    try:
        bq_nq = parse_nquads_builtin(nq)
        bq_trig = parse_trig_builtin(trig)
        a, b = set(_canon_quad(q) for q in bq_nq), set(_canon_quad(q) for q in bq_trig)
        ok = a == expected and b == expected
        rep["builtin"] = "ok (N-Quads and TriG both re-read: %d quads)" % len(a) if ok else \
            "MISMATCH (nq %d, trig %d, expected %d)" % (len(a), len(b), len(expected))
        if not ok:
            rep["errors"].append("built-in read-back differs from the written graph")
        parsed_for_structure = bq_nq
    except ValueError as e:
        rep["builtin"] = "parse error: %s" % e
        rep["errors"].append("built-in parser: %s" % e)
    try:
        rq_t = rdflib_quads(trig, "trig")
        if rq_t is None:
            rep["rdflib"] = "not installed (built-in parser used)"
        else:
            rq_n = rdflib_quads(nq, "nquads")
            a, b = set(_canon_quad(q) for q in rq_t), set(_canon_quad(q) for q in rq_n)
            ok = a == expected and b == expected
            rep["rdflib"] = "ok (rdflib %s re-read TriG and N-Quads: %d quads)" % (get_module("rdflib").__version__, len(a)) if ok else \
                "MISMATCH (trig %d, nq %d, expected %d)" % (len(a), len(b), len(expected))
            if not ok:
                rep["errors"].append("rdflib read-back differs from the written graph")
            parsed_for_structure = rq_n
    except Exception as e:
        rep["rdflib"] = "parse error: %s" % clip(repr(e), 200)
        rep["errors"].append("rdflib: %s" % clip(repr(e), 200))
    if parsed_for_structure is not None:
        n, errs = check_nanopub_structure(parsed_for_structure, quotes)
        rep["nanopubs"] = n
        rep["structure"] = "ok" if not errs else errs
        rep["errors"] += errs
        if n != len(ctx["assertions"]):
            rep["errors"].append("%d nanopublications re-read for %d assertions" % (n, len(ctx["assertions"])))
    return rep


def jsonschema_check(result, raw):
    js = get_module("jsonschema")
    if js is None or not isinstance(raw, dict) or not is_json_schema(raw) or "properties" not in raw:
        return "skipped (%s)" % ("jsonschema not installed" if js is None else "contract is not a JSON Schema")
    try:
        cls = js.validators.validator_for(raw)
        errs = sorted(cls(raw).iter_errors(json.loads(json.dumps(result))), key=lambda e: list(e.path))
        return ["%s: %s" % ("/".join(str(p) for p in e.path) or "/", e.message[:200]) for e in errs[:50]] or "ok"
    except Exception as e:
        return "jsonschema error: %s" % clip(repr(e), 200)


def write_jsonl(path, ctx):
    lines = []
    for r in ctx["assertions"]:
        rec = collections.OrderedDict([("id", r["id"]), ("label", r.get("label")), ("nanopub", r.get("np_iri"))])
        for k in ("text", "subject", "relation", "relation_raw", "object", "qualifiers", "polarity", "modality", "evidence_type",
                  "verdict", "question_id", "confidence", "confidence_basis", "notes", "check_status", "conflicts_with", "aliases",
                  "reviewed", "extra"):
            if r.get(k) not in (None, "", [], {}):
                rec[k] = r[k]
        rec["doc"] = (ctx["docs_by_key"].get(r.get("doc_key")) or {}).get("name")
        rec["evidence"] = [dict((k, e.get(k)) for k in ("id", "quote", "role", "note", "locator_resolved", "doc", "page", "paragraph",
                                                       "sentences", "char_start", "char_end", "occurrence", "occurrences_in_doc",
                                                       "table", "pointer", "cross_page", "section") if e.get(k) not in (None, ""))
                           for e in r.get("evidence") or [] if e.get("resolved")]
        rec["findings"] = [{"severity": s, "code": c, "message": m, "reviewed": (r.get("reviewed") or {}).get(c)}
                           for s, c, m in r.get("findings") or []]
        lines.append(json.dumps(rec, ensure_ascii=False))
    atomic_write_text(path, "\n".join(lines) + ("\n" if lines else ""))


def write_review_csv(path, ctx):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["assertion_id", "label", "assertion", "subject", "relation", "object", "polarity", "modality", "evidence_type",
                "role", "locator", "page", "paragraph", "quote", "note", "check_status", "open_prompts"])
    for r in ctx["assertions"]:
        prompts = "; ".join("%s: %s" % (c, m) for s, c, m in open_findings(r))
        evs = [e for e in r.get("evidence") or [] if e.get("resolved")] or [{}]
        for e in evs:
            w.writerow([r["id"], r.get("label") or "", r.get("text"), r.get("subject"), r.get("relation"), r.get("object"),
                        r.get("polarity"), r.get("modality"), r.get("evidence_type"), e.get("role", ""), e.get("locator_resolved", ""),
                        e.get("page", ""), e.get("paragraph", ""), e.get("quote", ""), e.get("note", ""), r.get("check_status"), prompts])
    atomic_write_text(path, buf.getvalue())


def review_markdown(ws, ctx, status, reason):
    L = ["# Assertion review: case %s" % ctx["case_id"], "",
         "Status **%s**: %s" % (status, reason), "",
         "Generated by nanopub.py %s from %d material(s). Locators are `file#pPAGE.paraN[.sK]` (page, paragraph, sentence), "
         "`file#tN.rRcC` (table cell) or `file#/json/pointer`." % (VERSION, len(ws.docs)), ""]
    for d in ws.docs:
        m = d.get("meta") or {}
        bits = ["%s: %s" % (k, clip(str(m[k]["value"]), 80)) for k in ("title", "year", "doi", "arxiv", "version") if (m.get(k) or {}).get("value")]
        L.append("- **%s** (%s, sha256 %s…): %s" % (d["name"], d.get("text_layer"), (d.get("sha256") or "")[:12], "; ".join(bits) or "no metadata found"))
    L.append("")
    for r in ctx["assertions"]:
        mark = "OK" if not open_findings(r) else "CHECK"
        L.append("## %s %s%s" % (mark, r.get("label") or r["id"], (" (`%s`)" % r["id"]) if r.get("label") else ""))
        L.append("")
        L.append("**Assertion:** %s" % r.get("text"))
        L.append("")
        L.append("**Structure:** %s —[%s]→ %s · polarity %s · modality %s · %s" % (
            r.get("subject") or "-", r.get("relation") or "-", r.get("object") or "-", r.get("polarity"), r.get("modality"), r.get("evidence_type")))
        q = r.get("qualifiers") or {}
        if q:
            L.append("")
            L.append("**Qualifiers:** " + "; ".join("%s = %s" % (k, v) for k, v in q.items()))
        L.append("")
        L.append("**Evidence:**")
        for i, e in enumerate([e for e in r.get("evidence") or [] if e.get("resolved")], 1):
            L.append("%d. [%s] `%s`%s: “%s” — %s" % (i, e.get("role"), e.get("locator_resolved"),
                                                                 " (occurrence %s of %s)" % (e.get("occurrence"), e.get("occurrences_in_doc")) if (e.get("occurrences_in_doc") or 1) > 1 else "",
                                                                 e.get("quote"), e.get("note") or ROLE_NOTES.get(e.get("role"), "")))
        fs = r.get("findings") or []
        if fs:
            L.append("")
            L.append("**Checks:**")
            for s, c, m in fs:
                rv = (r.get("reviewed") or {}).get(c)
                L.append("- %s `%s` %s%s" % ({"warn": "WARN", "info": "info", "reject": "REJECT"}.get(s, s), c, m,
                                             (" — reviewed: %s" % rv) if rv else ""))
        L.append("")
    if ctx["answers"]:
        L.append("## Answers")
        L.append("")
        for a in ctx["answers"]:
            L.append("- **%s** [%s]: %s" % (a["question_id"], a.get("status"), clip(str(a.get("answer")), 300)))
        L.append("")
    if ctx["uncertainty"]:
        L.append("## Uncertainty and open items")
        L.append("")
        for u in ctx["uncertainty"][:300]:
            L.append("- [%s] %s%s: %s" % (u["type"], u.get("id") or "", (" @ " + u["location"]) if u.get("location") else "", u.get("detail")))
    return "\n".join(L) + "\n"


# =============================================================================
#  ADD / CHECK / CONFLICTS
# =============================================================================
def read_input_text(a):
    if getattr(a, "file", None):
        try:
            return open(a.file, "rb").read().decode("utf-8-sig")
        except OSError as e:
            raise NpError("io", "cannot read %s: %s" % (a.file, e))
    if sys.stdin is None or sys.stdin.isatty():
        return ""
    try:
        import select
        r, _, _ = select.select([sys.stdin], [], [], 15.0)
        if not r:
            return ""
    except Exception:
        pass
    return sys.stdin.read()


def apply_checks(ws, kind, rec):
    ck = Checker(ws.idx, ws.state)
    if kind == "answer":
        known = set(ws.state["assertions"].keys()) | set(r.get("label") for r in ws.state["assertions"].values() if r.get("label"))
        findings = ck.check_answer(rec, known)
    else:
        findings = ck.check_assertion(rec)
    return [(s, c, m) for (s, c, m) in findings]


def cmd_add(a):
    ws = Workspace(a.work, a.out).load()
    text = read_input_text(a)
    recs, perrs = parse_input_records(text)
    if not recs:
        raise NpError("no_input", "no records parsed" + (": " + "; ".join(perrs[:3]) if perrs else ""),
                      "pipe JSON Lines (one assertion or answer object per line) via a heredoc, or use --file")
    st = ws.state
    results = []
    for where, raw in recs:
        kind, rec, probs = normalize_record(raw)
        if rec is None:
            results.append(("REJECT", "line %s" % where, probs))
            st["rejected"].append({"where": "line %s" % where, "label": None, "findings": [("reject", "bad_record", p) for p in probs],
                                   "time": now_iso(), "raw": raw})
            continue
        rv = raw.get("reviewed") or raw.get("acknowledged") or {}
        rec["reviewed"] = dict((str(k), str(v)) for k, v in rv.items()) if isinstance(rv, dict) else {}
        findings = list(probs) + apply_checks(ws, kind, rec)
        verdict = verdict_of([f for f in findings if not (f[0] == "warn" and f[1] in rec["reviewed"])])
        label = rec.get("label") or rec.get("question_id")
        if verdict == "rejected":
            st["rejected"].append({"where": "line %s" % where, "label": label, "kind": kind, "findings": findings,
                                   "time": now_iso(), "raw": raw})
            results.append(("REJECT", label or ("line %s" % where), findings))
            ws.log("reject", label, "; ".join(m for s, c, m in findings if s == "reject")[:300])
            continue
        for rj in st["rejected"]:
            if label and rj.get("label") == label:
                rj["superseded"] = True
        if kind == "answer":
            qid = rec["question_id"]
            prev = st["answers"].get(qid)
            rec["findings"] = findings
            rec["check_status"] = verdict
            st["answers"][qid] = rec
            ws.log("answer_replace" if prev else "answer_add", qid, rec.get("status"))
            results.append(("OK" if verdict == "ok" else "WARN", qid, findings))
            continue
        doc_key = next((e["doc_key"] for e in rec.get("evidence") or [] if e.get("resolved")), None) or \
            ((ws.idx.find_doc(rec.get("doc")) or {}).get("key")) or (ws.docs[0]["key"] if len(ws.docs) == 1 else "case")
        rec["doc_key"] = doc_key
        rid = assertion_id(rec, doc_key)
        rec["id"] = rid
        rec["findings"] = findings
        rec["check_status"] = verdict
        lab = rec.get("label")
        if lab:
            if lab in ("id",):
                pass
            for other_id, other in list(st["assertions"].items()):
                if other.get("label") == lab and other_id != rid:
                    if a.replace or raw.get("replace"):
                        del st["assertions"][other_id]
                        ws.log("replace", lab, "%s -> %s" % (other_id, rid))
                    else:
                        msg = ("id %r is already used by another assertion (%s); use a new id, or set \"replace\": true / "
                               "`add --replace` to supersede it" % (lab, other_id))
                        st["rejected"].append({"where": "line %s" % where, "label": None, "kind": kind,
                                               "findings": [("reject", "duplicate_id", msg)], "time": now_iso(), "raw": raw})
                        results.append(("REJECT", lab, [("reject", "duplicate_id", msg)]))
                        rec = None
                        break
            if rec is None:
                continue
        if rid in st["assertions"] and (a.replace or raw.get("replace")):
            prev = st["assertions"][rid]
            if prev.get("aliases"):
                rec["aliases"] = prev["aliases"]
            st["assertions"][rid] = rec
            ws.log("replace", lab or rid, "record re-submitted with replace; previous evidence discarded")
            results.append(("OK" if verdict == "ok" else "WARN", lab or rid, findings))
            continue
        if rid in st["assertions"]:
            old = st["assertions"][rid]
            merged = merge_evidence(old, rec)
            if old.get("label") and rec.get("label") and old["label"] != rec["label"]:
                old.setdefault("aliases", [])
                if rec["label"] not in old["aliases"]:
                    old["aliases"].append(rec["label"])
            old["reviewed"].update(rec.get("reviewed") or {})
            # re-check the merged record: added evidence can resolve (or raise) prompts
            raw_ev = [{"locator": e.get("locator_resolved"), "quote": e.get("quote"), "role": e.get("role"), "note": e.get("note")}
                      for e in old.get("evidence") or [] if e.get("resolved")]
            chk = dict(old, evidence_raw=raw_ev)
            new_f = [f for f in probs if f[1] in ("relation_vocab", "relation_inverted")] + apply_checks(ws, "assertion", chk)
            old["evidence"] = chk["evidence"]
            old["findings"] = new_f
            old["check_status"] = verdict_of([f for f in new_f if not (f[0] == "warn" and f[1] in old["reviewed"])])
            ws.log("merge_duplicate", old.get("label") or rid, "same proposition and value; %d new evidence fragment(s) merged" % merged)
            results.append(("MERGED", old.get("label") or rid, [("info", "duplicate", "same proposition and value as %s; evidence merged (%d new)"
                                                                 % (old.get("label") or rid, merged))] +
                            [f for f in new_f if f[0] in ("warn", "reject")]))
            continue
        st["assertions"][rid] = rec
        ws.log("add", lab or rid, clip(rec.get("text"), 120))
        results.append(("OK" if verdict == "ok" else "WARN", lab or rid, findings))
    detect_conflicts(ws)
    ws.save()
    rep = do_export(ws, quiet=True)
    rv_of = {}
    for r in list(st["assertions"].values()) + list(st["answers"].values()):
        rv_of[r.get("label") or r.get("question_id") or r.get("id")] = r.get("reviewed") or {}
    for verdict, label, findings in results:
        head = "[%s] %s" % (verdict, label)
        rv = rv_of.get(label) or {}
        msgs = [("%s %s: %s%s" % ("x" if s == "reject" else ("~" if (s == "warn" and c in rv) else ("!" if s == "warn" else "i")), c, m,
                                   (" [reviewed: %s]" % clip(rv[c], 80)) if (s == "warn" and c in rv) else ""))
                for s, c, m in findings if s in ("reject", "warn") or verdict == "MERGED"]
        out(head + ("" if msgs else " - all checks passed"))
        for m in msgs:
            out("    " + m)
    for e in perrs:
        out("[REJECT] " + e)
    acc = sum(1 for v, _, _ in results if v in ("OK", "WARN", "MERGED"))
    out("%d accepted (%d with prompts), %d rejected | result.json status=%s" % (
        acc, sum(1 for v, _, _ in results if v == "WARN"), sum(1 for v, _, _ in results if v == "REJECT") + len(perrs), rep["status"]))
    if any(v == "REJECT" for v, _, _ in results) or perrs:
        out("Fix rejected items and add them again (accepted ones are already saved).")
    return 0


def merge_evidence(old, new):
    have = set((e.get("locator_resolved"), match_form(e.get("quote") or "")[0]) for e in old.get("evidence") or [])
    n = 0
    for e in new.get("evidence") or []:
        key = (e.get("locator_resolved"), match_form(e.get("quote") or "")[0])
        if e.get("resolved") and key not in have:
            old.setdefault("evidence", []).append(e)
            old.setdefault("evidence_raw", []).append({"locator": e.get("locator_resolved"), "quote": e.get("quote"), "role": e.get("role"),
                                                       "note": e.get("note")})
            have.add(key)
            n += 1
    return n


def merge_findings(a, b):
    seen, outf = set(), []
    for f in (a or []) + (b or []):
        k = (f[0], f[1], f[2])
        if k not in seen:
            seen.add(k)
            outf.append(f)
    return outf


def detect_conflicts(ws):
    st = ws.state
    docs = dict((d["key"], d) for d in ws.docs)
    groups = collections.defaultdict(list)
    for r in st["assertions"].values():
        if r.get("evidence_type") in ("not_reported", "unreadable") or not r.get("subject"):
            continue
        pk = prop_key(dict(r, relation=_rel_family_key(r.get("relation"))))
        groups[pk].append(r)
    conflicts = []
    for r in st["assertions"].values():
        r.pop("conflicts_with", None)
    for pk, rs in groups.items():
        for i in range(len(rs)):
            for j in range(i + 1, len(rs)):
                a_, b_ = rs[i], rs[j]
                va, vb = value_key(a_), value_key(b_)
                if va == vb and a_.get("doc_key") == b_.get("doc_key"):
                    continue
                if va == vb:
                    kind = "corroboration"
                elif a_["doc_key"] != b_["doc_key"] and same_work(docs.get(a_["doc_key"]), docs.get(b_["doc_key"])):
                    kind = "version_change"
                elif a_["doc_key"] == b_["doc_key"]:
                    kind = "internal_inconsistency"
                else:
                    kind = "between_sources"
                if kind == "corroboration":
                    continue
                ida, idb = a_.get("label") or a_["id"], b_.get("label") or b_["id"]
                detail = "%s says %s (%s), %s says %s (%s)" % (ida, va.split("|")[0] or a_.get("polarity"), docs.get(a_["doc_key"], {}).get("name"),
                                                               idb, vb.split("|")[0] or b_.get("polarity"), docs.get(b_["doc_key"], {}).get("name"))
                if kind == "between_sources":
                    detail += "; check that both papers use the same definition (different studies/definitions are not merged)"
                conflicts.append({"type": kind, "assertions": [ida, idb], "detail": detail,
                                  "resolution": "both kept; downstream must not read either as unconditional"})
                a_.setdefault("conflicts_with", []).append(b_["id"])
                b_.setdefault("conflicts_with", []).append(a_["id"])
                for r in (a_, b_):
                    if r.get("evidence_type") != "conflicting" and not any(c == "conflict_detected" for s, c, m in r.get("findings") or []):
                        r.setdefault("findings", []).append(("warn", "conflict_detected", "%s with %s: %s" % (
                            kind, idb if r is a_ else ida, detail)))
                        r["check_status"] = verdict_of(r["findings"])
    prev = st.get("conflicts") or []
    st["conflicts"] = conflicts
    if len(conflicts) != len(prev):
        ws.log("conflicts", None, "%d conflict pair(s) recorded" % len(conflicts))


def _rel_family_key(rel):
    pairs = {"increases": "inc", "decreases": "inc", "higher_than": "cmp", "lower_than": "cmp", "positively_correlated_with": "cor",
             "negatively_correlated_with": "cor", "correlated_with": "cor", "associated_with": "cor", "not_associated_with": "cor",
             "no_significant_difference": "cmp", "equivalent_to": "cmp"}
    return pairs.get(rel, rel)


def cmd_check(a):
    ws = Workspace(a.work, a.out).load()
    st = ws.state
    changed = []
    for d in ws.docs:
        try:
            h = sha256_file(d["path"])
        except OSError:
            h = None
        if h != d.get("sha256"):
            changed.append(d)
    if changed:
        out("Index is stale for %d material(s): %s -> re-reading" % (len(changed), ", ".join(d["name"] for d in changed)))
        opts = st.get("opts") or {}
        for i, d in enumerate(ws.docs):
            if d in changed:
                nd = read_material(d["path"], d["key"], d["name"], opts) if os.path.isfile(d["path"]) else dict(d, units=[], issues=d["issues"] + [
                    {"code": "material_vanished", "message": "file no longer exists"}], text_layer="none")
                nd["declared"] = d.get("declared")
                nd["meta"] = extract_metadata(nd, {})
                nd["work_key"] = work_key(nd)
                ws.docs[i] = nd
                ws.log("reindex", d["name"], "file changed (sha256 %s -> %s)" % ((d.get("sha256") or "")[:12], (nd.get("sha256") or "")[:12]))
        ws.save_index()
    moved, lost = 0, 0
    for rid, r in list(st["assertions"].items()):
        before = [(e.get("locator_resolved"), e.get("quote")) for e in r.get("evidence") or []]
        raw_ev = [{"locator": e.get("locator_resolved") or e.get("locator"), "quote": e.get("quote"), "role": e.get("role"),
                   "note": e.get("note"), "occurrence": e.get("occurrence")} for e in r.get("evidence") or []] or r.get("evidence_raw") or []
        r2 = dict(r, evidence_raw=raw_ev)
        findings = apply_checks(ws, "assertion", r2)
        r["evidence"] = r2["evidence"]
        r["findings"] = merge_findings([f for f in r.get("findings") or [] if f[1] == "relation_vocab"], findings)
        r["check_status"] = verdict_of(r["findings"])
        after = [(e.get("locator_resolved"), e.get("quote")) for e in r.get("evidence") or []]
        if before != after:
            moved += 1
            ws.log("relocated", r.get("label") or rid, "evidence locators re-resolved after re-indexing")
        if r["check_status"] == "rejected":
            lost += 1
    for qid, ans in list(st["answers"].items()):
        raw_ev = [{"locator": e.get("locator_resolved") or e.get("locator"), "quote": e.get("quote"), "role": e.get("role"),
                   "note": e.get("note")} for e in ans.get("evidence") or []]
        a2 = dict(ans, evidence_raw=raw_ev)
        ans["findings"] = apply_checks(ws, "answer", a2)
        ans["evidence"] = a2["evidence"]
        ans["check_status"] = verdict_of(ans["findings"])
    detect_conflicts(ws)
    ws.save()
    rep = do_export(ws, quiet=True)
    n = len(st["assertions"])
    out("re-checked %d assertion(s), %d answer(s): %d with changed locators, %d now failing; status=%s" % (
        n, len(st["answers"]), moved, lost, rep["status"]))
    for r in st["assertions"].values():
        if r["check_status"] != "ok":
            for s, c, m in r["findings"]:
                if s in ("reject", "warn") and c not in (r.get("reviewed") or {}):
                    out("  [%s] %s %s: %s" % (s.upper(), r.get("label") or r["id"], c, clip(m, 160)))
    return 0


# =============================================================================
#  OTHER COMMANDS
# =============================================================================
def cmd_export(a):
    ws = Workspace(a.work, a.out).load()
    if a.status:
        if not a.reason:
            raise NpError("reason_required", "--status needs --reason", "explain why the run is %s" % a.status)
        ws.state["status_override"] = {"status": a.status, "reason": a.reason}
        ws.log("status_override", None, "%s: %s" % (a.status, a.reason))
    elif a.clear_status:
        ws.state["status_override"] = None
    rep = do_export(ws)
    errs = [v for v in rep["validation"] if v["severity"] == "error"]
    out("result.json: %s | status=%s | %s" % (rep["artifacts"]["result"], rep["status"], rep["reason"]))
    out("contract validation: %s" % ("ok" if not errs else "%d error(s)" % len(errs)))
    for v in errs[:15]:
        out("  x %s %s: %s" % (v["path"], v["code"], v["message"]))
    if isinstance(rep["ext_validation"], list):
        out("jsonschema: %d error(s)" % len(rep["ext_validation"]))
        for e in rep["ext_validation"][:8]:
            out("  x " + e)
    else:
        out("jsonschema: %s" % rep["ext_validation"])
    rb = rep["readback"]
    out("RDF: %s nanopublication(s), %d quads | rdflib: %s | built-in: %s" % (rb.get("nanopubs"), rb.get("quads"), rb.get("rdflib"), rb.get("builtin")))
    for e in rb.get("errors") or []:
        out("  x " + e)
    unm = [p for p, c in rep["trace"] if c == "unmapped"]
    if unm:
        out("unmapped contract fields (fill them with record fields of the same name, or `set PATH VALUE`): %s" % ", ".join(unm[:20]))
    out("files: " + ", ".join(os.path.basename(p) for p in rep["artifacts"].values()))
    return 0


def cmd_validate(a):
    ws = Workspace(a.work, a.out).load()
    p = os.path.join(ws.out, "result.json")
    res = load_json_file(p, "result.json")
    root = ws.state.get("contract")
    issues = []
    if not isinstance(res, dict):
        issues.append({"path": "/", "code": "not_object", "severity": "error", "message": "result.json is not a JSON object"})
    elif root:
        validate_against(res, root, "", issues)
    if isinstance(res, dict) and (res.get("case_id") != ws.state.get("case_id") or
                                  type(res.get("case_id")) is not type(ws.state.get("case_id"))):
        issues.append({"path": "/case_id", "code": "case_id_mismatch", "severity": "error", "message": "case_id differs from case.json"})
    for fn in ws.state.get("required_files") or {}:
        if not os.path.isfile(os.path.join(ws.out, fn)):
            issues.append({"path": fn, "code": "required_file_missing", "severity": "error", "message": "missing required file"})
    ext = jsonschema_check(res, ws.state.get("contract_raw"))
    trig = os.path.join(ws.out, "nanopubs.trig")
    try:
        ctx = build_ctx(ws)
        expected = [q for record in ctx["assertions"] for q in nanopub_quads(ctx, record)]
        with open(trig, encoding="utf-8") as tf, open(os.path.join(ws.out, "nanopubs.nq"), encoding="utf-8") as nf:
            report = readback_check(tf.read(), nf.read(), expected, ctx)
        rb = "%d nanopub(s), %s" % (report["nanopubs"], report["builtin"])
        for error in report["errors"]:
            issues.append({"path": "/rdf", "code": "rdf_mismatch", "severity": "error", "message": str(error)})
    except (OSError, ValueError, KeyError, IndexError, TypeError) as e:
        rb = "RDF unreadable: %s" % e
        issues.append({"path": "/rdf", "code": "rdf_unreadable", "severity": "error", "message": rb})
    errs = [i for i in issues if i["severity"] == "error"]
    out("validate %s: %d error(s), %d warning(s); jsonschema: %s; TriG: %s" % (
        p, len(errs), len(issues) - len(errs), ext if isinstance(ext, str) else "%d error(s)" % len(ext), rb or "none"))
    for i in issues[:30]:
        out("  %s %s %s: %s" % ("x" if i["severity"] == "error" else "!", i["path"], i["code"], i["message"]))
    return 1 if (a.strict and (errs or isinstance(ext, list))) else 0


def cmd_status(a):
    ws = Workspace(a.work, a.out).load()
    st = ws.state
    le = st.get("last_export") or {}
    out("case %s | %d assertion(s), %d answer(s), %d rejected submission(s), %d conflict(s) | last export: %s (%s)" % (
        st.get("case_id"), len(st["assertions"]), len(st["answers"]), len([r for r in st["rejected"] if not r.get("superseded")]),
        len(st.get("conflicts") or []), le.get("status"), le.get("reason")))
    return 0


def cmd_gaps(a):
    ws = Workspace(a.work, a.out).load()
    rep = do_export(ws, quiet=True)
    ctx = build_ctx(ws)
    U = build_uncertainty(ws, ctx, rep["validation"])
    order = ["contract_null_required", "contract_missing_field", "contract_type_mismatch", "contract_enum_violation",
             "contract_additional_property", "contract_required_file_missing", "unanswered", "rejected", "check_warning", "conflict",
             "metadata_missing", "material_issue", "material_missing"]
    U.sort(key=lambda u: order.index(u["type"]) if u["type"] in order else 99)
    out("status=%s: %s" % (rep["status"], rep["reason"]))
    unm = [p for p, c in rep["trace"] if c == "unmapped"]
    if unm:
        out("unmapped contract fields: %s" % ", ".join(unm[:30]))
    for u in U[:a.max]:
        out("- [%s] %s%s: %s%s" % (u["type"], u.get("id") or "", (" @" + u["location"]) if u.get("location") else "", clip(u["detail"], 200),
                                   ("  -> " + u["action"]) if u.get("action") else ""))
    if len(U) > a.max:
        out("... %d more (see run_report.json / review.md)" % (len(U) - a.max))
    return 0


def cmd_set(a):
    ws = Workspace(a.work, a.out).load()
    if a.clear:
        ws.state["overlay"].pop(a.path, None)
        ws.log("set_clear", a.path, None)
    else:
        try:
            val = json.loads(a.value)
        except ValueError:
            val = a.value
        ws.state["overlay"][a.path] = val
        ws.log("set", a.path, clip(json.dumps(val, ensure_ascii=False), 200))
    ws.save()
    rep = do_export(ws, quiet=True)
    out("%s %s; status=%s" % ("cleared" if a.clear else "set", a.path, rep["status"]))
    return 0


def cmd_meta(a):
    ws = Workspace(a.work, a.out).load()
    docs = [ws.idx.find_doc(a.doc)] if a.doc else ws.docs
    if a.doc and docs[0] is None:
        raise NpError("unknown_doc", "no material %r" % a.doc, "materials: " + ", ".join(d["name"] for d in ws.docs))
    for kv in a.set or []:
        if "=" not in kv:
            raise NpError("bad_set", "--set needs key=value", "e.g. --set doi=10.1234/abc --source paper.pdf#p1.para3")
        k, v = kv.split("=", 1)
        d = docs[0]
        verified = None
        if a.source:
            p = ws.idx.parse_locator(a.source, d)
            if p["error"]:
                raise NpError("bad_source", p["error"], "give a locator from `outline`/`find`")
            u = ws.idx.unit(p["doc"]["key"], p["uid"]) if p["uid"] else None
            texts = [u["text"]] if u else [x["text"] for _, x in ws.idx.units_of(p["doc"], p["page"])]
            verified = any(norm_key(v) in norm_key(t) for t in texts)
        val = [x.strip() for x in v.split(";") if x.strip()] if k == "authors" else (int(v) if k == "year" and v.isdigit() else v)
        d["meta"][k] = {"value": val, "source": a.source or "agent (no source given)", "method": "agent",
                        "status": "found" if verified else ("unverified" if a.source else "agent-asserted"),
                        "verified_in_source": verified}
        d["work_key"] = work_key(d)
        ws.log("meta_set", d["name"], "%s=%s (%s)" % (k, clip(v, 80), "verified in source" if verified else "NOT found in the cited source" if a.source else "no source"))
        out("%s.%s = %s (%s)" % (d["name"], k, clip(v, 80), "verified in %s" % a.source if verified else
                                 ("NOT found at %s; recorded as unverified" % a.source if a.source else "no source; recorded as agent-asserted")))
    if a.set:
        ws.save_index()
        ws.save()
        do_export(ws, quiet=True)
        return 0
    for d in docs:
        out("%s (%s)" % (d["name"], d.get("work_key")))
        for k, e in (d.get("meta") or {}).items():
            if k == "data_sources":
                out("  data_sources: %d found, e.g. %s" % (len(e), "; ".join("%s %s (%s)" % (x["type"], x["value"], x["source"]) for x in e[:4])))
                continue
            out("  %-8s %s | %s" % (k, clip(json.dumps(e.get("value"), ensure_ascii=False), 90), e.get("source") or e.get("reason")))
    return 0


def cmd_drop(a):
    ws = Workspace(a.work, a.out).load()
    st = ws.state
    n = 0
    for x in a.ids:
        for rid, r in list(st["assertions"].items()):
            if rid == x or r.get("label") == x:
                del st["assertions"][rid]
                ws.log("drop", x, a.reason)
                n += 1
        if x in st["answers"]:
            del st["answers"][x]
            ws.log("drop_answer", x, a.reason)
            n += 1
        for rj in st.get("rejected") or []:
            if not rj.get("superseded") and (rj.get("label") == x or (rj.get("raw") or {}).get("id") == x):
                rj["superseded"] = True
                rj["dismissed"] = a.reason
                ws.log("dismiss_rejected", x, a.reason)
                n += 1
    detect_conflicts(ws)
    ws.save()
    rep = do_export(ws, quiet=True)
    out("dropped %d record(s); status=%s" % (n, rep["status"]))
    return 0


def cmd_list(a):
    ws = Workspace(a.work, a.out).load()
    for r in sorted(ws.state["assertions"].values(), key=lambda r: (first_pos(ws.idx, r), r["id"])):
        of = open_findings(r)
        out("%-12s %-8s %s | %s -[%s]-> %s | %s" % (r.get("label") or r["id"], "ok" if not of else "%d prompt" % len(of),
                                                   clip(r.get("text"), 70), clip(r.get("subject"), 25), r.get("relation"),
                                                   clip(r.get("object"), 25), ", ".join(e.get("locator_resolved") or "?" for e in r.get("evidence") or [])))
    for qid, ans in ws.state["answers"].items():
        out("%-12s %-8s answer: %s" % (qid, ans.get("status"), clip(str(ans.get("answer")), 100)))
    pend = [rj for rj in ws.state["rejected"] if not rj.get("superseded")]
    if pend:
        out("rejected (not fixed): %s" % ", ".join(str(rj.get("label") or rj.get("where")) for rj in pend[:20]))
    return 0


def cmd_outline(a):
    ws = Workspace(a.work, a.out).load()
    docs = [ws.idx.find_doc(a.doc)] if a.doc else ws.docs
    if a.doc and docs[0] is None:
        raise NpError("unknown_doc", "no material %r" % a.doc, "materials: " + ", ".join(d["name"] for d in ws.docs))
    for d in docs:
        out("== %s (%s pages, %d units)" % (d["name"], d.get("pages") or "-", len(d["units"])))
        n = 0
        for u in d["units"]:
            if u["kind"] in ("fragment",) and not a.all:
                continue
            if a.page and u.get("page") != a.page:
                continue
            if u["kind"] == "cell" and not a.all:
                if u["table"]["row"] == 1 and u["table"]["col"] == 1:
                    out("  %-16s [table %s] %s" % (u["uid"], u["table"]["id"], "header + %s" % clip(u["text"], 40)))
                continue
            tag = {"heading": "#", "caption": "cap", "footnote": "fn", "table_text": "tab", "field": "fld", "para": ""}.get(u["kind"], u["kind"])
            out("  %-16s %-3s %s" % (u["uid"], tag, clip(u["text"], a.width)))
            n += 1
            if n >= a.max:
                out("  ... (use --page N or --max)")
                break
    return 0


def cmd_show(a):
    ws = Workspace(a.work, a.out).load()
    for loc in a.locators:
        p = ws.idx.parse_locator(loc)
        if p["error"] and not p["uid"]:
            raise NpError("bad_locator", p["error"], "copy a locator from `outline` or `find`")
        if p["error"]:
            out("! " + p["error"])
            continue
        d = p["doc"]
        units = [ws.idx.unit(d["key"], p["uid"])] if p["uid"] else [u for _, u in ws.idx.units_of(d, p["page"])]
        for u in units:
            if u is None:
                continue
            if a.context:
                prev = ws.idx.neighbor(d, u, -1)
                if prev is not None:
                    out("  (prev %s) %s" % (prev["uid"], clip(prev["text"], 200)))
            meta = []
            if u.get("table"):
                t = u["table"]
                meta.append("table %s row %d col %d; header=%r; row_label=%r" % (t["id"], t["row"], t["col"], t.get("header"), t.get("row_label")))
            if u.get("cont_of"):
                meta.append("continues %s" % u["cont_of"])
            if u.get("cont_to"):
                meta.append("continued in %s" % u["cont_to"])
            if u.get("ocr"):
                meta.append("OCR conf %s" % u.get("conf"))
            out("%s#%s [%s%s]" % (d["name"], u["uid"], u["kind"], ("; " + "; ".join(meta)) if meta else ""))
            for k, (s0, s1) in enumerate(u.get("sents") or [], 1):
                out("  s%d: %s" % (k, u["text"][s0:s1]))
            if a.context:
                nxt = ws.idx.neighbor(d, u, 1)
                if nxt is not None:
                    out("  (next %s) %s" % (nxt["uid"], clip(nxt["text"], 200)))
    return 0


def cmd_dump(a):
    ws = Workspace(a.work, a.out).load()
    docs = [ws.idx.find_doc(a.doc)] if a.doc else ws.docs
    pages = None
    if a.pages:
        pages = set()
        for part in a.pages.split(","):
            if "-" in part:
                x, y = part.split("-", 1)
                pages.update(range(int(x), int(y) + 1))
            elif part.strip():
                pages.add(int(part))
    total = 0
    for d in docs:
        if d is None:
            continue
        out("== %s" % d["name"])
        for u in d["units"]:
            if pages is not None and u.get("page") not in pages:
                continue
            if u["kind"] in ("fragment", "cell") and not a.all:
                continue
            line = "[%s] %s" % (u["uid"], u["text"])
            total += len(line)
            if total > a.max_chars:
                out("... truncated at %d chars (use --pages)" % a.max_chars)
                return 0
            out(line)
    return 0


def cmd_find(a):
    ws = Workspace(a.work, a.out).load()
    d = ws.idx.find_doc(a.doc) if a.doc else None
    hits = ws.idx.search(" ".join(a.query), d, top=a.top)
    if not hits:
        out("no hits for %r" % " ".join(a.query))
    for sc, doc, u in hits:
        out("%s#%s (%s, score %.1f): %s" % (doc["name"], u["uid"], u["kind"], sc, ws.idx.snippet(u, " ".join(a.query))))
    return 0


def cmd_quote(a):
    ws = Workspace(a.work, a.out).load()
    q = " ".join(a.text)
    d = ws.idx.find_doc(a.doc) if a.doc else None
    hits = ws.idx.locate(q, d)
    if hits:
        out("%d exact occurrence(s):" % len(hits))
        for h in hits:
            u = ws.idx.unit(h["doc"]["key"], h["uids"][0])
            out("  %s%s" % (ws.idx.locator(h["doc"], u), (" + " + h["uids"][1]) if h.get("cross") else ""))
        return 0
    fz = ws.idx.fuzzy(q, d, top=3)
    out("not found exactly." + (" Closest:" if fz else ""))
    for sim, doc, u, span in fz:
        out("  %.2f %s#%s: %s" % (sim, doc["name"], u["uid"], clip(span, 200)))
    return 0


def cmd_contract(a):
    ws = Workspace(a.work, a.out).load()
    st = ws.state
    text = read_input_text(a) if (a.file or not a.show) else ""
    if text.strip():
        try:
            raw = json.loads(text)
        except ValueError:
            raw = text.strip()
        root, notes = parse_contract(raw)
        if root is None:
            raise NpError("bad_contract", "contract not understood: %s" % "; ".join(notes),
                          "give a JSON Schema, an example object, or a list of field names")
        st["contract_previous"] = {"source": st.get("contract_source"), "raw": st.get("contract_raw")}
        st["contract"], st["contract_raw"], st["contract_notes"] = root, raw, notes
        st["contract_source"] = "agent (nanopub.py contract), replacing %s" % (st["contract_previous"]["source"] or "none")
        st["required_files"] = find_required_files(root, "", {})
        ws.log("contract_set", None, "output contract supplied by the agent (previous source: %s)" % st["contract_previous"]["source"])
        ws.save()
        rep = do_export(ws, quiet=True)
        out("contract set; result.json re-exported (status=%s)" % rep["status"])
    out("Output contract (%s):" % (st.get("contract_source") or "none"))
    for l in contract_tree_lines(st.get("contract")) or ["  (none: default structure)"]:
        out("  " + l)
    for n in st.get("contract_notes") or []:
        out("  note: " + n)
    return 0


def cmd_vocab(a):
    out("Relations (controlled vocabulary; closeMatch notes, not exact mappings):")
    for k, (fam, neg, note) in REL_VOCAB.items():
        out("  %-28s %-12s %s%s" % (k, fam, "negative; " if neg else "", note))
    out("passive/inverse forms are accepted and stored with subject and object swapped: " + ", ".join(sorted(REL_INVERSE_ALIASES)))
    out("evidence_type: " + ", ".join(EVIDENCE_TYPES))
    out("modality: " + ", ".join(MODALITIES) + " | polarity: positive, negative | verdict: " + ", ".join(VERDICTS))
    out("evidence roles: " + ", ".join(EV_ROLES))
    out("qualifier keys: " + ", ".join(QUAL_KEYS))
    out("answer status: " + ", ".join(ANSWER_STATUSES))
    return 0


# =============================================================================
#  SELF-TEST (offline, synthetic, clearly labelled local test material)
# =============================================================================
SYN_TITLE = "Nitrogen addition and plant species richness in a synthetic grassland experiment"
SYN_PAGES = [
    [("h", SYN_TITLE), ("p", "Ada Example, Ben Sample"), ("p", "Institute for Test Ecology, Example University"),
     ("p", "Synthetic Journal of Test Ecology 12 (2024) 1-3. doi:10.5555/np-selftest.0001"),
     ("h", "Abstract"),
     ("p", "We added nitrogen (N) to 24 of 48 plots for three years. Nitrogen addition reduced species richness by 18% relative "
           "to control plots (p = 0.003). Aboveground biomass increased in fertilized plots. Soil pH was not significantly "
           "different between treatments (p = 0.41)."),
     ("h", "1 Introduction"),
     ("p", "Atmospheric nitrogen deposition is associated with declining plant diversity in many grasslands [1]. However, "
           "observational surveys cannot separate nitrogen effects from climate."),
     ("h", "2 Methods"),
     ("p", "The experiment comprised 48 plots (24 fertilized, 24 control). Fertilized plots received 10 g N m-2 per year from "
           "2019 to 2021.")],
    [("h", "3 Results"),
     ("p", "After three years, mean species richness was 14.2 species per plot in control plots and 11.6 species per plot in "
           "fertilized plots (a reduction of 18%, p = 0.003)."),
     ("p", "Aboveground biomass was 412 g m-2 in fertilized plots compared with 305 g m-2 in control plots."),
     ("p", "Soil pH did not differ significantly between treatments (5.8 vs 5.9, p = 0.41)."),
     ("p", "Light availability at the soil surface was negatively correlated with biomass (r = -0.62)."),
     ("p", "These results suggest that light competition may contribute to the loss of species under nitrogen addition, "
           "although we did not measure")],
    [("p", "root competition directly."),
     ("h", "4 Discussion"),
     ("p", "The reduction in species richness varied among blocks. It was strongest in the two wettest blocks (-27%)."),
     ("p", "We found no evidence that nitrogen addition altered flowering phenology."),
     ("p", "Table 1 in the supplementary file table1.csv reports block-level richness.")],
]
SYN_V1 = (SYN_TITLE + "\n\nPreprint version 1 (local test material)\n\n"
          "Nitrogen addition reduced species richness by 15% relative to control plots (p = 0.01).\n\n"
          "Soil pH was not measured in the preprint analysis.\n")
SYN_CSV = "block,treatment,richness\nB1,control,14.0\nB1,fertilized,11.0\nB2,control,14.6\nB2,fertilized,12.4\n"
SYN_JSON = {"site": {"name": "Test Site A", "elevation_m": 410}, "soil_pH": {"control": 5.9, "fertilized": 5.8},
            "years": [2019, 2020, 2021]}


def selftest_pdf(path):
    pages = []
    for spec in SYN_PAGES:
        ops = [(72, 760, 8, "Synthetic Journal of Test Ecology (local test material)")]
        y = 720
        for kind, text in spec:
            if kind == "h":
                y -= 8
                ops.append((72, y, 12, "**" + text))
                y -= 22
                continue
            lines = textwrap.wrap(text, 92)
            for ln in lines:
                ops.append((72, y, 10, ln))
                y -= 12.5
            y -= 12
        ops.append((300, 40, 9, str(len(pages) + 1)))
        pages.append(ops)
    return write_simple_pdf(path, pages, info={"Title": SYN_TITLE, "Author": "Ada Example; Ben Sample"})


def selftest_case(d, contract=None):
    os.makedirs(d, exist_ok=True)
    selftest_pdf(os.path.join(d, "paper.pdf"))
    with open(os.path.join(d, "table1.csv"), "w", encoding="utf-8") as f:
        f.write(SYN_CSV)
    with open(os.path.join(d, "supplement.json"), "w", encoding="utf-8") as f:
        json.dump(SYN_JSON, f)
    with open(os.path.join(d, "preprint_v1.txt"), "w", encoding="utf-8") as f:
        f.write(SYN_V1)
    case = {"case_id": "selftest-np-001",
            "materials": ["paper.pdf", "table1.csv", "supplement.json", "preprint_v1.txt"],
            "questions": [{"id": "Q1", "question": "By how much did nitrogen addition change species richness?"},
                          {"id": "Q2", "question": "Did soil pH differ between treatments?"},
                          {"id": "Q3", "question": "What was the seed bank density?"}],
            "output_contract": contract or {
                "case_id": "string",
                "assertions": [{"assertion_id": "string", "statement": "string", "subject": "string", "predicate": "string",
                                "object": "string", "qualifiers": "object", "polarity": "positive | negative",
                                "evidence_type": "string", "evidence": [{"quote": "string", "file": "string", "page": "integer",
                                                                          "paragraph": "integer", "locator": "string", "role": "string"}],
                                "confidence": "string"}],
                "answers": [{"question_id": "string", "answer": "string", "status": "answered | not_reported | cannot_determine",
                             "evidence": "list"}],
                "provenance": {"title": "string", "authors": "list", "year": "integer", "doi": "string"},
                "nanopub_trig": "path to the TriG file nanopubs.trig",
                "status": "success | partial | failed",
                "uncertainty": "list"}}
    with open(os.path.join(d, "case.json"), "w", encoding="utf-8") as f:
        json.dump(case, f, indent=1)
    with open(os.path.join(d, "task.md"), "w", encoding="utf-8") as f:
        f.write("# Local self-test case (synthetic, not a real study)\n\nSplit the key results of paper.pdf into atomic "
                "assertions with minimal evidence and answer Q1-Q3. Output result.json per output_contract and nanopubs.trig.\n")
    return case


P = "paper.pdf#"
# (label, expectation, human_label, record)
#   expectation: accept | reject:<code> | warn:<code> | merge | conflict | autofix:<code>
#   human_label: 'ok' = a correct, well-bound assertion; 'error' = contains a defect a reviewer must catch
SYN_ASSERTIONS = [
    ("S01", "conflict", "ok", {"text": "Nitrogen addition reduced species richness by 18% relative to control plots.",
                             "subject": "nitrogen addition", "relation": "decreases", "object": "species richness",
                             "qualifiers": {"value": "18%", "group": "fertilized plots", "baseline": "control plots",
                                            "statistic": "p = 0.003", "time": "three years"},
                             "evidence_type": "direct_observation",
                             "evidence": [{"locator": P + "p1.para6", "quote": "Nitrogen addition reduced species richness by 18% relative to control plots (p = 0.003)"},
                                          {"locator": P + "p1.para6", "quote": "We added nitrogen (N) to 24 of 48 plots for three years", "role": "qualifies"}]}),
    ("S02", "accept", "ok", {"text": "Mean species richness was 11.6 species per plot in fertilized plots.",
                             "subject": "fertilized plots", "relation": "has_value", "object": "mean species richness",
                             "qualifiers": {"value": "11.6", "unit": "species per plot", "group": "fertilized plots",
                                            "baseline": "control plots", "time": "after three years"},
                             "evidence": [{"locator": P + "p2.para2", "quote": "mean species richness was 14.2 species per plot in control plots and 11.6 species per plot in fertilized plots"}]}),
    ("S03", "reject:quote_not_found", "error", {"text": "Nitrogen addition reduced species richness by 21%.", "subject": "nitrogen addition",
                                                 "relation": "decreases", "object": "species richness", "qualifiers": {"value": "21%"},
                                                 "evidence": [{"locator": P + "p1.para6", "quote": "Nitrogen addition reduced species richness by 21% relative to control plots"}]}),
    ("S04", "reject:value_not_in_evidence", "error", {"text": "Nitrogen addition reduced species richness by 20%.",
                                                      "subject": "nitrogen addition", "relation": "decreases", "object": "species richness",
                                                      "qualifiers": {"value": "20%"},
                                                      "evidence": [{"locator": P + "p1.para6", "quote": "Nitrogen addition reduced species richness by 18% relative to control plots"}]}),
    ("S05", "warn:group_value_mismatch", "error", {"text": "Mean species richness was 14.2 species per plot in fertilized plots.",
                                                   "subject": "fertilized plots", "relation": "has_value", "object": "mean species richness",
                                                   "qualifiers": {"value": "14.2", "group": "fertilized plots", "baseline": "control plots"},
                                                   "evidence": [{"locator": P + "p2.para2", "quote": "mean species richness was 14.2 species per plot in control plots and 11.6 species per plot in fertilized plots"}]}),
    ("S06", "warn:causal_from_correlation", "error", {"text": "Light availability decreases aboveground biomass.",
                                                      "subject": "light availability", "relation": "decreases", "object": "biomass",
                                                      "evidence": [{"locator": P + "p2.para5", "quote": "Light availability at the soil surface was negatively correlated with biomass (r = -0.62)"}]}),
    ("S07", "warn:nonsig_as_equivalence", "error", {"text": "Soil pH was equivalent between fertilized and control plots.",
                                                    "subject": "soil pH", "relation": "equivalent_to", "object": "soil pH in control plots",
                                                    "qualifiers": {"group": "fertilized plots", "baseline": "control plots"},
                                                    "evidence": [{"locator": P + "p2.para4", "quote": "Soil pH did not differ significantly between treatments (5.8 vs 5.9, p = 0.41)"}]}),
    ("S08", "warn:hedge_dropped", "error", {"text": "Light competition causes the loss of species under nitrogen addition.",
                                            "subject": "light competition", "relation": "causes", "object": "loss of species",
                                            "qualifiers": {"condition": "under nitrogen addition"},
                                            "evidence": [{"locator": P + "p2.para6", "quote": "These results suggest that light competition may contribute to the loss of species under nitrogen addition"}]}),
    ("S09", "warn:polarity_check", "error", {"text": "Nitrogen addition altered flowering phenology.", "subject": "nitrogen addition",
                                             "relation": "affects", "object": "flowering phenology",
                                             "evidence": [{"locator": P + "p3.para4", "quote": "We found no evidence that nitrogen addition altered flowering phenology"}]}),
    ("S10", "warn:compound_assertion", "error", {"text": "Nitrogen addition increased aboveground biomass and reduced soil pH.",
                                                 "subject": "nitrogen addition", "relation": "increases", "object": "aboveground biomass",
                                                 "evidence": [{"locator": P + "p1.para6", "quote": "Aboveground biomass increased in fertilized plots"}]}),
    ("S11", "warn:pronoun_without_antecedent", "error", {"text": "The reduction in species richness was strongest in the two wettest blocks.",
                                                         "subject": "reduction in species richness", "relation": "has_property",
                                                         "object": "strongest in the two wettest blocks",
                                                         "evidence": [{"locator": P + "p3.para3", "quote": "It was strongest in the two wettest blocks (-27%)"}]}),
    ("S12", "accept", "ok", {"text": "The reduction in species richness was strongest in the two wettest blocks (-27%).",
                             "subject": "two wettest blocks", "relation": "has_value", "object": "reduction in species richness",
                             "qualifiers": {"value": "-27%", "group": "two wettest blocks"},
                             "evidence": [{"locator": P + "p3.para3", "quote": "It was strongest in the two wettest blocks (-27%)"},
                                          {"locator": P + "p3.para3", "quote": "The reduction in species richness varied among blocks", "role": "antecedent",
                                           "note": "'It' refers to the reduction in species richness"}]}),
    ("S13", "accept", "ok", {"text": "In block B1, fertilized plots had a richness of 11.0.", "subject": "block B1 fertilized plots",
                             "relation": "has_value", "object": "richness", "qualifiers": {"value": "11.0", "group": "fertilized"},
                             "evidence": [{"locator": "table1.csv#t1.r3c3", "role": "value"}, {"locator": "table1.csv#t1.r1c3", "role": "header"},
                                          {"locator": "table1.csv#t1.r3c1", "role": "row_label"},
                                          {"locator": "table1.csv#t1.r3c2", "role": "row_label"}],
                             "reviewed": {"entity_not_in_evidence": "'plots' is the experimental unit named in the paper; the table rows are plots"}}),
    ("S14", "reject:header_value_misaligned", "error", {"text": "In block B1, fertilized plots had a richness of 11.0.",
                                                        "subject": "block B1 fertilized", "relation": "has_value", "object": "richness",
                                                        "qualifiers": {"value": "11.0", "metric": "richness"},
                                                        "evidence": [{"locator": "table1.csv#t1.r3c3", "role": "value"},
                                                                     {"locator": "table1.csv#t1.r1c2", "role": "header"}]}),
    ("S15", "accept", "ok", {"text": "The authors did not measure root competition directly.", "subject": "the authors",
                             "relation": "uses", "object": "direct measurement of root competition", "polarity": "negative",
                             "evidence": [{"locator": P + "p2.para6", "quote": "although we did not measure root competition directly", "role": "supports",
                                           "note": "sentence continues across the page break"}],
                             "reviewed": {"vague_subject": "'the authors' is the actor of the method statement"}}),
    ("S16", "merge", "ok", {"text": "Nitrogen addition reduced species richness by 18% relative to control plots.",
                            "subject": "nitrogen addition", "relation": "decreases", "object": "species richness",
                            "qualifiers": {"value": "18%", "group": "fertilized plots", "baseline": "control plots",
                                           "statistic": "p = 0.003", "time": "three years"},
                            "evidence": [{"locator": P + "p2.para2", "quote": "a reduction of 18%, p = 0.003"},
                                         {"locator": P + "p2.para2", "quote": "After three years", "role": "qualifies"}]}),
    ("S17", "conflict", "ok", {"text": "Nitrogen addition reduced species richness by 15% relative to control plots (preprint v1).",
                               "subject": "nitrogen addition", "relation": "decreases", "object": "species richness",
                               "qualifiers": {"value": "15%", "group": "fertilized plots", "baseline": "control plots",
                                              "statistic": "p = 0.01", "time": "three years"},
                               "evidence": [{"locator": "preprint_v1.txt#para3", "quote": "Nitrogen addition reduced species richness by 15% relative to control plots (p = 0.01)"}]}),
    ("S18", "accept", "ok", {"text": "The study does not report seed bank density.", "evidence_type": "not_reported",
                             "searched": ["seed bank", "seedbank"], "label_note": "absence claim"}),
    ("S19", "warn:not_reported_but_found", "error", {"text": "The study does not report aboveground biomass.", "evidence_type": "not_reported",
                                                     "searched": ["aboveground biomass"]}),
    ("S20", "reject:bad_locator", "error", {"text": "Soil pH was 5.8 in fertilized plots.", "subject": "fertilized plots", "relation": "has_value",
                                            "object": "soil pH", "qualifiers": {"value": "5.8"},
                                            "evidence": [{"locator": P + "p9.para2"}]}),
    ("S21", "reject:id_is_field_name", "error", {"id": "status", "text": "Fertilized plots received 10 g N m-2 per year.",
                                                 "subject": "fertilized plots", "relation": "has_value", "object": "nitrogen input",
                                                 "qualifiers": {"value": "10 g N m-2"},
                                                 "evidence": [{"locator": P + "p1.para10", "quote": "Fertilized plots received 10 g N m-2 per year from 2019 to 2021"}]}),
    ("S22", "reject:duplicate_id", "error", {"id": "S02", "text": "Biomass was 412 g m-2 in fertilized plots.", "subject": "fertilized plots",
                                             "relation": "has_value", "object": "aboveground biomass", "qualifiers": {"value": "412 g m-2"},
                                             "evidence": [{"locator": P + "p2.para3", "quote": "Aboveground biomass was 412 g m-2 in fertilized plots"}]}),
    ("S23", "reject:empty_evidence", "error", {"text": "Biomass was 305 g m-2 in control plots.", "subject": "control plots",
                                               "relation": "has_value", "object": "aboveground biomass", "qualifiers": {"value": "305 g m-2"},
                                               "evidence": [{"locator": "", "quote": ""}]}),
    ("S24", "accept", "ok", {"text": "Light competition may contribute to the loss of species under nitrogen addition.",
                             "subject": "light competition", "relation": "contributes_to", "object": "loss of species",
                             "qualifiers": {"condition": "under nitrogen addition"}, "modality": "hedged",
                             "evidence_type": "author_interpretation",
                             "evidence": [{"locator": P + "p2.para6", "quote": "These results suggest that light competition may contribute to the loss of species under nitrogen addition"}]}),
    ("S25", "reject:unit_mismatch", "error", {"text": "Fertilized plots received 10 kg N m-2 per year.", "subject": "fertilized plots",
                                              "relation": "has_value", "object": "nitrogen input", "qualifiers": {"value": "10 kg N m-2"},
                                              "evidence": [{"locator": P + "p1.para10", "quote": "Fertilized plots received 10 g N m-2 per year from 2019 to 2021"}]}),
    ("S26", "accept", "ok", {"text": "Soil pH in the control treatment was 5.9.", "subject": "control", "relation": "has_value", "object": "soil pH",
                             "qualifiers": {"value": "5.9", "group": "control"},
                             "evidence": [{"locator": "supplement.json#/soil_pH/control", "role": "value"}]}),
    ("S27", "autofix:locator_corrected", "error", {"text": "Aboveground biomass was 305 g m-2 in control plots.", "subject": "control plots",
                                                   "relation": "has_value", "object": "aboveground biomass",
                                                   "qualifiers": {"value": "305 g m-2", "group": "control plots"},
                                                   "evidence": [{"locator": P + "p2.para4", "quote": "compared with 305 g m-2 in control plots"}]}),
]
SYN_ANSWERS = [
    {"kind": "answer", "question_id": "Q1", "answer": "Species richness was reduced by 18% (p = 0.003).", "status": "answered",
     "assertion_ids": ["S01"], "evidence": [{"locator": P + "p1.para6", "quote": "Nitrogen addition reduced species richness by 18% relative to control plots (p = 0.003)"}]},
    {"kind": "answer", "question_id": "Q2", "answer": "No significant difference was found (5.8 vs 5.9, p = 0.41); this is not evidence of equivalence.",
     "status": "answered", "evidence": [{"locator": P + "p2.para4", "quote": "Soil pH did not differ significantly between treatments (5.8 vs 5.9, p = 0.41)"}]},
    {"kind": "answer", "question_id": "Q3", "answer": None, "status": "not_reported", "searched": ["seed bank"],
     "confidence_basis": "the term does not occur in any material"},
]


def simple_checker(idx, rec):
    """Baseline for the comparison: accept when every quote exists somewhere in the materials (citation existence only)."""
    evs = rec.get("evidence") or []
    if rec.get("evidence_type") == "not_reported":
        return "accept"
    if not evs:
        return "reject"
    for e in evs:
        q = (e.get("quote") or "").strip()
        if not q:
            loc = e.get("locator") or ""
            p = idx.parse_locator(loc) if loc else {"error": "empty"}
            if p.get("error") or not p.get("uid"):
                return "reject"
            continue
        if not idx.locate(q):
            return "reject"
    return "accept"


def _cli(script, args, cwd, env=None, stdin=None, isolated=True):
    cmd = [sys.executable] + (["-I"] if isolated else []) + [script] + args
    e = dict(os.environ)
    if env:
        e.update(env)
    p = subprocess.run(cmd, cwd=cwd, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=e, timeout=600)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def cmd_selftest(a):
    script = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0].endswith(".py") else os.path.abspath(__file__)
    root = os.path.abspath(a.out) if a.out else tempfile.mkdtemp(prefix="nanopub-selftest-")
    os.makedirs(root, exist_ok=True)
    tests = []
    t_start = time.time()

    def record(name, ok, detail):
        tests.append({"test": name, "ok": bool(ok), "detail": detail})
        out("  [%s] %s: %s" % ("PASS" if ok else "FAIL", name, clip(detail, 150)))
    out("nanopub.py selftest (local synthetic material, not real research data) -> %s" % root)
    # ---- 1. main scenario through the CLI, from a different cwd, script in a read-only directory, python -I -----
    case_dir = os.path.join(root, "input")
    selftest_case(case_dir)
    skill_dir = os.path.join(root, "skill_ro")
    os.makedirs(skill_dir, exist_ok=True)
    ro_script = os.path.join(skill_dir, "nanopub.py")
    shutil.copyfile(script, ro_script)
    os.chmod(ro_script, 0o555)
    os.chmod(skill_dir, 0o555)
    cwd2 = os.path.join(root, "elsewhere")
    os.makedirs(cwd2, exist_ok=True)
    W, O = os.path.join(root, "work"), os.path.join(root, "output")
    base = ["--work", W, "--out", O]
    rc, so, se = _cli(ro_script, ["init", "--case", os.path.join(case_dir, "case.json")] + base, cwd2)
    record("init via CLI (python -I, read-only skill dir, other cwd)", rc == 0 and os.path.isfile(os.path.join(O, "result.json")),
           "rc=%d; %s" % (rc, (se.strip().splitlines() or [""])[-1] if rc else "result.json written at init"))
    idxd = json.load(open(os.path.join(W, "index.json"), encoding="utf-8"))["docs"] if os.path.isfile(os.path.join(W, "index.json")) else []
    pdfd = next((d for d in idxd if d["name"] == "paper.pdf"), {})
    cont = [u for u in pdfd.get("units", []) if u.get("cont_to")]
    record("PDF read with the active backend", pdfd.get("text_layer") == "ok" and len(pdfd.get("units", [])) >= 15,
           "backend=%s, %d units, header/footer lines removed=%s" % (pdfd.get("backend"), len(pdfd.get("units", [])), pdfd.get("furniture_lines_removed")))
    record("cross-page paragraph linked", any(u["uid"].startswith("p2.") and u["cont_to"].startswith("p3.") for u in cont),
           ", ".join("%s->%s" % (u["uid"], u["cont_to"]) for u in cont) or "no continuation link")
    m = pdfd.get("meta") or {}
    record("metadata found with sources, nothing guessed",
           (m.get("doi") or {}).get("value") == "10.5555/np-selftest.0001" and (m.get("title") or {}).get("value") == SYN_TITLE,
           "doi=%s (%s); title from %s" % ((m.get("doi") or {}).get("value"), (m.get("doi") or {}).get("source"), (m.get("title") or {}).get("source")))
    rc, so, se = _cli(ro_script, ["outline"] + base, cwd2)
    record("outline", rc == 0 and "p2.para2" in so, "%d lines" % len(so.splitlines()))
    rc, so, se = _cli(ro_script, ["find", "species", "richness", "control"] + base, cwd2)
    record("find (BM25 + phrase)", rc == 0 and "paper.pdf#" in so, clip(so.splitlines()[0] if so else se, 120))
    # add all labelled assertions in two batches (the second batch also tests partial acceptance)
    lines = []
    for lab, exp, human, rec in SYN_ASSERTIONS:
        r = dict(rec)
        r.setdefault("id", lab)
        lines.append(json.dumps(r, ensure_ascii=False))
    half = len(lines) // 2
    rc1, so1, se1 = _cli(ro_script, ["add"] + base, cwd2, stdin="\n".join(lines[:half]).encode("utf-8"))
    rc2, so2, se2 = _cli(ro_script, ["add"] + base, cwd2, stdin=("\n".join(lines[half:]) + "\nthis line is not JSON").encode("utf-8"))
    record("add in batches (bad line rejected, rest kept)", rc1 == 0 and rc2 == 0 and "line" in so2 and "invalid JSON" in so2,
           so2.strip().splitlines()[-2] if so2.strip() else se2)
    ans = "\n".join(json.dumps(x, ensure_ascii=False) for x in SYN_ANSWERS)
    rc3, so3, se3 = _cli(ro_script, ["add"] + base, cwd2, stdin=ans.encode("utf-8"))
    record("answers with question IDs", rc3 == 0 and "Q3" in so3, (so3.strip().splitlines() or [""])[-1])
    st = json.load(open(os.path.join(W, "state.json"), encoding="utf-8"))
    by_label = {}
    for r in st["assertions"].values():
        by_label.setdefault(r.get("label"), r)
        for al in r.get("aliases") or []:
            by_label.setdefault(al, dict(r, merged_into=r.get("label")))
    rejected_by_text = {}
    for rj in st["rejected"]:
        if not rj.get("superseded"):
            raw = rj.get("raw") or {}
            rejected_by_text.setdefault((raw.get("id"), raw.get("text")), rj)
    # ---- 2. evaluate against labels: full checks vs simplified scheme -------------------------------
    docs = idxd
    sidx = Index(docs)
    rows = []
    for lab, exp, human, rec in SYN_ASSERTIONS:
        r = by_label.get(lab)
        if r is not None and r.get("text") != rec.get("text") and not r.get("merged_into"):
            r = None                          # the label belongs to another record (duplicate-id test)
        rj = rejected_by_text.get((rec.get("id") or lab, rec.get("text"))) if r is None else None
        codes_rej = [c for s, c, mm in (rj or {}).get("findings", []) if s == "reject"] if rj else []
        fnds = (r or {}).get("findings") or []
        rv = (r or {}).get("reviewed") or {}
        codes_warn = [c for s, c, mm in fnds if s == "warn" and c not in rv]
        if rj and not r:
            outcome = "reject"
        elif r and r.get("merged_into"):
            outcome = "merge"
        elif r and any(c == "conflict_detected" for c in codes_warn) or (r and r.get("conflicts_with") and exp == "conflict"):
            outcome = "conflict"
        elif r and codes_warn:
            outcome = "warn"
        elif r:
            outcome = "accept"
        else:
            outcome = "missing"
        if exp.startswith("autofix") and r and "locator_corrected" in codes_warn:
            outcome = "autofix"
        exp_kind, _, exp_code = exp.partition(":")
        got_codes = codes_rej + codes_warn
        hit = (outcome == exp_kind) and (not exp_code or exp_code in got_codes)
        if exp_kind == "merge":
            hit = outcome == "merge"
        simp = simple_checker(sidx, rec)
        rows.append({"label": lab, "human": human, "expected": exp, "outcome": outcome, "codes": got_codes, "as_expected": hit,
                     "simple": simp})
    full_flag = lambda x: x["outcome"] in ("reject", "warn", "autofix", "conflict")
    simp_flag = lambda x: x["simple"] == "reject"
    flagged_expect = lambda x: x["human"] == "error" or x["expected"] == "conflict"

    def metrics(flagf):
        tp = sum(1 for x in rows if flagged_expect(x) and flagf(x))
        fn = sum(1 for x in rows if flagged_expect(x) and not flagf(x))
        fp = sum(1 for x in rows if not flagged_expect(x) and flagf(x))
        tn = sum(1 for x in rows if not flagged_expect(x) and not flagf(x))
        return {"defects_or_conflicts": tp + fn, "detected": tp, "missed": fn, "false_alarms": fp, "clean_passed": tn}
    mf, ms = metrics(full_flag), metrics(simp_flag)
    mf["auto_rejected"] = sum(1 for x in rows if x["outcome"] == "reject")
    mf["prompts_for_review"] = sum(1 for x in rows if x["outcome"] in ("warn", "autofix", "conflict"))
    mf["manual_review_items"] = mf["auto_rejected"] + mf["prompts_for_review"]
    ms["auto_rejected"] = sum(1 for x in rows if x["simple"] == "reject")
    ms["prompts_for_review"] = 0
    ms["manual_review_items"] = len(rows)  # nothing flags the rest: a reviewer must re-read every accepted item
    exp_ok = sum(1 for x in rows if x["as_expected"])
    record("labelled assertions behave as expected", exp_ok == len(rows), "%d/%d (%s)" % (
        exp_ok, len(rows), ", ".join("%s:%s->%s" % (x["label"], x["expected"], x["outcome"]) for x in rows if not x["as_expected"]) or "all"))
    # ---- 3. export, validation, RDF read-back ------------------------------------------------------
    rc, so, se = _cli(ro_script, ["export"] + base, cwd2)
    res = json.load(open(os.path.join(O, "result.json"), encoding="utf-8"))
    report = json.load(open(os.path.join(O, "run_report.json"), encoding="utf-8"))
    rb = report.get("rdf_readback") or {}
    record("export: result.json follows the contract", rc == 0 and list(res.keys())[:7] == ["case_id", "assertions", "answers", "provenance",
                                                                                          "nanopub_trig", "status", "uncertainty"],
           "keys=%s; contract errors=%d" % (list(res.keys())[:8], sum(1 for v in report["validation"] if v["severity"] == "error")))
    record("question IDs kept in order", [x.get("question_id") for x in res.get("answers", [])] == ["Q1", "Q2", "Q3"],
           str([(x.get("question_id"), x.get("status")) for x in res.get("answers", [])]))
    record("TriG/N-Quads re-read and four-graph structure", not rb.get("errors") and rb.get("nanopubs") == len(st["assertions"]),
           "rdflib: %s | built-in: %s | %s nanopubs" % (rb.get("rdflib"), rb.get("builtin"), rb.get("nanopubs")))
    trig = open(os.path.join(O, "nanopubs.trig"), encoding="utf-8").read()
    neg_plain = "rel:uses" in trig and re.search(r"entity/the-authors> rel:uses", trig)
    record("negated/hedged claims not written as plain triples", not neg_plain, "S15 (negative) and S24 (hedged) only as rdf:Statement")
    h1 = sha256_file(os.path.join(O, "result.json"))
    _cli(ro_script, ["export"] + base, cwd2)
    h2 = sha256_file(os.path.join(O, "result.json"))
    record("repeated export is byte-identical", h1 == h2, "sha256 %s" % h1[:16])
    # ---- 4. reorder: same records, reverse order, fresh workspace -> same IDs --------------------------
    W2, O2 = os.path.join(root, "work_rev"), os.path.join(root, "output_rev")
    _cli(ro_script, ["init", "--case", os.path.join(case_dir, "case.json"), "--work", W2, "--out", O2], cwd2)
    order_free = [ln for (lab, exp, human, rec), ln in zip(SYN_ASSERTIONS, lines) if lab != "S22"]  # S22 reuses id S02 on purpose
    _cli(ro_script, ["add", "--work", W2, "--out", O2], cwd2, stdin="\n".join(reversed(order_free)).encode("utf-8"))
    st2 = json.load(open(os.path.join(W2, "state.json"), encoding="utf-8"))
    ids1, ids2 = sorted(st["assertions"]), sorted(st2["assertions"])
    record("stable IDs do not drift with input order", ids1 == ids2, "%d ids, identical=%s%s" % (
        len(ids1), ids1 == ids2, "" if ids1 == ids2 else "; only in forward run: %s; only in reversed run: %s" % (
            sorted(set(ids1) - set(ids2)), sorted(set(ids2) - set(ids1)))))
    # ---- 5. strict nested JSON-Schema contract -------------------------------------------------------
    strict = {"type": "object", "additionalProperties": False, "required": ["case_id", "nanopublications", "status"],
              "properties": {"case_id": {"type": "string"},
                             "nanopublications": {"type": "array", "items": {
                                 "type": "object", "additionalProperties": False, "required": ["np_id", "assertion", "provenance", "pubinfo"],
                                 "properties": {"np_id": {"type": "string"},
                                                "assertion": {"type": "object", "additionalProperties": False,
                                                              "required": ["subject", "predicate", "object"],
                                                              "properties": {"subject": {"type": "string"}, "predicate": {"type": "string"},
                                                                             "object": {"type": "string"}, "negated": {"type": "boolean"}}},
                                                "provenance": {"type": "object", "additionalProperties": False, "required": ["evidence"],
                                                               "properties": {"evidence": {"type": "array", "items": {
                                                                   "type": "object", "additionalProperties": False, "required": ["quote", "page"],
                                                                   "properties": {"quote": {"type": "string"}, "page": {"type": ["integer", "null"]},
                                                                                  "paragraph": {"type": ["integer", "null"]}}}},
                                                                   "source": {"type": "object", "properties": {"title": {"type": "string"},
                                                                                                               "doi": {"type": ["string", "null"]}}}}},
                                                "pubinfo": {"type": "object", "properties": {"created": {"type": "string"}, "creator": {"type": "string"}}}}}},
                             "status": {"type": "string", "enum": ["completed", "partial", "failed"]}}}
    sdir = os.path.join(root, "input_strict")
    selftest_case(sdir, contract=strict)
    W3, O3 = os.path.join(root, "work_strict"), os.path.join(root, "output_strict")
    _cli(ro_script, ["init", "--case", os.path.join(sdir, "case.json"), "--work", W3, "--out", O3], cwd2)
    good = [json.dumps(dict(rec, id=lab)) for lab, exp, human, rec in SYN_ASSERTIONS if exp == "accept" and rec.get("subject")]
    _cli(ro_script, ["add", "--work", W3, "--out", O3], cwd2, stdin="\n".join(good).encode("utf-8"))
    rc, so, se = _cli(ro_script, ["validate", "--strict", "--work", W3, "--out", O3], cwd2)
    r3 = json.load(open(os.path.join(O3, "result.json"), encoding="utf-8"))
    rep3 = json.load(open(os.path.join(O3, "run_report.json"), encoding="utf-8"))
    js = rep3.get("jsonschema_validation")
    own_err = [v for v in rep3["validation"] if v["severity"] == "error"]
    if isinstance(js, list):
        structural = [e for e in js if "None is not of type" not in e]
        nulls = ["/" + e.split(":")[0] for e in js if "None is not of type" in e]
    else:
        structural = [v for v in own_err if v["code"] != "null_required"]
        nulls = [v["path"] for v in own_err if v["code"] == "null_required"]
    nn = r3.get("nanopublications") or []
    record("strict nested contract (additionalProperties:false, nested objects, enum mapping)",
           set(r3) == set(["case_id", "nanopublications", "status"]) and r3.get("status") in ("completed", "partial", "failed")
           and nn and all(set(x) <= set(["np_id", "assertion", "provenance", "pubinfo"]) for x in nn) and not structural,
           "keys=%s, status=%s, %d nanopublications, structural schema violations=%d (jsonschema: %s)" % (
               sorted(r3), r3.get("status"), len(nn), len(structural), "used" if isinstance(js, list) or js == "ok" else js))
    reported = set(v["path"] for v in rep3["validation"])
    omitted = [p for p, c in rep3.get("mapping_trace") or [] if c.startswith("omitted")]
    sup_missing = [u for u in rep3.get("uncertainty") or [] if u.get("type") == "metadata_missing" and u.get("id") == "supplement.json"
                   and "title" in u.get("detail", "")]
    record("missing source data is not invented (optional field omitted or null, reported in run_report.json)",
           all(p in reported for p in nulls) and (rc == 1) == bool(nulls or structural) and
           any(p.endswith("/source/title") for p in omitted) and sup_missing,
           "omitted: %s; supplement.json gaps reported: %d; validate --strict rc=%d" % (", ".join(omitted[:3]) or "none", len(sup_missing), rc))
    # ---- 6. failure injections -------------------------------------------------------------------------
    fdir = os.path.join(root, "input_faults")
    os.makedirs(fdir, exist_ok=True)
    with open(os.path.join(fdir, "case.json"), "w") as f:
        f.write('{"case_id": "fault-01", "materials": ["broken.pdf", "scan.pdf", "missing.pdf", "notes.txt"], "output_contract": ["case_id", "assertions", "status"]')
    with open(os.path.join(fdir, "broken.pdf"), "wb") as f:
        f.write(b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\ngarbage" + os.urandom(64))
    write_simple_pdf(os.path.join(fdir, "scan.pdf"), [{"image_gray": (120, 160)}])
    with open(os.path.join(fdir, "notes.txt"), "w", encoding="utf-8") as f:
        f.write("Readable note.\n\nThe measured value was 3.2 mm.\n")
    W4, O4 = os.path.join(root, "work_faults"), os.path.join(root, "output_faults")
    rc, so, se = _cli(ro_script, ["init", "--case", os.path.join(fdir, "case.json"), "--work", W4, "--out", O4], cwd2)
    r4 = json.load(open(os.path.join(O4, "result.json"), encoding="utf-8")) if os.path.isfile(os.path.join(O4, "result.json")) else {}
    utypes = collections.Counter(u.get("type") for u in r4.get("uncertainty", []) if isinstance(u, dict))
    record("damaged case.json: case_id recovered, materials still read", rc == 0 and r4.get("case_id") == "fault-01",
           "rc=%d, case_id=%s, uncertainty types=%s" % (rc, r4.get("case_id"), dict(utypes)))
    st4 = json.load(open(os.path.join(W4, "state.json"), encoding="utf-8")) if os.path.isfile(os.path.join(W4, "state.json")) else {}
    idx4 = json.load(open(os.path.join(W4, "index.json"), encoding="utf-8"))["docs"] if os.path.isfile(os.path.join(W4, "index.json")) else []
    codes4 = dict((d["name"], [i["code"] for i in d["issues"]]) for d in idx4)
    record("broken PDF / image-only PDF / missing file reported, readable note kept",
           any("notes.txt" == d["name"] and d["units"] for d in idx4) and codes4.get("scan.pdf") and codes4.get("broken.pdf") is not None
           and any("missing.pdf" in x for x in st4.get("case_issues", [])),
           "issues=%s" % codes4)
    rc, so, se = _cli(ro_script, ["add", "--work", W4, "--out", O4], cwd2, stdin=json.dumps({
        "id": "N1", "text": "The measured value was 3.2 mm.", "subject": "measured value", "relation": "has_value", "object": "value",
        "qualifiers": {"value": "3.2 mm"}, "evidence": [{"locator": "notes.txt#para2", "quote": "The measured value was 3.2 mm"}]}).encode("utf-8"))
    r4 = json.load(open(os.path.join(O4, "result.json"), encoding="utf-8"))
    record("partial status names the gaps", r4.get("status") == "partial" and "material" in json.dumps(r4.get("status_reason", "")),
           "status=%s: %s" % (r4.get("status"), clip(str(r4.get("status_reason")), 120)))
    # missing dependencies: force the stdlib PDF reader
    W5, O5 = os.path.join(root, "work_stdlib"), os.path.join(root, "output_stdlib")
    rc, so, se = _cli(ro_script, ["init", "--case", os.path.join(case_dir, "case.json"), "--work", W5, "--out", O5], cwd2,
                      env={"NANOPUB_DISABLE": "pymupdf,pdftotext,pdfplumber,pypdf,rdflib,jsonschema"})
    idx5 = json.load(open(os.path.join(W5, "index.json"), encoding="utf-8"))["docs"]
    p5 = next((d for d in idx5 if d["name"] == "paper.pdf"), {})
    _cli(ro_script, ["add", "--work", W5, "--out", O5], cwd2, stdin="\n".join(lines[:2]).encode("utf-8"),
         env={"NANOPUB_DISABLE": "pymupdf,pdftotext,pdfplumber,pypdf,rdflib,jsonschema"})
    rep5 = json.load(open(os.path.join(O5, "run_report.json"), encoding="utf-8"))
    record("no optional dependencies: stdlib PDF reader + built-in RDF parser", p5.get("backend") == "builtin" and
           "ok" in str(rep5["rdf_readback"].get("builtin")) and "not installed" in str(rep5["rdf_readback"].get("rdflib")),
           "backend=%s; %s; rdflib=%s" % (p5.get("backend"), rep5["rdf_readback"].get("builtin"), rep5["rdf_readback"].get("rdflib")))
    # stale index: change a material after init
    with open(os.path.join(case_dir, "table1.csv"), "w", encoding="utf-8") as f:
        f.write(SYN_CSV.replace("B1,fertilized,11.0", "B1,fertilized,11.5"))
    rc, so, se = _cli(ro_script, ["check"] + base, cwd2)
    st6 = json.load(open(os.path.join(W, "state.json"), encoding="utf-8"))
    s13 = next((r for r in st6["assertions"].values() if r.get("label") == "S13"), {})
    record("stale index detected and evidence re-checked", rc == 0 and "stale" in so and s13.get("check_status") == "rejected",
           "S13 after table change: %s (%s)" % (s13.get("check_status"), ", ".join(c for s, c, mm in s13.get("findings", []) if s == "reject")))
    with open(os.path.join(case_dir, "table1.csv"), "w", encoding="utf-8") as f:
        f.write(SYN_CSV)
    _cli(ro_script, ["check"] + base, cwd2)
    # empty input
    edir = os.path.join(root, "input_empty")
    os.makedirs(edir, exist_ok=True)
    with open(os.path.join(edir, "case.json"), "w") as f:
        json.dump({"case_id": "empty-01", "output_contract": {"case_id": "string", "assertions": "list", "status": "string"}}, f)
    rc, so, se = _cli(ro_script, ["init", "--case", os.path.join(edir, "case.json"), "--work", os.path.join(root, "w_e"), "--out", os.path.join(root, "o_e")], cwd2)
    re_ = json.load(open(os.path.join(root, "o_e", "result.json"), encoding="utf-8"))
    record("no materials -> status failed with reason, no fabricated content", re_.get("status") == "failed" and re_.get("assertions") == [],
           "status=%s reason=%s" % (re_.get("status"), clip(str(re_.get("status_reason")), 80)))
    rc, so, se = _cli(ro_script, ["add", "--work", os.path.join(root, "nowhere"), "--out", os.path.join(root, "o_x")], cwd2, stdin=b"{}")
    record("locatable error without a workspace", rc == 2 and "fix:" in se, (se.strip().splitlines() or [""])[0])
    # ---- report -------------------------------------------------------------------------------------
    elapsed = round(time.time() - t_start, 1)
    rep = collections.OrderedDict([("tool", "nanopub.py %s" % VERSION), ("note", "local synthetic test material; not a real study and "
                                                                                 "not a platform evaluation"),
                                   ("elapsed_s", elapsed), ("tests", tests), ("labelled_assertions", rows),
                                   ("comparison", {"full_checks": mf, "citation_existence_only": ms}),
                                   ("environment", backend_inventory())])
    atomic_write_json(os.path.join(root, "selftest_report.json"), rep)
    L = ["# nanopub.py selftest (local synthetic material)", "", "| check | result | detail |", "|---|---|---|"]
    for t in tests:
        L.append("| %s | %s | %s |" % (t["test"], "PASS" if t["ok"] else "FAIL", t["detail"].replace("|", "/")))
    L += ["", "## Same 27 candidates, same labels: citation-existence-only vs full checks", "",
          "| metric | citation existence only | full checks |", "|---|---|---|"]
    for k in ("defects_or_conflicts", "detected", "missed", "false_alarms", "clean_passed", "auto_rejected", "prompts_for_review", "manual_review_items"):
        L.append("| %s | %s | %s |" % (k, ms.get(k), mf.get(k)))
    L += ["", "| label | human label | expected | full checks | citation-only |", "|---|---|---|---|---|"]
    for x in rows:
        L.append("| %s | %s | %s | %s %s | %s |" % (x["label"], x["human"], x["expected"], x["outcome"], ",".join(x["codes"][:3]), x["simple"]))
    atomic_write_text(os.path.join(root, "selftest_report.md"), "\n".join(L) + "\n")
    npass = sum(1 for t in tests if t["ok"])
    out("")
    out("comparison on %d labelled candidates (defects or conflicts: %d):" % (len(rows), mf["defects_or_conflicts"]))
    out("  citation-existence only: detected %d, missed %d, false alarms %d" % (ms["detected"], ms["missed"], ms["false_alarms"]))
    out("  full checks:             detected %d, missed %d, false alarms %d (auto-rejected %d, prompts %d)" % (
        mf["detected"], mf["missed"], mf["false_alarms"], mf["auto_rejected"], mf["prompts_for_review"]))
    out("selftest: %d/%d checks passed in %.1fs; report: %s" % (npass, len(tests), elapsed, os.path.join(root, "selftest_report.md")))
    try:
        os.chmod(skill_dir, 0o755)
    except OSError:
        pass
    return 0 if npass == len(tests) else 1


# =============================================================================
#  CLI
# =============================================================================
EPILOG = """
Typical run (Agent):
  NP=/skills/weekly-skill/nanopub.py
  python3 $NP init                         # read /input, write result.json skeleton (status partial)
  python3 $NP outline | find WORDS | show paper.pdf#p3.para2
  python3 $NP add <<'EOF'                  # JSON Lines: one assertion or answer per line
  {"id":"A1","text":"...","subject":"...","relation":"decreases","object":"...",
   "evidence":[{"locator":"paper.pdf#p3.para2","quote":"exact minimal text"}]}
  EOF
  python3 $NP gaps                         # what is still missing
  python3 $NP export                       # result.json + nanopubs.trig/.nq + review.md, validated
"""


def build_parser():
    ap = argparse.ArgumentParser(prog="nanopub.py", formatter_class=argparse.RawDescriptionHelpFormatter, epilog=EPILOG,
                                 description="Evidence-bound scientific assertions (nanopublication-style) with deterministic checks.")
    ap.add_argument("--version", action="version", version="nanopub.py %s" % VERSION)
    sub = ap.add_subparsers(dest="cmd")

    def common(p):
        p.add_argument("--work", default=None, help="workspace dir (default $NANOPUB_WORK, /app/work/nanopub, or a temp dir)")
        p.add_argument("--out", default=None, help="output dir (default $NANOPUB_OUT, /app/output, or a temp dir)")
    p = sub.add_parser("init", help="read case.json, task.md and materials; write result.json skeleton")
    common(p)
    p.add_argument("--case", default=None, help="path to case.json (default /input/case.json)")
    p.add_argument("--input", default=None, help="input directory (default: directory of case.json)")
    p.add_argument("--material", action="append", default=[], help="extra material file (repeatable)")
    p.add_argument("--case-id", default=None, help="case id when case.json has none")
    p.add_argument("--pdf-backend", default="auto", choices=["auto", "pymupdf", "pdftotext", "builtin", "pdfplumber", "pypdf"])
    p.add_argument("--ocr", default="auto", choices=["auto", "on", "off"])
    p.add_argument("--lang", default="eng", help="tesseract language(s), e.g. eng+chi_sim")
    p.add_argument("--no-tables", action="store_true", help="skip PDF table detection")
    p.add_argument("--task-chars", type=int, default=6000, help="max characters of task.md to print")
    p.add_argument("--force", action="store_true", help="rebuild an existing workspace")
    p.set_defaults(func=cmd_init)
    for name, fn, hlp in (("outline", cmd_outline, "list headings/paragraphs/tables with locators"),
                          ("status", cmd_status, "one-line progress"), ("list", cmd_list, "list recorded assertions and answers"),
                          ("check", cmd_check, "re-verify everything (detects changed materials)"),
                          ("vocab", cmd_vocab, "relation vocabulary, evidence types, roles")):
        p = sub.add_parser(name, help=hlp)
        if name != "vocab":
            common(p)
        p.set_defaults(func=fn)
        if name == "outline":
            p.add_argument("--doc", default=None)
            p.add_argument("--page", type=int, default=None)
            p.add_argument("--max", type=int, default=400)
            p.add_argument("--width", type=int, default=110)
            p.add_argument("--all", action="store_true", help="include figure fragments and table cells")
    p = sub.add_parser("show", help="print units with numbered sentences: show paper.pdf#p3.para2 [more...]")
    common(p)
    p.add_argument("locators", nargs="+")
    p.add_argument("--context", action="store_true", help="also show the neighbouring units")
    p.set_defaults(func=cmd_show)
    p = sub.add_parser("dump", help="print full text with locators (for reading)")
    common(p)
    p.add_argument("--doc", default=None)
    p.add_argument("--pages", default=None, help="e.g. 1-3,5")
    p.add_argument("--max-chars", type=int, default=60000)
    p.add_argument("--all", action="store_true")
    p.set_defaults(func=cmd_dump)
    p = sub.add_parser("find", help="ranked search over all materials")
    common(p)
    p.add_argument("query", nargs="+")
    p.add_argument("--doc", default=None)
    p.add_argument("--top", type=int, default=8)
    p.set_defaults(func=cmd_find)
    p = sub.add_parser("quote", help="where does this exact text occur?")
    common(p)
    p.add_argument("text", nargs="+")
    p.add_argument("--doc", default=None)
    p.set_defaults(func=cmd_quote)
    p = sub.add_parser("add", help="add assertions/answers (JSON Lines on stdin or --file); verified immediately")
    common(p)
    p.add_argument("--file", default=None)
    p.add_argument("--replace", action="store_true", help="a record with an existing id supersedes the old one")
    p.set_defaults(func=cmd_add)
    p = sub.add_parser("drop", help="remove assertions/answers by id")
    common(p)
    p.add_argument("ids", nargs="+")
    p.add_argument("--reason", default="removed by agent")
    p.set_defaults(func=cmd_drop)
    p = sub.add_parser("gaps", help="what is still missing for the contract / questions / checks")
    common(p)
    p.add_argument("--max", type=int, default=40)
    p.set_defaults(func=cmd_gaps)
    p = sub.add_parser("meta", help="show document metadata, or --set key=value --source LOCATOR")
    common(p)
    p.add_argument("--doc", default=None)
    p.add_argument("--set", action="append", default=[])
    p.add_argument("--source", default=None)
    p.set_defaults(func=cmd_meta)
    p = sub.add_parser("set", help="set a result.json field directly: set PATH JSON_VALUE (kept across exports)")
    common(p)
    p.add_argument("path")
    p.add_argument("value", nargs="?", default="null")
    p.add_argument("--clear", action="store_true")
    p.set_defaults(func=cmd_set)
    p = sub.add_parser("contract", help="show the parsed output contract, or replace it (JSON on stdin / --file) when the case gives only free text")
    common(p)
    p.add_argument("--file", default=None)
    p.add_argument("--show", action="store_true", help="only print the current contract")
    p.set_defaults(func=cmd_contract)
    p = sub.add_parser("export", help="write result.json, assertions.jsonl, review.md/csv, nanopubs.trig/.nq; validate")
    common(p)
    p.add_argument("--status", default=None, choices=["success", "partial", "failed", "cannot_determine", "refused"])
    p.add_argument("--reason", default=None)
    p.add_argument("--clear-status", action="store_true")
    p.set_defaults(func=cmd_export)
    p = sub.add_parser("validate", help="validate result.json against the contract (exit 1 with --strict on errors)")
    common(p)
    p.add_argument("--strict", action="store_true")
    p.set_defaults(func=cmd_validate)
    p = sub.add_parser("selftest", help="offline end-to-end test on synthetic material")
    p.add_argument("--out", default=None, help="directory for the test run (default: a new temp dir)")
    p.set_defaults(func=cmd_selftest)
    return ap


def main(argv=None):
    ap = build_parser()
    a = ap.parse_args(argv)
    if not getattr(a, "cmd", None):
        ap.print_help()
        return 0
    try:
        return a.func(a)
    except NpError as e:
        sys.stderr.write(e.render() + "\n")
        return 2
    except KeyboardInterrupt:
        sys.stderr.write("interrupted\n")
        return 130
    except BrokenPipeError:
        return 0
    except Exception:
        sys.stderr.write(traceback.format_exc())
        sys.stderr.write("INTERNAL ERROR in nanopub.py %s (command %s). Saved workspace files and earlier outputs are unchanged; "
                         "re-run the command, and if it persists continue manually from result.json.\n" % (VERSION, a.cmd))
        return 3


if __name__ == "__main__":
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    sys.exit(main())
