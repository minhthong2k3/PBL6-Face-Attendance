"""Giải mã WebFace từ train.idx và train.rec theo định dạng MXNet RecordIO.

Independent little-endian decoder based on the official format documentation:
https://github.com/dmlc/dmlc-core/blob/main/include/dmlc/recordio.h
https://github.com/dmlc/dmlc-core/blob/main/src/recordio.cc
https://github.com/apache/mxnet/blob/master/python/mxnet/recordio.py
No upstream source files, pretrained models or datasets are vendored.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import struct

MAGIC = 0xCED7230A
MAGIC_BYTES = struct.pack("<I", MAGIC)
MAX_RECORD_BYTES = 32 * 1024 * 1024
SOURCE_NAMES = ("property", "train.idx", "train.rec", "train.lst")


class AuditError(ValueError):
    """Invalid/unsupported data or an unsafe output destination."""


@dataclass(frozen=True)
class ImageRecord:
    flag: int
    labels: tuple[float, ...]
    record_id: int
    record_id2: int
    payload: bytes


def exact_read(stream, count: int) -> bytes:
    data = stream.read(count)
    if len(data) != count:
        raise AuditError("Truncated RecordIO header/data/padding")
    return data


def read_record(stream, offset: int, boundary: int) -> bytes:
    """Read one indexed record, restoring escaped magic bytes between chunks."""
    if offset < 0 or offset % 4 or boundary <= offset:
        raise AuditError("Invalid record offset/boundary")
    stream.seek(offset)
    decoded = bytearray()
    first = True
    while True:
        if stream.tell() + 8 > boundary:
            raise AuditError("Truncated record or missing final chunk")
        magic, size_flag = struct.unpack("<II", exact_read(stream, 8))
        flag, size = size_flag >> 29, size_flag & ((1 << 29) - 1)
        if magic != MAGIC:
            raise AuditError("Wrong RecordIO magic (only little-endian is supported)")
        if flag not in ((0, 1) if first else (2, 3)):
            raise AuditError("Invalid RecordIO continuation sequence")
        if flag in (1, 2) and size % 4:
            raise AuditError("Non-final chunk must end at a 4-byte boundary")
        padded = (size + 3) & ~3
        if len(decoded) + size + (4 if flag in (1, 2) else 0) > MAX_RECORD_BYTES:
            raise AuditError("Record exceeds the audit safety limit")
        if stream.tell() + padded > boundary:
            raise AuditError("Record overlaps the next index offset or EOF")
        decoded.extend(exact_read(stream, padded)[:size])
        if flag in (0, 3):
            if stream.tell() != boundary:
                raise AuditError("Unindexed bytes/gap after record")
            return bytes(decoded)
        decoded.extend(MAGIC_BYTES)
        first = False


def unpack_record(data: bytes) -> ImageRecord:
    if len(data) < 24:
        raise AuditError("MXImageRecord header is shorter than 24 bytes")
    flag, label, record_id, record_id2 = struct.unpack_from("<IfQQ", data)
    if flag > 4096 or 24 + flag * 4 > len(data):
        raise AuditError("Truncated or unsupported label array")
    labels = struct.unpack_from(f"<{flag}f", data, 24) if flag else (label,)
    if not all(math.isfinite(x) for x in labels):
        raise AuditError("Non-finite record label")
    return ImageRecord(flag, tuple(labels), record_id, record_id2, data[24 + flag * 4:])


def integer_label(value: float) -> int:
    if not math.isfinite(value) or value < 0 or value != int(value):
        raise AuditError("Identity/range label must be a finite nonnegative integer")
    return int(value)


def read_index(path: Path, rec_size: int) -> dict[int, tuple[int, int]]:
    entries, seen_keys, seen_offsets = [], set(), set()
    with path.open("r", encoding="utf-8-sig") as source:
        for number, line in enumerate(source, 1):
            parts = line.strip().split()
            if len(parts) != 2:
                raise AuditError(f"Index line {number}: expected key and offset")
            try:
                key, offset = map(int, parts)
            except ValueError as exc:
                raise AuditError(f"Index line {number}: non-integer field") from exc
            if key < 0 or offset < 0 or offset % 4 or offset >= rec_size:
                raise AuditError(f"Index line {number}: out-of-range/unaligned field")
            if key in seen_keys or offset in seen_offsets:
                raise AuditError(f"Index line {number}: duplicate key or offset")
            seen_keys.add(key)
            seen_offsets.add(offset)
            entries.append((offset, key))
    entries.sort()
    if not entries or entries[0][0] != 0:
        raise AuditError("Empty index or unindexed prefix")
    return {
        key: (offset, entries[i + 1][0] if i + 1 < len(entries) else rec_size)
        for i, (offset, key) in enumerate(entries)
    }


def read_property(path: Path) -> tuple[int, int, int]:
    try:
        values = tuple(int(v) for v in path.read_text(encoding="utf-8-sig").strip().split(","))
    except ValueError as exc:
        raise AuditError("property must contain class_count,width,height") from exc
    if len(values) != 3 or min(values) <= 0 or max(values[1:]) > 4096:
        raise AuditError("Invalid property class count or dimensions")
    return values


def source_paths(root: Path) -> dict[str, Path]:
    """Exact allowlist: never enumerate/open benchmark .bin contents."""
    files = {}
    for name in SOURCE_NAMES:
        candidate = root / name
        if name == "train.lst" and not candidate.exists():
            continue
        if not candidate.is_file() or candidate.is_symlink() or candidate.resolve().parent != root:
            raise AuditError(f"Missing/linked source file: {name}")
        files[name] = candidate
    return files


def inspect_layout(stream, index: dict) -> tuple[list[int], dict[int, tuple[int, int]]]:
    """Accept flat single-label images or InsightFace's record-zero range header."""
    ranges = {}
    if 0 in index:
        header = unpack_record(read_record(stream, *index[0]))
        if header.flag == 2 and not header.payload:
            image_end, identity_end = map(integer_label, header.labels)
            if not 1 < image_end <= identity_end or identity_end != len(index):
                raise AuditError("Invalid InsightFace record-zero ranges")
            if set(index) != set(range(identity_end)):
                raise AuditError("Record keys do not match record-zero ranges")
            next_start = 1
            for key in range(image_end, identity_end):
                record = unpack_record(read_record(stream, *index[key]))
                if record.flag != 2 or record.payload:
                    raise AuditError(f"Invalid identity metadata at record {key}")
                start, end = map(integer_label, record.labels)
                if not next_start == start < end <= image_end:
                    raise AuditError(f"Gapped/overlapping identity range at record {key}")
                ranges[key - image_end] = (start, end)
                next_start = end
            if next_start != image_end:
                raise AuditError("Identity metadata does not cover all images")
            return list(range(1, image_end)), ranges
    return sorted(index), ranges
