from collections.abc import Mapping

from lib.application import BaseFacade, BaseRepository
from lib.application_errors import ConflictError, NotFoundError, ValidationError
from lib.db import in_clause, next_sort
from lib.normalize import normalize_display, normalize_key
from lib.product_rules import (allow_keys as _allow, is_int as _is_int,
                               has_store_barcode_prefix, next_store_barcode,
                               parse_store_barcode, ensure_store_codes_for_shared)
from lib import price_fill, product_data


def _update_by_id(conn, table, id_col, item_id, fields):
    if fields:
        conn.execute(f"UPDATE {table} SET " + ",".join(f"{key}=?" for key in fields) +
                     f" WHERE {id_col}=?", (*fields.values(), item_id))


def _mapping(value, name):
    if not isinstance(value, Mapping):
        raise ValidationError(f"{name} 格式不正確")
    return value


def _int_list(value, name):
    if not isinstance(value, list) or any(not _is_int(item) for item in value):
        raise ValidationError(f"{name} 格式不正確")


def _validate_barcode(value):
    value = _mapping(value, "條碼")
    _allow(value, {"barcode", "source"})
    if value.get("barcode") is not None and not isinstance(value["barcode"], str):
        raise ValidationError("條碼格式不正確")
    if "source" in value and not isinstance(value["source"], str):
        raise ValidationError("條碼來源格式不正確")


def _validate_variant(value):
    value = _mapping(value, "子產品")
    _allow(value, {"attributes", "price", "active", "model_ids", "barcodes"})
    if "attributes" in value: _mapping(value["attributes"], "規格")
    if value.get("price") is not None and (not _is_int(value["price"]) or value["price"] < 0): raise ValidationError("售價須為 0 以上的整數")
    if value.get("active") is not None and not _is_int(value["active"]): raise ValidationError("啟用狀態格式不正確")
    if "model_ids" in value: _int_list(value["model_ids"], "型號")
    if "barcodes" in value:
        if not isinstance(value["barcodes"], list): raise ValidationError("條碼清單格式不正確")
        for item in value["barcodes"]: _validate_barcode(item)


def _validate_editor_fields(value):
    value = _mapping(value, "更新欄位")
    _allow(value, {"attributes", "price"})
    if "attributes" in value: _mapping(value["attributes"], "規格")
    if value.get("price") is not None and (not _is_int(value["price"]) or value["price"] < 0):
        raise ValidationError("售價須為 0 以上的整數")


def _validate_draft(value):
    value = _mapping(value, "子產品")
    _allow(value, {"draft_id", "attributes", "price", "active", "model_ids", "barcodes"})
    if value.get("draft_id") is not None and not isinstance(value["draft_id"], str):
        raise ValidationError("draft_id 格式不正確")
    if "attributes" in value: _mapping(value["attributes"], "規格")
    if value.get("price") is not None and (not _is_int(value["price"]) or value["price"] < 0): raise ValidationError("售價須為 0 以上的整數")
    if value.get("active") is not None and not _is_int(value["active"]): raise ValidationError("啟用狀態格式不正確")
    if "model_ids" in value: _int_list(value["model_ids"], "型號")
    if "barcodes" in value:
        if not isinstance(value["barcodes"], list): raise ValidationError("條碼清單格式不正確")
        for item in value["barcodes"]: _validate_barcode(item)


