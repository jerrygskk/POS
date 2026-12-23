from lib import correction_service, dayclose_service, product_data, stock_ledger
from lib.refund_rules import allocate_paid, refund_limit
from lib.application import BaseFacade, BaseRepository
from lib.application_errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from lib.product_rules import allow_keys as _allow, date_range, date_sql, is_int as _is_int, require_employee

DISPOSITIONS = ("restock", "discard", "reject")
RETURN_KINDS = ("normal", "repair")
HISTORY_KINDS = RETURN_KINDS
REASON_MAX = 30
# 返修是整張單的模式(ReturnSession.kind),返修單的品項沒有個別處理方式
REPAIR_SQL = "kind='repair'"

def _optional_text(payload, key):
    if payload.get(key) is not None and not isinstance(payload[key], str):
        raise ValidationError(f"{key} 必須是字串")

def _validate(action, payload):
    allowed = {"returns.create":{"employee","kind"}, "returns.list":set(),
        "returns.history":{"date_from","date_to","kind"}, "returns.detail":{"return_id"},
        "returns.repair_receive":{"return_id","employee","items"},
        "returns.close_item":{"return_id","item_id","reason"}, "returns.reopen_item":{"return_id","item_id"},
        "returns.scan":{"return_id","variant_id","qty"}, "returns.set_qty":{"return_id","item_id","qty"},
        "returns.set_reason":{"return_id","item_id","reason"},
        "returns.load_sale":{"return_id","sale_id"}, "returns.pick":{"return_id","sale_item_id","qty"},
        "returns.clear":{"return_id"}, "returns.set_refund":{"return_id","item_id","amount"},
        "returns.set_member":{"return_id","member_id"},
        "returns.remove_item":{"return_id","item_id"},
        "returns.close":{"return_id"},
        "returns.set_disposition":{"return_id","item_id","disposition"},
        "returns.set_kind":{"return_id","kind"},
        "returns.approve":{"return_id","kind","items","business_date"}, "returns.cancel":{"return_id","employee"},
        "returns.pending_count":set()}[action]
    _allow(payload, allowed)
    for key in ("return_id", "variant_id", "item_id", "sale_item_id", "sale_id"):
        if key in allowed and not _is_int(payload.get(key)): raise ValidationError(f"{key} 必須是整數")
    if action in {"returns.scan", "returns.set_qty", "returns.pick"} and (not _is_int(payload.get("qty")) or payload["qty"] <= 0):
        raise ValidationError("數量必須是正整數")
    if action == "returns.repair_receive":
        items = payload.get("items")
        if not isinstance(items, list) or not items: raise ValidationError("items 必須是非空清單")
        for it in items:
            if not isinstance(it, dict) or set(it) != {"item_id", "qty"}: raise ValidationError("items 格式不正確")
            if not _is_int(it["item_id"]): raise ValidationError("item_id 必須是整數")
            if not _is_int(it["qty"]) or it["qty"] <= 0: raise ValidationError("數量必須是正整數")
        if len({it["item_id"] for it in items}) != len(items): raise ValidationError("品項重複")
    if action == "returns.close_item":
        if not isinstance(payload.get("reason"), str) or not payload["reason"].strip():
            raise ValidationError("請輸入結案理由")
        if len(payload["reason"].strip()) > REASON_MAX: raise ValidationError(f"結案理由最多 {REASON_MAX} 字")
    if action in {"returns.create", "returns.cancel", "returns.repair_receive"}:
        require_employee(payload.get("employee"))
    if action == "returns.set_refund" and (not _is_int(payload.get("amount")) or payload["amount"] < 0):
        raise ValidationError("退貨價格須為 0 以上的整數")
    if action == "returns.set_member":
        if "member_id" not in payload or (payload["member_id"] is not None and not _is_int(payload["member_id"])):
            raise ValidationError("會員資料格式不正確")
    if action == "returns.set_reason":
        if "reason" not in payload: raise ValidationError("reason 為必填")
        _optional_text(payload, "reason")
        # 退貨原因在返新進貨與紀錄查詢都要一行顯示完,故限 30 字
        if len((payload["reason"] or "").strip()) > REASON_MAX: raise ValidationError(f"退貨原因最多 {REASON_MAX} 字")
    if action == "returns.set_disposition" and payload.get("disposition") not in DISPOSITIONS:
        raise ValidationError("處理方式不正確")
    if action == "returns.approve":
        # 前端把確認框上顯示的種類與各品項處理方式一起送來,後端核對一致才入帳
        if payload.get("kind") not in RETURN_KINDS: raise ValidationError("退貨種類不正確")
        items = payload.get("items")
        if not isinstance(items, list): raise ValidationError("items 必須是清單")
        for it in items:
            if not isinstance(it, dict) or set(it) != {"item_id", "qty", "disposition", "refund"}: raise ValidationError("items 格式不正確")
            if not _is_int(it["item_id"]): raise ValidationError("item_id 必須是整數")
            if not _is_int(it["qty"]) or it["qty"] <= 0: raise ValidationError("數量必須是正整數")
            if it["disposition"] is not None and it["disposition"] not in DISPOSITIONS: raise ValidationError("處理方式不正確")
            if it["refund"] is not None and (not _is_int(it["refund"]) or it["refund"] < 0): raise ValidationError("退貨價格格式不正確")
        if len({it["item_id"] for it in items}) != len(items): raise ValidationError("品項重複")
    if action in {"returns.set_kind", "returns.create"} and payload.get("kind") not in RETURN_KINDS:
        raise ValidationError("退貨種類不正確")
    if action == "returns.approve":
        if payload["kind"] == "normal":
            if not isinstance(payload.get("business_date"), str) or not payload["business_date"]:
                raise ValidationError("請確認退款帳日")
            date_range({"date_from": payload["business_date"]})
        elif "business_date" in payload:
            raise ValidationError("返修單不記退款帳日")
    if action == "returns.history":
        if payload.get("kind", "normal") not in HISTORY_KINDS: raise ValidationError("退貨種類不正確")
        date_range(payload)

