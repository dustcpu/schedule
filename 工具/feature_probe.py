# -*- coding: utf-8 -*-
"""高风险功能的自动检查（2026-10-16 队友审计第 19 条后补）

补的是回归清单里的 4 个盲区 —— 以前这几个功能只有人肉试，改坏了自动检查不会报：

  1. **走班**（H30~H34）：加两张走班 sheet 后排课，输出必须有「走班表1」且课表里
     出现带「→」的走班格（走班整体没生效时这两样都会消失）。
  2. **结构化约束**（H27/H28）：给某位老师禁掉周三第 7、8 节，排完后**必须真的没课**
     —— 只断言"引擎说生效了"不够，要看结果。
  3. **H29 班主任须教自己班**：打开开关后，每个班班主任必须出现在本班任课表里。
  4. **`--validate` 子命令**：外壳靠它做输入预检，必须是一行合法 JSON 且 stats 有数。

每个用例都用 `engine/test_input_25_new/input.xlsx` 现造输入，跑一次短预算（1 套方案），
跑完删临时目录。总耗时约 1 分钟。
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
ENGINE = os.path.join(REPO, "engine")
SRC_XLSX = os.path.join(ENGINE, "test_input_25_new", "input.xlsx")

fails = []


def note(ok, msg):
    print(("  ✔ " if ok else "  ✘ ") + msg)
    if not ok:
        fails.append(msg)


def make_input(tag, mutate=None):
    """复制合成输入到临时目录，可选地改一改；返回工作目录。"""
    d = tempfile.mkdtemp(prefix="paike_feature_" + tag)
    inp = os.path.join(d, "input")
    out = os.path.join(d, "output")
    os.makedirs(inp)
    os.makedirs(out)
    shutil.copy(SRC_XLSX, os.path.join(inp, "input.xlsx"))
    hl = {"solver": {"max_time_seconds": 20, "num_plans": 1, "min_plans": 1}}
    if mutate:
        mutate(inp, hl)
    with open(os.path.join(inp, "hard_limits.json"), "w", encoding="utf-8") as f:
        json.dump(hl, f, ensure_ascii=False)
    return d, inp, out


def run_engine(inp, out, tag):
    p = subprocess.run([sys.executable, os.path.join(ENGINE, "engine.py"), inp, out, tag],
                       cwd=ENGINE, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    st_path = os.path.join(out, "status.json")
    st = {}
    if os.path.isfile(st_path):
        with open(st_path, encoding="utf-8") as f:
            st = json.load(f)
    if (p.returncode or st.get("code") not in (0, 1) or not st.get("plans")
            or not os.path.isfile(os.path.join(out, "result.xlsx"))):
        print(f"  ✘ {tag} 未生成有效课表。进程退出码 {p.returncode}，引擎状态 {st.get('code')}")
        print(st.get("message", "引擎未返回说明"), *st.get("warnings", []), sep="\n")
        print(p.stdout[-1600:], p.stderr[-800:])
        sys.exit(1)
    return p, st


def load_map(out, inp=None):
    """返回 (任课 dict[(班ID,学科)]=教师,**统一成教师ID**, 班名→班ID)。

    ⚠️ 交付的「任课表」里写的是**教师姓名**（如「语文老师001」），不是编号 ——
    第一次写这个探针时直接拿 ID 去比，全判成"没排到"。这里按「教师」表把姓名换回编号。
    """
    from openpyxl import load_workbook
    name2id = {}
    if inp:
        wb0 = load_workbook(os.path.join(inp, "input.xlsx"), data_only=True, read_only=True)
        for r in wb0["教师"].iter_rows(min_row=2, values_only=True):
            if r and r[0] and len(r) > 1 and r[1]:
                name2id[str(r[1]).strip()] = str(r[0])
        wb0.close()
    wb = load_workbook(os.path.join(out, "result.xlsx"), data_only=True)
    rows = list(wb["任课表1"].iter_rows(values_only=True))
    subj_cols = [(i, h) for i, h in enumerate(rows[0]) if i >= 2 and h]
    teach, cname2id = {}, {}
    for r in rows[1:]:
        if not r or not r[0] or not r[1]:
            continue
        cname2id[str(r[1])] = str(r[0])
        for i, h in subj_cols:
            if r[i]:
                v = str(r[i]).strip()
                teach[(str(r[0]), h)] = name2id.get(v, v)
    wb.close()
    return teach, cname2id


def grid_of(out, plan=1):
    """方案N → {班ID: {天: [(节, 学科)]}}。"""
    from openpyxl import load_workbook
    wb = load_workbook(os.path.join(out, "result.xlsx"), data_only=True)
    sname = f"方案{plan}"
    if sname not in wb.sheetnames:
        wb.close()
        return {}, []
    ws = wb[sname]
    cols = {c: ws.cell(1, c).value for c in range(3, ws.max_column + 1)}
    grid, cur = {}, None
    for r in range(2, ws.max_row + 1):
        d = ws.cell(r, 1).value
        if d:
            cur = d
        m = re.match(r"第(\d+)节", str(ws.cell(r, 2).value or ""))
        if not m:
            continue
        per = int(m.group(1))
        for c, nm in cols.items():
            v = ws.cell(r, c).value
            if isinstance(v, str) and v.strip():
                grid.setdefault(str(nm), {}).setdefault(cur, []).append((per, v))
    sheets = wb.sheetnames
    wb.close()
    return grid, sheets


# ==================== 1) 走班 ====================
print("=" * 78)
print("1) 走班（H30~H34）：两张表填上后，走班格与「走班表」必须出现")
print("-" * 78)


def _add_walk(inp, hl):
    from openpyxl import load_workbook
    p = os.path.join(inp, "input.xlsx")
    wb = load_workbook(p)
    rows = list(wb["教师"].iter_rows(values_only=True))
    hdr = [str(x).strip() if x else "" for x in rows[0]]
    i_id, i_sub = hdr.index("教师ID"), hdr.index("任教学科")
    by = {}
    for r in rows[1:]:
        if r and r[i_id]:
            by.setdefault(str(r[i_sub]).strip(), []).append(r[i_id])
    ws1 = wb.create_sheet("走班时间")
    ws1.append(["独立时间ID", "周次数", "连排节数", "参与班级"])
    ws1.append(["走班1", 2, 1, "C01,C04"])
    ws2 = wb.create_sheet("走班教学班")
    ws2.append(["教学班ID", "独立时间", "学科", "来源班级", "人数", "教室", "任课教师"])
    ws2.append(["政治走班1", "走班1", "政治", "C01", 20, "C01教室", by["政治"][0]])
    ws2.append([None, None, None, "C04", 22, None, None])
    ws2.append(["地理走班1", "走班1", "地理", "C01", 25, "走班教室1", by["地理"][0]])
    ws2.append([None, None, None, "C04", 23, None, None])
    wb.save(p)
    wb.close()


d, inp, out = make_input("walk", _add_walk)
try:
    proc, st = run_engine(inp, out, "walkprobe")
    note(st.get("code") in (0, 1) and st.get("plans"),
         "走班输入能排出课（code=%s，方案 %d 套）" % (st.get("code"), len(st.get("plans") or [])))
    note(any("走班已启用" in w for w in st.get("warnings", [])),
         "引擎提示走班已启用")
    grid, sheets = grid_of(out)
    walk_sheets = [s for s in sheets if s.startswith("走班表")]
    n_walk = sum(1 for dd in grid.values() for lst in dd.values()
                 for _p, v in lst if "→" in v)
    note(bool(walk_sheets), "输出了「走班表」sheet：%s" % walk_sheets)
    note(n_walk > 0, "课表里有走班格（含「→」）：%d 个" % n_walk)
finally:
    shutil.rmtree(d, ignore_errors=True)

# ==================== 2) 结构化约束 ====================
print()
print("=" * 78)
print("2) 结构化约束（H27/H28）：禁掉某位老师周三第 7、8 节 —— 结果里必须真的没课")
print("-" * 78)


def _add_struct(inp, hl):
    """同时下两条：**强制**指定某位语文老师教 C01 语文 + 禁掉他周三第 7、8 节。

    ⚠️ 必须"先指定再禁"：只下禁令的话，求解器完全可以**不给他排任何课**，
    约束就空转了（第一次写这个探针时正是这么错的，断言"他有课"直接失败）。
    """
    from openpyxl import load_workbook
    wb = load_workbook(os.path.join(inp, "input.xlsx"), read_only=True)
    rows = list(wb["教师"].iter_rows(min_row=2, values_only=True))
    wb.close()
    tid = next(str(r[0]) for r in rows if r and r[0] and str(r[2]).strip() == "语文")
    with open(os.path.join(inp, "requirements.txt"), "w", encoding="utf-8") as f:
        f.write(json.dumps({"version": 1, "constraints": [
            {"type": "assign_teacher", "teacher": tid, "class": "C01", "subject": "语文"},
            {"type": "teacher_unavailable", "teacher": tid, "days": [3], "periods": [7, 8]},
        ]}, ensure_ascii=False))
    hl["_probe_teacher"] = tid


d, inp, out = make_input("struct", _add_struct)
try:
    proc, st = run_engine(inp, out, "structprobe")
    tid = json.load(open(os.path.join(inp, "hard_limits.json"), encoding="utf-8"))["_probe_teacher"]
    note(any("结构化约束已生效" in w for w in st.get("warnings", [])),
         "引擎回显：结构化约束已生效")
    teach, name2id = load_map(out, inp)
    grid, _ = grid_of(out)
    note(teach.get(("C01", "语文")) == tid,
         "强制指定生效：C01 的语文由 %s 教（实际 %s）" % (tid, teach.get(("C01", "语文"))))
    mine = {}                       # 班ID → 这位老师在本班教的学科集合
    for (cid, subj), t in teach.items():
        if t == tid:
            mine.setdefault(cid, set()).add(subj)
    note(bool(mine), "这位老师（%s）在 %d 个班有课" % (tid, len(mine)))
    bad = []
    for cname, dd in grid.items():
        cid = name2id.get(cname, cname)
        for per, subj in dd.get("周三", []):
            if per in (7, 8) and subj in mine.get(cid, ()):
                bad.append((cname, per, subj))
    note(not bad, "周三第 7、8 节没有他的课（违规 %d 处）%s" % (len(bad), bad[:3]))
finally:
    shutil.rmtree(d, ignore_errors=True)

# ==================== 3) H29 班主任 ====================
print()
print("=" * 78)
print("3) H29：打开「班主任须在自己班任课」后，每个班班主任都要出现在本班任课表里")
print("-" * 78)


def _on_homeroom(inp, hl):
    hl["classes"] = {"homeroom_must_teach_own": True}
    # 分散班主任与同科集中分别检查。
    from openpyxl import load_workbook
    wb = load_workbook(os.path.join(inp, "input.xlsx"))
    ts = [r for r in wb["教师"].iter_rows(min_row=2, values_only=True) if r and r[0]]
    ids = [r[0] for r in ts][::2]           # 隔一个取一个 → 跨学科
    ws = wb["班级"]
    k = 0
    for r in range(2, ws.max_row + 1):
        if not ws.cell(r, 1).value:
            continue
        ws.cell(r, 4).value = ids[k] if k < len(ids) else None
        k += 1
    wb.save(os.path.join(inp, "input.xlsx"))
    wb.close()


def _concentrated(inp, hl):
    hl["classes"] = {"homeroom_must_teach_own": True}


for tag, mutate in [("h29", _on_homeroom), ("h29_concentrated", _concentrated)]:
    d, inp, out = make_input(tag, mutate)
    try:
        proc, st = run_engine(inp, out, "h29probe")
        from openpyxl import load_workbook
        # ⚠️ 必须从**改过的输入**读班主任（第一次写时读的是原始 SRC，于是断言全错）
        wb = load_workbook(os.path.join(inp, "input.xlsx"), data_only=True, read_only=True)
        rows = list(wb["班级"].iter_rows(min_row=2, values_only=True))
        homeroom = {str(r[0]): str(r[3]).strip() for r in rows if r and r[0] and r[3]}
        wb.close()
        teach, _ = load_map(out, inp)
        ok_cnt, bad = 0, []
        for cid, tid in homeroom.items():
            got = {t for (c, _s), t in teach.items() if c == cid}
            if tid in got:
                ok_cnt += 1
            else:
                bad.append((cid, tid))
        note(ok_cnt > 0 and not bad,
             "班主任都排到了本班：%d/%d 个班（未覆盖 %s）" % (ok_cnt, len(homeroom), bad[:3]))
        note(any("班主任必须教自己带的班" in w for w in st.get("warnings", [])),
             "引擎回显了这条开关的生效情况")
    finally:
        shutil.rmtree(d, ignore_errors=True)

# ==================== 4) --validate 子命令 ====================
print()
print("=" * 78)
print("4) `engine --validate`：外壳靠它做输入预检，必须是一行合法 JSON")
print("-" * 78)
p = subprocess.run([sys.executable, os.path.join(ENGINE, "engine.py"), "--validate", SRC_XLSX],
                   cwd=ENGINE, capture_output=True, text=True, encoding="utf-8",
                   errors="replace", env=dict(os.environ, PYTHONIOENCODING="utf-8"))
try:
    data = json.loads((p.stdout or "").strip())
    note(data.get("valid") is True, "预检返回 valid=true")
    note((data.get("stats") or {}).get("teachers", 0) > 0,
         "预检带回统计：教师 %s 位 / 班级 %s 个"
         % ((data.get("stats") or {}).get("teachers"), (data.get("stats") or {}).get("classes")))
except Exception as e:
    note(False, "预检 stdout 不是合法 JSON（%s）：%r" % (e, (p.stdout or "")[:120]))

# ==================== 结论 ====================
print()
print("=" * 78)
if fails:
    print()
    print("结果：有 %d 项未通过 ❌" % len(fails))
    for f in fails:
        print("   ✘ " + f)
    sys.exit(1)
print()
print("结果：全部通过 ✅")
