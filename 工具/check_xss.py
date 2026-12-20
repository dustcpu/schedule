# -*- coding: utf-8 -*-
"""恶意 xlsx / XSS 回归检查（2026-10-16 队友审计后新增）

审计指出的链：input.xlsx 里的教师ID、班级ID 会经引擎的报错文本回显到前端 →
前端若原样拼进 innerHTML 就能执行脚本 → 叠加 `csp:null` + `withGlobalTauri:true`，
注入的脚本能直接调所有自定义命令（含 open_url）→ `cmd /c start` 的 `&` 之后
变成任意命令。修复后由本脚本守住，**纯 Python，不依赖 node**：

  ① 引擎层：教师ID 里塞 XSS 载荷时，预检不能崩，且载荷在回显里**原样保留**。
     "原样"不是缺陷 —— 说明数据层不做净化，所以 ② 必须成立。
  ② 前端层：`esc()` 存在、覆盖五个字符（含属性上下文的引号），且所有把引擎文本
     拼进 innerHTML 的位置都过了它；`open_url` 有协议白名单、不再经 `cmd`。

判据是"关键写法存在"，属于**防回归**：谁把转义删了、把白名单去了，这里就红。
"""
import io
import json
import os
import re
import shutil
import sys
import tempfile

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
UI_INDEX = os.path.join(REPO, "ui", "index.html")
UI_SETTINGS = os.path.join(REPO, "ui", "settings.html")
MAIN_RS = os.path.join(REPO, "src-tauri", "src", "main.rs")
CONF = os.path.join(REPO, "src-tauri", "tauri.conf.json")
SRC_XLSX = os.path.join(REPO, "engine", "test_input_25_new", "input.xlsx")

# 经典载荷：既试标签、又试属性上下文里的引号闭合
PAYLOAD = '<img src=x onerror=alert(1)>" onmouseover="alert(2)'

fails, notes = [], []


def check(cond, ok_msg, bad_msg):
    if cond:
        print("  ✔ " + ok_msg)
    else:
        print("  ✘ " + bad_msg)
        fails.append(bad_msg)


# ---------------- ① 引擎层：恶意 xlsx ----------------
print("=" * 78)
print("① 引擎层：教师ID 里塞 XSS 载荷，预检不能崩")
print("-" * 78)
tmp = tempfile.mkdtemp(prefix="paike_xss_")
try:
    dst = os.path.join(tmp, "input.xlsx")
    shutil.copy(SRC_XLSX, dst)
    from openpyxl import load_workbook
    wb = load_workbook(dst)
    ws = wb["教师"]
    n_hit = 0
    for r in range(2, min(ws.max_row, 6) + 1):
        if ws.cell(r, 1).value:
            # 保持 ID 唯一，否则重复 ID 会在构造预检统计前被拒绝。
            ws.cell(r, 1).value = PAYLOAD if n_hit == 0 else PAYLOAD + str(n_hit)
            n_hit += 1
    ws2 = wb["班级"]
    for r in range(2, min(ws2.max_row, 4) + 1):
        if ws2.cell(r, 1).value:
            ws2.cell(r, 4).value = PAYLOAD     # 班主任列也塞一份
    wb.save(dst)
    wb.close()
    print(f"  已把「教师ID」「班主任」共 {n_hit + 2} 处换成载荷：{PAYLOAD[:30]}…")

    sys.path.insert(0, os.path.join(REPO, "engine"))
    try:
        from validate_input import validate           # 与 engine --validate 同一实现
        res = validate(dst)
        check(res.get("valid"), "预检正常返回且工作簿有效", "有效 ID 回显测试未通过预检")
        # ⚠️ 别拿整串去 json 里搜：载荷里的 `"` 在 JSON 里会变成 `\"`，搜不到是正常的。
        #    要看的是"这个值**作为数据**原样传到了前端"，所以比 stats 里的值 + 标签片段。
        stats = res.get("stats", {}) or {}
        ids = list(stats.get("teacher_ids") or [])
        tag = PAYLOAD.split('"')[0]                    # <img src=x onerror=alert(1)>
        raw = json.dumps(res, ensure_ascii=False)
        check(PAYLOAD in ids,
              "载荷原样出现在 teacher_ids 里（说明前端必须转义）",
              "载荷没进 teacher_ids —— 检查用例是否真的写进了 xlsx")
        check(tag in raw, "载荷标签片段也进了预检回显",
              "载荷标签片段没进预检回显")
        # 同样的文本若作为重复 ID 触发错误，也必须走前端转义路径。
        wb = load_workbook(dst)
        wb["教师"].cell(3, 1).value = PAYLOAD
        wb.save(dst)
        wb.close()
        duplicate = validate(dst)
        check(not duplicate["valid"] and any(PAYLOAD in e and "重复" in e for e in duplicate["errors"]),
              "重复编号进入错误回显，前端也需转义", "重复编号错误回显丢失")
    except ImportError as e:
        notes.append(f"跳过引擎实跑（缺依赖：{e}）")
        print(f"  · 跳过引擎实跑：{e}")
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# ---------------- ② 前端层：转义与白名单 ----------------
print()
print("=" * 78)
print("② 前端层：esc() 覆盖 + 关键位置都过了它 + open_url 白名单")
print("-" * 78)
idx = io.open(UI_INDEX, encoding="utf-8").read()
stg = io.open(UI_SETTINGS, encoding="utf-8").read()
rs = io.open(MAIN_RS, encoding="utf-8").read()

