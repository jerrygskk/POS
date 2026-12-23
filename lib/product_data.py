from lib.application_errors import ConflictError, ValidationError
from lib.db import in_clause, next_sort, stock_map
from lib.normalize import normalize_key
from lib import product_rules
from lib.product_rules import FIELD_TYPES

FEATURE_FIELD_KEY = normalize_key("特性詞條")  # 每個種類各自一份的詞條欄


def variant_signature(conn, variant_id, feature_id):
    """正式規格（排除特性詞條）與適用型號的持久化簽章。"""
    signature = set()
    for row in conn.execute(
            "SELECT field_id, option_id, text_value FROM VariantAttribute "
            "WHERE variant_id=?", (variant_id,)):
        if feature_id is not None and row["field_id"] == feature_id:
            continue
        if row["option_id"] is not None:
            signature.add((row["field_id"], "o", row["option_id"]))
        elif (row["text_value"] or "").strip():
            signature.add((row["field_id"], "t", row["text_value"]))
    for row in conn.execute(
            "SELECT model_id FROM VariantModel WHERE variant_id=?", (variant_id,)):
        signature.add(("m", row["model_id"]))
    return frozenset(signature)


def set_variant_models(conn, variant_id, model_ids):
    try:
        conn.execute("DELETE FROM VariantModel WHERE variant_id=?", (variant_id,))
        for model_id in dict.fromkeys(model_ids):
            conn.execute("INSERT OR IGNORE INTO VariantModel(variant_id,model_id) VALUES(?,?)",
                         (variant_id, model_id))
    except Exception as exc:
        raise ValidationError("型號不存在") from exc


def _model_links_by_variant(conn, ids):
    out = {}
    if not ids: return out
    qs = in_clause(ids)
    for r in conn.execute(
            "SELECT vm.variant_id,m.model_id,COALESCE(NULLIF(m.alias,''),m.name) name "
            "FROM VariantModel vm JOIN PhoneModel m ON vm.model_id=m.model_id "
            f"WHERE vm.variant_id IN ({qs}) ORDER BY m.sort,m.model_id", ids):
        out.setdefault(r["variant_id"], []).append((r["model_id"], r["name"]))
    return out


def models_by_variant(conn, ids):
    return {vid: [name for _, name in links]
            for vid, links in _model_links_by_variant(conn, ids).items()}


def display_models_by_variant(conn, ids):
    """畫面要顯示的適用機型:種類設為不使用機型時一律空白,VariantModel 資料不動。"""
    models = models_by_variant(conn, ids)
    if not models: return models
    used = {r["variant_id"] for r in conn.execute(
        "SELECT v.variant_id FROM Variant v JOIN Product p ON v.product_id=p.product_id "
        "JOIN Category c ON p.category_id=c.category_id "
        f"WHERE c.model_mode='required' AND v.variant_id IN ({in_clause(ids)})", ids)}
    return {vid: names for vid, names in models.items() if vid in used}


def _empty(v):
    if v is None or v == "": return True
    if isinstance(v, (list, tuple)): return not any(str(x).strip() for x in v)
    return not str(v).strip()


def _resolve_field(conn, name, category_id):
    """依欄名解析欄位:須為該種類已綁定且啟用的模板欄位。

    特性詞條每個種類各自一份(同名不同 field_id),故不做跨種類的名稱退路——
    退路會把詞條寫進別的種類那一份。"""
    field = conn.execute(
        "SELECT f.field_id,f.field_type FROM AttributeField f "
        "WHERE f.name=? AND f.active=1 AND f.category_id=? LIMIT 1",
        (name, category_id)).fetchone()
    return field


