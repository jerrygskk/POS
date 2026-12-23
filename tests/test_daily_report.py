"""日報表獨立工具:POS 唯讀取數、手填資料存取、計算、PDF 產出。"""
import os
import shutil
import sqlite3
import tempfile
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests.base import fresh_db

import datetime
import logging

from daily_report import calc, pdf_export
from daily_report.main import Bridge, auto_backup
from daily_report.pos_reader import PosReadError, read_month
from daily_report.store import Store, StoreError
from lib.backup import backup_now


def add_sale(conn, date, total, employee, voided=False):
    conn.execute(
        "INSERT INTO Sale(payment, payment_id, total, paid, employee, business_date, voided_at, void_reason) "
        "VALUES('現金', 1, ?, ?, ?, ?, ?, ?)",
        (total, total, employee, date, "2026-11-01 10:00:00" if voided else None, "測試" if voided else None))


def close_day(conn, date, cash_sales, refund=0, count=1):
    if cash_sales:
        conn.execute("INSERT INTO DayClosePayment(business_date, payment_id, name, count, total, fee_rate) "
                     "VALUES(?, 1, '現金', ?, ?, 0)", (date, count, cash_sales))
    conn.execute("INSERT INTO DayClose(business_date, employee, float_amount, counted_total, cash_sales, "
                 "cash_refund, diff) VALUES(?, 1, 0, ?, ?, ?, 0)",
                 (date, cash_sales - refund, cash_sales, refund))


def lines(*amounts):
    return [{"text": f"項目{i}", "amount": a} for i, a in enumerate(amounts)]


class PosReaderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = fresh_db(self.tmp)
        conn = sqlite3.connect(self.db)
        with conn:
            add_sale(conn, "2026-11-01", 500, 1)
            add_sale(conn, "2026-11-01", 300, 2)
            add_sale(conn, "2026-11-01", 200, None)
            add_sale(conn, "2026-11-01", 999, 1, voided=True)
            close_day(conn, "2026-11-01", 1000, refund=100, count=3)
            close_day(conn, "2026-11-02", 0)          # 有立帳、沒有銷售
            add_sale(conn, "2026-11-03", 700, 3)      # 尚未立帳
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_closed_days_only_with_refund_deducted(self):
        days = read_month(self.db, 2026, 11)
        self.assertEqual(set(days), {"2026-11-01", "2026-11-02"})
        day = days["2026-11-01"]
        self.assertEqual(day["revenue"], 900)
        self.assertEqual(day["employees"], [500, 300, 0, 0, 0, 0])
        self.assertEqual(days["2026-11-02"]["revenue"], 0)

    def test_read_only_and_rejects_other_files(self):
        before = os.path.getmtime(self.db)
        read_month(self.db, 2026, 11)
        self.assertEqual(before, os.path.getmtime(self.db))
        other = os.path.join(self.tmp, "other.db")
        sqlite3.connect(other).close()
        with self.assertRaises(PosReadError):
            read_month(other, 2026, 11)
        with self.assertRaises(PosReadError):
            read_month(os.path.join(self.tmp, "missing.db"), 2026, 11)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.tmp, "daily_report.db"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_round_trip_skips_blank_lines(self):
        self.store.save_day("2026-11-05", {
            "weather": "雨",
            "goods": [{"text": "甲廠", "amount": 1200}, {"text": "", "amount": None}],
            "expense": [{"text": "收回", "amount": -50}], "owed": [], "note": [{"text": "垃圾袋", "amount": 30}]})
        entry = self.store.month_entries(2026, 11)["2026-11-05"]
        self.assertEqual(entry["weather"], "雨")
        self.assertEqual(self.store.first_date(), "2026-11-05")
        self.assertEqual(entry["goods"], [{"text": "甲廠", "amount": 1200}])
        self.assertEqual(entry["expense"][0]["amount"], -50)

    def test_resave_replaces_and_invalid_keeps_old(self):
        self.store.save_day("2026-11-05", {"goods": lines(100, 200)})
        with self.assertRaises(StoreError):
            self.store.save_day("2026-11-05", {"goods": lines(-1)})
        with self.assertRaises(StoreError):
            self.store.save_day("2026-11-05", {"owed": lines(*range(1, 8))})
        self.store.save_day("2026-11-06", {"owed": [{"text": "大成配件 12000", "amount": 5}]})
        self.assertEqual(self.store.month_entries(2026, 11)["2026-11-06"]["owed"],
                         [{"text": "大成配件 12000", "amount": 5}])
        self.assertEqual(len(self.store.month_entries(2026, 11)["2026-11-05"]["goods"]), 2)
        self.store.save_day("2026-11-05", {"goods": lines(5)})
        self.assertEqual(self.store.month_entries(2026, 11)["2026-11-05"]["goods"][0]["amount"], 5)

    def test_setting(self):
        self.assertIsNone(self.store.get_setting("pos_db_path"))
        self.store.set_setting("pos_db_path", "D:/x.db")
        self.assertEqual(self.store.get_setting("pos_db_path"), "D:/x.db")


