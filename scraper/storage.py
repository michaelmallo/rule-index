"""Lossless chunked storage for SQLite database and static JSON exports.

Keeps every committed artifact well under GitHub's 50 MB recommended file size
limit (and 100 MB hard limit) without losing any data.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import sqlite3
from pathlib import Path
from typing import Any

# Conservative chunk ceilings (well below GitHub's 50 MB warning threshold)
DB_CHUNK_MAX_BYTES = 25 * 1024 * 1024  # 25 MiB per compressed SQLite part
JSON_CHUNK_MAX_BYTES = 15 * 1024 * 1024  # 15 MiB per static JSON part

DB_MANIFEST_NAME = "manifest.json"
DB_PART_PREFIX = "rules.db.gz.part"
JSON_MANIFEST_NAME = "rules-manifest.json"
JSON_PART_PREFIX = "rules-part-"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


class _ChunkedFileWriter(io.RawIOBase):
    """Stream writer that automatically splits written bytes into numbered part files."""

    def __init__(self, chunks_dir: Path, prefix: str, max_chunk_bytes: int) -> None:
        self.chunks_dir = chunks_dir
        self.prefix = prefix
        self.max_chunk_bytes = max_chunk_bytes
        self.parts: list[dict[str, Any]] = []
        self._current_fh: io.BufferedWriter | None = None
        self._current_size = 0
        self._part_index = 0
        self._open_next_part()

    def _open_next_part(self) -> None:
        self._close_current_part()
        filename = f"{self.prefix}{self._part_index:03d}"
        self._current_path = self.chunks_dir / filename
        self._current_fh = self._current_path.open("wb")
        self._current_size = 0
        self._part_index += 1

    def _close_current_part(self) -> None:
        if self._current_fh is not None:
            self._current_fh.close()
            self._current_fh = None
            if self._current_size > 0:
                self.parts.append(
                    {
                        "file": self._current_path.name,
                        "bytes": self._current_size,
                    }
                )
            elif self._current_path.exists():
                self._current_path.unlink()

    def writable(self) -> bool:
        return True

    def write(self, b: bytes | bytearray | memoryview) -> int:  # type: ignore[override]
        data = memoryview(b).tobytes()
        offset = 0
        total = len(data)
        while offset < total:
            assert self._current_fh is not None
            remaining = self.max_chunk_bytes - self._current_size
            if remaining <= 0:
                self._open_next_part()
                remaining = self.max_chunk_bytes
            chunk = data[offset : offset + remaining]
            self._current_fh.write(chunk)
            self._current_size += len(chunk)
            offset += len(chunk)
        return total

    def close(self) -> None:
        if not self.closed:
            self._close_current_part()
            super().close()


def split_database(
    db_path: Path,
    chunks_dir: Path,
    max_chunk_bytes: int = DB_CHUNK_MAX_BYTES,
    vacuum: bool = True,
) -> dict[str, Any]:
    """Compact, gzip-compress, and split `db_path` into <= `max_chunk_bytes` parts."""
    db_path = Path(db_path)
    chunks_dir = Path(chunks_dir)
    if not db_path.exists():
        raise FileNotFoundError(f"SQLite database not found at {db_path}")

    if vacuum:
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("VACUUM")
            conn.commit()
        finally:
            conn.close()

    chunks_dir.mkdir(parents=True, exist_ok=True)
    uncompressed_bytes = db_path.stat().st_size
    sha256 = _sha256_file(db_path)

    writer = _ChunkedFileWriter(chunks_dir, DB_PART_PREFIX, max_chunk_bytes)
    try:
        with gzip.GzipFile(filename="", mode="wb", fileobj=writer, compresslevel=6, mtime=0) as gz:
            with db_path.open("rb") as src:
                for block in iter(lambda: src.read(1024 * 1024), b""):
                    gz.write(block)
    finally:
        writer.close()

    written_files = {p["file"] for p in writer.parts}
    for existing in chunks_dir.glob(f"{DB_PART_PREFIX}*"):
        if existing.name not in written_files:
            existing.unlink()

    manifest = {
        "version": 1,
        "compression": "gzip",
        "sha256": sha256,
        "uncompressed_bytes": uncompressed_bytes,
        "compressed_bytes": sum(p["bytes"] for p in writer.parts),
        "max_chunk_bytes": max_chunk_bytes,
        "parts": writer.parts,
    }
    (chunks_dir / DB_MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def reassemble_database(
    chunks_dir: Path,
    db_path: Path,
    force: bool = False,
) -> bool:
    """Reassemble `db_path` from chunked gzip parts if missing or out-of-date.

    Returns True if the database was reassembled, False if already up-to-date or no manifest exists.
    """
    chunks_dir = Path(chunks_dir)
    db_path = Path(db_path)
    manifest_path = chunks_dir / DB_MANIFEST_NAME
    if not manifest_path.exists():
        return False

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected_sha256 = str(manifest["sha256"])

    if not force and db_path.exists() and _sha256_file(db_path) == expected_sha256:
        return False

    parts = manifest.get("parts", [])
    if not parts:
        raise ValueError(f"Database manifest {manifest_path} lists no parts.")

    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_gz = db_path.with_suffix(".tmp.gz")
    tmp_db = db_path.with_suffix(".tmp.db")

    try:
        with tmp_gz.open("wb") as combined:
            for part in parts:
                part_path = chunks_dir / part["file"]
                if not part_path.exists():
                    raise FileNotFoundError(f"Missing database chunk: {part_path}")
                with part_path.open("rb") as src:
                    for block in iter(lambda: src.read(1024 * 1024), b""):
                        combined.write(block)

        digest = hashlib.sha256()
        with gzip.open(tmp_gz, "rb") as gz, tmp_db.open("wb") as out:
            for block in iter(lambda: gz.read(1024 * 1024), b""):
                digest.update(block)
                out.write(block)

        actual_sha256 = digest.hexdigest()
        if actual_sha256 != expected_sha256:
            raise ValueError(
                f"Reassembled database SHA-256 mismatch: expected {expected_sha256}, got {actual_sha256}"
            )

        tmp_db.replace(db_path)
        return True
    finally:
        if tmp_gz.exists():
            tmp_gz.unlink()
        if tmp_db.exists():
            tmp_db.unlink()


def export_chunked_json(
    payload: dict[str, Any],
    output_dir: Path,
    max_chunk_bytes: int = JSON_CHUNK_MAX_BYTES,
) -> dict[str, Any]:
    """Export `payload['rules']` into <= `max_chunk_bytes` JSON array files + manifest."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    rules: list[dict[str, Any]] = payload.get("rules", [])
    chunks_meta: list[dict[str, Any]] = []
    written_files: set[str] = set()

    current_items: list[str] = []
    # Reserve 2 bytes for surrounding `[` and `]`
    current_bytes = 2
    chunk_index = 0

    def _flush_chunk() -> None:
        nonlocal current_items, current_bytes, chunk_index
        if not current_items:
            return
        filename = f"{JSON_PART_PREFIX}{chunk_index:03d}.json"
        serialized = "[" + ",".join(current_items) + "]"
        encoded = serialized.encode("utf-8")
        (output_dir / filename).write_bytes(encoded)
        chunks_meta.append(
            {
                "file": filename,
                "count": len(current_items),
                "bytes": len(encoded),
            }
        )
        written_files.add(filename)
        chunk_index += 1
        current_items = []
        current_bytes = 2

    for rule in rules:
        item_str = json.dumps(rule, separators=(",", ":"), ensure_ascii=False)
        item_bytes = len(item_str.encode("utf-8"))
        comma_bytes = 1 if current_items else 0

        if current_items and (current_bytes + comma_bytes + item_bytes > max_chunk_bytes):
            _flush_chunk()
            comma_bytes = 0

        current_items.append(item_str)
        current_bytes += comma_bytes + item_bytes

    _flush_chunk()

    # Remove stale part files from previous runs that had more chunks
    for existing in output_dir.glob(f"{JSON_PART_PREFIX}*.json"):
        if existing.name not in written_files:
            existing.unlink()

    manifest = {
        "generated_at": payload["generated_at"],
        "stats": payload["stats"],
        "chunks": chunks_meta,
    }
    (output_dir / JSON_MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return manifest
