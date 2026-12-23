"""Раздельная публикация: миграция рабочей базы, доступ и редактирование скрытых карточек."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import bot
from admin import AdminPanel, STEPS
from card_header import CardHeader
from import_catalog import validated_catalog
from reporting import MOSCOW, report_content
from storage import CatalogDB
from test_workflows import FakeAPI, callback, message


TABLES = ("properties", "property_photos", "users", "user_events", "catalog_imports",
          "report_deliveries", "bot_settings", "sqlite_sequence")


def snapshot(connection):
    return {table: [dict(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in TABLES}


class VisibilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "gudd.sqlite3"
        _, self.items = validated_catalog()
        bot.ACTIVE_DETAILS.clear()

    def tearDown(self):
        bot.ACTIVE_DETAILS.clear()
        self.temp.cleanup()

    def legacy_database(self):
        with patch.object(CatalogDB, "_migrate_visibility", return_value=None):
            db = CatalogDB(self.path)
        batch, items = validated_catalog()
        db.import_catalog(batch, items)
        db.apply_title_corrections(batch, items)
        db.apply_button_text_defaults(batch, items)
        db.set_card_header(CardHeader("Своя подпись с телефоном"))
        with db.conn:
            db.conn.execute("INSERT INTO bot_settings(key, value) VALUES ('card_header_footer_v1', '1')")
            db.conn.execute("UPDATE properties SET is_active = 0, price = '72 тыс.', description = 'Правка администратора', sort_order = 100 WHERE id = 1")
            db.conn.execute("UPDATE sqlite_sequence SET seq = 500 WHERE name = 'properties'")
        db.upsert_user({"id": 100, "username": "buyer", "first_name": "Посетитель"})
        db.record_event(100, "property_opened", 1)
        db.record_event(100, "property_opened", 3)
        db.delete_property(3)
        db.mark_report_sent("2026-12-22", "example@example.com")
        self.assertEqual(db.conn.execute("PRAGMA user_version").fetchone()[0], 8)
        return db

    def test_version_eight_upgrade_preserves_all_data_and_backs_up_committed_wal(self):
        old = self.legacy_database()
        self.assertEqual(old.conn.execute("PRAGMA journal_mode = WAL").fetchone()[0], "wal")
        old.record_event(100, "property_opened", 2)
        before = snapshot(old.conn)
        db = None
        try:
            db = CatalogDB(self.path)
            self.assertTrue(db.migration_backup_path.is_file())
            with closing(sqlite3.connect(str(db.migration_backup_path))) as backup:
                backup.row_factory = sqlite3.Row
                self.assertEqual(backup.execute("PRAGMA user_version").fetchone()[0], 8)
                self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(snapshot(backup), before)
            after = snapshot(db.conn)
            for row in after["properties"]:
                self.assertEqual(row.pop("rent_enabled"), row["is_active"])
                self.assertEqual(row.pop("sale_enabled"), row["is_active"])
            self.assertEqual(after, before)
            self.assertEqual(db.conn.execute("PRAGMA user_version").fetchone()[0], 9)
            self.assertEqual(db.conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(db.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertIsNone(db.get_property(1, mode="rent"))
            self.assertIsNone(db.get_property(1, mode="sale"))
            db.set_mode_active(2, "rent", False)
            self.assertTrue(db.get_property(2, mode="sale"))
            self.assertGreater(db.create_property(self.items[0], ["new_photo"]), 500)
        finally:
            old.close()
            if db is not None:
                db.close()
        db = CatalogDB(self.path)
        try:
            self.assertIsNone(db.migration_backup_path)
            self.assertEqual(len(list((self.path.parent / "backups").glob("*.sqlite3"))), 1)
            self.assertFalse(db.get_property(2, active_only=False).rent_enabled)
            self.assertTrue(db.get_property(2, mode="sale").sale_enabled)
        finally:
            db.close()

    def test_failed_upgrade_rolls_back_both_columns_and_keeps_backup(self):
        old = self.legacy_database()
        before = snapshot(old.conn)
        with old.conn:
            old.conn.execute("""CREATE TRIGGER block_visibility BEFORE UPDATE ON properties
                                BEGIN SELECT RAISE(ABORT, 'test migration failure'); END""")
        old.close()
        with self.assertRaises(sqlite3.IntegrityError):
            CatalogDB(self.path)
        with closing(sqlite3.connect(str(self.path))) as conn:
            conn.row_factory = sqlite3.Row
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 8)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(properties)")}
            self.assertNotIn("rent_enabled", columns)
            self.assertNotIn("sale_enabled", columns)
            self.assertEqual(snapshot(conn), before)
        self.assertEqual(len(list((self.path.parent / "backups").glob("*.sqlite3"))), 1)

    def test_failed_backup_prevents_any_migration(self):
        old = self.legacy_database()
        before = snapshot(old.conn)
        old.close()
        with patch.object(CatalogDB, "_backup_before_upgrade", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                CatalogDB(self.path)
        with closing(sqlite3.connect(str(self.path))) as conn:
            conn.row_factory = sqlite3.Row
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 8)
            self.assertEqual(snapshot(conn), before)

    def test_each_catalog_and_its_arrows_use_only_enabled_objects(self):
        db = CatalogDB(self.path)
        try:
            for rent, sale in ((True, True), (True, False), (False, True), (False, False)):
                db.create_property(dict(self.items[0], rent_enabled=rent, sale_enabled=sale), ["photo"])
            for mode, expected in (("rent", [1, 2]), ("sale", [1, 3])):
                _, markup = bot.catalog(db, mode)
                self.assertEqual([row[0]["callback_data"] for row in markup["inline_keyboard"][:-1]],
                                 [f"show:{mode}:{item_id}" for item_id in expected])
                text, controls = bot.detail_controls(db, db.get_property(1, mode=mode), mode)
                self.assertEqual(text, "Объект 1 из 2")
                self.assertEqual([button["callback_data"] for button in controls["inline_keyboard"][0]],
                                 [f"view:{mode}:{expected[1]}"] * 2)
            db.set_mode_active(1, "rent", False)
            self.assertEqual(bot.detail_controls(db, db.get_property(2, mode="rent"), "rent")[0], "Объект 1 из 1")
            db.set_mode_active(2, "rent", False)
            self.assertIn("Пока нет", bot.catalog(db, "rent")[0])
            self.assertEqual(len(db.list_properties(active_only=False)), 4)
        finally:
            db.close()

    def test_old_buttons_cannot_open_disabled_mode_or_record_views(self):
        db = CatalogDB(self.path)
        try:
            item_id = db.create_property(self.items[0], ["photo"])
            api = FakeAPI()
            admin = AdminPanel(api, db, {42}, bot.send_detail)
            bot.handle_callback(api, db, admin, callback(100, f"show:rent:{item_id}"))
            controls_id = bot.ACTIVE_DETAILS[100].controls_id
            db.set_mode_active(item_id, "rent", False)
            for data in (f"show:rent:{item_id}", f"view:rent:{item_id}", f"show:{item_id}", f"open:{item_id}:0:0"):
                before_calls = len(api.calls)
                bot.handle_callback(api, db, admin, callback(100, data, message_id=controls_id))
                new_calls = api.calls[before_calls:]
                self.assertFalse(any(method in ("sendPhoto", "sendMediaGroup") for method, _ in new_calls))
                self.assertIn("больше не доступен", new_calls[-1][1]["text"])
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM user_events WHERE event_type = 'property_opened'").fetchone()[0], 1)
            bot.handle_callback(api, db, admin, callback(100, f"show:sale:{item_id}"))
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM user_events WHERE event_type = 'property_opened'").fetchone()[0], 2)
        finally:
            db.close()

    def test_hidden_card_remains_editable_previewable_and_in_reports(self):
        db = CatalogDB(self.path)
        try:
            item_id = db.create_property(self.items[0], ["photo1", "photo2"])
            api = FakeAPI()
            admin = AdminPanel(api, db, {42}, bot.send_detail)
            for actor in (43, 42, 42):
                admin.handle_callback(callback(actor, f"adm:visibility:{item_id}:rent:0"))
                if actor == 43:
                    self.assertTrue(db.get_property(item_id).rent_enabled)
            item = db.get_property(item_id, active_only=False)
            self.assertFalse(item.rent_enabled)
            self.assertTrue(item.sale_enabled)
            admin.handle_callback(callback(42, f"adm:field:{item_id}:sale_price"))
            admin.handle_message(message(42, "24 млн."))
            self.assertEqual(db.get_property(item_id, mode="sale").sale_price, "24 млн.")
            admin.handle_callback(callback(42, f"adm:visibility:{item_id}:sale:0"))
            admin.handle_callback(callback(42, f"adm:field:{item_id}:description"))
            admin.handle_message(message(42, "Обновлённые условия продажи"))
            item = db.get_property(item_id, active_only=False)
            self.assertEqual(item.description, "Обновлённые условия продажи")
            self.assertEqual(item.photos, ("photo1", "photo2"))
            self.assertFalse(item.rent_enabled or item.sale_enabled)
            admin.handle_callback(callback(42, f"adm:toggle:{item_id}"))
            self.assertIsNone(db.get_property(item_id))
            for mode in ("rent", "sale"):
                admin.handle_callback(callback(42, f"adm:preview:{item_id}:{mode}"))
                album = next(params for method, params in reversed(api.calls) if method == "sendMediaGroup")
                self.assertIn("Обновлённые условия продажи", album["media"][0]["caption"])
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM user_events").fetchone()[0], 0)
            db.upsert_user({"id": 100, "first_name": "Посетитель"})
            db.record_event(100, "property_opened", item_id)
            _, body, _ = report_content(db, datetime(2000, 1, 1, tzinfo=MOSCOW), datetime(2100, 1, 1, tzinfo=MOSCOW))
            self.assertIn(item.location + ": 1 просмотр, 1 посетитель", body)
            admin.handle_callback(callback(42, f"adm:visibility:{item_id}:rent:1"))
            self.assertTrue(db.get_property(item_id, mode="rent"))
            self.assertIsNone(db.get_property(item_id, mode="sale"))
        finally:
            db.close()

    def test_creation_selects_sections_and_rejects_stale_or_unauthorized_choices(self):
        db = CatalogDB(self.path)
        try:
            api = FakeAPI()
            admin = AdminPanel(api, db, {42}, bot.send_detail)
            for index, option in enumerate(("rent", "sale", "both"), 1):
                admin.handle_callback(callback(42, "adm:add"))
                values = dict(self.items[0], area="29", features="/skip", teaser="/skip")
                for field, _ in STEPS:
                    admin.handle_message(message(42, values[field]))
                admin.handle_message(message(42, photo="photo"))
                admin.handle_message(message(42, "/done"))
                token = admin.states[42].token
                self.assertEqual(admin.states[42].mode, "choose_visibility")
                admin.handle_callback(callback(42, f"adm:previewdraft:{token}"))
                self.assertEqual(admin.states[42].mode, "choose_visibility")
                admin.handle_callback(callback(42, f"adm:save:{token}"))
                admin.handle_callback(callback(43, f"adm:publish:{token}:{option}"))
                admin.handle_callback(callback(42, f"adm:publish:stale:{option}"))
                self.assertEqual(len(db.list_properties(active_only=False)), index - 1)
                admin.handle_callback(callback(42, f"adm:publish:{token}:{option}"))
                admin.handle_callback(callback(42, f"adm:choosevisibility:{token}"))
                admin.handle_callback(callback(42, f"adm:publish:{token}:{option}"))
                admin.handle_callback(callback(42, f"adm:previewdraft:{token}:sale"))
                self.assertEqual(admin.states[42].mode, "confirm_create")
                admin.handle_callback(callback(42, f"adm:save:{token}"))
                admin.handle_callback(callback(42, f"adm:save:{token}"))
                item = db.list_properties(active_only=False)[-1]
                self.assertEqual((item.rent_enabled, item.sale_enabled), (option != "sale", option != "rent"))
                self.assertEqual(len(db.list_properties(active_only=False)), index)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