def entry(**kw):
    base = {"weather": "", "goods": [], "owed": [], "note": [], "expense": []}
    base.update(kw)
    return base


class CalcTest(unittest.TestCase):
    def rows(self):
        pos = {"2026-11-01": {"revenue": 1000, "employees": [600, 400, 0, 0, 0, 0]},
               "2026-11-03": {"revenue": 500, "employees": [0, 500, 0, 0, 0, 0]}}
        entries = {"2026-11-01": entry(expense=lines(100), goods=lines(2000), note=lines(30)),
                   "2026-11-02": entry(expense=lines(200), goods=lines(500)),
                   "2026-11-03": entry(expense=lines(50, -20))}
        return calc.build_month(2026, 11, pos, entries, 0, "2026-11-01")

    def test_daily_and_cumulative(self):
        rows = self.rows()
        self.assertEqual(len(rows), 30)
        d1, d2, d3 = rows[:3]
        # 尚餘現流＝當日餘額＋累計現流－貨款－備註：900＋0－2000－30
        self.assertEqual((d1["balance"], d1["cum_cash"], d1["remain"]), (900, 0, -1130))
        self.assertEqual(d1["note_total"], 30)
        # 未立帳:營業額空白、餘額空白,現流照扣開支與貨款
        self.assertIsNone(d2["revenue"])
        self.assertIsNone(d2["balance"])
        self.assertEqual((d2["cum_revenue"], d2["cum_expense"], d2["cum_cash"]), (1000, 300, -1130))
        self.assertEqual(d2["remain"], -1830)
        self.assertEqual((d3["expense"], d3["balance"], d3["cum_cash"], d3["remain"]), (30, 470, -1830, -1360))
        self.assertEqual(d3["cum_employees"][:2], [600, 900])
        self.assertEqual(d1["emp_active"], [True, True, False, False, False, False])

    def test_employee_blank_until_first_sale(self):
        pos = {"2026-11-01": {"revenue": 100, "employees": [100, 0, 0, 0, 0, 0]},
               "2026-11-02": {"revenue": 300, "employees": [100, 0, 200, 0, 0, 0]}}
        d1, d2 = calc.build_month(2026, 11, pos, {})[:2]
        self.assertFalse(d1["emp_active"][2])
        self.assertTrue(d2["emp_active"][2])

    def test_goods_cumulative_before_and_including_today(self):
        d1, d2, d3 = self.rows()[:3]
        self.assertEqual((d1["cum_goods"], d1["goods_total"]), (0, 2000))
        self.assertEqual((d2["cum_goods"], d2["goods_total"]), (2000, 2500))
        self.assertEqual((d3["cum_goods"], d3["goods_total"]), (2500, 2500))
        self.assertEqual(d1["weekday"], "星期日")