def find_option(conn, field_id, value, prefer=()):
    """依批次新增同一套正規化(normalize_key:大小寫／全半形／空白)找既有選項,含停用者。

    舊資料可能同時有 Blue 與 BLUE,不可無聲改掛:字串完全相同者優先,其次是款式
    原本就引用的(prefer),再其次啟用中的,最後才是編號最小的停用選項。"""
    key = normalize_key(value)
    rows = [row for row in conn.execute(
        "SELECT option_id,value,active FROM AttributeOption WHERE field_id=? ORDER BY option_id",
        (field_id,)) if normalize_key(row["value"]) == key]
    if not rows:
        return None
    prefer = set(prefer or ())
    exact = [row for row in rows if row["value"] == value]
    for group in (exact, rows):
        for test in (lambda r: r["option_id"] in prefer, lambda r: r["active"], lambda r: True):
            for row in group:
                if test(row):
                    return row
    return None


def cleanup_unused_options(conn, option_ids):
    """硬刪使用數已歸零且非任何種類模板預設值的選項(連同 OptionModel)。

    傳入候選 option_id 集合(通常為剛因子產品修改/刪除而被移除引用者);
    逐一檢查:仍被任何 VariantAttribute 引用者跳過;被任何
    AttributeField.default_option_id 引用者跳過;其餘硬刪。回傳實際刪除的 id 清單。"""
    deleted = []
    for oid in {o for o in (option_ids or ()) if o is not None}:
        if conn.execute("SELECT 1 FROM VariantAttribute WHERE option_id=? LIMIT 1",
                        (oid,)).fetchone():
            continue
        if conn.execute("SELECT 1 FROM AttributeField WHERE default_option_id=? LIMIT 1",
                        (oid,)).fetchone():
            continue
        conn.execute("DELETE FROM OptionModel WHERE option_id=?", (oid,))
        conn.execute("DELETE FROM AttributeOption WHERE option_id=?", (oid,))
        deleted.append(oid)
    return deleted


def set_variant_attributes(conn, vid, category_id, attributes):
    """寫入子產品規格值。讀取修改前現值逐值比較——
    原已存在的停用選項可保留或移除,不得新增停用選項值(新建亦不得直接指定停用值)。
    停用/未綁定欄位的既有值原樣保留,不由本次覆寫刪除。"""
    # 修改前現值:逐欄 option_id 集合(供停用值差異驗證);另收集全部舊引用選項,
    # 供覆寫後清理使用數歸零的孤兒選項。
    prev = {}
    prev_option_ids = set()
    for r in conn.execute(
            "SELECT field_id, option_id FROM VariantAttribute "
            "WHERE variant_id=? AND option_id IS NOT NULL", (vid,)):
        prev.setdefault(r["field_id"], set()).add(r["option_id"])
        prev_option_ids.add(r["option_id"])
    # 本次可覆寫的欄位=該種類啟用中的模板欄位(+特性詞條);其餘欄位既有值保留
    editable = {r[0] for r in conn.execute(
        "SELECT f.field_id FROM AttributeField f WHERE f.category_id=? AND f.active=1",
        (category_id,))}
    if editable:
        qs = in_clause(list(editable))
        conn.execute(f"DELETE FROM VariantAttribute WHERE variant_id=? AND field_id IN ({qs})",
                     (vid, *editable))
    for name, value in (attributes or {}).items():
        if _empty(value): continue
        field = _resolve_field(conn, name, category_id)
        if field is None: raise ValidationError(f"規格欄「{name}」不存在或未套用於此種類")
        fid, kind = field["field_id"], field["field_type"]
        if fid not in editable:
            # 特性詞條等未在 editable 名單者,先清本欄既有值再寫入
            conn.execute("DELETE FROM VariantAttribute WHERE variant_id=? AND field_id=?", (vid, fid))
        values = value if isinstance(value, (list, tuple)) else [value]
        values = list(dict.fromkeys(str(x).strip() for x in values if str(x).strip()))
        if kind == "text":
            conn.execute("INSERT INTO VariantAttribute(variant_id,field_id,text_value) VALUES(?,?,?)", (vid, fid, str(value)))
            continue
        if kind == "select" and len(values) != 1: raise ValidationError(f"規格欄「{name}」格式不正確")
        original = prev.get(fid, set())
        for val in values:
            row = find_option(conn, fid, val, original)
            if row is None and kind == "tags":
                conn.execute("INSERT OR IGNORE INTO AttributeOption(field_id,value,sort) VALUES(?,?,?)",
                             (fid, val, next_sort(conn, "AttributeOption", "field_id=?", (fid,))))
                row = find_option(conn, fid, val)
            if row is None: raise ValidationError(f"規格欄「{name}」查無選項「{val}」")
            oid = row["option_id"]
            # 停用選項僅允許沿用既有值,不得新增
            if not row["active"] and oid not in original:
                raise ValidationError(f"規格欄「{name}」的選項「{val}」已停用，不可指定")
            conn.execute("INSERT INTO VariantAttribute(variant_id,field_id,option_id) VALUES(?,?,?)", (vid, fid, oid))
    check_variant_attributes(conn, [vid])
    # 覆寫後清理:舊引用中已無任何子產品使用者硬刪(default 引用除外)
    cleanup_unused_options(conn, prev_option_ids)