def _clean(text):
    return (text or "").strip() or None

class ReturnsRepository(BaseRepository):
    def session(self, rid): return self.one("SELECT * FROM ReturnSession WHERE return_id=?", (rid,))
    def require(self, rid, status, message):
        row = self.session(rid)
        if row is None: raise NotFoundError("找不到退貨單")
        if row["status"] != status: raise ConflictError(message)
        return row
    def require_open(self, rid): return self.require(rid, "open", "退貨單不是進行中")
    def require_pending(self, rid): return self.require(rid, "pending", "退貨單不是待核准狀態")
    def repaired(self, rid):
        """{退貨品項 id: 已返新件數}"""
        ids = [r["id"] for r in self.all("SELECT id FROM ReturnItem WHERE return_id=?", (rid,))]
        return stock_ledger.repaired_by_item(self.connection, ids)
    def label_codes(self, vids):
        if not vids: return {}
        marks = ",".join("?" * len(vids))
        return {r["variant_id"]: r["code"] for r in self.all(
            "SELECT variant_id,COALESCE(MIN(CASE WHEN source='store' THEN barcode END),"
            f"MIN(CASE WHEN source='factory' THEN barcode END)) code FROM Barcode WHERE variant_id IN ({marks}) GROUP BY variant_id", vids)}
    def repair_item(self, rid, item_id):
        row = self.one("SELECT i.* FROM ReturnItem i JOIN ReturnSession s ON s.return_id=i.return_id "
                       "WHERE i.return_id=? AND i.id=? AND s.kind='repair'", (rid, item_id))
        if row is None: raise NotFoundError("找不到返修品項")
        return row
    # 每個返修品項都返新或結案完,整張單才算完成;撤回結案時退回返修中
    def refresh_completion(self, rid):
        done = self.repaired(rid)
        left = [r for r in self.all("SELECT id,qty,closed_qty FROM ReturnItem WHERE return_id=?", (rid,))
                if r["qty"] - r["closed_qty"] - done.get(r["id"], 0) > 0]
        if left:
            self.execute("UPDATE ReturnSession SET status='repairing',completed_at=NULL WHERE return_id=?", (rid,))
        else:
            self.execute("UPDATE ReturnSession SET status='closed',completed_at=datetime('now','localtime') "
                         "WHERE return_id=? AND status='repairing'", (rid,))
        return not left
    def require_sale(self, sale_id):
        if sale_id is None:
            return
        row = self.one("SELECT voided_at FROM Sale WHERE sale_id=?", (sale_id,))
        if row is None:
            raise NotFoundError("找不到銷售單編號")
        if row["voided_at"] is not None:
            raise ConflictError("此銷售單已作廢，不可填為原銷售單")
    def require_variant(self, vid):
        if self.one("SELECT 1 FROM Variant WHERE variant_id=?", (vid,)) is None:
            raise NotFoundError("找不到子產品")
    def update_item(self, sql, args):
        if self.execute(sql, args).rowcount == 0: raise NotFoundError("找不到退貨品項")
    def check_kind(self, rid):
        """單據種類與品項處理方式一致:返修單的品項全為 NULL,一般單全有處理方式。
        跨兩張表,不寫 trigger,所有會改到兩邊的寫入在同一交易內呼叫。"""
        bad = self.one("SELECT 1 FROM ReturnItem i JOIN ReturnSession s ON s.return_id=i.return_id "
                       "WHERE i.return_id=? AND (s.kind='repair') <> (i.disposition IS NULL) LIMIT 1", (rid,))
        if bad: raise ConflictError("退貨品項的處理方式與退貨單種類不一致")