class PaperCashTest(unittest.TestCase):
    """紙本 11/1～11/4 的實際算例；起始的 10,000 用備註填負數帶入。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.tmp, "daily_report.db"))
        self.pos = {"2026-11-01": {"revenue": 20000, "employees": [10000, 10000, 0, 0, 0, 0]},
                    "2026-11-02": {"revenue": 15000, "employees": [7500, 7500, 0, 0, 0, 0]},
                    "2026-11-03": {"revenue": 13000, "employees": [6500, 6500, 0, 0, 0, 0]},
                    "2026-11-04": {"revenue": 12000, "employees": [6000, 6000, 0, 0, 0, 0]}}
        self.days = {"2026-11-01": {"goods": lines(3000), "note": lines(-10000, 1000), "expense": lines(20)},
                     "2026-11-02": {},
                     "2026-11-03": {"note": lines(5000), "expense": lines(300)},
                     "2026-11-04": {"goods": lines(10000), "note": lines(1000), "expense": lines(100)}}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_four_days_match_paper(self):
        entries = {k: entry(**v) for k, v in self.days.items()}
        rows = calc.build_month(2026, 11, self.pos, entries, 0, "2026-11-01")
        self.assertEqual([r["cum_cash"] for r in rows[:4]], [0, 25980, 40980, 48680])
        self.assertEqual([r["remain"] for r in rows[:4]], [25980, 40980, 48680, 49580])
        self.assertEqual([r["balance"] for r in rows[:4]], [19980, 15000, 12700, 11900])
        self.assertEqual((rows[3]["goods"], rows[3]["note_total"]), (10000, 1000))

    def test_carries_across_months_from_first_entry(self):
        # 只有手填資料、沒選 POS：10/31 起始 10,000，11 月要接續上個月底的尚餘現流
        self.store.save_day("2026-10-31", {"note": lines(-10000)})
        self.store.save_day("2026-11-01", {"note": lines(1000)})
        bridge = Bridge(self.store, logging.getLogger("test"))
        rows, error, needs_pos = bridge._month(datetime.date(2026, 11, 1))
        self.assertEqual((rows[0]["cum_cash"], rows[0]["remain"]), (10000, 9000))
        self.assertEqual((error, needs_pos), ("", False))

    def test_days_before_first_entry_not_counted(self):
        pos = {"2026-11-01": {"revenue": 5000, "employees": [5000, 0, 0, 0, 0, 0]},
               "2026-11-02": {"revenue": 700, "employees": [700, 0, 0, 0, 0, 0]}}
        rows = calc.build_month(2026, 11, pos, {}, 0, "2026-11-02")
        self.assertEqual((rows[0]["cum_cash"], rows[0]["remain"]), (None, None))
        self.assertEqual((rows[1]["cum_cash"], rows[1]["remain"]), (0, 700))

    def test_no_entries_leaves_cash_blank(self):
        pos = {"2026-11-01": {"revenue": 5000, "employees": [5000, 0, 0, 0, 0, 0]}}
        rows = calc.build_month(2026, 11, pos, {})
        self.assertEqual({(r["cum_cash"], r["remain"]) for r in rows}, {(None, None)})

    def test_history_month_pos_error_is_reported(self):
        # 上個月讀不到 POS 時營業額當 0，現流會不準，畫面必須看得到錯誤
        self.store.save_day("2026-10-31", {"note": lines(-10000)})
        self.store.set_setting("pos_db_path", os.path.join(self.tmp, "missing.db"))
        self.store.switch_source("2026-10-01")
        bridge = Bridge(self.store, logging.getLogger("test"))
        bridge._pos = lambda y, m: ({}, "讀取失敗") if m == 10 else ({}, "")
        _, error, _ = bridge._month(datetime.date(2026, 11, 1))
        self.assertIn("2026 年 10 月", error)


class SourceModeTest(unittest.TestCase):
    """營業額來源的生效日：切換、取消、保留後續設定。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "daily_report.db")
        self.store = Store(self.path)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def mode(self, date):
        from daily_report.store import source_on
        return source_on(self.store.source_changes(), date)

    def test_new_file_starts_manual_and_switch_applies_from_date(self):
        self.assertEqual(self.store.source_changes(), [("0000-01-01", "manual")])
        self.assertEqual(self.store.switch_source("2026-12-15"), "pos")
        self.assertEqual((self.mode("2026-12-14"), self.mode("2026-12-15"), self.mode("2027-01-01")),
                         ("manual", "pos", "pos"))

    def test_cancel_on_same_day_keeps_later_change(self):
        # 原本「手填，12/15 起 POS」；12/10 改 POS 再切回手填，12/15 那筆不能消失
        self.store.switch_source("2026-12-15")
        before = self.store.source_changes()
        self.store.switch_source("2026-12-10")
        self.assertEqual(self.mode("2026-12-12"), "pos")
        self.store.switch_source("2026-12-10")
        self.assertEqual(self.store.source_changes(), before)
        self.assertEqual((self.mode("2026-12-12"), self.mode("2026-12-15")), ("manual", "pos"))

    def test_switch_between_changes_only_affects_that_range(self):
        self.store.switch_source("2026-12-01")   # 12/1 起 POS
        self.store.switch_source("2026-12-20")   # 12/20 起手填
        self.store.switch_source("2026-12-05")   # 12/5 起手填（到 12/19）
        self.assertEqual([self.mode(d) for d in ("2026-12-03", "2026-12-10", "2026-12-25")],
                         ["pos", "manual", "manual"])
        self.assertIn(("2026-12-20", "manual"), self.store.source_changes())

    def test_old_file_gets_columns_and_seed_from_pos_setting(self):
        old = os.path.join(self.tmp, "old.db")
        conn = sqlite3.connect(old)
        with conn:
            conn.executescript("""
                CREATE TABLE DayEntry(date TEXT PRIMARY KEY NOT NULL, weather TEXT NOT NULL DEFAULT '', payable INTEGER);
                CREATE TABLE Line(id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL, kind TEXT NOT NULL,
                                  seq INTEGER NOT NULL, text TEXT NOT NULL DEFAULT '', amount INTEGER);
                CREATE TABLE Setting(key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL);
                INSERT INTO DayEntry(date, weather) VALUES('2026-11-01', '晴');
                INSERT INTO Line(date, kind, seq, text, amount) VALUES('2026-11-01', 'goods', 0, '甲廠', 500);
            """)
            # 檔案暫時不在也算已選過 POS
            conn.execute("INSERT INTO Setting VALUES('pos_db_path', ?)", (os.path.join(self.tmp, "gone.db"),))
        conn.close()
        store = Store(old)
        self.assertEqual(store.source_changes(), [("0000-01-01", "pos")])
        day = store.month_entries(2026, 11)["2026-11-01"]
        self.assertEqual((day["weather"], day["revenue"], day["goods"][0]["amount"]), ("晴", None, 500))
        # 之後換資料庫不會重新決定種子
        store.set_setting("pos_db_path", "")
        self.assertEqual(Store(old).source_changes(), [("0000-01-01", "pos")])


