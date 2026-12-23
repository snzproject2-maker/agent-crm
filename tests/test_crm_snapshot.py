import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from crm_snapshot import copy


class SnapshotTests(unittest.TestCase):
    def test_open_wal_database_with_attachment_and_tampered_backup(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "server"
            uploads = source / "uploads/chat"
            uploads.mkdir(parents=True)
            (uploads / "drawing").write_bytes(b"source bytes")
            (source / "secret.key").write_bytes(b"test key")
            db = sqlite3.connect(source / "crm.db")
            self.addCleanup(db.close)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE chat_attachments(stored_name TEXT)")
            db.execute("INSERT INTO chat_attachments VALUES('drawing')")
            db.commit()
            snapshot = copy(source, root / "snapshot")
            restored = copy(snapshot, root / "restored", True)
            self.assertEqual((restored / "uploads/chat/drawing").read_bytes(), b"source bytes")
            self.assertEqual((restored / "secret.key").read_bytes(), b"test key")
            (snapshot / "uploads/chat/drawing").write_bytes(b"changed")
            with self.assertRaises(ValueError):
                copy(snapshot, root / "damaged", True)
            self.assertFalse((root / "damaged").exists())
