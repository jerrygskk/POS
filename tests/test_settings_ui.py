"""設定頁前端邏輯 Node 煙霧測試(目前:型號排序在搜尋過濾下的位置回填)。"""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"


@unittest.skipUnless(shutil.which("node"), "Node.js is required")
class SettingsUiTests(unittest.TestCase):
    def _run(self, body):
        script = r'''
const fs = require("fs"), vm = require("vm");
const context = {
  window: { pywebview: { api: { invoke: async () => ({ ok: true, data: {} }) } } },
  PosConfirm: { ask: async () => true },
  console, setTimeout, clearTimeout,
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);  // api.js
vm.runInContext("window.__testAPI = API;", context);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), context);  // pos_shared.js
vm.runInContext(fs.readFileSync(process.argv[3], "utf8"), context);  // settings.js
const window = context.window;
const API = window.__testAPI;
const page = window.PosPages["page-settings"];

function mkState(extra) {
  // guard／guardReload 由全域 mixin(pos_shared.js)提供,測試給等效替身
  const errors = [];
  const s = { showError: message => errors.push(message),
              guard: async (fn) => { try { return await fn(); } catch (e) {} },
              guardReload: async (fn) => { try { await fn(); await s.reloadAll(); } catch (e) {} } };
  Object.assign(s, window.PosMixin.methods);
  for (const k of Object.keys(page.methods)) s[k] = page.methods[k].bind(s);
  Object.assign(s, page.data.call(s));
  Object.assign(s, extra || {});
  s._errors = errors;
  return s;
}
const out = {};
function done() { process.stdout.write(JSON.stringify(out)); }
BODY
'''.replace("BODY", body)
        result = subprocess.run(
            ["node", "-e", script, str(STATIC / "js" / "api.js"),
             str(STATIC / "js" / "pos_shared.js"), str(STATIC / "js" / "settings.js")],
            cwd=ROOT, text=True, capture_output=True, encoding="utf-8")
        if result.returncode != 0:
            self.fail(result.stderr)
        return json.loads(result.stdout)

    def test_mount_consumes_category_context_before_reload_and_falls_back(self):
        out = self._run(r'''
window.addEventListener = () => {};
API.listCategories = async () => [{category_id:1}, {category_id:3}];
API.listBrands = API.listPhoneBrands = API.listDeviceTypes = API.listModels = async () => [];
const loaded = [];
(async () => {
  for (const ctx of [{category_id:3}, {category_id:99}, null]) {
    let reads = 0;
    const s = mkState({section:"models", takePageContext: () => {reads++; return ctx;},
      loadCategoryDetail: async function(){ loaded.push(this.selCatId); }});
    await page.mounted.call(s);
    (out.states || (out.states = [])).push([s.selCatId, s.section, reads]);
  }
  const s = mkState({loadCategoryDetail: async () => {}});
  await page.mounted.call(s);
  out.noContextProvider = s.selCatId;
  out.loaded = loaded;
  out.injected = page.inject.includes("takePageContext");
  done();
})();
''')
        self.assertEqual(out["states"], [[3, "category", 1], [1, "category", 1],
                                          [1, "models", 1]])
        self.assertEqual(out["loaded"], [3, 1, 1])
        self.assertEqual(out["noContextProvider"], 1)
        self.assertTrue(out["injected"])

    def _models(self):
        return """
const models = [
  { model_id: 1, brand_name: "iPhone", name: "17" },
  { model_id: 2, brand_name: "iPhone", name: "16" },
  { model_id: 3, brand_name: "iPhone", name: "11 Pro Max" },
  { model_id: 4, brand_name: "iPhone", name: "11 Pro" },
  { model_id: 5, brand_name: "iPhone", name: "11" },
  { model_id: 6, brand_name: "SAMSUNG", name: "S25" },
];
"""

    def _phone_brand_edits(self):
        return r'''
const savedBrands = [
  {phone_brand_id:10, name:"品牌甲", active:1, sort:1},
  {phone_brand_id:20, name:"品牌乙", active:1, sort:2},
];
const savedModels = [
  {model_id:1, phone_brand_id:10, brand_name:"品牌甲", name:"型號一", alias:"別名一", device_type_id:1, active:1, sort:1},
  {model_id:2, phone_brand_id:10, brand_name:"品牌甲", name:"型號二", alias:null, device_type_id:1, active:1, sort:2},
  {model_id:3, phone_brand_id:20, brand_name:"品牌乙", name:"型號三", alias:null, device_type_id:1, active:1, sort:1},
];
const clone = value => JSON.parse(JSON.stringify(value));
const lists = [];
API.listCategories = async () => { lists.push("categories"); return []; };
API.listBrands = async () => { lists.push("brands"); return [{brand_id:7,name:"廠牌"}]; };
API.listPhoneBrands = async () => { lists.push("phoneBrands"); return clone(savedBrands); };
API.listDeviceTypes = async () => [{device_type_id:1,name:"手機",active:1,sort:1},{device_type_id:2,name:"平板",active:1,sort:2}];
API.listModels = async () => { lists.push("models"); return clone(savedModels); };
const s = mkState({phoneBrands:clone(savedBrands), models:clone(savedModels),
  brands:[{brand_id:7,name:"廠牌"}]});
const errors = [];
s.showError = message => errors.push(message);
s._takeSnap();
const modelSnap = s.snap["models:1"];
s.models[0].name = "型號一修改";
s.models[0].alias = "別名修改";
s.models[0].device_type_id = 2;
s.brands[0].name = "廠牌修改";
s.models = [s.models[1], s.models[0], s.models[2]];
s.onModelSortPending("品牌甲", [2,1]);
s.openBrands = {"品牌甲":true, "品牌乙":false};
function collect() {
  out.models = s.models;
  out.lists = lists;
  out.errors = errors;
  out.pending = s.pendingModelSort;
  out.collapsed = s.openBrands;
  out.modelUnsaved = s.hasUnsaved("models");
  out.brandUnsaved = s.hasUnsaved("phoneBrands");
  out.otherUnsaved = s.hasUnsaved("brands");
  out.modelSnapUnchanged = s.snap["models:1"] === modelSnap && s._snap["models:1"] === modelSnap;
  out.snapsAgree = JSON.stringify(s.snap) === JSON.stringify(s._snap);
  out.phoneBrands = s.phoneBrands;
}
'''

    def _assert_model_edits_preserved(self, out, ids=(2, 1, 3)):
        self.assertEqual([m["model_id"] for m in out["models"]], list(ids))
        edited = next(m for m in out["models"] if m["model_id"] == 1)
        self.assertEqual([edited["name"], edited["alias"], edited["device_type_id"]],
                         ["型號一修改", "別名修改", 2])
        self.assertTrue(out["modelUnsaved"])
        self.assertTrue(out["otherUnsaved"])
        self.assertTrue(out["modelSnapUnchanged"])
        self.assertTrue(out["snapsAgree"])
        self.assertNotIn("models", out["lists"])

    def test_phone_brand_rename_preserves_model_edits_and_marks_only_brand_saved(self):
        out = self._run(self._phone_brand_edits() + r'''
API.updatePhoneBrand = async (id, body) => { out.sent = [id, body]; };
(async () => {
  s.phoneBrands[0].name = "新品牌";
  await s.saveItemName("phoneBrands", s.phoneBrands[0]);
  collect(); done();
})();
''')
        self._assert_model_edits_preserved(out)
        self.assertEqual(out["sent"], [10, {"name": "新品牌"}])
        self.assertFalse(out["brandUnsaved"])
        self.assertEqual(out["lists"], [])
        self.assertEqual(out["errors"], [])

    def test_phone_brand_rename_remaps_model_groups_pending_order_and_collapsed_state(self):
        out = self._run(self._phone_brand_edits() + r'''
API.updatePhoneBrand = async () => {};
(async () => {
  s.phoneBrands[0].name = "新品牌";
  await s.saveItemName("phoneBrands", s.phoneBrands[0]);
  out.groups = page.computed.modelGroups.call(s).map(g => [g.brand, g.items.map(m => m.model_id)]);
  collect(); done();
})();
''')
        self._assert_model_edits_preserved(out)
        self.assertEqual([m["brand_name"] for m in out["models"]], ["新品牌", "新品牌", "品牌乙"])
        self.assertEqual(out["groups"], [["新品牌", [2, 1]], ["品牌乙", [3]]])
        self.assertEqual(out["pending"], {"新品牌": [2, 1]})
        self.assertEqual(out["collapsed"], {"新品牌": True, "品牌乙": False})

    def test_phone_brand_save_snapshots_sent_name_when_user_keeps_typing(self):
        out = self._run(self._phone_brand_edits() + r'''
let finish;
API.updatePhoneBrand = (id, body) => {
  out.sent = [id, body];
  return new Promise(resolve => { finish = resolve; });
};
(async () => {
  s.phoneBrands[0].name = "品牌B";
  const saving = s.saveItemName("phoneBrands", s.phoneBrands[0]);
  s.phoneBrands[0].name = "品牌C";
  finish();
  await saving;
  out.savedName = JSON.parse(s.snap["phoneBrands:10"]).name;
  collect(); done();
})();
''')
        self._assert_model_edits_preserved(out)
        self.assertEqual(out["sent"], [10, {"name": "品牌B"}])
        self.assertEqual(out["savedName"], "品牌B")
        self.assertEqual(out["phoneBrands"][0]["name"], "品牌C")
        self.assertTrue(out["brandUnsaved"])
        self.assertEqual([m["brand_name"] for m in out["models"]],
                         ["品牌B", "品牌B", "品牌乙"])
        self.assertEqual(out["pending"], {"品牌B": [2, 1]})
        self.assertEqual(out["collapsed"], {"品牌B": True, "品牌乙": False})
        self.assertEqual(out["lists"], [])

    def test_consecutive_phone_brand_saves_move_state_from_latest_saved_name(self):
        out = self._run(self._phone_brand_edits() + r'''
const pending = [];
API.updatePhoneBrand = (id, body) => new Promise(resolve => {
  pending.push({id, body, resolve});
});
(async () => {
  s.phoneBrands[0].name = "品牌B";
  const savingB = s.saveItemName("phoneBrands", s.phoneBrands[0]);
  s.phoneBrands[0].name = "品牌C";
  const savingC = s.saveItemName("phoneBrands", s.phoneBrands[0]);
  pending[0].resolve();
  await savingB;
  out.afterB = {
    savedName:JSON.parse(s.snap["phoneBrands:10"]).name,
    name:s.phoneBrands[0].name, unsaved:s.hasUnsaved("phoneBrands"),
    pending:clone(s.pendingModelSort), collapsed:clone(s.openBrands),
    modelBrands:s.models.map(m => m.brand_name),
  };
  pending[1].resolve();
  await savingC;
  out.sent = pending.map(p => [p.id, p.body]);
  out.savedName = JSON.parse(s.snap["phoneBrands:10"]).name;
  collect(); done();
})();
''')
        self._assert_model_edits_preserved(out)
        self.assertEqual(out["afterB"], {
            "savedName": "品牌B", "name": "品牌C", "unsaved": True,
            "pending": {"品牌B": [2, 1]},
            "collapsed": {"品牌B": True, "品牌乙": False},
            "modelBrands": ["品牌B", "品牌B", "品牌乙"],
        })
        self.assertEqual(out["sent"], [[10, {"name": "品牌B"}], [10, {"name": "品牌C"}]])
        self.assertEqual(out["savedName"], "品牌C")
        self.assertEqual(out["phoneBrands"][0]["name"], "品牌C")
        self.assertFalse(out["brandUnsaved"])
        self.assertEqual([m["brand_name"] for m in out["models"]],
                         ["品牌C", "品牌C", "品牌乙"])
        self.assertEqual(out["pending"], {"品牌C": [2, 1]})
        self.assertEqual(out["collapsed"], {"品牌C": True, "品牌乙": False})
        self.assertEqual(out["lists"], [])

    def test_phone_brand_rename_failure_reloads_only_brands_and_preserves_model_edits(self):
        out = self._run(self._phone_brand_edits() + r'''
API.updatePhoneBrand = async () => { throw new Error("品牌更新失敗"); };
(async () => {
  s.phoneBrands[0].name = "新品牌";
  await s.saveItemName("phoneBrands", s.phoneBrands[0]);
  collect(); done();
})();
''')
        self._assert_model_edits_preserved(out)
        self.assertEqual(out["phoneBrands"][0]["name"], "品牌甲")
        self.assertEqual(out["errors"], ["品牌更新失敗"])
        self.assertEqual(out["lists"], ["phoneBrands"])
        self.assertFalse(out["brandUnsaved"])
        self.assertEqual(out["pending"], {"品牌甲": [2, 1]})

    def test_blank_phone_brand_name_restores_snapshot_without_list_calls(self):
        out = self._run(self._phone_brand_edits() + r'''
(async () => {
  s.phoneBrands[0].name = "  ";
  await s.saveItemName("phoneBrands", s.phoneBrands[0]);
  collect(); done();
})();
''')
        self._assert_model_edits_preserved(out)
        self.assertEqual(out["phoneBrands"][0]["name"], "品牌甲")
        self.assertEqual(out["errors"], ["名稱不可空白"])
        self.assertEqual(out["lists"], [])

    def test_phone_brand_sort_preserves_model_edits_and_stably_reorders_groups(self):
        out = self._run(self._phone_brand_edits() + r'''
API.sortPhoneBrands = async ids => { out.sent = ids; };
(async () => {
  s.phoneBrands.reverse();
  await s.saveSort("phoneBrands", [20,10]);
  out.groups = page.computed.modelGroups.call(s).map(g => g.brand);
  collect(); done();
})();
''')
        self._assert_model_edits_preserved(out, ids=(3, 2, 1))
        self.assertEqual(out["sent"], [20, 10])
        self.assertEqual(out["groups"], ["品牌乙", "品牌甲"])
        self.assertEqual(out["pending"], {"品牌甲": [2, 1]})
        self.assertEqual(out["lists"], [])

    def test_phone_brand_sort_failure_reloads_only_brands_and_preserves_model_order(self):
        out = self._run(self._phone_brand_edits() + r'''
API.sortPhoneBrands = async () => { throw new Error("品牌排序失敗"); };
(async () => {
  s.phoneBrands.reverse();
  await s.saveSort("phoneBrands", [20,10]);
  collect(); done();
})();
''')
        self._assert_model_edits_preserved(out)
        self.assertEqual([b["phone_brand_id"] for b in out["phoneBrands"]], [10, 20])
        self.assertEqual(out["lists"], ["phoneBrands"])
        self.assertEqual(out["errors"], ["品牌排序失敗"])
        self.assertEqual(out["pending"], {"品牌甲": [2, 1]})

    def test_full_list_drag_sends_that_brand_in_new_order(self):
        out = self._run(self._models() + r'''
const s = mkState({ models });
s.onModelSortPending("iPhone", [2, 1, 3, 4, 5]);
out.pending = s.pendingModelSort;
done();
''')
        self.assertEqual(out["pending"], {"iPhone": [2, 1, 3, 4, 5]})

    def test_sorting_is_disabled_while_filtering(self):
        """搜尋只看得到部分型號,此時一律不給拖、不給改序號——
        排序 API 會把送進來的 id 依序重編成 1..N,漏掉的型號號碼會全亂。"""
        html = (ROOT / "static/index.html").read_text(encoding="utf-8")
        # 只有排序被關掉;名稱、別名、系列在搜尋中照常可改
        self.assertIn(':disabled="!!modelQuery.trim()"', html)
        self.assertIn('<input class="name" v-model="m.name">', html)
        sortable = (STATIC / "js" / "sortable.js").read_text(encoding="utf-8")
        self.assertIn("disabled: { type: Boolean, default: false }", sortable)
        self.assertIn("if (this.disabled || src === dst", sortable)

    def test_delete_keeps_other_unsaved_edits(self):
        """刪除會重新載入清單。除了被刪掉的那筆之外,使用者還沒儲存的名稱修改與
        拖過的順序都要留著——重新載入把它們一起沖掉,等於幫使用者做了決定。"""
        out = self._run(self._models() + r'''
const s = mkState({ models: models.slice() });
s.snap = {};
for (const m of s.models) s.snap["models:" + m.model_id] = JSON.stringify(s._itemBody("models", m));
context.PosConfirm = window.PosConfirm = { ask: async () => true };
// 刪除第 3 筆(11 Pro Max);重新載入＝資料庫內容,未儲存的修改本來會被沖掉
s.reloadAll = async () => {
  s.models = models.filter(m => m.model_id !== 3)
    .map(m => Object.assign({}, m));
  s.snap = {};
  for (const m of s.models) s.snap["models:" + m.model_id] = JSON.stringify(s._itemBody("models", m));
};
(async () => {
  s.models[0].name = "17 改過";            // 未儲存的名稱修改
  s.onModelSortPending("iPhone", [2, 1, 3, 4, 5]);  // 未儲存的順序
  await s.deleteItem("models", s.models[2]);
  out.names = s.models.map(m => m.name);
  out.ids = s.models.map(m => m.model_id);
  out.pending = s.pendingModelSort;
  out.stillUnsaved = s.hasUnsaved("models");
  done();
})();
''')
        self.assertNotIn(3, out["ids"])              # 被刪的那筆不見了
        self.assertEqual(out["names"][0], "17 改過")  # 其餘未儲存的修改還在
        self.assertEqual(out["pending"], {"iPhone": [2, 1, 4, 5]})  # 順序剔除已刪 id
        self.assertTrue(out["stillUnsaved"])

    def test_device_sort_keeps_model_draft_and_visible_order(self):
        out = self._run(self._models() + r'''
const saved = models.map(m => ({ ...m, device_type_id: 1 }));
const s = mkState({ models: saved.map(m => ({ ...m })) });
for (const [key, rows] of Object.entries({
  Categories: [], Brands: [], PhoneBrands: [], DeviceTypes: [{device_type_id:1,name:"手機"}],
  Models: saved, Payments: [],
})) API["list" + key] = async () => rows.map(row => ({...row}));
API.idleLogout = async () => ({minutes:5});
API.backupDir = async () => ({path:""});
API.sortDeviceTypes = async () => {};
s._takeSnap();
s.models[0].alias = "別名草稿";
s.onModelSortPending("iPhone", [2, 1, 3, 4, 5]);
(async () => {
  await s.saveSort("deviceTypes", [1]);
  const first = page.computed.modelGroups.call(s)[0];
  out.ids = first.items.map(row => row.model_id);
  out.alias = first.items[1].alias;
  out.dirty = s.hasUnsaved("models");
  done();
})();
''')
        self.assertEqual(out, {"ids": [2, 1, 3, 4, 5], "alias": "別名草稿", "dirty": True})

    def test_model_sort_rejects_cross_type_and_leave_draft_untouched(self):
        out = self._run(r'''
const path = require("path");
vm.runInContext(fs.readFileSync(path.join(path.dirname(process.argv[3]), "sortable.js"), "utf8"), context);
const component = window.PosComponents["sortable-list"];
const s = {rows:[{model_id:1,device_type_id:1},{model_id:2,device_type_id:1},{model_id:3,device_type_id:2}],
  itemKey:"model_id", moveGroupKey:"device_type_id", dirty:false, events:[],
  $emit(...args) { this.events.push(args); }};
s.moveRow = component.methods.moveRow.bind(s);
s.moveRow(0, 2);
out.blocked = [s.dirty, s.rows.map(row => row.model_id), s.events.slice()];
s.moveRow(0, 1);
out.withinType = s.events[1];
done();
''')
        self.assertEqual(out["blocked"], [False, [1, 2, 3], [["blocked"]]])
        self.assertEqual(out["withinType"], ["pending", [2, 1, 3]])

    def test_unsaved_notice_covers_pending_model_order(self):
        out = self._run(self._models() + r'''
const s = mkState({ models });
// 比照載入後的狀態:先對現況取快照,才不會被當成「名稱改過」
s.snap = {};
for (const m of models) s.snap["models:" + m.model_id] = JSON.stringify(s._itemBody("models", m));
out.before = s.hasUnsaved("models");
s.onModelSortPending("iPhone", [2, 1, 3, 4, 5]);
out.after = s.hasUnsaved("models");
done();
''')
        self.assertFalse(out["before"])
        self.assertTrue(out["after"])

    def test_field_editor_uses_shared_child_window_options_and_keeps_invalid_return(self):
        out = self._run(r'''
const events = [];
window.PosDesktopLock = {
  lock: () => events.push("lock"), unlock: () => events.push("unlock")};
let reject = false;
API.invoke = async (action, payload) => {
  events.push(action); out.payload = payload;
  if (reject) throw new Error("開啟失敗");
};
const s = mkState({selCatId:7, hasOptions:f => f.field_type !== "text"});
s.showError = message => { out.error = message; };
(async () => {
  await s.openFieldPopup(null);
  await s.openFieldPopup({field_id:3, field_type:"text"});
  await s.openFieldPopup({field_id:4, field_type:"select"});
  out.afterSuccess = events.slice();
  reject = true;
  await s.openFieldPopup({field_id:5, field_type:"select"});
  out.afterFailure = events.slice();
  done();
})();
''')
        self.assertEqual(out["afterSuccess"], ["lock", "desktop.child_window.open"])
        self.assertEqual(out["payload"], {
            "page": "field_editor", "title": "規格選項",
            "context": {"category_id": 7, "field_id": 5},
        })
        self.assertEqual(out["afterFailure"], [
            "lock", "desktop.child_window.open", "lock", "desktop.child_window.open", "unlock"])
        self.assertEqual(out["error"], "開啟失敗")

    def test_late_brand_failure_does_not_continue_or_affect_new_editor(self):
        out = self._run(r'''
const pending = [];
API.listBrands = ({category_id}) => new Promise((resolve, reject) => pending.push({category_id, resolve, reject}));
const s = mkState({categories:[{category_id:1}, {category_id:2}]});
const errors = [];
s.showError = message => errors.push(message);
const old = s.openBrandEditor({brand_id:1, name:"舊廠牌"});
const newer = s.openBrandEditor({brand_id:2, name:"新廠牌"});
const waitForRequest = async index => {
  while (!pending[index]) await Promise.resolve();
};
(async () => {
  await waitForRequest(1);
  pending[1].resolve([{brand_id:2}]);
  await waitForRequest(2);
  pending[2].resolve([]);
  await newer;
  out.afterNew = [s.openBrand, s.openBrandName, s.brandCatChecked];
  pending[0].reject(new Error("舊廠牌讀取失敗"));
  await old;
  out.afterOldFailure = [s.openBrand, s.openBrandName, s.brandCatChecked];
  out.requests = pending.map(x => x.category_id);
  out.errors = errors;
  done();
})();
''')
        self.assertEqual(out["afterNew"], [2, "新廠牌", {"1": True}])
        self.assertEqual(out["afterOldFailure"], [2, "新廠牌", {"1": True}])
        self.assertEqual(out["requests"], [1, 1, 2])
        self.assertEqual(out["errors"], [])

    def test_late_brand_category_toggle_does_not_affect_new_editor(self):
        out = self._run(r"""
API.listBrands = () => Promise.resolve([]);
let pending = null;
API.setBrandCategories = (brand_id, ids) =>
  new Promise((resolve, reject) => { pending = {brand_id, ids, resolve, reject}; });
const s = mkState({categories:[{category_id:1}, {category_id:2}]});
const errors = [];
s.showError = message => errors.push(message);
(async () => {
  await s.openBrandEditor({brand_id:1, name:"舊廠牌"});
  const toggling = s.toggleBrandCat({category_id:1});
  await s.openBrandEditor({brand_id:2, name:"新廠牌"});
  out.sent = [pending.brand_id, pending.ids];
  pending.resolve({ok:true});
  await toggling;
  out.afterLateSuccess = [s.openBrand, s.openBrandName, s.brandCatChecked];
  out.errors = errors;
  done();
})();
""")
        self.assertEqual(out["sent"], [1, [1]])
        self.assertEqual(out["afterLateSuccess"], [2, "新廠牌", {}])
        self.assertEqual(out["errors"], [])

    def test_late_brand_category_toggle_failure_does_not_show_error(self):
        out = self._run(r"""
API.listBrands = () => Promise.resolve([]);
let pending = null;
API.setBrandCategories = (brand_id, ids) =>
  new Promise((resolve, reject) => { pending = {brand_id, ids, resolve, reject}; });
const s = mkState({categories:[{category_id:1}]});
const errors = [];
s.showError = message => errors.push(message);
(async () => {
  await s.openBrandEditor({brand_id:1, name:"舊廠牌"});
  const toggling = s.toggleBrandCat({category_id:1});
  await s.openBrandEditor({brand_id:2, name:"新廠牌"});
  pending.reject(new Error("寫入失敗"));
  await toggling;
  out.errors = errors;
  out.editor = [s.openBrand, s.brandCatChecked];
  done();
})();
""")
        self.assertEqual(out["errors"], [])
        self.assertEqual(out["editor"], [2, {}])

    def test_current_brand_category_toggle_failure_shows_error(self):
        out = self._run(r"""
API.listBrands = () => Promise.resolve([]);
API.setBrandCategories = () => Promise.reject(new Error("寫入失敗"));
const s = mkState({categories:[{category_id:1}]});
s.showError = message => { out.error = message; };
(async () => {
  await s.openBrandEditor({brand_id:1, name:"舊廠牌"});
  await s.toggleBrandCat({category_id:1});
  out.checked = s.brandCatChecked;
  done();
})();
""")
        self.assertEqual(out["error"], "寫入失敗")
        self.assertEqual(out["checked"], {})

    def test_current_brand_load_failure_shows_error(self):
        out = self._run(r'''
API.listBrands = () => Promise.reject(new Error("廠牌讀取失敗"));
const s = mkState({categories:[{category_id:1}]});
s.showError = message => { out.error = message; };
(async () => {
  await s.openBrandEditor({brand_id:2, name:"新廠牌"});
  out.editor = [s.openBrand, s.openBrandName, s.brandCatChecked];
  done();
})();
''')
        self.assertEqual(out["editor"], [2, "新廠牌", {}])
        self.assertEqual(out["error"], "廠牌讀取失敗")