class ManualEntryTest(unittest.TestCase):
    """手填營業額與個績：存取、POS 日擋寫入、計算與 POS 讀取規則。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.tmp, "daily_report.db"))
        self.bridge = Bridge(self.store, logging.getLogger("test"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_save_and_weather_only_resave_keeps_numbers(self):
        self.store.save_day("2026-12-01", {"revenue": 8000, "employees": [5000, 3000, None, None, None, None]})
        self.store.save_day("2026-12-01", {"weather": "晴", "revenue": 8000,
                                           "employees": [5000, 3000, None, None, None, None]})
        day = self.store.month_entries(2026, 12)["2026-12-01"]
        self.assertEqual((day["weather"], day["revenue"], day["employees"][:3]), ("晴", 8000, [5000, 3000, None]))

    def test_pos_day_ignores_manual_numbers(self):
        self.store.save_day("2026-12-10", {"revenue": 700})
        self.store.switch_source("2026-12-10")
        self.store.save_day("2026-12-10", {"weather": "雨", "revenue": 99999, "employees": [1, 1, 1, 1, 1, 1]})
        day = self.store.month_entries(2026, 12)["2026-12-10"]
        self.assertEqual((day["weather"], day["revenue"], day["employees"][0]), ("雨", 700, None))

    def test_invalid_numbers_rejected(self):
        for data in ({"revenue": -1}, {"revenue": 1.5}, {"revenue": 10 ** 9},
                     {"employees": [None] * 5}, {"employees": [-5, None, None, None, None, None]}):
            with self.assertRaises(StoreError):
                self.store.save_day("2026-12-01", data)

    def test_manual_month_never_reads_pos(self):
        self.store.set_setting("pos_db_path", os.path.join(self.tmp, "missing.db"))
        self.store.save_day("2026-12-01", {"revenue": 1000, "employees": [None, 400, None, None, None, None],
                                           "expense": lines(100)})
        self.store.save_day("2026-12-02", {"employees": [200, None, None, None, None, None]})
        rows, error, needs_pos = self.bridge._month(datetime.date(2026, 12, 1))
        self.assertEqual((error, needs_pos), ("", False))
        d1, d2, d3 = rows[:3]
        self.assertEqual((d1["source"], d1["revenue"], d1["balance"], d1["remain"]), ("manual", 1000, 900, 900))
        self.assertEqual(d1["employees"][:2], [0, 400])
        # 只填個績：營業額留空（要提示未填），累計營業額與現流當 0，個績照算
        self.assertEqual((d2["revenue"], d2["balance"], d2["cum_revenue"], d2["remain"], d2["cum_employees"][:2]),
                         (None, None, 1000, 900, [200, 400]))
        self.assertIsNone(d3["revenue"])

    def test_mixed_month_uses_each_days_source(self):
        pos = fresh_db(self.tmp)
        conn = sqlite3.connect(pos)
        with conn:
            close_day(conn, "2026-12-01", 5000)   # 手填日：POS 有立帳也不採用
            close_day(conn, "2026-12-02", 3000)
        conn.close()
        self.store.set_setting("pos_db_path", pos)
        self.store.save_day("2026-12-01", {"revenue": 100, "note": lines(-1000)})
        self.store.save_day("2026-12-02", {"revenue": 777})
        self.store.switch_source("2026-12-02")
        rows, error, needs_pos = self.bridge._month(datetime.date(2026, 12, 2))
        self.assertEqual((error, needs_pos), ("", True))
        self.assertEqual((rows[0]["revenue"], rows[0]["closed"]), (100, False))
        self.assertEqual((rows[1]["revenue"], rows[1]["manual_revenue"], rows[1]["closed"]), (3000, 777, True))
        self.assertEqual(rows[1]["remain"], 1100 + 3000)

    def test_history_pos_month_error_shown_on_manual_month(self):
        # 11 月 POS、12 月全手填、沒選資料庫：12 月現流依賴 11 月，要看得到錯誤與資料庫入口
        self.store.switch_source("2026-11-01")
        self.store.switch_source("2026-12-01")
        self.store.save_day("2026-11-05", {"note": lines(-500)})
        rows, error, needs_pos = self.bridge._month(datetime.date(2026, 12, 3))
        self.assertIn("2026 年 11 月", error)
        self.assertTrue(needs_pos)
        self.assertEqual(rows[2]["source"], "manual")

    def test_all_pdf_exports_warn_but_remain_available_after_historical_pos_read_error(self):
        self.store.switch_source("2026-11-01")
        self.store.save_day("2026-11-05", {"note": lines(-500)})
        self.store.switch_source("2026-12-01")
        self.store.save_day("2026-12-01", {"revenue": 1000})
        for method, renderer in (("export_day", "day_pages_pdf"), ("export_days", "day_pages_pdf"),
                                 ("export_month", "month_pdf")):
            with self.subTest(method=method), patch.object(pdf_export, renderer, wraps=getattr(pdf_export, renderer)) as pdf:
                path = os.path.join(self.tmp, method + ".pdf")
                self.bridge._window = Mock()
                self.bridge._window.create_file_dialog.return_value = [path]
                result = getattr(self.bridge, method)("2026-12-01")
                self.assertTrue(result["ok"], result)
                self.assertIs(pdf.call_args.args[-1], True)
                with open(path, "rb") as f:
                    self.assertEqual(f.read(5), b"%PDF-")

    def test_empty_day_entry_has_manual_fields(self):
        # 畫面依 entry 的營業額與個績建表單，沒資料的日子也要帶這兩項
        entry = self.bridge.load("2026-12-20")["data"]["row"]["entry"]
        self.assertEqual((entry["revenue"], entry["employees"]), (None, [None] * 6))

    def test_switch_refused_with_unsaved_changes(self):
        self.bridge.set_dirty(True)
        result = self.bridge.switch_source("2026-12-01")
        self.assertFalse(result["ok"])
        self.assertEqual(self.store.source_changes(), [("0000-01-01", "manual")])
        self.bridge.set_dirty(False)
        result = self.bridge.switch_source("2026-12-01")
        self.assertEqual(result["data"]["row"]["source"], "pos")


class AutoBackupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.tmp, "daily_report.db"))
        self.offsite = os.path.join(self.tmp, "offsite")
        os.makedirs(self.offsite)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def files(self, folder):
        return sorted(os.listdir(folder)) if os.path.isdir(folder) else []

    def test_backs_up_locally_and_to_own_offsite_folder(self):
        self.store.set_setting("backup_dir", self.offsite)
        auto_backup(self.store, self.tmp, logging.getLogger("test"))
        local = self.files(os.path.join(self.tmp, "backups"))
        self.assertEqual(len(local), 3)  # 日、週、月各一份
        self.assertTrue(all(name.startswith("daily_report_") for name in local))
        self.assertEqual(self.files(self.offsite), local)

    def test_ignores_pos_offsite_setting(self):
        pos = fresh_db(self.tmp)
        conn = sqlite3.connect(pos)
        with conn:
            conn.execute("INSERT INTO Setting(key, value) VALUES('backup_extra_dir', ?)", (self.offsite,))
        conn.close()
        self.store.set_setting("pos_db_path", pos)
        auto_backup(self.store, self.tmp, logging.getLogger("test"))
        self.assertEqual(len(self.files(os.path.join(self.tmp, "backups"))), 3)
        self.assertEqual(self.files(self.offsite), [])


class FakeWindow:
    def __init__(self, picked):
        self.picked = picked

    def create_file_dialog(self, *args, **kwargs):
        return self.picked


class BackupNowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.tmp, "daily_report.db"))
        self.offsite = os.path.join(self.tmp, "offsite")
        os.makedirs(self.offsite)
        self.bridge = Bridge(self.store, logging.getLogger("test"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def revenue_in(self, path):
        conn = sqlite3.connect(path)
        try:
            row = conn.execute("SELECT revenue FROM DayEntry WHERE date='2026-12-01'").fetchone()
        finally:
            conn.close()
        return row[0] if row else None

    def test_replaces_todays_backup_with_current_data(self):
        self.store.save_day("2026-12-01", {"revenue": 100})
        first = backup_now(self.store.db_path, self.offsite, "daily_report")
        self.store.save_day("2026-12-01", {"revenue": 200})
        self.bridge._window = FakeWindow([self.offsite])
        result = self.bridge.choose_backup_dir()
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.revenue_in(first), 200)
        self.assertEqual(self.store.get_setting("backup_dir"), os.path.realpath(self.offsite))

    def test_unwritable_folder_fails_and_keeps_old_backup(self):
        self.store.save_day("2026-12-01", {"revenue": 100})
        first = backup_now(self.store.db_path, self.offsite, "daily_report")
        os.makedirs(first + ".tmp")   # 暫存檔位置被佔住＝寫不進去
        self.store.save_day("2026-12-01", {"revenue": 200})
        self.bridge._window = FakeWindow([self.offsite])
        result = self.bridge.choose_backup_dir()
        self.assertFalse(result["ok"])
        self.assertEqual(self.revenue_in(first), 100)
        self.assertIsNone(self.store.get_setting("backup_dir"))

    def test_missing_folder_not_saved(self):
        self.bridge._window = FakeWindow([os.path.join(self.tmp, "nowhere")])
        self.assertFalse(self.bridge.choose_backup_dir()["ok"])
        self.assertIsNone(self.store.get_setting("backup_dir"))

    def test_cancel_changes_nothing(self):
        self.bridge._window = FakeWindow(None)
        self.assertEqual(self.bridge.choose_backup_dir()["data"], {"cancelled": True})
        self.assertIsNone(self.store.get_setting("backup_dir"))


class UpdateBridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.tmp, "daily_report.db"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_source_run_reports_no_update(self):
        bridge = Bridge(self.store, logging.getLogger("test"))
        result = bridge.update("check")
        self.assertTrue(result["ok"])
        self.assertFalse(result["data"]["available"])

    def test_steps_route_to_updater_and_errors_are_shown(self):
        from lib.application_errors import ValidationError

        class FakeUpdater:
            def __init__(self):
                self.calls = []

            def check(self):
                return {"available": True, "version": "9.9.9", "current": "1.0.0"}

            def start(self):
                raise ValidationError("目前沒有可安裝的新版本")

            def status(self):
                return {"state": "done", "got": 1, "total": 1}

            def restart(self, window):
                self.calls.append(window)

        fake = FakeUpdater()
        bridge = Bridge(self.store, logging.getLogger("test"), fake)
        bridge._window = "win"
        self.assertEqual(bridge.update("check")["data"]["version"], "9.9.9")
        self.assertEqual(bridge.update("start"), {"ok": False, "error": "目前沒有可安裝的新版本"})
        self.assertEqual(bridge.update("status")["data"]["state"], "done")
        self.assertTrue(bridge.update("restart")["ok"])
        self.assertEqual(fake.calls, ["win"])
        self.assertFalse(bridge.update("x")["ok"])


class PdfTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_pdfs_written(self):
        full = entry(weather="晴",
                     goods=lines(*[123456] * 12), owed=lines(*[50000] * 6),
                     note=lines(*[30] * 12), expense=lines(*[-1500] * 12))
        pos = {"2026-11-01": {"revenue": 1234567, "employees": [1, 2, 3, 4, 5, 6]}}
        rows = calc.build_month(2026, 11, pos, {"2026-11-01": full})
        day, month = os.path.join(self.tmp, "d.pdf"), os.path.join(self.tmp, "m.pdf")
        pdf_export.day_pages_pdf(day, [pdf_export.pair_of(rows, 1), pdf_export.pair_of(rows, 30)])
        pdf_export.month_pdf(month, 2026, 11, rows)
        for path in (day, month):
            with open(path, "rb") as f:
                self.assertTrue(f.read(5) == b"%PDF-")


@unittest.skipUnless(shutil.which("node"), "Node.js is required")
class DailyReportBusyUiTest(unittest.TestCase):
    def test_inflight_load_and_save_hold_edit_lock_and_failed_save_keeps_form(self):
        static = Path(__file__).resolve().parents[1] / "static"
        html = (static / "daily_report.html").read_text(encoding="utf-8")
        self.assertIn('class="dr-toolbar" :inert="busy ? true : null"', html)
        self.assertIn('class="dr-paper" :inert="busy ? true : null"', html)
        script = r"""