def _validate_action_payload(action, payload):
    id_actions={"products.update","products.delete","variants.update","variants.set_models","variants.update_details","variants.delete","variants.activate"}
    if action in ("variants.issues","variants.price_list"):
        _allow(payload,set())
        return
    if action=="variants.price_save":
        _allow(payload,{"changes"})
        price_fill.validate_changes(payload.get("changes"))
        return
    if action in ("variants.batch_create", "variants.batch_precheck"):
        _allow(payload,{"product_id","drafts"})
        if not _is_int(payload.get("product_id")):raise ValidationError("商品識別碼格式不正確")
        if not isinstance(payload.get("drafts"),list) or not payload["drafts"]:raise ValidationError("尚未加入任何子產品")
        for item in payload["drafts"]:_validate_draft(item)
        return
    if action=="variants.field_usage":
        _allow(payload,{"category_id","field_id","brand_id","product_id"})
        if not _is_int(payload.get("category_id")) or not _is_int(payload.get("field_id")):raise ValidationError("識別碼格式不正確")
        # 候選前排範圍:未提供或 None 表示不指定(退回種類次數)
        for key in ("brand_id","product_id"):
            if payload.get(key) is not None and not _is_int(payload[key]):raise ValidationError("識別碼格式不正確")
        return
    if action=="variants.model_usage":
        _allow(payload,{"category_id","brand_id","product_id"})
        if not _is_int(payload.get("category_id")):raise ValidationError("識別碼格式不正確")
        for key in ("brand_id","product_id"):
            if payload.get(key) is not None and not _is_int(payload[key]):raise ValidationError("識別碼格式不正確")
        return
    if action=="variants.update_editor":
        _allow(payload,{"id","fields","model_ids","deleted_barcodes","factory_barcodes","store_barcode_count"})
        if not _is_int(payload.get("id")):raise ValidationError("識別碼格式不正確")
        _validate_editor_fields(payload.get("fields",{}))
        _int_list(payload.get("model_ids",[]),"型號")
        for key in ("deleted_barcodes","factory_barcodes"):
            codes=payload.get(key,[])
            if not isinstance(codes,list) or any(not isinstance(code,str) for code in codes):
                raise ValidationError("條碼清單格式不正確")
            if key=="factory_barcodes" and any(not code.strip() for code in codes):
                raise ValidationError("原廠條碼不可空白")
        count=payload.get("store_barcode_count",0)
        if not _is_int(count) or count < 0:raise ValidationError("自取碼數量格式不正確")
        return
    if action=="products.create":
        _allow(payload,{"name","category_id","brand_id","brand_name","note","variants"})
        if not isinstance(payload.get("name"),str) or not _is_int(payload.get("category_id")):raise ValidationError("商品資料格式不正確")
        if payload.get("brand_id") is not None and not _is_int(payload["brand_id"]):raise ValidationError("廠牌格式不正確")
        if payload.get("brand_name") is not None and not isinstance(payload["brand_name"],str):raise ValidationError("廠牌名稱格式不正確")
        if payload.get("note") is not None and not isinstance(payload["note"],str):raise ValidationError("備註格式不正確")
        if not isinstance(payload.get("variants",[]),list):raise ValidationError("子產品清單格式不正確")
        for item in payload.get("variants",[]):_validate_variant(item)
    elif action in ("products.list","catalog.list"):
        allowed={"q","category_id","brand_id","model_id"}|({"include_inactive","pending"} if action=="catalog.list" else set());_allow(payload,allowed)
        if not isinstance(payload.get("q",""),str):raise ValidationError("查詢字串格式不正確")
        for key in ("category_id","brand_id","model_id"):
            if payload.get(key) is not None and not _is_int(payload[key]):raise ValidationError("篩選條件格式不正確")
        for key in ("include_inactive","pending"):
            if key in payload and not isinstance(payload[key],bool):raise ValidationError("篩選格式不正確")
    elif action in id_actions:
        allowed={"id"}
        if action in ("products.update","variants.update","variants.update_details"):allowed.add("fields")
        if action in ("variants.set_models","variants.update_details"):allowed.add("model_ids")
        _allow(payload,allowed)
        if not _is_int(payload.get("id")):raise ValidationError("識別碼格式不正確")
        if "fields" in payload:
            fields=_mapping(payload["fields"],"更新欄位")
            if action=="products.update":
                _allow(fields,{"name","category_id","brand_id","brand_name","note","active"})
                if fields.get("name") is not None and not isinstance(fields["name"],str):raise ValidationError("商品名稱格式不正確")
                for key in ("category_id","brand_id","active"):
                    if fields.get(key) is not None and not _is_int(fields[key]):raise ValidationError(f"{key} 格式不正確")
                if fields.get("brand_name") is not None and not isinstance(fields["brand_name"],str):raise ValidationError("廠牌名稱格式不正確")
                if fields.get("note") is not None and not isinstance(fields["note"],str):raise ValidationError("備註格式不正確")
            else:_validate_variant(fields)
        if "model_ids" in payload:_int_list(payload["model_ids"],"型號")
    elif action=="variants.create":
        _allow(payload,{"product_id","fields"})
        if not _is_int(payload.get("product_id")):raise ValidationError("商品識別碼格式不正確")
        _validate_variant(payload.get("fields"))
    else:
        _allow(payload,{"code"})
        if not isinstance(payload.get("code"),str):raise ValidationError("條碼格式不正確")