def check_variant_attributes(conn, variant_ids):
    """規格值的跨表一致性檢查(資料庫只擋得住單筆規則,這幾條由此處集中把關)。

    ①規格欄屬於商品目前的種類 ②欄型別與值型別對應(text 存文字,其餘存選項)
    ③select 只能一個值。寫規格值、產品改種類都要在同一交易內呼叫。"""
    ids = [v for v in dict.fromkeys(variant_ids or ()) if v is not None]
    if not ids:
        return
    base = ("FROM VariantAttribute va JOIN AttributeField f ON f.field_id=va.field_id "
            "JOIN Variant v ON v.variant_id=va.variant_id JOIN Product p ON p.product_id=v.product_id "
            f"WHERE va.variant_id IN ({in_clause(ids)})")
    row = conn.execute(f"SELECT f.name {base} AND f.category_id IS NOT p.category_id LIMIT 1", ids).fetchone()
    if row:
        raise ValidationError(f"規格欄「{row[0]}」不屬於此商品的種類")
    row = conn.execute(f"SELECT f.name {base} AND (f.field_type='text') <> (va.text_value IS NOT NULL) "
                       "LIMIT 1", ids).fetchone()
    if row:
        raise ValidationError(f"規格欄「{row[0]}」的值與欄位型態不符")
    row = conn.execute(f"SELECT f.name {base} AND f.field_type IN ('select','text') "
                       "GROUP BY va.variant_id, va.field_id HAVING COUNT(*)>1 LIMIT 1", ids).fetchone()
    if row:
        raise ValidationError(f"規格欄「{row[0]}」只能填一個值")


def check_field_name(conn, category_id, name, exclude_field_id=None):
    """同種類規格欄名不可重複:以 normalize_key 比對(全半形、大小寫、空白),型別不同也算重複,
    因為前端以欄名當 attributes 的鍵。不同種類同名合法。"""
    key = normalize_key(name)
    for row in conn.execute("SELECT field_id, name FROM AttributeField WHERE category_id=?", (category_id,)):
        if row["field_id"] != exclude_field_id and normalize_key(row["name"]) == key:
            raise ConflictError(f"此種類已有同名規格「{row['name']}」")


def attr_rows(conn, ids):
    if not ids: return []
    qs=in_clause(ids)
    return conn.execute(
        "SELECT va.variant_id,f.name field_name,f.field_type,o.value option_value,va.text_value "
        "FROM VariantAttribute va JOIN AttributeField f ON va.field_id=f.field_id "
        "JOIN Variant v ON va.variant_id=v.variant_id JOIN Product p ON v.product_id=p.product_id "
        "LEFT JOIN AttributeOption o ON va.option_id=o.option_id "
        f"WHERE va.variant_id IN ({qs}) ORDER BY va.variant_id,f.sort,f.field_id,o.sort,o.option_id", ids).fetchall()


