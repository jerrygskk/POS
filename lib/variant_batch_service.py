"""子產品批次建立。

單一 transaction 內:重新驗證全部 draft → 必填／model_mode／條碼檢查 →
C 規則重複判定(批內互查＋對 DB)→ 建新選項(等於停用選項者列為錯誤,不重新啟用)→
建 Variant/VariantAttribute/VariantModel/Barcode → 需要時配自取碼。
任一 draft 有誤即整批 raise;交易由呼叫端 rollback(含自取碼計數器與選項回復)。
"""

from lib.application_errors import NotFoundError, ValidationError
from lib.db import next_sort
from lib.normalize import normalize_display, normalize_key
from lib.product_data import FEATURE_FIELD_KEY, check_variant_attributes, find_option, variant_signature
from lib.product_rules import has_store_barcode_prefix, next_store_barcode, ensure_store_codes_for_shared


def _err(code, message, field_id=None, related_variant_id=None, related_draft_id=None):
    return {
        "code": code,
        "field_id": field_id,
        "message": message,
        "related_variant_id": related_variant_id,
        "related_draft_id": related_draft_id,
    }


class VariantBatchService:
    def __init__(self, connection):
        self.conn = connection

    # ---- 前置查詢 ----

    def _require_product(self, product_id):
        row = self.conn.execute(
            "SELECT p.category_id, p.active p_active, c.active c_active "
            "FROM Product p LEFT JOIN Category c ON p.category_id=c.category_id "
            "WHERE p.product_id=?", (product_id,)).fetchone()
        if row is None:
            raise NotFoundError("找不到商品")
        if not row["p_active"]:
            raise ValidationError("產品已停用，不可新增子產品")
        if row["category_id"] is None or not row["c_active"]:
            raise ValidationError("商品種類不存在或已停用")
        return row["category_id"]

    def _writable_fields(self, category_id):
        """該種類可輸入的模板欄位(f.active=1)。回 {正規化欄名: row}。"""
        out = {}
        for r in self.conn.execute(
                "SELECT f.field_id, f.name, f.field_type, f.required "
                "FROM AttributeField f WHERE f.category_id=? AND f.active=1",
                (category_id,)):
            out[normalize_key(r["name"])] = r
        return out

    def _feature_field_id(self, category_id):
        """本種類的特性詞條欄。每個種類各自一份同名欄,不可跨種類取用。"""
        for row in self.conn.execute(
                "SELECT f.field_id, f.name FROM AttributeField f "
                "WHERE f.category_id=? AND f.active=1 ORDER BY f.field_id",
                (category_id,)):
            if normalize_key(row["name"]) == FEATURE_FIELD_KEY:
                return row["field_id"]
        return None

    # ---- 選項解析(沿用既有 / 新建;停用同名回傳 None 由呼叫端列錯) ----

    def _resolve_option(self, field_id, value, created, dry=False):
        key = normalize_key(value)
        option = find_option(self.conn, field_id, value)
        if option is not None:
            return option["option_id"] if option["active"] else None
        if dry:
            return ("new", key)
        sort = next_sort(self.conn, "AttributeOption", "field_id=?", (field_id,))
        cur = self.conn.execute(
            "INSERT INTO AttributeOption(field_id,value,sort) VALUES(?,?,?)",
            (field_id, normalize_display(value), sort))
        created.add(cur.lastrowid)
        return cur.lastrowid

    # ---- 單筆 draft 解析 ----

    def _resolve_draft(self, draft, category_id, writable, feature_id,
                       model_mode, created, dry=False):
        errors = []             # 全部錯誤(嚴格批次用)
        hard = []               # 結構性錯誤(容錯建立仍須拒絕,非 VariantIssue 可表達)
        attrs_out = []          # [(field_id, "option"/"text", value)]
        sig = set()             # 正式規格簽章元素(不含特性詞條)
        provided = set()        # 已填欄位 field_id(必填檢查用)
        missing_field_ids = []  # 缺必填欄位 field_id(容錯建立寫 missing_required)
        attributes = draft.get("attributes") or {}

        def fail_hard(code, message, field_id=None):
            error = _err(code, message, field_id=field_id)
            errors.append(error)
            hard.append(error)

        for name, raw in attributes.items():
            key = normalize_key(name)
            if feature_id is not None and key == FEATURE_FIELD_KEY:
                fid, ftype, is_feature = feature_id, "tags", True
            elif key in writable:
                f = writable[key]
                fid, ftype, is_feature = f["field_id"], f["field_type"], False
            else:
                fail_hard("unknown_field", f"規格欄「{name}」不存在或未套用於此種類")
                continue
            if ftype == "text":
                text = normalize_display(str(raw)) if raw is not None else ""
                if not text:
                    continue
                attrs_out.append((fid, "text", text))
                provided.add(fid)
                if not is_feature:
                    sig.add((fid, "t", text))
                continue
            values = raw if isinstance(raw, (list, tuple)) else [raw]
            # 既有值要先以原字串比對，才不會誤掛舊資料中的全形或空白別名。
            values = [str(v) for v in values if str(v).strip()]
            values = list(dict.fromkeys(values))
            if not values:
                continue
            if ftype == "select" and len(values) != 1:
                # 輸入的不同寫法若對到同一值仍算單選；舊資料若精確對到不同 ID 則不能合併。
                identities = set()
                for value in values:
                    option = find_option(self.conn, fid, value)
                    identities.add(option["option_id"] if option else ("new", normalize_key(value)))
                if len(identities) != 1:
                    fail_hard("select_multi_value", f"規格欄「{name}」僅能選一個值", fid)
                    continue
                values = values[:1]
            provided.add(fid)
            seen_options = set()
            for v in values:
                oid = self._resolve_option(fid, v, created, dry=dry)
                if oid is None:
                    fail_hard("option_inactive", f"選項「{v}」已停用", fid)
                    continue
                if oid in seen_options:
                    continue
                seen_options.add(oid)
                attrs_out.append((fid, "option", oid))
                if not is_feature:
                    sig.add((fid, "o", oid))
        # 必填檢查(required=1 的可輸入欄)——軟性:容錯建立以 missing_required 記錄
        for f in writable.values():
            if f["required"] and f["field_id"] not in provided:
                errors.append(_err("missing_required", f"「{f['name']}」未填",
                                   field_id=f["field_id"]))
                missing_field_ids.append(f["field_id"])
        # 適用型號
        model_ids = list(dict.fromkeys(draft.get("model_ids") or []))
        for mid in model_ids:
            if self.conn.execute("SELECT 1 FROM PhoneModel WHERE model_id=?",
                                 (mid,)).fetchone() is None:
                fail_hard("model_not_found", f"型號(id={mid})不存在")
        model_required_missing = model_mode == "required" and not model_ids
        if model_required_missing:
            errors.append(_err("missing_models", "需指定型號"))
        for mid in model_ids:
            sig.add(("m", mid))
        # 條碼
        barcodes = []
        seen_codes = set()
        for bc in draft.get("barcodes") or []:
            code = bc.get("barcode")
            code = code.strip() if isinstance(code, str) else code
            source = bc.get("source") or ("factory" if code else "store")
            if has_store_barcode_prefix(code):
                fail_hard("store_prefix_barcode", "TL 不得作為自訂開頭條碼")
                continue
            if code:
                if code in seen_codes:
                    errors.append(_err("repeated_barcode", f"條碼重複「{code}」"))
                    continue
                seen_codes.add(code)
            barcodes.append({"barcode": code or None, "source": source})
        # 每筆至少要有一組條碼:沒有廠商條碼就得配自取碼。軟性錯誤——
        # 批次建立是全有全無,等於擋住;容錯建立(匯入舊資料)不受影響。
        if not barcodes:
            errors.append(_err("missing_barcode", "需填條碼或配自取碼"))
        price = draft.get("price")
        active = 1 if draft.get("active", 1) else 0
        return {
            "draft_id": draft.get("draft_id"),
            "attrs": attrs_out, "model_ids": model_ids, "barcodes": barcodes,
            "price": price, "active": active,
            "signature": frozenset(sig), "errors": errors, "notices": [],
            "structural_errors": hard,
            "missing_field_ids": missing_field_ids,
            "model_required_missing": model_required_missing,
        }

    # ---- 對 DB 既有子產品簽章 ----

    def _existing_signatures(self, product_id, feature_id):
        """回傳 {簽章: variant_id}。含停用欄位值(正式規格皆納入,特性詞條除外)。"""
        vids = [r["variant_id"] for r in self.conn.execute(
            "SELECT variant_id FROM Variant WHERE product_id=?", (product_id,))]
        out = {}
        for vid in vids:
            out[variant_signature(self.conn, vid, feature_id)] = vid
        return out

    # ---- 共用驗證 / 解析 ----

    def _validate_batch(self, payload, dry):
        product_id = payload["product_id"]
        drafts = payload["drafts"]
        if not drafts:
            raise ValidationError("尚未加入任何子產品")
        category_id = self._require_product(product_id)
        writable = self._writable_fields(category_id)
        feature_id = self._feature_field_id(category_id)
        model_mode = self.conn.execute(
            "SELECT model_mode FROM Category WHERE category_id=?",
            (category_id,)).fetchone()["model_mode"]
        created = set()
        resolved = [self._resolve_draft(d, category_id, writable, feature_id,
                                        model_mode, created, dry=dry)
                    for d in drafts]

        first_seen = {}
        for idx, r in enumerate(resolved):
            sig = r["signature"]
            if sig in first_seen:
                first_idx, first_draft_id = first_seen[sig]
                r["errors"].append(_err(
                    "duplicate_signature", f"與第 {first_idx + 1} 筆子產品規格重複",
                    related_draft_id=first_draft_id))
            else:
                first_seen[sig] = (idx, r["draft_id"])

        existing = self._existing_signatures(product_id, feature_id)
        for r in resolved:
            variant_id = existing.get(r["signature"])
            if variant_id is not None:
                r["errors"].append(_err(
                    "duplicate_signature", "與既有子產品規格重複",
                    related_variant_id=variant_id))

        batch_count = {}
        batch_store = set()
        for r in resolved:
            for bc in r["barcodes"]:
                code = bc["barcode"]
                if code:
                    batch_count[code] = batch_count.get(code, 0) + 1
                    if bc["source"] == "store":
                        batch_store.add(code)
        for r in resolved:
            for bc in r["barcodes"]:
                code = bc["barcode"]
                if not code:
                    continue
                owners = self.conn.execute(
                    "SELECT variant_id,source FROM Barcode WHERE barcode=?", (code,)).fetchall()
                if (any(owner["source"] == "store" for owner in owners)
                        or (bc["source"] == "store" and owners)
                        or (code in batch_store and batch_count[code] >= 2)):
                    r["errors"].append(_err(
                        "duplicate_barcode", "此條碼已存在",
                        related_variant_id=owners[0]["variant_id"] if owners else None))
                elif (batch_count[code] >= 2 or owners) and not r["notices"]:
                    r["notices"].append({"code": "shared_barcode", "message": "(已重複)"})
        return resolved, {"created": created,
                          "category_id": category_id, "feature_id": feature_id}

    # ---- 主流程 ----

    def precheck(self, payload):
        resolved, _ = self._validate_batch(payload, dry=True)
        results = []
        for i, r in enumerate(resolved):
            duplicate = next((error for error in r["errors"]
                              if error["code"] == "duplicate_signature"
                              and error.get("related_variant_id") is not None), None)
            results.append({"index": i, "draft_id": r["draft_id"],
                            "errors": r["errors"], "notices": r["notices"],
                            "existing_duplicate": duplicate is not None,
                            "related_variant_id": duplicate and duplicate["related_variant_id"]})
        return {"product_id": payload["product_id"], "results": results,
                "summary": {"total": len(results),
                            "invalid": sum(1 for result in results if result["errors"]),
                            "existing_duplicates": sum(
                                1 for result in results if result["existing_duplicate"])}}

    def batch_create(self, payload):
        product_id = payload["product_id"]
        resolved, ctx = self._validate_batch(payload, dry=False)

        errors = [{"index": i, "draft_id": r["draft_id"], "errors": r["errors"]}
                  for i, r in enumerate(resolved) if r["errors"]]
        if errors:
            raise ValidationError("部分子產品資料有誤，請修正後再送出", details=errors)

        # 全數通過:寫入
        results = []
        for r in resolved:
            cur = self.conn.execute(
                "INSERT INTO Variant(product_id,price,active) VALUES(?,?,?)",
                (product_id, r["price"], r["active"]))
            vid = cur.lastrowid
            for fid, kind, val in r["attrs"]:
                if kind == "option":
                    self.conn.execute(
                        "INSERT INTO VariantAttribute(variant_id,field_id,option_id) "
                        "VALUES(?,?,?)", (vid, fid, val))
                else:
                    self.conn.execute(
                        "INSERT INTO VariantAttribute(variant_id,field_id,text_value) "
                        "VALUES(?,?,?)", (vid, fid, val))
            for mid in r["model_ids"]:
                self.conn.execute(
                    "INSERT OR IGNORE INTO VariantModel(variant_id,model_id) VALUES(?,?)",
                    (vid, mid))
            codes = []
            for bc in r["barcodes"]:
                code = bc["barcode"] or next_store_barcode(self.conn)
                self.conn.execute(
                    "INSERT INTO Barcode(barcode,variant_id,source) VALUES(?,?,?)",
                    (code, vid, bc["source"]))
                codes.append({"barcode": code, "source": bc["source"]})
            results.append({"draft_id": r["draft_id"], "variant_id": vid,
                            "barcodes": codes})

        check_variant_attributes(self.conn, [r["variant_id"] for r in results])
        self._ensure_shared_codes(resolved, results)
        return {"product_id": product_id, "results": results,
                "created_option_ids": sorted(ctx["created"])}

    # ---- 容錯建立(供未來匯入等入口;批次建立維持嚴格全有全無) ----

    def tolerant_create(self, payload):
        """問題子產品照建但停用並逐問題寫 VariantIssue;正常筆維持啟用。
        僅容忍兩種業務問題(missing_required/duplicate_signature);
        結構性錯誤(未知欄、select 多值、型號不存在、TL 條碼)仍整批拒絕。"""
        product_id = payload["product_id"]
        resolved, ctx = self._validate_batch(payload, dry=False)
        hard = [{"index": i, "draft_id": r["draft_id"], "errors": r["structural_errors"]}
                for i, r in enumerate(resolved) if r["structural_errors"]]
        if hard:
            raise ValidationError("部分資料結構有誤，無法建立", details=hard)

        sig_owner = dict(self._existing_signatures(product_id, ctx["feature_id"]))
        collisions = [{"index": i, "draft_id": r["draft_id"], "errors": [e for e in r["errors"]
                       if e["code"] == "duplicate_barcode"]} for i, r in enumerate(resolved)
                      if any(e["code"] == "duplicate_barcode" for e in r["errors"])]
        if collisions:
            raise ValidationError("部分子產品資料有誤，請修正後再送出", details=collisions)
        results = []
        for r in resolved:
            issues = []                 # [(issue_type, field_id, source_value, related_variant_id)]
            for fid in r["missing_field_ids"]:
                issues.append(("missing_required", fid, None, None))
            if r["model_required_missing"]:
                issues.append(("missing_required", None, "適用型號", None))
            vid = self.conn.execute(
                "INSERT INTO Variant(product_id,price,active) VALUES(?,?,1)",
                (product_id, r["price"])).lastrowid
            for fid, kind, val in r["attrs"]:
                if kind == "option":
                    self.conn.execute(
                        "INSERT INTO VariantAttribute(variant_id,field_id,option_id) VALUES(?,?,?)",
                        (vid, fid, val))
                else:
                    self.conn.execute(
                        "INSERT INTO VariantAttribute(variant_id,field_id,text_value) VALUES(?,?,?)",
                        (vid, fid, val))
            for mid in r["model_ids"]:
                self.conn.execute(
                    "INSERT OR IGNORE INTO VariantModel(variant_id,model_id) VALUES(?,?)", (vid, mid))
            sig = r["signature"]
            if sig in sig_owner:
                issues.append(("duplicate_signature", None, None, sig_owner[sig]))
            else:
                sig_owner[sig] = vid
            codes = []
            for bc in r["barcodes"]:
                code = bc["barcode"]
                if code is not None and self.conn.execute(
                        "SELECT 1 FROM Barcode WHERE barcode=? AND variant_id=?", (code, vid)).fetchone():
                    continue
                code = code or next_store_barcode(self.conn)
                self.conn.execute(
                    "INSERT INTO Barcode(barcode,variant_id,source) VALUES(?,?,?)",
                    (code, vid, bc["source"]))
                codes.append({"barcode": code, "source": bc["source"]})
            if issues:
                self.conn.execute("UPDATE Variant SET active=0 WHERE variant_id=?", (vid,))
                for t, fid, sv, rel in issues:
                    self.conn.execute(
                        "INSERT INTO VariantIssue(variant_id,issue_type,field_id,source_value,related_variant_id) "
                        "VALUES(?,?,?,?,?)", (vid, t, fid, sv, rel))
            elif not r["active"]:
                self.conn.execute("UPDATE Variant SET active=0 WHERE variant_id=?", (vid,))
            results.append({"draft_id": r["draft_id"], "variant_id": vid,
                            "issue_count": len(issues), "barcodes": codes})
        check_variant_attributes(self.conn, [r["variant_id"] for r in results])
        self._ensure_shared_codes(resolved, results)
        return {"product_id": product_id, "results": results,
                "created_option_ids": sorted(ctx["created"])}

    def _ensure_shared_codes(self, resolved, results):
        codes = dict.fromkeys(bc["barcode"] for r in resolved for bc in r["barcodes"]
                              if bc["barcode"] and bc["source"] == "factory")
        by_id = {r["variant_id"]: r for r in results}
        for code in codes:
            for vid, store in ensure_store_codes_for_shared(self.conn, code):
                if vid in by_id:
                    by_id[vid]["barcodes"].append({"barcode": store, "source": "store"})