class ProductRepository(BaseRepository):
    def require_active_category(self, category_id):
        row = self.one("SELECT active FROM Category WHERE category_id=?", (category_id,))
        if row is None or not row["active"]:
            raise ValidationError("商品種類不存在或已停用")

    def require_brand(self, brand_id):
        if brand_id is None:
            return
        if self.one("SELECT 1 FROM Brand WHERE brand_id=?", (brand_id,)) is None:
            raise ValidationError("廠牌不存在")

    def require_variant(self, variant_id):
        if self.one("SELECT 1 FROM Variant WHERE variant_id=?", (variant_id,)) is None:
            raise NotFoundError("找不到子產品")

    def require_product(self, product_id):
        if self.one("SELECT 1 FROM Product WHERE product_id=?", (product_id,)) is None:
            raise NotFoundError("找不到商品")


class ProductService:
    def __init__(self, repository):
        self.repo = repository

    def _resolve_brand(self, category_id, brand_id, brand_name):
        """廠牌解析:brand_name(inline)以 normalize_key 比對既有,同名沿用,否則建立;
        回傳最終 brand_id。呼叫端另建 BrandCategory 關聯。"""
        if brand_name is not None and brand_name.strip():
            key = normalize_key(brand_name)
            for r in self.repo.all("SELECT brand_id,name FROM Brand"):
                if normalize_key(r["name"]) == key:
                    return r["brand_id"]
            cur = self.repo.execute("INSERT INTO Brand(name,sort) VALUES(?,?)",
                                    (normalize_display(brand_name), next_sort(self.repo.connection, "Brand")))
            return cur.lastrowid
        self.repo.require_brand(brand_id)
        return brand_id

    def _same_category_name_exists(self, category_id, name, exclude_pid=None):
        key = normalize_key(name)
        sql = "SELECT product_id,name FROM Product WHERE category_id=?"
        args = [category_id]
        if exclude_pid is not None:
            sql += " AND product_id<>?"; args.append(exclude_pid)
        return any(normalize_key(r["name"]) == key for r in self.repo.all(sql, args))

    def create(self, payload):
        self.repo.require_active_category(payload["category_id"])
        brand_id = self._resolve_brand(payload["category_id"], payload.get("brand_id"),
                                       payload.get("brand_name"))
        if self._same_category_name_exists(payload["category_id"], payload["name"]):
            raise ConflictError("此種類已有同名產品")
        cur = self.repo.execute(
            "INSERT INTO Product(name,category_id,brand_id,note) VALUES(?,?,?,?)",
            (payload["name"], payload["category_id"], brand_id, payload.get("note")))
        if brand_id is not None:
            self.repo.execute("INSERT OR IGNORE INTO BrandCategory(brand_id,category_id) VALUES(?,?)",
                              (brand_id, payload["category_id"]))
        variant_ids = []
        for variant in payload.get("variants", []):
            variant_ids.append(self._create_variant(cur.lastrowid, payload["category_id"], variant)[0])
        return {"product_id": cur.lastrowid, "variant_ids": variant_ids}

    def _create_variant(self, product_id, category_id, payload):
        cur = self.repo.execute("INSERT INTO Variant(product_id,price) VALUES(?,?)",
                                (product_id, payload.get("price")))
        vid = cur.lastrowid
        product_data.set_variant_attributes(self.repo.connection, vid, category_id, payload.get("attributes", {}))
        product_data.set_variant_models(self.repo.connection, vid, payload.get("model_ids", []))
        codes = []
        for barcode in payload.get("barcodes", []):
            codes.append(self._add_barcode(vid, barcode)["barcode"])
        for row in self.repo.all("SELECT barcode FROM Barcode WHERE variant_id=? AND source='factory'", (vid,)):
            created = ensure_store_codes_for_shared(self.repo.connection, row["barcode"])
            codes.extend(code for owner, code in created if owner == vid)
        return vid, codes

    def add_variant(self, product_id, payload):
        row = self.repo.one("SELECT category_id,active FROM Product WHERE product_id=?", (product_id,))
        if row is None:
            raise NotFoundError("找不到商品")
        # 子產品建立要求 Category 與 Product 皆 active
        if not row["active"]:
            raise ValidationError("產品已停用，不可新增子產品")
        self.repo.require_active_category(row["category_id"])
        vid, codes = self._create_variant(product_id, row["category_id"], payload)
        return {"variant_id": vid, "barcodes": codes}

    def _add_barcode(self, variant_id, payload):
        self.repo.require_variant(variant_id)
        code = payload.get("barcode")
        if has_store_barcode_prefix(code):
            raise ValidationError("TL 開頭條碼僅供系統自動產生")
        source = payload.get("source", "store")
        if code:
            if self.repo.one("SELECT 1 FROM Barcode WHERE barcode=? AND variant_id=?", (code, variant_id)):
                raise ConflictError("此條碼已在此子產品")
            if self.repo.one("SELECT 1 FROM Barcode WHERE barcode=? AND (source='store' OR ?='store')", (code, source)):
                raise ConflictError("此條碼已存在")
        else:
            code = next_store_barcode(self.repo.connection)
            source = "store"
        self.repo.execute("INSERT INTO Barcode(barcode,variant_id,source) VALUES(?,?,?)",
                          (code, variant_id, source))
        return {"barcode": code}

    def scan(self, code):
        # 自取碼先驗檢查碼：掃錯或打錯一位時明確回報格式錯誤，
        # 不要拿錯碼去查資料庫而回報成「查無此條碼」，避免誤判為商品未建檔。
        if has_store_barcode_prefix(code) and parse_store_barcode(code) is None:
            raise ValidationError("自取碼格式不正確")
        rows = self.repo.all(
            "SELECT DISTINCT v.variant_id,v.product_id,v.price price,p.name,"
            "CASE WHEN EXISTS(SELECT 1 FROM VariantIssue vi WHERE vi.variant_id=v.variant_id "
            "AND vi.issue_type='duplicate_signature') THEN 'issue' "
            "WHEN EXISTS(SELECT 1 FROM VariantIssue vi WHERE vi.variant_id=v.variant_id) "
            "AND NOT (COALESCE(c.active,1) AND p.active AND v.active) THEN 'issue' "
            "WHEN NOT (COALESCE(c.active,1) AND p.active AND v.active) THEN 'inactive' ELSE 'active' END status,"
            "(SELECT MIN(barcode) FROM Barcode WHERE variant_id=v.variant_id AND source='store') store_barcode,"
            "(SELECT MIN(barcode) FROM Barcode WHERE variant_id=v.variant_id AND source='factory') factory_barcode "
            "FROM Barcode b "
            "JOIN Variant v ON b.variant_id=v.variant_id JOIN Product p ON v.product_id=p.product_id "
            "LEFT JOIN Category c ON p.category_id=c.category_id "
            "WHERE b.barcode=? ORDER BY p.name,v.variant_id", (code,))
        if not rows:
            raise NotFoundError("找不到此條碼")
        ids = [r["variant_id"] for r in rows]
        attrs = product_data.attrs_by_variant(self.repo.connection, ids)
        display = product_data.display_attrs(self.repo.connection, ids)
        models = product_data.display_models_by_variant(self.repo.connection, ids)
        return {"matches": [{"variant_id": row["variant_id"], "product_id": row["product_id"], "name": row["name"],
                "attributes": attrs.get(row["variant_id"], {}), "attr_display": display.get(row["variant_id"], ""),
                "models": models.get(row["variant_id"], []),
                "price": row["price"], "stock": product_data.stock_of(self.repo.connection, row["variant_id"]),
                "status": row["status"], "store_barcode": row["store_barcode"],
                "label_barcode": row["store_barcode"] if row["store_barcode"] is not None else row["factory_barcode"]}
                for row in rows]}

    def search(self, payload):
        sql = ("SELECT v.variant_id,p.name,v.price price,"
               "c.name category_name,b.name brand_name FROM Variant v "
               "JOIN Product p ON v.product_id=p.product_id LEFT JOIN Category c ON p.category_id=c.category_id "
               "LEFT JOIN Brand b ON p.brand_id=b.brand_id "
               "WHERE p.active=1 AND v.active=1 AND (c.active=1 OR c.category_id IS NULL)")
        args = []
        for key, column in (("category_id", "p.category_id"), ("brand_id", "p.brand_id")):
            if payload.get(key) is not None:
                sql += f" AND {column}=?"; args.append(payload[key])
        if payload.get("model_id") is not None:
            sql += " AND v.variant_id IN (SELECT variant_id FROM VariantModel WHERE model_id=?)"
            args.append(payload["model_id"])
        rows = self.repo.all(sql + " ORDER BY v.variant_id", args)
        attrs = product_data.attrs_by_variant(self.repo.connection, [r["variant_id"] for r in rows])
        query = payload.get("q", "").lower()
        if query:
            rows = [r for r in rows if query in (r["name"] or "").lower() or
                    any(query in str(v).lower() for v in attrs.get(r["variant_id"], {}).values())]
        rows = rows[:100]; vids = [r["variant_id"] for r in rows]
        models = product_data.display_models_by_variant(self.repo.connection, vids)
        display = product_data.display_attrs(self.repo.connection, vids)
        from lib.db import stock_map
        stocks = stock_map(self.repo.connection, vids)
        codes = {}
        if vids:
            codes = {r["variant_id"]: r["label_barcode"] for r in self.repo.all(
                "SELECT variant_id,COALESCE(MIN(CASE WHEN source='store' THEN barcode END),"
                "MIN(CASE WHEN source='factory' THEN barcode END)) label_barcode "
                f"FROM Barcode WHERE variant_id IN ({in_clause(vids)}) GROUP BY variant_id", vids)}
        return [{"variant_id": r["variant_id"], "name": r["name"],
                 "attributes": attrs.get(r["variant_id"], {}), "attr_display": display.get(r["variant_id"], ""),
                 "price": r["price"], "category_name": r["category_name"], "brand_name": r["brand_name"],
                 "label_barcode": codes.get(r["variant_id"]),
                 "models": models.get(r["variant_id"], []), "stock": stocks.get(r["variant_id"], 0)} for r in rows]

    def catalog(self, payload):
        data = product_data.catalog(self.repo.connection, payload.get("include_inactive", False),
                                    payload.get("category_id"), payload.get("brand_id"), payload.get("model_id"),
                                    pending=payload.get("pending", False))
        return product_data.filter_catalog(data, payload.get("q", ""))

    def update_product(self, pid, fields):
        self.repo.require_product(pid)
        row = self.repo.one("SELECT category_id FROM Product WHERE product_id=?", (pid,))
        fields = dict(fields)
        category_id = fields.get("category_id") if fields.get("category_id") is not None else row["category_id"]
        if fields.get("category_id") is not None: self.repo.require_active_category(fields["category_id"])
        # 廠牌 inline 新增(brand_name)或指定 brand_id
        brand_name = fields.pop("brand_name", None)
        if brand_name is not None or "brand_id" in fields:
            brand_id = self._resolve_brand(category_id, fields.get("brand_id"), brand_name)
            fields["brand_id"] = brand_id
            if brand_id is not None and category_id is not None:
                self.repo.execute("INSERT OR IGNORE INTO BrandCategory(brand_id,category_id) VALUES(?,?)",
                                  (brand_id, category_id))
        if fields.get("name") is not None and category_id is not None:
            if self._same_category_name_exists(category_id, fields["name"], exclude_pid=pid):
                raise ConflictError("此種類已有同名產品")
        _update_by_id(self.repo.connection, "Product", "product_id", pid, fields)
        if fields.get("category_id") is not None and fields["category_id"] != row["category_id"]:
            # 規格欄隸屬種類:已填原種類規格的產品改種類會留下不相容的值,擋下而不自動清掉
            ids = [r[0] for r in self.repo.all("SELECT variant_id FROM Variant WHERE product_id=?", (pid,))]
            try:
                product_data.check_variant_attributes(self.repo.connection, ids)
            except ValidationError:
                raise ConflictError("此產品的子產品已填有原種類的規格，無法變更種類") from None
        return {"ok": True}

    def update_variant(self, vid, fields, model_ids=None):
        self.repo.require_variant(vid)
        row = self.repo.one("SELECT p.category_id FROM Variant v JOIN Product p ON v.product_id=p.product_id WHERE v.variant_id=?", (vid,))
        fields = dict(fields); marker = "attributes" in fields; attrs = fields.pop("attributes", None)
        # 修改前是否為待處理筆(僅對既有問題筆重驗,不新標記正常子產品)
        had_issues = self.repo.one("SELECT 1 FROM VariantIssue WHERE variant_id=?", (vid,)) is not None
        activating = fields.get("active") == 1
        conn = self.repo.connection
        feature_id = self._feature_field_id(row["category_id"])
        before = product_data.variant_signature(conn, vid, feature_id)
        _update_by_id(conn, "Variant", "variant_id", vid, fields)
        if marker: product_data.set_variant_attributes(conn, vid, row["category_id"], attrs)
        if model_ids is not None: product_data.set_variant_models(conn, vid, model_ids)
        after = product_data.variant_signature(conn, vid, feature_id)
        # 規格有變才比對:改成和同商品另一筆完全相同的規格一律拒絕(比照批次新增的簽章)
        if after != before:
            for other in self.repo.all(
                    "SELECT variant_id FROM Variant WHERE product_id=(SELECT product_id FROM Variant "
                    "WHERE variant_id=?) AND variant_id<>?", (vid, vid)):
                if product_data.variant_signature(conn, other["variant_id"], feature_id) == after:
                    raise ConflictError("同商品已有相同規格的款式，無法儲存")
        related = self.repo.all(
            "SELECT DISTINCT variant_id FROM VariantIssue WHERE issue_type='duplicate_signature' "
            "AND related_variant_id=? AND variant_id<>?", (vid, vid)) if after != before else []
        if had_issues or related:
            from lib.variant_issue_service import VariantIssueService
            issues = VariantIssueService(conn)
            for other in related:
                issues.revalidate(other["variant_id"])
        if had_issues:
            state = issues.revalidate(vid)
            # 待處理筆改由完整驗證把關啟用:仍有問題不得啟用(繞過雙擊/行內編輯亦擋)
            if activating and state["issues"]:
                raise ValidationError("子產品仍有待處理問題，無法啟用", details=state["issues"])
        return {"ok": True}

    def update_variant_editor(self, payload):
        vid = payload["id"]
        self.repo.require_variant(vid)
        row = self.repo.one(
            "SELECT p.category_id FROM Variant v JOIN Product p ON v.product_id=p.product_id "
            "WHERE v.variant_id=?", (vid,))
        attributes = payload.get("fields", {}).get("attributes", {})
        self._ensure_editor_options(row["category_id"], attributes)
        self.update_variant(vid, payload.get("fields", {}), payload.get("model_ids", []))
        for code in payload.get("deleted_barcodes", []):
            if self.repo.execute(
                    "DELETE FROM Barcode WHERE barcode=? AND variant_id=?", (code, vid)).rowcount == 0:
                raise NotFoundError("找不到此條碼")
        for code in payload.get("factory_barcodes", []):
            self._add_barcode(vid, {"barcode": code, "source": "factory"})
        store_barcodes = []
        for _ in range(payload.get("store_barcode_count", 0)):
            store_barcodes.append(self._add_barcode(
                vid, {"source": "store"})["barcode"])
        for row in self.repo.all("SELECT barcode FROM Barcode WHERE variant_id=? AND source='factory'", (vid,)):
            created = ensure_store_codes_for_shared(self.repo.connection, row["barcode"])
            store_barcodes.extend(code for owner, code in created if owner == vid)
        return {"ok": True, "store_barcodes": store_barcodes}

    def _feature_field_id(self, category_id):
        for r in self.repo.all(
                "SELECT f.field_id,f.name FROM AttributeField f "
                "WHERE f.category_id=? ORDER BY f.field_id",
                (category_id,)):
            if normalize_key(r["name"]) == product_data.FEATURE_FIELD_KEY:
                return r["field_id"]
        return None

    def _ensure_editor_options(self, category_id, attributes):
        """編輯器輸入的選項:正規化後找得到既有選項就沿用既有值(停用者不碰,
        交給 set_variant_attributes 擋新增停用值);找不到才新建。"""
        conn = self.repo.connection
        for name, raw in list((attributes or {}).items()):
            field = product_data._resolve_field(conn, name, category_id)
            if field is None or field["field_type"] not in ("select", "multi", "tags"):
                continue
            values = raw if isinstance(raw, (list, tuple)) else [raw]
            values = dict.fromkeys(
                normalize_display(str(item)) for item in values if str(item).strip())
            canonical = []
            for value in values:
                existing = product_data.find_option(conn, field["field_id"], value)
                if existing is None:
                    self.repo.execute(
                        "INSERT INTO AttributeOption(field_id,value,sort) VALUES(?,?,?)",
                        (field["field_id"], value, next_sort(
                            conn, "AttributeOption", "field_id=?", (field["field_id"],))))
                    canonical.append(value)
                else:
                    canonical.append(existing["value"])
            canonical = list(dict.fromkeys(canonical))
            attributes[name] = canonical if isinstance(raw, (list, tuple)) else canonical[0] if canonical else raw

    def activate_variant(self, vid):
        self.repo.require_variant(vid)
        from lib.variant_issue_service import VariantIssueService
        return VariantIssueService(self.repo.connection).activate(vid)

    def list_issues(self):
        from lib.variant_issue_service import VariantIssueService
        return VariantIssueService(self.repo.connection).summary()

    def _require_deletable(self, vids, subject):
        if product_data.has_records(self.repo.connection, vids):
            raise ConflictError(f"{subject}已有交易紀錄，無法刪除")
        # 進行中或已作廢的盤點單、退貨單仍保留這筆款式的明細,刪了單據就對不到商品
        marks = in_clause(vids)
        for table, label in (("StocktakeItem", "盤點單"), ("ReturnItem", "退貨單")):
            if self.repo.one(f"SELECT 1 FROM {table} WHERE variant_id IN ({marks}) LIMIT 1", vids):
                raise ConflictError(f"{subject}已列在{label}中，無法刪除，請改用停用")

    def _delete_variant_rows(self, vids):
        """刪款式本身與附屬資料;待處理標記一併清掉,被它標成重複的其他款式重新驗證。"""
        conn = self.repo.connection
        marks = in_clause(vids)
        touched = {r["option_id"] for r in self.repo.all(
            f"SELECT DISTINCT option_id FROM VariantAttribute WHERE variant_id IN ({marks}) AND option_id IS NOT NULL", vids)}
        related = {r["variant_id"] for r in self.repo.all(
            f"SELECT variant_id FROM VariantIssue WHERE related_variant_id IN ({marks})", vids)} - set(vids)
        self.repo.execute(f"DELETE FROM VariantIssue WHERE variant_id IN ({marks}) OR related_variant_id IN ({marks})",
                          (*vids, *vids))
        for table in ("VariantAttribute", "VariantModel", "Barcode", "Variant"):
            self.repo.execute(f"DELETE FROM {table} WHERE variant_id IN ({marks})", vids)
        product_data.cleanup_unused_options(conn, touched)
        if related:
            from lib.variant_issue_service import VariantIssueService
            service = VariantIssueService(conn)
            for other in sorted(related):
                service.revalidate(other)

    def delete_variant(self, vid):
        self.repo.require_variant(vid)
        self._require_deletable([vid], "子產品")
        self._delete_variant_rows([vid])
        return {"ok": True}

    def delete_product(self, pid):
        self.repo.require_product(pid)
        vids = [r["variant_id"] for r in self.repo.all("SELECT variant_id FROM Variant WHERE product_id=?", (pid,))]
        if vids:
            self._require_deletable(vids, "商品")
            self._delete_variant_rows(vids)
        self.repo.execute("DELETE FROM Product WHERE product_id=?", (pid,))
        return {"ok": True}