def attrs_by_variant(conn, ids):
    out={}
    for r in attr_rows(conn,ids):
        d=out.setdefault(r["variant_id"],{})
        if r["field_type"] in ("multi","tags"): d.setdefault(r["field_name"],[]).append(r["option_value"])
        else: d[r["field_name"]]=r["option_value"] if r["option_value"] is not None else r["text_value"]
    return out


def display_attrs(conn, ids):
    acc={}
    for r in attr_rows(conn,ids):
        fields=acc.setdefault(r["variant_id"],[]); kind=r["field_type"]
        if kind in ("multi","tags"):
            if fields and fields[-1][0]==r["field_name"]: fields[-1][2].append(r["option_value"])
            else: fields.append([r["field_name"],kind,[r["option_value"]]])
        else: fields.append([r["field_name"],kind,r["option_value"] if r["option_value"] is not None else r["text_value"]])
    return {vid:"｜".join(("+" if k=="multi" else ", ").join(v) if k in ("multi","tags") else str(v) for _,k,v in fields) for vid,fields in acc.items()}


def variant_sort_keys(conn, ids):
    keys={vid:[0,0,[],[]] for vid in ids}
    if not ids:return {}
    qs=in_clause(ids)
    for r in conn.execute(
        "SELECT va.variant_id,f.field_type,f.sort fsort,f.field_id,o.sort osort,o.option_id,o.value oval "
        "FROM VariantAttribute va JOIN AttributeField f ON va.field_id=f.field_id "
        "JOIN Variant v ON va.variant_id=v.variant_id JOIN Product p ON v.product_id=p.product_id "
        "LEFT JOIN AttributeOption o ON va.option_id=o.option_id "
        f"WHERE va.variant_id IN ({qs}) ORDER BY va.variant_id,f.sort,f.field_id,o.sort,o.option_id", ids):
        k=keys[r["variant_id"]]
        if r["field_type"]=="tags":
            if r["oval"]=="抗AR":k[1]=1
            if r["osort"] is not None:k[3].append((r["fsort"] or 0,r["field_id"],r["osort"],r["option_id"]))
        else:
            if r["field_type"]=="multi":k[0]+=1
            if r["osort"] is not None:k[2].append((r["fsort"] or 0,r["field_id"],r["osort"],r["option_id"]))
    return {vid:(k[0],k[1],tuple(k[2]),tuple(k[3])) for vid,k in keys.items()}


def _option_scope_counts(conn, field_id, column, value):
    """回傳 {option_id: 次數}:該欄位選項在指定範圍(廠牌或產品)內的使用子產品數。"""
    rows = conn.execute(
        "SELECT va.option_id, COUNT(DISTINCT va.variant_id) c "
        "FROM VariantAttribute va "
        "JOIN Variant v ON v.variant_id=va.variant_id "
        "JOIN Product p ON p.product_id=v.product_id "
        "WHERE va.field_id=? AND p." + column + "=? AND va.option_id IS NOT NULL "
        "GROUP BY va.option_id", (field_id, value)).fetchall()
    return {r["option_id"]: r["c"] for r in rows}


