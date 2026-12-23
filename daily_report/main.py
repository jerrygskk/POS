"""日報表：營業額與個績依模式手填或讀 POS 已立帳資料，加上老闆手填的開支與貨款，產生日報與月總表 PDF。"""
import calendar
import ctypes
import datetime
import functools
import logging
import sys
import traceback
from pathlib import Path

# 開發時直接執行本檔要能 import daily_report；打包後不可加：上一層是系統 Temp，
# 會讓同名的零散 .py(例如 clr.py)蓋掉套件，pywebview 因此開不起來
if __package__ in (None, "") and not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from daily_report import calc, pdf_export
from lib import selfupdate
from lib.backup import backup_now, offsite_ready, run_auto_backup
from lib.app_update import AppUpdater
from lib.application_errors import InternalError, ValidationError
from daily_report.pos_reader import PosReadError, read_month
from daily_report.store import Store, StoreError, source_on

DB_SETTING = "pos_db_path"
BACKUP_SETTING = "backup_dir"
# 跟 POS 共用 backups 資料夾，檔名開頭不同才不會互相輪替刪檔
BACKUP_PREFIX = "daily_report"


def runtime_dirs():
    """(資料夾放 daily_report.db 與 error.log, 前端檔案資料夾)。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent, Path(sys._MEIPASS) / "static"
    here = Path(__file__).resolve().parent
    return here, here.parent / "static"


def _parse_date(text):
    try:
        return datetime.date.fromisoformat(text)
    except (TypeError, ValueError):
        raise StoreError("日期格式錯誤") from None


class Bridge:
    """前端呼叫的介面；回傳一律 {ok, data} 或 {ok: False, error}。"""

    def __init__(self, store, logger, updater=None):
        self._store = store
        self._logger = logger
        # exe=None（從原始碼執行）時一律回報無新版
        self._updater = updater or AppUpdater(exe=None, logger=logger)
        self._window = None
        self._dirty = False

    def _respond(self, func, *args):
        try:
            return {"ok": True, "data": func(*args)}
        except (StoreError, PosReadError, ValidationError, InternalError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:
            self._logger.exception("日報表執行失敗")
            return {"ok": False, "error": "發生未預期的錯誤，詳細記錄已寫入 error.log"}

    def _pos(self, year, month):
        db_path = self._store.get_setting(DB_SETTING)
        if not db_path:
            return {}, "尚未選擇 POS 資料庫"
        try:
            return read_month(db_path, year, month), ""
        except PosReadError as exc:
            return {}, str(exc)

    def _month_rows(self, y, m, changes, opening, start):
        """整個月都是手填日就不讀 POS：手填月份不需要 POS 資料庫，也不該跳出讀取錯誤。"""
        def source_of(day):
            return source_on(changes, day)
        days = calendar.monthrange(y, m)[1]
        needs_pos = any(source_of(f"{y:04d}-{m:02d}-{d:02d}") == "pos" for d in range(1, days + 1))
        pos_days, error = self._pos(y, m) if needs_pos else ({}, "")
        rows = calc.build_month(y, m, pos_days, self._store.month_entries(y, m), opening, start, source_of)
        return rows, error, needs_pos

    def _month(self, date):
        """回傳 (本月各列, POS 錯誤, 是否用到 POS)。
        累計現流跨月接續：從日報表第一筆資料的月份逐月算到上個月底。前幾個月讀不到 POS 時營業額會當 0、
        現流跟著錯，所以錯誤要顯示出來，本月就算全是手填日也一樣，並露出選擇資料庫的入口。"""
        start = self._store.first_date()
        changes = self._store.source_changes()
        opening, history_error, needs_pos = 0, "", False
        if start:
            y, m = int(start[:4]), int(start[5:7])
            while (y, m) < (date.year, date.month):
                rows, error, needs = self._month_rows(y, m, changes, opening, start)
                needs_pos = needs_pos or needs
                if error and not history_error:
                    history_error = f"{y} 年 {m} 月{error}"
                opening = rows[-1]["remain"]
                y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        rows, pos_error, needs = self._month_rows(date.year, date.month, changes, opening, start)
        return rows, pos_error or history_error, needs_pos or needs

    def _day(self, text):
        date = _parse_date(text)
        rows, pos_error, needs_pos = self._month(date)
        changes = self._store.source_changes()
        later = [d for d, _ in changes if d > text]
        return {"row": rows[date.day - 1], "pos_error": pos_error, "needs_pos": needs_pos,
                "next_change": later[0] if later else None,
                "db_path": self._store.get_setting(DB_SETTING) or "",
                "backup_dir": self._store.get_setting(BACKUP_SETTING) or ""}

    def load(self, date):
        return self._respond(self._day, date)

    def today(self):
        return self._respond(lambda: datetime.date.today().isoformat())

    def choose_db(self):
        def run():
            picked = self._window.create_file_dialog(
                10, file_types=("POS 資料庫 (*.db)", "所有檔案 (*.*)"))
            if not picked:
                return {"cancelled": True}
            path = picked[0] if isinstance(picked, (list, tuple)) else picked
            read_month(path, 2000, 1)  # 先確認是 POS 資料庫才記住
            self._store.set_setting(DB_SETTING, str(Path(path).resolve()))
            return {"cancelled": False}
        return self._respond(run)

    def save(self, date, data):
        def run():
            _parse_date(date)
            self._store.save_day(date, data)
            self._dirty = False
            return self._day(date)
        return self._respond(run)

    def switch_source(self, date):
        """從 date 起切換營業額來源；未存的修改會因模式改變而被丟掉或擋下，所以必須先存。"""
        def run():
            _parse_date(date)
            if self._dirty:
                raise StoreError("目前的修改尚未儲存，請先儲存再切換。")
            self._store.switch_source(date)
            return self._day(date)
        return self._respond(run)

    def choose_backup_dir(self):
        """選好異地備份資料夾後立刻備份一次，確認寫得進去才記住設定。"""
        def run():
            picked = self._window.create_file_dialog(20)
            if not picked:
                return {"cancelled": True}
            folder = str(Path(picked[0] if isinstance(picked, (list, tuple)) else picked).resolve())
            if not offsite_ready(folder):
                raise StoreError("無法使用這個資料夾，請確認隨身碟或網路磁碟已連接。")
            try:
                backup_now(self._store.db_path, folder, BACKUP_PREFIX)
            except Exception as exc:
                self._logger.error("異地備份失敗：%s", exc)
                raise StoreError("無法寫入這個資料夾，備份失敗，設定未變更。") from None
            self._store.set_setting(BACKUP_SETTING, folder)
            return {"cancelled": False, "path": folder}
        return self._respond(run)

    def set_dirty(self, dirty):
        self._dirty = bool(dirty)
        return {"ok": True, "data": None}

    def _save_pdf(self, filename, build):
        picked = self._window.create_file_dialog(30, save_filename=filename, file_types=("PDF (*.pdf)",))
        if not picked:
            return {"cancelled": True}
        path = picked[0] if isinstance(picked, (list, tuple)) else picked
        build(path)
        return {"cancelled": False, "path": str(path)}

    def export_day(self, date):
        def run():
            day = _parse_date(date)
            rows, pos_error, _ = self._month(day)
            top, bottom = pdf_export.pair_of(rows, day.day)
            name = top["date"] + (f"至{bottom['date'][-2:]}" if bottom else "")
            return self._save_pdf(f"日報表_{name}.pdf",
                                  lambda path: pdf_export.day_pages_pdf(path, [(top, bottom)], bool(pos_error)))
        return self._respond(run)

    def export_days(self, date):
        def run():
            day = _parse_date(date)
            rows, pos_error, _ = self._month(day)
            # 整月只印有資料的日子所在的那幾面，月底還沒到的日子不印空白頁
            pairs = [pdf_export.pair_of(rows, d) for d in range(1, len(rows) + 1, 2)]
            pairs = [p for p in pairs if p[0]["has_data"] or (p[1] and p[1]["has_data"])]
            if not pairs:
                raise StoreError("本月還沒有任何資料可以匯出")
            return self._save_pdf(f"日報表_{day:%Y-%m}.pdf",
                                  lambda path: pdf_export.day_pages_pdf(path, pairs, bool(pos_error)))
        return self._respond(run)

    def export_month(self, date):
        def run():
            day = _parse_date(date)
            rows, pos_error, _ = self._month(day)
            return self._save_pdf(f"月總表_{day:%Y-%m}.pdf",
                                  lambda path: pdf_export.month_pdf(path, day.year, day.month, rows, bool(pos_error)))
        return self._respond(run)

    def update(self, step):
        """線上更新（流程同 POS，前端沿用 app_update.js）；不收前端給的網址或路徑。"""
        def run():
            if step == "check":
                return self._updater.check()
            if step == "start":
                return self._updater.start()
            if step == "status":
                return self._updater.status()
            if step == "restart":
                self._updater.restart(self._window)
                return {"ok": True}
            raise StoreError("未知的更新動作")
        return self._respond(run)

    def on_closing(self):
        if not self._dirty:
            return True
        # MB_OKCANCEL | MB_ICONWARNING；回傳 1＝確定
        answer = ctypes.windll.user32.MessageBoxW(
            None, "目前的修改尚未儲存，確定要關閉並放棄修改？", "日報表", 0x01 | 0x30)
        return answer == 1


def auto_backup(store, data_dir, logger):
    """開啟時備份 daily_report.db：本機 backups 資料夾，加上日報表自己設定的異地備份資料夾。
    不讀 POS 的設定：日報表可以不接 POS 單獨使用。失敗只寫 error.log，不擋開啟。"""
    try:
        run_auto_backup(store.db_path, Path(data_dir) / "backups",
                        on_error=lambda message, exc: logger.error("%s：%s", message, exc),
                        extra_dir=store.get_setting(BACKUP_SETTING) or "", prefix=BACKUP_PREFIX)
    except Exception:
        logger.exception("自動備份失敗")


def main():
    data_dir, static_dir = runtime_dirs()
    logger = logging.getLogger("daily_report")
    logger.setLevel(logging.ERROR)
    logger.addHandler(logging.FileHandler(data_dir / "error.log", encoding="utf-8", delay=True))
    try:
        store = Store(data_dir / "daily_report.db")
    except Exception as exc:
        logger.error("".join(traceback.format_exception(exc)))
        ctypes.windll.user32.MessageBoxW(None, f"無法開啟日報表資料檔：{exc}", "日報表", 0x10)
        raise SystemExit(1)
    auto_backup(store, data_dir, logger)
    # 主 logger 門檻是 ERROR；查詢新版失敗是 warning，另開一個才寫得進 error.log
    update_logger = logging.getLogger("daily_report.update")
    update_logger.setLevel(logging.WARNING)
    update_logger.propagate = False
    update_logger.addHandler(logging.FileHandler(data_dir / "error.log", encoding="utf-8", delay=True))
    updater = AppUpdater(exe=selfupdate.frozen_exe(), logger=update_logger,
                         fetch=functools.partial(selfupdate.fetch_latest,
                                                 asset_name=selfupdate.DAILY_REPORT_ASSET))
    import webview
    bridge = Bridge(store, logger, updater)
    window = webview.create_window(
        "日報表", (static_dir / "daily_report.html").resolve().as_uri(),
        js_api=bridge, width=1180, height=760, min_size=(940, 600), maximized=True)
    bridge._window = window
    window.events.closing += bridge.on_closing
    updater.startup_cleanup()
    try:
        webview.start(gui="edgechromium")
    finally:
        updater.shutdown()


if __name__ == "__main__":
    main()