class ProductFacade(BaseFacade):
    ACTIONS = {"products.create", "products.list", "catalog.list", "products.update", "products.delete",
               "variants.create", "variants.update", "variants.set_models", "variants.update_details", "variants.update_editor", "variants.delete",
               "variants.batch_create", "variants.batch_precheck", "variants.field_usage", "variants.model_usage", "variants.activate", "variants.issues",
               "variants.price_list", "variants.price_save", "barcodes.scan"}

    ERROR_MESSAGE = "不支援的商品操作"

    def _prepare_payload(self, action, payload):
        _validate_action_payload(action, payload)
        if action == "variants.update_editor":
            return {**payload, "factory_barcodes": [
                code.strip() for code in payload.get("factory_barcodes", [])]}
        return payload

    def _dispatch(self, action, payload, connection):
        s = ProductService(ProductRepository(connection))
        if action == "products.create": return s.create(payload)
        if action == "products.list": return s.search(payload)
        if action == "catalog.list": return s.catalog(payload)
        if action == "products.update": return s.update_product(payload["id"], payload.get("fields", {}))
        if action == "products.delete": return s.delete_product(payload["id"])
        if action == "variants.create": return s.add_variant(payload["product_id"], payload.get("fields", payload))
        if action == "variants.update": return s.update_variant(payload["id"], payload.get("fields", {}))
        if action == "variants.set_models": return s.update_variant(payload["id"], {}, payload.get("model_ids", []))
        if action == "variants.update_details": return s.update_variant(payload["id"], payload.get("fields", {}), payload.get("model_ids", []))
        if action == "variants.update_editor": return s.update_variant_editor(payload)
        if action == "variants.delete": return s.delete_variant(payload["id"])
        if action == "variants.activate": return s.activate_variant(payload["id"])
        if action == "variants.issues": return s.list_issues()
        if action == "variants.price_list": return price_fill.list_price_rows(connection)
        if action == "variants.price_save": return price_fill.save_prices(s, connection, payload["changes"])
        if action == "variants.batch_create":
            from lib.variant_batch_service import VariantBatchService
            return VariantBatchService(connection).batch_create(payload)
        if action == "variants.batch_precheck":
            from lib.variant_batch_service import VariantBatchService
            return VariantBatchService(connection).precheck(payload)
        if action == "variants.field_usage":
            return product_data.option_usage_in_category(
                connection, payload["field_id"], payload["category_id"],
                brand_id=payload.get("brand_id"), product_id=payload.get("product_id"))
        if action == "variants.model_usage":
            return product_data.model_usage_in_category(
                connection, payload["category_id"],
                brand_id=payload.get("brand_id"), product_id=payload.get("product_id"))
        if action == "barcodes.scan": return s.scan(payload["code"])