def option_usage_in_category(conn, field_id, category_id, brand_id=None,
                             product_id=None):
    """回傳指定欄位在指定種類內各選項的使用次數排序清單。
    可重用:特性詞條選取器與後續規格候選選單皆走「該種類用過的值優先＋搜尋全部」。
    使用次數=該種類內以此選項為值的子產品數。
    排序:使用次數多→少、既有 sort、選項值、option_id(穩定)。含停用選項(帶 active)。

    前排範圍(lead)採三層退路:該廠牌用過 → 該產品用過 → 都沒有則不指定,
    由前端沿用種類次數前幾名。理由:廠牌能區隔各家專屬款式(如 SolidX 只有一家有);
    廠牌欄為空的商品(無品牌皮套)退回產品仍能收斂;全新產品第一筆才無歷史可用。
    固定次序的值(PINNED_OPTION_VALUES)一律列入前排且次序寫死。"""
    rows = conn.execute(
        "SELECT o.option_id, o.value, o.active, o.sort, "
        "COUNT(DISTINCT va.variant_id) usage_count "
        "FROM AttributeOption o "
        "LEFT JOIN VariantAttribute va ON va.option_id=o.option_id "
        "AND va.variant_id IN (SELECT v.variant_id FROM Variant v "
        "JOIN Product p ON v.product_id=p.product_id WHERE p.category_id=?) "
        "WHERE o.field_id=? "
        "GROUP BY o.option_id ORDER BY usage_count DESC, o.sort, o.value, o.option_id",
        (category_id, field_id)).fetchall()
    # 各選項限定型號(特別色):供候選清單依適用型號過濾;未綁型號者恆通用
    om = {}
    for r in conn.execute(
            "SELECT om.option_id, om.model_id FROM OptionModel om "
            "JOIN AttributeOption o ON o.option_id=om.option_id "
            "WHERE o.field_id=? ORDER BY om.model_id", (field_id,)):
        om.setdefault(r["option_id"], []).append(r["model_id"])
    out = [{"option_id": r["option_id"], "value": r["value"],
            "active": bool(r["active"]), "usage_count": r["usage_count"],
            "model_ids": om.get(r["option_id"], [])} for r in rows]
    # 前排範圍:廠牌優先,廠牌欄為空(或該廠牌無紀錄)退回產品,再無則不指定
    lead = {}
    if brand_id is not None:
        lead = _option_scope_counts(conn, field_id, "brand_id", brand_id)
    if not lead and product_id is not None:
        lead = _option_scope_counts(conn, field_id, "product_id", product_id)
    for o in out:
        count = lead.get(o["option_id"], 0)
        o["lead_count"] = count
        o["lead"] = bool(lead) and count > 0
    if lead:
        # 前排內部依次數多→少;非前排維持種類次數順序(sorted 穩定)
        out.sort(key=lambda o: (0, -o["lead_count"]) if o["lead"] else (1, 0))
    # 玻璃貼材質等固定次序的值排到最前並強制列入前排
    out = product_rules.sort_pinned_options(out)
    if lead:
        # 有前排範圍時,固定次序的值即使該廠牌沒用過也要留在前排
        for o in out:
            if product_rules.pinned_option_rank(o["value"]) is not None:
                o["lead"] = True
    return out


def _model_scope_counts(conn, column, value):
    """回傳 {model_id: 次數}:型號在指定範圍(廠牌或產品)內被幾個子產品用過。"""
    rows = conn.execute(
        "SELECT vm.model_id, COUNT(DISTINCT vm.variant_id) c "
        "FROM VariantModel vm "
        "JOIN Variant v ON v.variant_id=vm.variant_id "
        "JOIN Product p ON p.product_id=v.product_id "
        "WHERE p." + column + "=? GROUP BY vm.model_id", (value,)).fetchall()
    return {r["model_id"]: r["c"] for r in rows}


def model_usage_in_category(conn, category_id, brand_id=None, product_id=None):
    """型號的候選前排資料,與 option_usage_in_category 同一套規則。

    使用次數=該種類內綁到此型號的子產品數;前排(lead)三層退路:
    該產品用過 → 該廠牌用過 → 都沒有則不指定(前端就全部展開)。
    ⚠️ 型號候選上百個,全部攤開太擠;前排只放這個產品／廠牌真的賣過的機型,
    其餘收進「更多…」,搜尋仍搜得到全部。"""
    rows = conn.execute(
        "SELECT m.model_id, COUNT(DISTINCT vm.variant_id) usage_count "
        "FROM PhoneModel m "
        "LEFT JOIN VariantModel vm ON vm.model_id=m.model_id "
        "AND vm.variant_id IN (SELECT v.variant_id FROM Variant v "
        "JOIN Product p ON v.product_id=p.product_id WHERE p.category_id=?) "
        "GROUP BY m.model_id", (category_id,)).fetchall()
    lead = {}
    if product_id is not None:
        lead = _model_scope_counts(conn, "product_id", product_id)
    if not lead and brand_id is not None:
        lead = _model_scope_counts(conn, "brand_id", brand_id)
    out = []
    for r in rows:
        count = lead.get(r["model_id"], 0)
        out.append({"model_id": r["model_id"], "usage_count": r["usage_count"],
                    "lead_count": count, "lead": bool(lead) and count > 0})
    return out


