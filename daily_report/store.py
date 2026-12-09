"""日報表手填資料（daily_report.db）的讀寫。"""
import re
import sqlite3
from contextlib import closing

# 列數照老闆現用的 Excel 每日頁，PDF 的格子也依此配置；放寬前要先確認版面放得下
LINE_LIMITS = {"goods": 12, "owed": 6, "note": 12, "expense": 12}
WEATHERS = ("", "晴", "雨")
TEXT_MAX = 30
AMOUNT_MAX = 100_000_000
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
EMPLOYEES = 6
# 手填模式的營業額與 6 位員工個績；空白＝沒填，0＝填了 0
MANUAL_COLS = ("revenue",) + tuple(f"emp{i}" for i in range(1, EMPLOYEES + 1))
# 種子紀錄的日期比任何真實日期都早，每一天一定查得到模式；切換的生效日不可能是這天，所以種子不會被刪
SEED_DATE = "0000-01-01"

SCHEMA = """
-- payable 已不使用（應付貨款改為自動計算）；欄位留著，既有資料檔不必改結構
CREATE TABLE IF NOT EXISTS DayEntry(
  date TEXT PRIMARY KEY NOT NULL,
  weather TEXT NOT NULL DEFAULT '',
  payable INTEGER
);
CREATE TABLE IF NOT EXISTS Line(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('goods','owed','note','expense')),
  seq INTEGER NOT NULL,
  text TEXT NOT NULL DEFAULT '',
  amount INTEGER
);
CREATE INDEX IF NOT EXISTS idx_line_date ON Line(date);
CREATE TABLE IF NOT EXISTS Setting(key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL);
-- 營業額來源的生效日：某天的模式＝生效日 <= 該天的最後一筆
CREATE TABLE IF NOT EXISTS SourceChange(
  date TEXT PRIMARY KEY NOT NULL,
  source TEXT NOT NULL CHECK(source IN ('manual','pos'))
);
"""


class StoreError(Exception):
    pass


