"""Unit tests for lossless SQLite and JSON chunking."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from database import RuleDatabase
from seed_data import build_seed_rules
from storage import (
    DB_MANIFEST_NAME,
    JSON_MANIFEST_NAME,
    export_chunked_json,
    reassemble_database,
    split_database,
)


class ChunkedStorageTestCase(unittest.TestCase):
    """Verify lossless splitting, reassembly, checksum validation, and JSON chunking."""

    def test_database_split_and_reassemble_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            orig_db = tmp / "rules.db"
            chunks_dir = tmp / "db_chunks"
            restored_db = tmp / "restored.db"

            # Arrange: seed a real SQLite DB
            with RuleDatabase(orig_db) as db:
                db.upsert_canonical_rules(build_seed_rules())

            # Act: split with a tiny chunk size (4 KB) to force multiple parts
            manifest = split_database(orig_db, chunks_dir, max_chunk_bytes=4096)

            # Assert: multiple chunks created, all <= 4096 bytes
            self.assertGreater(len(manifest["parts"]), 1)
            for part in manifest["parts"]:
                part_path = chunks_dir / part["file"]
                self.assertTrue(part_path.exists())
                self.assertLessEqual(part_path.stat().st_size, 4096)

            # Act: reassemble into a fresh DB path
            did_reassemble = reassemble_database(chunks_dir, restored_db)
            self.assertTrue(did_reassemble)

            # Assert: second call is a no-op because SHA-256 already matches
            self.assertFalse(reassemble_database(chunks_dir, restored_db))

            # Assert: exact byte-for-byte & row-count fidelity
            self.assertEqual(orig_db.read_bytes(), restored_db.read_bytes())
            conn = sqlite3.connect(restored_db)
            try:
                count = conn.execute("SELECT COUNT(*) FROM canonical_rules").fetchone()[0]
                self.assertEqual(count, len(build_seed_rules()))
            finally:
                conn.close()

    def test_database_reassemble_detects_corrupted_checksum(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            orig_db = tmp / "rules.db"
            chunks_dir = tmp / "db_chunks"
            restored_db = tmp / "restored.db"

            with RuleDatabase(orig_db) as db:
                db.upsert_canonical_rules(build_seed_rules())
            split_database(orig_db, chunks_dir, max_chunk_bytes=8192)

            # Tamper with manifest SHA-256
            manifest_path = chunks_dir / DB_MANIFEST_NAME
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["sha256"] = "0" * 64
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            with self.assertRaises(ValueError):
                reassemble_database(chunks_dir, restored_db, force=True)

    def test_export_chunked_json_preserves_all_rules_within_size_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db_path = tmp / "rules.db"
            out_dir = tmp / "json_chunks"

            with RuleDatabase(db_path) as db:
                db.upsert_canonical_rules(build_seed_rules())
                payload = db.build_export_payload()

            # Force multiple chunks using a 6 KB limit
            manifest = export_chunked_json(payload, out_dir, max_chunk_bytes=6144)

            self.assertTrue((out_dir / JSON_MANIFEST_NAME).exists())
            self.assertGreater(len(manifest["chunks"]), 1)

            reconstructed: list[dict] = []
            for chunk in manifest["chunks"]:
                chunk_path = out_dir / chunk["file"]
                self.assertTrue(chunk_path.exists())
                self.assertLessEqual(chunk_path.stat().st_size, 6144)
                items = json.loads(chunk_path.read_text(encoding="utf-8"))
                self.assertEqual(len(items), chunk["count"])
                reconstructed.extend(items)

            self.assertEqual(len(reconstructed), len(payload["rules"]))
            self.assertEqual(
                [r["id"] for r in reconstructed],
                [r["id"] for r in payload["rules"]],
            )


if __name__ == "__main__":
    unittest.main()