def stock_of(conn, vid): return conn.execute("SELECT COALESCE(SUM(qty),0) s FROM StockMovement WHERE variant_id=?",(vid,)).fetchone()["s"]
def has_records(conn, ids):
    if not ids:return False
    qs=in_clause(ids)
    return any(conn.execute(f"SELECT 1 FROM {t} WHERE variant_id IN ({qs}) LIMIT 1",ids).fetchone() for t in ("SaleItem","StockMovement"))


def variant_issues(conn, ids):
    """回傳 {variant_id: [issue_dict,...]}。issue_dict 含 issue_type、field_id、
    field_name(缺必填欄名)、source_value、related_variant_id 與 related_label
    (對照子產品的「產品名 規格 條碼」摘要),供前端一次列出全部問題。"""
    out = {}
    if not ids:
        return out
    qs = in_clause(ids)
    rows = conn.execute(
        f"SELECT vi.issue_id, vi.variant_id, vi.issue_type, vi.field_id, "
        f"vi.source_value, vi.related_variant_id, f.name field_name "
        f"FROM VariantIssue vi LEFT JOIN AttributeField f ON vi.field_id=f.field_id "
        f"WHERE vi.variant_id IN ({qs}) ORDER BY vi.variant_id, vi.issue_id", ids).fetchall()
    related_ids = [r["related_variant_id"] for r in rows if r["related_variant_id"] is not None]
    labels = _variant_labels(conn, related_ids)
    for r in rows:
        out.setdefault(r["variant_id"], []).append({
            "issue_type": r["issue_type"], "field_id": r["field_id"],
            "field_name": r["field_name"], "source_value": r["source_value"],
            "related_variant_id": r["related_variant_id"],
            "related_label": labels.get(r["related_variant_id"], "")})
    return out


def _variant_labels(conn, ids):
    """對照子產品摘要:{variant_id: '產品名｜規格｜條碼'}。"""
    out = {}
    ids = [i for i in dict.fromkeys(ids) if i is not None]
    if not ids:
        return out
    qs = in_clause(ids)
    names = {r["variant_id"]: r["name"] for r in conn.execute(
        f"SELECT v.variant_id, p.name FROM Variant v JOIN Product p "
        f"ON v.product_id=p.product_id WHERE v.variant_id IN ({qs})", ids)}
    disp = display_attrs(conn, ids)
    bars = {}
    for r in conn.execute(
            f"SELECT variant_id, barcode FROM Barcode WHERE variant_id IN ({qs}) "
            f"ORDER BY variant_id, barcode", ids):
        bars.setdefault(r["variant_id"], []).append(r["barcode"])
    for vid in ids:
        parts = [names.get(vid, "")]
        if disp.get(vid):
            parts.append(disp[vid])
        if bars.get(vid):
            parts.append("、".join(bars[vid]))
        out[vid] = "｜".join(p for p in parts if p)
    return out


