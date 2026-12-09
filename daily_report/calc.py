"""日報表計算：算法照老闆現用的 Excel（日營業額v5.xlsx），每月 1 日重新累計。"""
import calendar
import datetime

WEEKDAYS = "一二三四五六日"


def _sum(lines):
    return sum(line["amount"] or 0 for line in lines)


def build_month(year, month, pos_days, entries, opening=0, start=None, source_of=lambda date: "pos"):
    """回傳當月每一天的報表列（list，索引 0＝1 日）。

    尚未立帳／沒手填的日子營業額、個績、當日餘額為 None；累計時營業額當 0，手填數字照常加總。
    opening＝上個月底的尚餘現流；start＝日報表第一天有資料的日期（None＝還沒有任何資料）。
    start 之前的日子累計現流、尚餘現流為 None：開始用日報表以前的 POS 營業額不算進現金。
    source_of(日期字串)＝那天的營業額來源 manual／pos；每天只用一邊的數字，另一邊有資料也不採用。
    """
    rows = []
    cum = {"revenue": 0, "expense": 0, "goods": 0}
    cash = opening
    cum_emp = [0] * 6
    for day in range(1, calendar.monthrange(year, month)[1] + 1):
        date = datetime.date(year, month, day)
        key = date.isoformat()
        source = source_of(key)
        entry = entries.get(key) or {"weather": "", "revenue": None, "employees": [None] * 6,
                                     "goods": [], "owed": [], "note": [], "expense": []}
        manual_revenue = entry.get("revenue")
        manual_emps = entry.get("employees") or [None] * 6
        if source == "manual":
            pos = None
            # 營業額沒填就留 None（畫面與 PDF 才會提示「未填營業額」），累計與現流另外當 0；
            # 營業額或任一格個績有填，其餘沒填的個績格當 0
            revenue = manual_revenue
            filled = manual_revenue is not None or any(v is not None for v in manual_emps)
            employees = [v or 0 for v in manual_emps] if filled else None
        else:
            pos = pos_days.get(key)
            revenue = pos["revenue"] if pos else None
            employees = list(pos["employees"]) if pos else None
        expense = _sum(entry["expense"])
        goods = _sum(entry["goods"])
        note = _sum(entry["note"])
        goods_before = cum["goods"]
        cum["revenue"] += revenue or 0
        cum["expense"] += expense
        cum["goods"] += goods
        # 照紙本：累計現流＝前一天的尚餘現流（跨月接續）；應付貨款＝當日貨款＋備註（備註是現金付的雜支）
        started = start is not None and key >= start
        cum_cash = cash if started else None
        if started:
            cash = cum_cash + (revenue or 0) - expense - goods - note
        if employees:
            cum_emp = [a + b for a, b in zip(cum_emp, employees)]
        # 個績只顯示當月到這天為止有過業績的員工：沒班、還沒到職的代號留白，比照紙本只寫有人的格子
        active = [n > 0 for n in cum_emp]
        balance = None if revenue is None else revenue - expense
        rows.append({
            "date": key,
            "weekday": "星期" + WEEKDAYS[date.weekday()],
            "source": source,
            "closed": pos is not None,   # 只代表 POS 已立帳；手填日一律 False
            "has_data": pos is not None or key in entries,
            "revenue": revenue,
            # POS 日存過的手填營業額，畫面註明「未採用」用
            "manual_revenue": manual_revenue if source == "pos" else None,
            "cum_revenue": cum["revenue"],
            "employees": employees,
            "cum_employees": list(cum_emp),
            "emp_active": active,
            "expense": expense,
            "cum_expense": cum["expense"],
            "balance": balance,
            "cum_cash": cum_cash,
            "goods": goods,
            "cum_goods": goods_before,   # 累計貨款＝到前一天（Excel G5）
            "goods_total": cum["goods"],  # 總貨款＝含當天（Excel G8、總表 J 欄）
            "note_total": note,
            "remain": cash if started else None,               # 尚餘現流＝當日餘額＋累計現流－貨款－備註
            "entry": entry,
        })
    return rows