class ReturnsService:
    def __init__(self, repository):
        self.repo = repository
    def create(self, employee, kind):
        cur = self.repo.execute("INSERT INTO ReturnSession(employee,kind) VALUES(?,?)", (employee,kind))
        return {"return_id": cur.lastrowid}
    def _item(self, rid, item_id):
        row = self.repo.one("SELECT * FROM ReturnItem WHERE return_id=? AND id=?", (rid,item_id))
        if row is None: raise NotFoundError("找不到退貨品項")
        return row
    def _sale_lines(self, session):
        sid, rid = session["sale_id"], session["return_id"]
        if sid is None: return []
        sale = self.repo.one("SELECT * FROM Sale WHERE sale_id=?", (sid,))
        lines = [dict(r) for r in self.repo.all("SELECT si.* FROM SaleItem si WHERE si.sale_id=? ORDER BY si.item_id", (sid,))]
        vids = [r["variant_id"] for r in lines]
        models = product_data.display_models_by_variant(self.repo.connection,vids)
        paid = allocate_paid(lines, sale["total"])
        used = self.repo.all(
            "SELECT i.sale_item_id,i.qty,"
            "CASE WHEN s.business_date IS NOT NULL THEN i.refund_approved ELSE i.refund_request END amount,s.return_id,s.kind "
            "FROM ReturnItem i JOIN ReturnSession s ON s.return_id=i.return_id "
            "WHERE s.sale_id=? AND s.return_id<>? AND s.status<>'cancelled' "
            "AND (i.disposition IS NULL OR i.disposition<>'reject')", (sid,rid))
        chosen = {r["sale_item_id"]: r["id"] for r in self.repo.all("SELECT id,sale_item_id FROM ReturnItem WHERE return_id=?", (rid,))}
        for row, amount in zip(lines, paid):
            taken = [u for u in used if u["sale_item_id"] == row["item_id"]]
            left_qty = row["qty"] - sum(u["qty"] for u in taken)
            # 返修占用額度，不算現金退款。合計後捨去零頭，單筆先退的一般退貨仍可用原四捨五入額。
            repair_qty = sum(u["qty"] for u in taken if u["kind"] == "repair")
            repair_share = amount * repair_qty // row["qty"]
            left_amount = amount - sum(u["amount"] or 0 for u in taken) - repair_share
            row.update(line_paid=amount, returnable_qty=max(0,left_qty), remaining_amount=max(0,left_amount),
                       refund_limit=max(0,left_amount), selected_item_id=chosen.get(row["item_id"]),
                       occupied_returns=sorted({u["return_id"] for u in taken}),
                       attributes={},attr_display=row["spec"],models=models.get(row["variant_id"],[]))
        return lines
    def _limit(self, session, item):
        if session["sale_id"] is None:
            price = self.repo.one("SELECT price FROM Variant WHERE variant_id=?", (item["variant_id"],))["price"]
            return None if price is None else price * item["qty"]
        line = next((r for r in self._sale_lines(session) if r["item_id"] == item["sale_item_id"]), None)
        if line is None: raise ConflictError("退貨品項不屬於原銷售單")
        if item["qty"] > line["returnable_qty"]:
            raise ConflictError(f"可退數量不足，已由退貨單 {line['occupied_returns']} 佔用")
        return refund_limit(line["line_paid"],line["qty"],line["returnable_qty"],line["remaining_amount"],item["qty"])
    def _check(self, rid, approved=False, require_amount=False, check_price=True):
        session = self.repo.session(rid)
        self.repo.check_kind(rid)
        items = self.repo.all("SELECT * FROM ReturnItem WHERE return_id=?", (rid,))
        total = 0
        for item in items:
            if (session["sale_id"] is None) != (item["sale_item_id"] is None):
                raise ConflictError("退貨品項與原銷售單不一致")
            if item["disposition"] == "reject": continue
            amount = item["refund_approved" if approved else "refund_request"]
            if session["kind"] == "normal" and require_amount and amount is None:
                raise ConflictError("退貨價格未填寫，請作廢後重新開單" if approved else "請填寫退貨價格")
            limit = self._limit(session,item) if session["sale_id"] is not None or check_price else None
            if session["kind"] == "normal" and amount is not None and limit is not None and amount > limit:
                raise ConflictError(f"退貨價格超過上限 {limit} 元")
            total += amount or 0
        if session["sale_id"] is not None:
            used = self.repo.one(
                "SELECT COALESCE(SUM(CASE WHEN s.business_date IS NOT NULL THEN i.refund_approved ELSE i.refund_request END),0) n "
                "FROM ReturnItem i JOIN ReturnSession s ON s.return_id=i.return_id "
                "WHERE s.sale_id=? AND s.return_id<>? AND s.status<>'cancelled' AND i.disposition<>'reject'",
                (session["sale_id"],rid))["n"]
            sale = self.repo.one("SELECT total,voided_at FROM Sale WHERE sale_id=?", (session["sale_id"],))
            if sale["voided_at"] is not None: raise ConflictError("原銷售單已作廢")
            if total + used > sale["total"]: raise ConflictError("累計退款超過原銷售單應收")
        return total
    def load_sale(self, rid, sale_id):
        session = self.repo.require_open(rid)
        if session["sale_id"] is not None or self.repo.one("SELECT 1 FROM ReturnItem WHERE return_id=?", (rid,)):
            raise ConflictError("請先清空品項再帶入銷售單")
        self.repo.require_sale(sale_id)
        sale = self.repo.one("SELECT member_id FROM Sale WHERE sale_id=?", (sale_id,))
        self.repo.execute("UPDATE ReturnSession SET sale_id=?,member_id=? WHERE return_id=?", (sale_id,sale["member_id"],rid))
        return {"ok": True}
    def pick(self, rid, sale_item_id, qty):
        session = self.repo.require_open(rid)
        if session["sale_id"] is None: raise ConflictError("請先帶入銷售單")
        line = next((r for r in self._sale_lines(session) if r["item_id"] == sale_item_id), None)
        if line is None: raise NotFoundError("找不到原銷售明細")
        item = {"variant_id":line["variant_id"],"sale_item_id":sale_item_id,"qty":qty}
        limit = self._limit(session,item)
        repair = session["kind"] == "repair"
        self.repo.execute(
            "INSERT INTO ReturnItem(return_id,variant_id,sale_item_id,qty,disposition,refund_request,name,spec) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (rid, line["variant_id"], sale_item_id, qty, None if repair else "restock", None if repair else limit,
             line["name"], line["spec"]))
        self._check(rid)
        return {"ok":True}
    def clear(self, rid):
        self.repo.require_open(rid)
        self.repo.execute("DELETE FROM ReturnItem WHERE return_id=?", (rid,))
        self.repo.execute("UPDATE ReturnSession SET sale_id=NULL,member_id=NULL WHERE return_id=?", (rid,))
        return {"ok":True}
    def set_member(self, rid, member_id):
        session = self.repo.require_open(rid)
        if session["sale_id"] is not None: raise ConflictError("帶單退貨不可修改會員")
        if member_id is not None and self.repo.one("SELECT 1 FROM Member WHERE member_id=? AND active=1", (member_id,)) is None:
            raise ConflictError("會員不存在或已停用")
        self.repo.execute("UPDATE ReturnSession SET member_id=? WHERE return_id=?", (member_id,rid))
        return {"ok":True}
    def set_refund(self, rid, item_id, amount, is_admin):
        session = self.repo.session(rid)
        if session is None: raise NotFoundError("找不到退貨單")
        if session["status"] == "pending" and not is_admin: raise ForbiddenError()
        if session["status"] not in ("open","pending"): raise ConflictError("退貨單已核准或作廢")
        if session["kind"] != "normal": raise ConflictError("返修單不退款")
        item = self._item(rid,item_id)
        pending = session["status"] == "pending"
        if pending and (item["refund_request"] is None or amount > item["refund_request"]):
            raise ConflictError("管理者只能調低申請金額")
        field = "refund_approved" if pending else "refund_request"
        self.repo.execute(f"UPDATE ReturnItem SET {field}=? WHERE id=?", (amount,item_id))
        self._check(rid,approved=pending,check_price=not pending)
        return {"ok":True}
    # 退貨頁只列最近 10 筆;更早的到紀錄查詢頁看
    def list(self):
        return [dict(r) for r in self.repo.all(
            "SELECT s.*,m.name member_name,"
            "(SELECT SUM(CASE WHEN i.disposition='reject' THEN 0 ELSE COALESCE(i.refund_approved,i.refund_request,0) END) "
            " FROM ReturnItem i WHERE i.return_id=s.return_id) request_total "
            "FROM ReturnSession s LEFT JOIN Member m ON m.member_id=s.member_id "
            "ORDER BY s.return_id DESC LIMIT 10")]
    # 紀錄查詢分兩區:一般退貨列所有狀態(含作廢,立帳短少時才查得到原因);返修退貨的返修中一律列出(不論日期),完成的依完成日期篩
    def history(self, filters, kind="normal"):
        if kind == "repair":
            suffix, args = date_sql(filters, "completed_at")
            rows = self.repo.all(f"SELECT return_id FROM ReturnSession WHERE {REPAIR_SQL} AND (status='repairing' OR "
                                 "(status='closed'" + suffix + ")) ORDER BY return_id DESC", args)
        else:
            # 返修單核准前(進行中/待核准)仍算一般退貨,核准後才移到返修區
            suffix, args = date_sql(filters, "COALESCE(business_date,approved_at,cancelled_at,submitted_at,started_at)")
            rows = self.repo.all(f"SELECT return_id FROM ReturnSession WHERE NOT "
                                 f"(status IN ('repairing','closed') AND {REPAIR_SQL})" + suffix + " ORDER BY return_id DESC", args)
        return self._details([r["return_id"] for r in rows])
    def detail(self, rid):
        if self.repo.session(rid) is None: raise NotFoundError("找不到退貨單")
        return self._details([rid])[0]
    # 多張單一次撈品項、屬性、返新數、標籤碼再分組,避免逐張查詢
    def _details(self, rids):
        if not rids: return []
        marks = ",".join("?" * len(rids))
        sessions = {r["return_id"]: r for r in self.repo.all(
            "SELECT s.*,m.name member_name FROM ReturnSession s LEFT JOIN Member m ON m.member_id=s.member_id "
            f"WHERE return_id IN ({marks})", rids)}
        all_rows = self.repo.all("SELECT ri.*,v.price FROM ReturnItem ri JOIN Variant v ON ri.variant_id=v.variant_id "
                                 f"WHERE ri.return_id IN ({marks}) ORDER BY ri.id", rids)
        vids = list(dict.fromkeys(r["variant_id"] for r in all_rows))
        models = product_data.display_models_by_variant(self.repo.connection, vids)
        codes = self.repo.label_codes(vids)
        done = stock_ledger.repaired_by_item(self.repo.connection, [r["id"] for r in all_rows])
        grouped = {rid: [] for rid in rids}
        for r in all_rows: grouped[r["return_id"]].append(r)
        out = [self._shape(sessions[rid], grouped[rid], models, done, codes) for rid in rids]
        for detail in out:
            session = sessions[detail["return_id"]]
            detail["approval_business_date"] = dayclose_service.current_business_date(self.repo.connection) if session["kind"] == "normal" else None
            detail["sale_lines"] = self._sale_lines(session)
            detail["sale"] = None if session["sale_id"] is None else dict(self.repo.one(
                "SELECT sale_id,ts,total,member_id FROM Sale WHERE sale_id=?", (session["sale_id"],)))
            detail["sale_refunded"] = self.repo.one(
                "SELECT COALESCE(SUM(refund_amount),0) n FROM ReturnSession WHERE sale_id=? AND return_id<>?",
                (session["sale_id"],session["return_id"]))["n"]
            for item in detail["items"]:
                try: item["refund_limit"] = self._limit(session,item)
                except ConflictError: item["refund_limit"] = 0
        return correction_service.attach(self.repo.connection, "return", out, "return_id")
    @staticmethod
    def _shape(session, rows, models, repaired, codes):
        items = [{"id": r["id"], "variant_id": r["variant_id"], "name": r["name"], "attributes": {},
                  "attr_display": r["spec"], "models": models.get(r["variant_id"], []), "qty": r["qty"], "sale_item_id": r["sale_item_id"], "reason": r["reason"],
                  "price": r["price"], "refund_request": r["refund_request"], "refund_approved": r["refund_approved"],
                  "disposition": r["disposition"], "closed_qty": r["closed_qty"], "closed_reason": r["closed_reason"],
                  "closed_at": r["closed_at"], "repaired_qty": repaired.get(r["id"], 0),
                  "label_barcode": codes.get(r["variant_id"])} for r in rows]
        return {**dict(session), "items": items}
    def scan(self, rid, vid, qty):
        session = self.repo.require_open(rid)
        if session["sale_id"] is not None: raise ConflictError("已帶入銷售單，不可掃描其他商品")
        self.repo.require_variant(vid)
        # 新品項依單據種類:返修單沒有個別處理方式,一般單預設加回庫存
        session = self.repo.session(rid)
        disp = None if session["kind"] == "repair" else "restock"
        name = self.repo.one(
            "SELECT p.name FROM Variant v JOIN Product p ON p.product_id=v.product_id WHERE v.variant_id=?", (vid,))["name"]
        spec = product_data.display_attrs(self.repo.connection, [vid]).get(vid, "")
        # 品名、規格存掃入當下的文字,同款再掃只加數量
        self.repo.execute("INSERT INTO ReturnItem(return_id,variant_id,qty,disposition,name,spec) VALUES(?,?,?,?,?,?) "
                          "ON CONFLICT(return_id,variant_id) WHERE sale_item_id IS NULL DO UPDATE SET qty=qty+excluded.qty",
                          (rid, vid, qty, disp, name, spec))
        self.repo.check_kind(rid)
        return {"qty": self.repo.one("SELECT qty FROM ReturnItem WHERE return_id=? AND variant_id=?", (rid, vid))["qty"]}
    def set_qty(self, rid, item_id, qty):
        self.repo.require_open(rid)
        self.repo.update_item("UPDATE ReturnItem SET qty=? WHERE return_id=? AND id=?", (qty, rid, item_id))
        # 數量減少後原金額可能超過新上限:清空讓店員重填,否則數量改不動;送出時會擋空白金額
        session = self.repo.session(rid)
        item = self.repo.one("SELECT * FROM ReturnItem WHERE id=?", (item_id,))
        limit = self._limit(session, item)
        if limit is not None and item["refund_request"] is not None and item["refund_request"] > limit:
            self.repo.execute("UPDATE ReturnItem SET refund_request=NULL WHERE id=?", (item_id,))
        self._check(rid)
        return {"ok": True}
    def set_reason(self, rid, item_id, reason):
        self.repo.require_open(rid)
        self.repo.update_item("UPDATE ReturnItem SET reason=? WHERE return_id=? AND id=?", (_clean(reason), rid, item_id))
        return {"ok": True}
    def remove_item(self, rid, item_id):
        self.repo.require_open(rid)
        self.repo.update_item("DELETE FROM ReturnItem WHERE return_id=? AND id=?", (rid, item_id))
        return {"ok": True}
    def close(self, rid):
        self.repo.require_open(rid)
        if self.repo.one("SELECT 1 FROM ReturnItem WHERE return_id=? LIMIT 1", (rid,)) is None:
            raise ConflictError("退貨單沒有品項，無法送出")
        self._check(rid,require_amount=True)
        self.repo.execute("UPDATE ReturnItem SET refund_approved=refund_request WHERE return_id=?", (rid,))
        self.repo.execute("UPDATE ReturnSession SET status='pending',submitted_at=datetime('now','localtime') WHERE return_id=?", (rid,))
        return {"ok": True}
    def set_disposition(self, rid, item_id, disposition):
        # 只改一般退貨的單一品項;整張單切換返修走 set_kind
        session = self.repo.require_pending(rid)
        if session["kind"] != "normal": raise ConflictError("返修單的品項不逐項選處理方式")
        self.repo.update_item("UPDATE ReturnItem SET disposition=? WHERE return_id=? AND id=?", (disposition, rid, item_id))
        self.repo.check_kind(rid)
        self._check(rid,approved=True,check_price=False)
        return {"ok": True}
    def set_kind(self, rid, kind):
        # 整張單切換:切返修時品項處理方式全部清空,切回一般時全部設回加回庫存;
        # 種類沒變就不動,重送不得蓋掉已選的不入庫／不同意
        session = self.repo.session(rid)
        if session is None: raise NotFoundError("找不到退貨單")
        # 送出後不可改種類:店員已退現金,改成返修會清掉金額而漏記退款
        if session["status"] == "pending": raise ConflictError("退貨單已送出，無法變更退貨種類")
        if session["status"] != "open": raise ConflictError("退貨單已核准或作廢")
        if session["kind"] == kind: return {"ok": True}
        self.repo.execute("UPDATE ReturnSession SET kind=? WHERE return_id=?", (kind, rid))
        self.repo.execute("UPDATE ReturnItem SET disposition=?,refund_request=NULL,refund_approved=NULL WHERE return_id=?",
                          (None if kind == "repair" else "restock", rid))
        self.repo.check_kind(rid)
        return {"ok": True}
    def approve(self, rid, kind, items, business_date=None):
        # 只有「加回庫存」的品項寫入庫存流水;不入庫與不同意只留在退貨單上
        session = self.repo.require_pending(rid)
        self.repo.check_kind(rid)
        # 確認框顯示的內容(種類、品項、數量、處理方式)必須等於資料庫現況;
        # 切換尚未讀回就拒絕,避免照未確認的內容入帳
        saved = {r["id"]: (r["qty"], r["disposition"], r["refund_approved"]) for r in self.repo.all(
            "SELECT id,qty,disposition,refund_approved FROM ReturnItem WHERE return_id=?", (rid,))}
        if session["kind"] != kind or saved != {it["item_id"]: (it["qty"], it["disposition"],it["refund"]) for it in items}:
            raise ConflictError("退貨單內容已變更，請重新確認後再核准")
        if session["kind"] == "repair":
            self._check(rid)
            # 返修品項等返新進貨或結案才完成,核准當下不動庫存
            self.repo.execute("UPDATE ReturnSession SET status='repairing',approved_at=datetime('now','localtime') "
                              "WHERE return_id=?", (rid,))
            return {"ok": True}
        if business_date != dayclose_service.current_business_date(self.repo.connection):
            raise ConflictError("退款帳日已變更，請重新確認後再核准")
        amount = self._check(rid,approved=True,require_amount=True,check_price=False)
        self.repo.execute("UPDATE ReturnSession SET status='closed',approved_at=datetime('now','localtime'),"
                          "refund_amount=?,business_date=? WHERE return_id=?", (amount,business_date,rid))
        for row in self.repo.all("SELECT id FROM ReturnItem WHERE return_id=? AND disposition='restock' ORDER BY id", (rid,)):
            stock_ledger.post(self.repo.connection, "return", row["id"])
        return {"ok": True}
    def cancel(self, rid, employee, is_admin):
        session = self.repo.session(rid)
        if session is None: raise NotFoundError("找不到退貨單")
        if session["status"] == "pending" and not is_admin: raise ForbiddenError()
        if self.repo.execute("UPDATE ReturnSession SET status='cancelled',cancelled_at=datetime('now','localtime'),"
                             "cancelled_by=? WHERE return_id=? AND status IN ('open','pending')",
                             (employee, rid)).rowcount == 0:
            raise ConflictError("退貨單已結案或已作廢，無法作廢")
        return {"ok": True}
    def repair_receive(self, rid, employee, items):
        self.repo.require(rid, "repairing", "退貨單不是返修中")
        for it in items:
            self.repo.repair_item(rid, it["item_id"])  # 須是本單的返修品項
            stock_ledger.post(self.repo.connection, "repair", it["item_id"], it["qty"], employee)
        return {"done": self.repo.refresh_completion(rid)}
    def close_item(self, rid, item_id, reason):
        self.repo.require(rid, "repairing", "退貨單不是返修中")
        row = self.repo.repair_item(rid, item_id)
        left = row["qty"] - row["closed_qty"] - self.repo.repaired(rid).get(item_id, 0)
        if left <= 0: raise ConflictError("此品項已處理完畢")
        self.repo.execute("UPDATE ReturnItem SET closed_qty=closed_qty+?,closed_reason=?,closed_at=datetime('now','localtime') "
                          "WHERE return_id=? AND id=?", (left, reason.strip(), rid, item_id))
        return {"done": self.repo.refresh_completion(rid)}
    def reopen_item(self, rid, item_id):
        session = self.repo.session(rid)
        if session is None: raise NotFoundError("找不到退貨單")
        if session["status"] not in ("repairing", "closed"): raise ConflictError("退貨單不是返修單")
        if self.repo.repair_item(rid, item_id)["closed_qty"] == 0: raise ConflictError("此品項沒有結案")
        self.repo.execute("UPDATE ReturnItem SET closed_qty=0,closed_reason=NULL,closed_at=NULL WHERE return_id=? AND id=?", (rid, item_id))
        self.repo.refresh_completion(rid)
        return {"ok": True}
    def pending_count(self):
        return {"count": self.repo.one("SELECT COUNT(*) AS n FROM ReturnSession WHERE status='pending'")["n"]}