const fs = require("fs"), vm = require("vm"), assert = require("node:assert/strict");
let resolve, calls = 0;
const deferred = () => { calls++; return new Promise(done => { resolve = done; }); };
const bridge = { load: deferred, save: deferred, choose_db: deferred };
const window = { pywebview: { api: bridge } };
const context = { window, Vue: { createApp: () => ({ mount() {} }) } };
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), context);
const app = window.DailyReportApp;
const s = app.data();
for (const [key, method] of Object.entries(app.methods)) s[key] = method.bind(s);
s.form.weather = "晴";
s.apply = () => { s.form.weather = "雨"; };
(async () => {
  const loading = s.load("2026-01-01");
  assert.equal(s.busy, true);
  await s.changeDate();
  assert.equal(await s.save(), false);
  assert.equal(calls, 1);
  resolve({ok:true});
  await loading;
  assert.equal(s.busy, false);
  assert.equal(s.form.weather, "雨");
  s.form.weather = "晴";
  const saving = s.save();
  assert.equal(s.busy, true);
  await Promise.resolve();
  resolve({ok:false, error:"disk error"});
  assert.equal(await saving, false);
  assert.equal(s.busy, false);
  assert.equal(s.form.weather, "晴");
  const choosing = s.chooseDb();
  assert.equal(s.busy, true);
  await Promise.resolve();
  resolve({ok:true, data:{cancelled:true}});
  await choosing;
  assert.equal(s.busy, false);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", script, str(static / "js" / "daily_report.js")],
                                capture_output=True, text=True, encoding="utf-8", timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


class PairTest(unittest.TestCase):
    def test_fixed_pairs(self):
        rows = calc.build_month(2026, 12, {}, {})
        self.assertEqual([r["date"] for r in pdf_export.pair_of(rows, 20)], ["2026-12-19", "2026-12-20"])
        self.assertEqual([r["date"] for r in pdf_export.pair_of(rows, 19)], ["2026-12-19", "2026-12-20"])
        top, bottom = pdf_export.pair_of(rows, 31)
        self.assertEqual((top["date"], bottom), ("2026-12-31", None))


if __name__ == "__main__":
    unittest.main()