@unittest.skipUnless(shutil.which("node"), "Node.js is required")
class FieldEditorUiTests(unittest.TestCase):
    def _run(self, body):
        script = r'''
const fs = require("fs"), vm = require("vm");
const calls = [], questions = [];
const context = {
  window: {}, document: {addEventListener() {}},
  API: {invoke: async (action, payload) => { calls.push([action, payload]); return {}; },
        setCategoryField: async (...args) => { calls.push(["setCategoryField", args]); }},
  PosConfirm: {ask: async message => { questions.push(message); return false; }},
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);
const page = context.window.FieldEditorApp, API = context.API;
function mkState(extra) {
  const s = page.data();
  for (const key of Object.keys(page.methods)) s[key] = page.methods[key].bind(s);
  Object.assign(s, {loading:false}, extra || {});
  return s;
}
const out = {};
function done() { process.stdout.write(JSON.stringify(out)); }
BODY
'''.replace("BODY", body)
        result = subprocess.run(
            ["node", "-e", script, str(STATIC / "js" / "field_editor.js")],
            cwd=ROOT, text=True, capture_output=True, encoding="utf-8")
        if result.returncode != 0:
            self.fail(result.stderr)
        return json.loads(result.stdout)

    def test_template_explains_immediate_options_and_select_only_save(self):
        html = (STATIC / "field_editor.html").read_text(encoding="utf-8")
        self.assertIn('@click="cancel">關閉</button>', html)
        self.assertNotIn("取消", html)
        self.assertIn('<div class="dialog-hint">選項新增、刪除後立即生效。</div>', html)
        self.assertIn('type="submit" v-if="fieldType===\'select\'"', html)
        self.assertIn("saving ? '儲存中…' : '儲存預設值'", html)
        self.assertIn('@submit.prevent="save"', html)
        self.assertIn('@keydown.enter="handleOptionEnter"', html)

    def test_non_select_save_never_calls_api(self):
        out = self._run(r'''
(async () => {
  for (const fieldType of ["multi", "tags", "text"]) await mkState({fieldType}).save();
  out.calls = calls;
  done();
})();
''')
        self.assertEqual(out["calls"], [])

    def test_changed_default_close_requires_confirmation_and_rejection_keeps_window(self):
        out = self._run(r'''
(async () => {
  const s = mkState({_loadedDefaultOptionId:1, defaultOptionId:2});
  await s.cancel();
  out.rejectedCalls = calls.slice();
  context.PosConfirm.ask = async message => { questions.push(message); return true; };
  await s.cancel();
  out.questions = questions;
  out.calls = calls;
  done();
})();
''')
        self.assertEqual(out["rejectedCalls"], [])
        self.assertEqual(out["questions"], ["建檔預設帶入值尚未儲存，確定關閉？"] * 2)
        self.assertEqual(out["calls"], [["desktop.child_window.close", {"saved": False}]])

    def test_escape_uses_same_confirmation_and_saving_prevents_close(self):
        out = self._run(r'''
(async () => {
  const s = mkState({_loadedDefaultOptionId:1, defaultOptionId:null});
  await s.handleKeydown({key:"Escape"});
  s.saving = true;
  await s.cancel();
  out.questions = questions;
  out.calls = calls;
  done();
})();
''')
        self.assertEqual(out["questions"], ["建檔預設帶入值尚未儲存，確定關閉？"])
        self.assertEqual(out["calls"], [])

    def test_load_snapshot_and_immediate_option_add_do_not_prompt(self):
        out = self._run(r'''
(async () => {
  API.invoke = async (action, payload) => {
    calls.push([action,payload]);
    return {context:{category_id:4,field_id:7}};
  };
  API.listFields = async () => [{field_id:7,name:"顏色",field_type:"select",default_option_id:3}];
  const options = [];
  API.listOptions = async () => options.slice();
  API.createOption = async payload => { options.push({option_id:8,value:payload.value,active:1}); };
  const s = mkState();
  await s.load();
  out.snapshot = s._loadedDefaultOptionId;
  s.newOption = "新增選項";
  await s.addOption();
  await s.cancel();
  out.options = s.options;
  out.questions = questions;
  out.calls = calls;
  done();
})();
''')
        self.assertEqual(out["snapshot"], 3)
        self.assertEqual(out["questions"], [])
        self.assertEqual(out["options"], [{"option_id": 8, "value": "新增選項", "active": 1}])
        self.assertEqual(out["calls"][-1], ["desktop.child_window.close", {"saved": False}])

    def test_escape_already_handled_by_confirmation_does_not_prompt_again(self):
        out = self._run(r'''
(async () => {
  const s = mkState({_loadedDefaultOptionId:1, defaultOptionId:2});
  await s.handleKeydown({key:"Escape", defaultPrevented:true});
  out.handledQuestions = questions.slice();
  await s.handleKeydown({key:"Escape", defaultPrevented:false});
  out.questions = questions;
  out.calls = calls;
  done();
})();
''')
        self.assertEqual(out["handledQuestions"], [])
        self.assertEqual(out["questions"], ["建檔預設帶入值尚未儲存，確定關閉？"])
        self.assertEqual(out["calls"], [])

    def test_select_save_writes_default_and_closes_as_saved(self):
        out = self._run(r'''
(async () => {
  const s = mkState({categoryId:4,fieldId:7,defaultOptionId:null});
  await s.save();
  out.calls = calls;
  out.saving = s.saving;
  done();
})();
''')
        self.assertEqual(out["calls"], [
            ["setCategoryField", [4, 7, {"default_option_id": None}]],
            ["desktop.child_window.close", {"saved": True}],
        ])
        self.assertFalse(out["saving"])


if __name__ == "__main__":
    unittest.main()