READ_ACTIONS = {"returns.list", "returns.history", "returns.detail", "returns.pending_count"}
ADMIN_ONLY = {"returns.set_disposition", "returns.approve", "returns.pending_count", "returns.close_item", "returns.reopen_item"}

class ReturnsFacade(BaseFacade):
    ACTIONS = {"returns.create", "returns.list", "returns.history", "returns.detail",
               "returns.scan", "returns.set_qty", "returns.load_sale", "returns.pick", "returns.clear", "returns.set_refund", "returns.set_member", "returns.set_reason", "returns.remove_item",
               "returns.close", "returns.set_disposition", "returns.set_kind", "returns.approve",
               "returns.cancel", "returns.pending_count", "returns.repair_receive", "returns.close_item", "returns.reopen_item"}
    ERROR_MESSAGE = "不支援的退貨操作"
    def __init__(self, db_path, session=None):
        super().__init__(db_path)
        self.session = session
    def _is_admin(self): return self.session is not None and self.session.is_admin()
    def _prepare_payload(self, action, payload):
        if action in ADMIN_ONLY and not self._is_admin():
            raise ForbiddenError()
        _validate(action, payload)
        if action == "returns.history":
            payload = {**payload, "kind": payload.get("kind", "normal")}
        return payload
    def _dispatch(self, action, payload, conn):
        # 狀態與庫存異動在同一交易，避免核准與修改同時執行。
        if action not in READ_ACTIONS:
            conn.execute("BEGIN IMMEDIATE")
        s = ReturnsService(ReturnsRepository(conn))
        p = payload
        if action == "returns.create": return s.create(p["employee"],p["kind"])
        if action == "returns.list": return s.list()
        if action == "returns.history":
            return s.history(date_range(p), p["kind"])
        if action == "returns.detail": return s.detail(p["return_id"])
        if action == "returns.scan": return s.scan(p["return_id"], p["variant_id"], p["qty"])
        if action == "returns.set_qty": return s.set_qty(p["return_id"], p["item_id"], p["qty"])
        if action == "returns.load_sale": return s.load_sale(p["return_id"],p["sale_id"])
        if action == "returns.pick": return s.pick(p["return_id"],p["sale_item_id"],p["qty"])
        if action == "returns.clear": return s.clear(p["return_id"])
        if action == "returns.set_refund": return s.set_refund(p["return_id"],p["item_id"],p["amount"],self._is_admin())
        if action == "returns.set_member": return s.set_member(p["return_id"],p["member_id"])
        if action == "returns.set_kind": return s.set_kind(p["return_id"],p["kind"])
        if action == "returns.set_reason": return s.set_reason(p["return_id"], p["item_id"], p["reason"])
        if action == "returns.remove_item": return s.remove_item(p["return_id"], p["item_id"])
        if action == "returns.close": return s.close(p["return_id"])
        if action == "returns.cancel": return s.cancel(p["return_id"], p["employee"], self._is_admin())
        if action == "returns.repair_receive": return s.repair_receive(p["return_id"], p["employee"], p["items"])
        # 管理者動作在交易內再確認一次身分(確認視窗期間可能已閒置登出)
        if not self._is_admin(): raise ForbiddenError()
        if action == "returns.set_disposition": return s.set_disposition(p["return_id"], p["item_id"], p["disposition"])
        if action == "returns.approve": return s.approve(p["return_id"], p["kind"], p["items"],p.get("business_date"))
        if action == "returns.close_item": return s.close_item(p["return_id"], p["item_id"], p["reason"])
        if action == "returns.reopen_item": return s.reopen_item(p["return_id"], p["item_id"])
        return s.pending_count()