for name, txt in (("index.html", idx), ("settings.html", stg)):
    check("function esc(" in txt, f"{name} 有统一转义函数 esc()",
          f"{name} 找不到 esc()")
    # 五个字符都要转：属性上下文里引号同样能闭合
    m = re.search(r"function esc\(s\)\s*\{(.*?)\n    \}", txt, re.S)
    body = m.group(1) if m else ""
    check(bool(re.search(r"/\[<>&\"'\]/", body)),
          f"{name} 的 esc() 覆盖了 < > & \" ' 五个字符",
          f"{name} 的 esc() 没覆盖全部五个字符（属性注入会漏）")

REQUIRED = [
    (idx, "esc(e)", "预检失败时的异常对象"),
    (idx, "esc(w)", "预检的 warnings 列表"),
    (idx, "esc(e)).join", "预检的 errors 列表"),
    (idx, "t.map(esc)", "「书写规范」里的教师ID"),
    (idx, "esc(p.name)", "方案卡片里的方案名"),
    (stg, "esc(fc.subject)", "设置页固定课的科目（属性值）"),
    (stg, "esc(fc.note)", "设置页固定课的备注（属性值）"),
]
for txt, snippet, what in REQUIRED:
    check(snippet in txt, f"已转义：{what}", f"未转义：{what}（找不到 {snippet}）")

# open_url：协议白名单 + 不再经 cmd
check('starts_with("https://")' in rs and 'starts_with("http://")' in rs,
      "open_url 有 http/https 协议白名单", "open_url 缺协议白名单")
check('"/c", "start"' not in rs,
      "open_url 不再经 cmd（绕开命令行二次解析）", "open_url 仍在用 cmd /c start")

# CSP 只提示不判失败 —— 它要动内联脚本，单独排期
try:
    conf = json.load(io.open(CONF, encoding="utf-8"))
    csp = conf.get("app", {}).get("security", {}).get("csp")
    print(f"  · 参考：tauri.conf.json 的 csp = {csp!r}"
          + ("（仍是 null —— 转义+白名单已挡住已知链路，但 CSP 建议后续补）"
             if csp is None else ""))
except Exception as e:
    notes.append(f"读 tauri.conf.json 失败：{e}")

# ---------------- 结论 ----------------
print()
print("=" * 78)
for n in notes:
    print("  · " + n)
if fails:
    print(f"结果：有 {len(fails)} 项未通过 ❌")
    for f in fails:
        print("   ✘ " + f)
    sys.exit(1)
print("结果：全部通过 ✅")