def catalog(conn, include_inactive=False, category_id=None, brand_id=None, model_id=None,
            pending=False):
    clauses=[];args=[]
    if not include_inactive:clauses.append("p.active=1 AND (c.active=1 OR c.category_id IS NULL)")
    if category_id is not None:clauses.append("p.category_id=?");args.append(category_id)
    if brand_id is not None:clauses.append("p.brand_id=?");args.append(brand_id)
    where=" WHERE "+" AND ".join(clauses) if clauses else ""
    products=conn.execute(
        "SELECT p.*,c.name category_name,b.name brand_name FROM Product p "
        "LEFT JOIN Category c ON p.category_id=c.category_id LEFT JOIN Brand b ON p.brand_id=b.brand_id"
        + where + " ORDER BY c.sort,p.category_id,b.sort,p.name,p.product_id", args).fetchall()
    pids=[p["product_id"] for p in products]; rows=[]
    # 待處理篩選需納入停用中的問題子產品(問題筆恆停用)
    if pids:
        qs=in_clause(pids);active="" if (include_inactive or pending) else " AND active=1"
        rows=conn.execute(f"SELECT * FROM Variant WHERE product_id IN ({qs}){active} ORDER BY product_id,variant_id",pids).fetchall()
    if model_id is not None:
        allowed={r[0] for r in conn.execute("SELECT variant_id FROM VariantModel WHERE model_id=?",(model_id,))}
        rows=[r for r in rows if r["variant_id"] in allowed]
    ids=[r["variant_id"] for r in rows]; attrs=attrs_by_variant(conn,ids);disp=display_attrs(conn,ids);models=_model_links_by_variant(conn,ids);sorts=variant_sort_keys(conn,ids);stocks=stock_map(conn,ids);issues=variant_issues(conn,ids)
    if pending:
        rows=[r for r in rows if issues.get(r["variant_id"])]
    barcode_ids=[r["variant_id"] for r in rows]
    bars={}
    if barcode_ids:
        qs=in_clause(barcode_ids)
        for r in conn.execute(
                f"SELECT variant_id,barcode,source FROM Barcode "
                f"WHERE variant_id IN ({qs}) ORDER BY variant_id,barcode", barcode_ids):
            bars.setdefault(r["variant_id"],[]).append(
                {"barcode":r["barcode"],"source":r["source"]})
    codes = list(dict.fromkeys(b["barcode"] for items in bars.values() for b in items))
    shared = set()
    for start in range(0, len(codes), 900):
        chunk = codes[start:start + 900]
        shared.update(r[0] for r in conn.execute(
            f"SELECT barcode FROM Barcode WHERE barcode IN ({in_clause(chunk)}) "
            "GROUP BY barcode HAVING COUNT(DISTINCT variant_id)>1", chunk))
    for items in bars.values():
        for barcode in items:
            barcode["shared"] = barcode["barcode"] in shared
    by={}
    for r in rows:by.setdefault(r["product_id"],[]).append(r)
    out=[]
    for p in products:
        vs=[]
        for r in sorted(by.get(p["product_id"],[]),key=lambda x:(sorts[x["variant_id"]],x["variant_id"])):
            vid=r["variant_id"];vs.append({"variant_id":vid,"attributes":attrs.get(vid,{}),"attr_display":disp.get(vid,""),"price":r["price"],"stock":stocks.get(vid,0),"active":bool(r["active"]),"models":[name for _,name in models.get(vid,[])],"model_ids":[mid for mid,_ in models.get(vid,[])],"barcodes":bars.get(vid,[]),"issues":issues.get(vid,[])})
        if (model_id is not None or pending) and not vs:continue
        out.append({"product_id":p["product_id"],"name":p["name"],"category_id":p["category_id"],"category_name":p["category_name"],"brand_id":p["brand_id"],"brand_name":p["brand_name"],"note":p["note"],"active":bool(p["active"]),"variants":vs})
    return out


def filter_catalog(products,q):
    terms=[term.casefold() for term in str(q or "").split()]
    if not terms:return products
    out=[]
    for p in products:
        shared=[p.get("name"),p.get("category_name"),p.get("brand_name")]
        hits=[]
        for v in p["variants"]:
            values=list(shared)
            for value in v.get("attributes",{}).values():
                if isinstance(value,(list,tuple)):
                    values.extend(value)
                else:
                    values.append(value)
            values.extend(v.get("models",[]))
            values.extend(b.get("barcode") for b in v.get("barcodes",[]))
            searchable=[str(value).casefold() for value in values if value is not None]
            if all(any(term in value for value in searchable) for term in terms):
                hits.append(v)
        if hits:
            matched=dict(p);matched["variants"]=hits;out.append(matched)
    return out