class Store:
    def __init__(self, db_path):
        self.db_path = str(db_path)
        with closing(self._conn()) as conn, conn:
            conn.executescript(SCHEMA)
            # 老闆現有的資料檔沒有手填營業額欄位，開檔時補上
            have = {r[1] for r in conn.execute("PRAGMA table_info(DayEntry)")}
            for col in MANUAL_COLS:
                if col not in have:
                    conn.execute(f"ALTER TABLE DayEntry ADD COLUMN {col} INTEGER")
            # 只在模式表空白時決定一次：選過 POS 資料庫（檔案暫時不在也算）就維持 POS，既有計算結果不變。
            # 之後換資料庫不得重新決定，否則以前日子的數字會跟著變
            if conn.execute("SELECT 1 FROM SourceChange LIMIT 1").fetchone() is None:
                pos = conn.execute("SELECT value FROM Setting WHERE key='pos_db_path'").fetchone()
                conn.execute("INSERT INTO SourceChange(date, source) VALUES(?, ?)",
                             (SEED_DATE, "pos" if pos and pos[0] else "manual"))

    def _conn(self):
        return sqlite3.connect(self.db_path, timeout=3)

    def get_setting(self, key):
        with closing(self._conn()) as conn:
            row = conn.execute("SELECT value FROM Setting WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_setting(self, key, value):
        with closing(self._conn()) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO Setting(key, value) VALUES(?, ?)", (key, value))

    def source_changes(self):
        """[(生效日, 模式)]，依日期排序；第一筆一定是種子。"""
        with closing(self._conn()) as conn:
            return conn.execute("SELECT date, source FROM SourceChange ORDER BY date").fetchall()

    def switch_source(self, date):
        """從 date 起改用另一種模式，回傳新模式。
        date 當天已有紀錄且前一段就是目標模式時只刪這筆（＝取消之前在這天的切換）；
        其他日期的紀錄一律不動：老闆設好的後續生效日要保留，即使暫時跟前一筆相同。"""
        if not isinstance(date, str) or not DATE_RE.match(date):
            raise StoreError("日期格式錯誤")
        with closing(self._conn()) as conn, conn:
            changes = conn.execute("SELECT date, source FROM SourceChange ORDER BY date").fetchall()
            target = "pos" if source_on(changes, date) == "manual" else "manual"
            before = [c for c in changes if c[0] < date]
            if any(d == date for d, _ in changes) and before[-1][1] == target:
                conn.execute("DELETE FROM SourceChange WHERE date=?", (date,))
            else:
                conn.execute("INSERT OR REPLACE INTO SourceChange(date, source) VALUES(?, ?)", (date, target))
        return target

    def first_date(self):
        """日報表最早有資料的日期，沒有資料回傳 None。"""
        with closing(self._conn()) as conn:
            row = conn.execute("SELECT MIN(date) FROM (SELECT date FROM DayEntry UNION SELECT date FROM Line)").fetchone()
        return row[0]

    def month_entries(self, year, month):
        """{日期: 一天的手填資料}，沒填過的日子不在裡面。"""
        prefix = f"{year:04d}-{month:02d}-%"
        days = {}
        with closing(self._conn()) as conn:
            for date, weather, revenue, *employees in conn.execute(
                    f"SELECT date, weather, {', '.join(MANUAL_COLS)} FROM DayEntry WHERE date LIKE ?", (prefix,)):
                days[date] = _empty_entry()
                days[date].update(weather=weather, revenue=revenue, employees=employees)
            for date, kind, text, amount in conn.execute(
                    "SELECT date, kind, text, amount FROM Line WHERE date LIKE ? ORDER BY date, kind, seq",
                    (prefix,)):
                days.setdefault(date, _empty_entry())[kind].append({"text": text, "amount": amount})
        return days

    def save_day(self, date, data):
        entry = validate_entry(date, data)
        # 主檔與明細同一個交易寫入，失敗就整天都不動。
        # 不可整筆 REPLACE：沒列到的欄位會被清空。POS 模式的日子只寫天氣，原本的手填數字保留、前端送來的不採用
        with closing(self._conn()) as conn, conn:
            changes = conn.execute("SELECT date, source FROM SourceChange ORDER BY date").fetchall()
            cols = ("weather",) + (MANUAL_COLS if source_on(changes, date) == "manual" else ())
            values = [entry["weather"], entry["revenue"], *entry["employees"]][:len(cols)]
            conn.execute("DELETE FROM Line WHERE date=?", (date,))
            conn.execute(
                f"INSERT INTO DayEntry(date, {', '.join(cols)}) VALUES(?{', ?' * len(cols)}) "
                f"ON CONFLICT(date) DO UPDATE SET {', '.join(f'{c}=excluded.{c}' for c in cols)}",
                (date, *values))
            for kind in LINE_LIMITS:
                for seq, line in enumerate(entry[kind]):
                    conn.execute("INSERT INTO Line(date, kind, seq, text, amount) VALUES(?, ?, ?, ?, ?)",
                                 (date, kind, seq, line["text"], line["amount"]))
        return entry


def source_on(changes, date):
    """changes＝依日期排序的 [(生效日, 模式)]；回傳 date 當天的模式。"""
    current = changes[0][1]
    for day, source in changes:
        if day > date:
            break
        current = source
    return current


def _empty_entry():
    return {"weather": "", "revenue": None, "employees": [None] * EMPLOYEES,
            **{kind: [] for kind in LINE_LIMITS}}


def _amount(value, label, allow_negative=False):
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise StoreError(f"{label}必須是整數")
    if abs(value) > AMOUNT_MAX or (value < 0 and not allow_negative):
        raise StoreError(f"{label}金額不正確")
    return value


def validate_entry(date, data):
    if not isinstance(date, str) or not DATE_RE.match(date):
        raise StoreError("日期格式錯誤")
    if not isinstance(data, dict):
        raise StoreError("資料格式錯誤")
    weather = data.get("weather", "")
    if weather not in WEATHERS:
        raise StoreError("天氣只能是晴或雨")
    entry = {"weather": weather, "revenue": _amount(data.get("revenue"), "營業額")}
    employees = data.get("employees") or [None] * EMPLOYEES
    if not isinstance(employees, list) or len(employees) != EMPLOYEES:
        raise StoreError("資料格式錯誤")
    entry["employees"] = [_amount(v, f"第 {i} 位個績") for i, v in enumerate(employees, 1)]
    names = {"goods": "貨款明細", "owed": "尚欠貨款", "note": "備註", "expense": "開（收）支明細"}
    for kind, limit in LINE_LIMITS.items():
        lines = data.get(kind) or []
        if not isinstance(lines, list):
            raise StoreError("資料格式錯誤")
        clean = []
        for line in lines:
            if not isinstance(line, dict):
                raise StoreError("資料格式錯誤")
            text = str(line.get("text") or "").strip()
            # 開支明細的收入以負數記，備註也可填負數；尚欠貨款只是記錄，不參與任何計算
            amount = _amount(
                line.get("amount"), names[kind], allow_negative=(kind in ("expense", "note")))
            if not text and amount is None:
                continue
            if len(text) > TEXT_MAX:
                raise StoreError(f"{names[kind]}的文字最多 {TEXT_MAX} 字")
            clean.append({"text": text, "amount": amount})
        if len(clean) > limit:
            raise StoreError(f"{names[kind]}最多 {limit} 列")
        entry[kind] = clean
    return entry
