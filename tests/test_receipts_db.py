"""Tests for Belege SQLite persistence."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from web import receipts_db  # noqa: E402
from web.receipts_state import (  # noqa: E402
    clear_last_rows,
    ensure_receipts_dirs,
    find_row_by_path,
    get_last_rows,
    load_receipt_item_categories,
    set_last_rows,
    set_receipt_item_category,
)


class ReceiptsDbTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.env = mock.patch.dict(os.environ, {"EXPENSE_DATA_DIR": self.tmp})
        self.env.start()
        receipts_db.reset_schema_flag()
        ensure_receipts_dirs()

    def tearDown(self):
        receipts_db.reset_schema_flag()
        self.env.stop()
        self._tmp.cleanup()

    def test_schema_and_upsert_roundtrip(self):
        path = Path(self.tmp) / "receipts" / "bon.pdf"
        path.write_bytes(b"%PDF-1")
        file_hash = receipts_db.hash_file(path)
        row = {
            "path": str(path),
            "file": "bon.pdf",
            "status": "Extracted",
            "error": "",
            "merchant": "Markt",
            "date": "2024-05-01",
            "total": 12.5,
            "result": {
                "merchant": "Markt",
                "date": "2024-05-01",
                "total": 12.5,
                "subtotal": 10.0,
                "tax": 2.5,
                "merchant_category": "Lebensmittel",
                "notes": "ok",
                "raw_text": "Markt\n...",
                "items": [
                    {"description": "Milch", "amount": 1.29, "category": ""},
                    {"description": "Brot", "amount": 3.0, "category": "Backwaren"},
                ],
            },
        }
        receipts_db.upsert_row_from_import_dict(row, file_hash=file_hash)
        loaded = receipts_db.get_row_by_path(path)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["status"], "Extracted")
        self.assertEqual(loaded["merchant"], "Markt")
        self.assertEqual(loaded["date"], "2024-05-01")
        self.assertEqual(loaded["date_extracted"], "2024-05-01")
        self.assertIsNone(loaded["date_override"])
        self.assertEqual(loaded["file_hash"], file_hash)
        self.assertEqual(loaded["item_count"], 2)
        self.assertEqual(loaded["result"]["items"][0]["description"], "Milch")
        self.assertEqual(loaded["result"]["items"][1]["category"], "Backwaren")
        self.assertEqual(loaded["result"]["date"], "2024-05-01")
        self.assertNotIn("quantity", loaded["result"]["items"][0])
        conn = receipts_db.ensure_db()
        try:
            columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(receipt_items)")
            }
            self.assertNotIn("quantity", columns)
        finally:
            conn.close()

    def test_existing_quantity_column_is_removed_without_losing_items(self):
        path = Path(self.tmp) / "receipts" / "legacy.pdf"
        path.write_bytes(b"%PDF-1")
        receipts_db.upsert_row_from_import_dict(
            {
                "path": str(path),
                "file": "legacy.pdf",
                "status": "Extracted",
                "date": "2024-05-01",
                "result": {
                    "items": [
                        {
                            "description": "Brot",
                            "amount": 4.25,
                            "category": "Backwaren",
                        }
                    ]
                },
            }
        )
        conn = receipts_db.ensure_db()
        try:
            conn.execute("ALTER TABLE receipt_items ADD COLUMN quantity REAL")
            conn.execute("UPDATE receipt_items SET quantity = 3")
            conn.commit()
        finally:
            conn.close()

        receipts_db.reset_schema_flag()
        conn = receipts_db.ensure_db()
        try:
            columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(receipt_items)")
            }
            self.assertNotIn("quantity", columns)
        finally:
            conn.close()
        item = receipts_db.get_row_by_path(path)["result"]["items"][0]
        self.assertEqual(item["description"], "Brot")
        self.assertEqual(item["category"], "Backwaren")
        self.assertAlmostEqual(item["amount"], 4.25)

    def test_hash_skip_unchanged(self):
        path = Path(self.tmp) / "receipts" / "same.pdf"
        path.write_bytes(b"content-a")
        h1 = receipts_db.hash_file(path)
        receipts_db.upsert_row_from_import_dict(
            {
                "path": str(path),
                "file": "same.pdf",
                "status": "Extracted",
                "merchant": "A",
                "date": "2024-01-01",
                "result": {
                    "merchant": "A",
                    "date": "2024-01-01",
                    "items": [{"description": "X", "amount": 1.0}],
                },
            },
            file_hash=h1,
        )
        existing = receipts_db.get_row_by_path(path)
        self.assertEqual(existing["file_hash"], h1)
        # Same content → same hash
        self.assertEqual(receipts_db.hash_file(path), h1)
        path.write_bytes(b"content-b")
        self.assertNotEqual(receipts_db.hash_file(path), h1)

    def test_date_override_preserved_on_reocr(self):
        path = Path(self.tmp) / "receipts" / "d.pdf"
        path.write_bytes(b"v1")
        receipts_db.upsert_row_from_import_dict(
            {
                "path": str(path),
                "file": "d.pdf",
                "status": "Extracted",
                "date": "2024-01-10",
                "result": {
                    "date": "2024-01-10",
                    "merchant": "Shop",
                    "items": [{"description": "A", "amount": 1.0}],
                },
            },
            file_hash=receipts_db.hash_file(path),
        )
        self.assertTrue(receipts_db.set_date_override(path, "2024-02-20"))
        loaded = receipts_db.get_row_by_path(path)
        self.assertEqual(loaded["date"], "2024-02-20")
        self.assertEqual(loaded["date_extracted"], "2024-01-10")
        self.assertEqual(loaded["date_override"], "2024-02-20")
        self.assertEqual(loaded["result"]["date"], "2024-02-20")

        path.write_bytes(b"v2")
        receipts_db.upsert_row_from_import_dict(
            {
                "path": str(path),
                "file": "d.pdf",
                "status": "Extracted",
                "date": "2024-03-01",
                "result": {
                    "date": "2024-03-01",
                    "merchant": "Shop2",
                    "items": [{"description": "B", "amount": 2.0}],
                },
            },
            file_hash=receipts_db.hash_file(path),
            preserve_date_override=True,
        )
        again = receipts_db.get_row_by_path(path)
        self.assertEqual(again["date_extracted"], "2024-03-01")
        self.assertEqual(again["date_override"], "2024-02-20")
        self.assertEqual(again["date"], "2024-02-20")
        self.assertEqual(again["merchant"], "Shop2")
        self.assertEqual(again["result"]["items"][0]["description"], "B")

    def test_clear_date_override(self):
        path = Path(self.tmp) / "receipts" / "c.pdf"
        path.write_bytes(b"x")
        receipts_db.upsert_row_from_import_dict(
            {
                "path": str(path),
                "file": "c.pdf",
                "status": "Extracted",
                "date": "2024-01-01",
                "result": {"date": "2024-01-01", "items": []},
            },
            file_hash="abc",
        )
        receipts_db.set_date_override(path, "2024-06-01")
        receipts_db.set_date_override(path, None)
        loaded = receipts_db.get_row_by_path(path)
        self.assertIsNone(loaded["date_override"])
        self.assertEqual(loaded["date"], "2024-01-01")

    def test_migrate_categories_from_json(self):
        json_path = Path(self.tmp) / "receipt_item_categories.json"
        json_path.write_text(
            json.dumps({"Banane": "Obst", "Milch": "Milchprodukte"}, ensure_ascii=False),
            encoding="utf-8",
        )
        receipts_db.reset_schema_flag()
        # Fresh ensure should import.
        mapping = receipts_db.load_categories()
        self.assertEqual(mapping["Banane"], "Obst")
        self.assertEqual(mapping["Milch"], "Milchprodukte")
        # JSON left as backup.
        self.assertTrue(json_path.is_file())
        # Second ensure does not wipe / re-import over existing.
        set_receipt_item_category("Brot", "Backwaren")
        receipts_db.reset_schema_flag()
        mapping2 = receipts_db.load_categories()
        self.assertEqual(mapping2["Brot"], "Backwaren")
        self.assertEqual(mapping2["Banane"], "Obst")

    def test_rename_category_updates_mappings_items_and_merchant(self):
        """Rename replaces category strings in map, line items, and merchant_category."""
        path = Path(self.tmp) / "receipts" / "bon.pdf"
        path.write_bytes(b"%PDF-1")
        receipts_db.upsert_row_from_import_dict(
            {
                "path": str(path),
                "file": "bon.pdf",
                "status": "Extracted",
                "date": "2024-05-01",
                "result": {
                    "merchant": "Markt",
                    "date": "2024-05-01",
                    "total": 5.0,
                    "merchant_category": "AltKat",
                    "items": [
                        {"description": "Milch", "amount": 1.0, "category": "AltKat"},
                        {"description": "Brot", "amount": 2.0, "category": "Andere"},
                    ],
                },
            },
            file_hash="h1",
        )
        set_receipt_item_category("Milch", "AltKat")
        set_receipt_item_category("Joghurt", "AltKat")
        set_receipt_item_category("Kaese", "Andere")
        changed = receipts_db.rename_category("AltKat", "NeuKat")
        self.assertGreaterEqual(changed, 3)
        mapping = load_receipt_item_categories()
        self.assertEqual(mapping["Milch"], "NeuKat")
        self.assertEqual(mapping["Joghurt"], "NeuKat")
        self.assertEqual(mapping["Kaese"], "Andere")
        loaded = receipts_db.get_row_by_path(path)
        self.assertEqual(loaded["result"]["merchant_category"], "NeuKat")
        by_desc = {i["description"]: i["category"] for i in loaded["result"]["items"]}
        self.assertEqual(by_desc["Milch"], "NeuKat")
        self.assertEqual(by_desc["Brot"], "Andere")
        self.assertEqual(receipts_db.rename_category("AltKat", "NeuKat"), 0)
        self.assertEqual(receipts_db.rename_category("", "X"), 0)

    def test_categories_survive_reocr(self):
        set_receipt_item_category("Milch", "Milchprodukte")
        path = Path(self.tmp) / "receipts" / "m.pdf"
        path.write_bytes(b"1")
        receipts_db.upsert_row_from_import_dict(
            {
                "path": str(path),
                "file": "m.pdf",
                "status": "Extracted",
                "date": "2024-01-01",
                "result": {
                    "date": "2024-01-01",
                    "items": [{"description": "Milch", "amount": 1.0}],
                },
            },
            file_hash="h1",
        )
        path.write_bytes(b"2")
        receipts_db.upsert_row_from_import_dict(
            {
                "path": str(path),
                "file": "m.pdf",
                "status": "Extracted",
                "date": "2024-01-02",
                "result": {
                    "date": "2024-01-02",
                    "items": [{"description": "Milch", "amount": 1.5}],
                },
            },
            file_hash="h2",
        )
        self.assertEqual(load_receipt_item_categories()["Milch"], "Milchprodukte")

    def test_prune_and_delete(self):
        keep = Path(self.tmp) / "receipts" / "keep.pdf"
        gone = Path(self.tmp) / "receipts" / "gone.pdf"
        keep.write_bytes(b"1")
        gone.write_bytes(b"2")
        for p in (keep, gone):
            receipts_db.upsert_row_from_import_dict(
                {
                    "path": str(p),
                    "file": p.name,
                    "status": "Extracted",
                    "date": "2024-01-01",
                    "result": {"date": "2024-01-01", "items": []},
                },
                file_hash="x",
            )
        gone.unlink()
        self.assertEqual(receipts_db.prune_missing(), 1)
        self.assertIsNone(receipts_db.get_row_by_path(gone))
        self.assertIsNotNone(receipts_db.get_row_by_path(keep))
        self.assertTrue(receipts_db.delete_row_by_path(keep))
        self.assertEqual(receipts_db.list_rows(), [])

    def test_scan_merge_does_not_wipe_other_rows(self):
        """Upserting one file must not delete another still on disk."""
        a = Path(self.tmp) / "receipts" / "a.pdf"
        b = Path(self.tmp) / "receipts" / "uploads" / "b.pdf"
        a.write_bytes(b"a")
        b.write_bytes(b"b")
        set_last_rows(
            [
                {
                    "path": str(a),
                    "file": "a.pdf",
                    "status": "Extracted",
                    "date": "2024-01-01",
                    "result": {"date": "2024-01-01", "items": []},
                },
                {
                    "path": str(b),
                    "file": "b.pdf",
                    "status": "Extracted",
                    "date": "2024-02-01",
                    "result": {"date": "2024-02-01", "items": []},
                },
            ]
        )
        # "Scan" only touches a (upsert again).
        set_last_rows(
            [
                {
                    "path": str(a),
                    "file": "a.pdf",
                    "status": "Extracted",
                    "date": "2024-01-15",
                    "result": {"date": "2024-01-15", "items": []},
                }
            ]
        )
        paths = {r["file"] for r in get_last_rows()}
        self.assertEqual(paths, {"a.pdf", "b.pdf"})
        self.assertEqual(find_row_by_path(a)["date"], "2024-01-15")
        self.assertEqual(find_row_by_path(b)["date"], "2024-02-01")

    def test_update_add_and_delete_line_items(self):
        path = Path(self.tmp) / "receipts" / "bon.pdf"
        other = Path(self.tmp) / "receipts" / "other.pdf"
        path.write_bytes(b"1")
        other.write_bytes(b"2")
        receipts_db.upsert_row_from_import_dict(
            {
                "path": str(path),
                "file": "bon.pdf",
                "status": "Extracted",
                "date": "2024-06-01",
                "result": {
                    "date": "2024-06-01",
                    "items": [
                        {"description": "Gurken", "amount": 1.92},
                    ],
                },
            },
            file_hash="h1",
        )
        receipts_db.upsert_row_from_import_dict(
            {
                "path": str(other),
                "file": "other.pdf",
                "status": "Extracted",
                "date": "2024-06-02",
                "result": {
                    "date": "2024-06-02",
                    "items": [{"description": "Gurken", "amount": 1.92}],
                },
            },
            file_hash="h2",
        )
        item_id = receipts_db.get_row_by_path(path)["result"]["items"][0]["id"]
        other_id = receipts_db.get_row_by_path(other)["result"]["items"][0]["id"]
        self.assertEqual(receipts_db.update_item_amounts(path, [(item_id, 7.92)]), 1)
        self.assertEqual(receipts_db.update_item_amounts(path, [(item_id, 7.92)]), 0)
        self.assertEqual(receipts_db.update_item_amounts(path, [(other_id, 9.0)]), 0)
        self.assertAlmostEqual(
            receipts_db.get_row_by_path(path)["result"]["items"][0]["amount"], 7.92
        )
        self.assertAlmostEqual(
            receipts_db.get_row_by_path(other)["result"]["items"][0]["amount"], 1.92
        )

        new_id = receipts_db.add_receipt_item(
            path,
            description="Avocado",
            amount=2.5,
            category="",
        )
        self.assertIsNotNone(new_id)
        descs = [
            i["description"]
            for i in receipts_db.get_row_by_path(path)["result"]["items"]
        ]
        self.assertEqual(descs, ["Gurken", "Avocado"])
        self.assertFalse(receipts_db.delete_receipt_item(other, new_id))
        self.assertTrue(receipts_db.delete_receipt_item(path, new_id))
        descs = [
            i["description"]
            for i in receipts_db.get_row_by_path(path)["result"]["items"]
        ]
        self.assertEqual(descs, ["Gurken"])

    def test_manual_receipt_persists_without_file_and_tracks_line_total(self):
        path = Path(self.tmp) / "receipts" / "manual" / "manual-1.manual"
        receipts_db.create_manual_receipt(
            path,
            merchant="Wochenmarkt",
            date="2026-11-14",
            description="Äpfel",
            amount=3.5,
            category="Obst",
        )
        self.assertFalse(path.exists())
        self.assertEqual(receipts_db.prune_missing(), 0)
        row = receipts_db.get_row_by_path(path)
        self.assertEqual(row["status"], "Manual")
        self.assertEqual(row["merchant"], "Wochenmarkt")
        self.assertEqual(row["date"], "2026-11-14")
        self.assertAlmostEqual(row["total"], 3.5)

        item = row["result"]["items"][0]
        self.assertTrue(
            receipts_db.update_manual_receipt_item(
                path,
                item_id=item["id"],
                description="Birnen",
                amount=4.25,
                category="Obst",
            )
        )
        self.assertTrue(
            receipts_db.update_manual_receipt(
                path, merchant="Neuer Markt", date="2026-11-13"
            )
        )
        updated = receipts_db.get_row_by_path(path)
        self.assertEqual(updated["merchant"], "Neuer Markt")
        self.assertEqual(updated["date"], "2026-11-13")
        self.assertAlmostEqual(updated["total"], 4.25)


if __name__ == "__main__":
    unittest.main()
