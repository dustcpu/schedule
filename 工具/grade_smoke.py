"""用合成教师测试满课时、两个交错走班时段、隔周自习及一个班的固定课例外。"""
from pathlib import Path
import json
import subprocess
import sys
import tempfile

from openpyxl import load_workbook
import pymupdf

ENGINE = Path(__file__).resolve().parents[1] / "engine"
sys.path.insert(0, str(ENGINE))
from verify_hard import verify_xlsx


def make_fixture(folder):
    wb = load_workbook(ENGINE / "test_input_25_new/input.xlsx")
    cls, std = wb["班级"], wb["课时标准"]
    for j, header in enumerate(["信息课时", "通用课时", "心理课时", "校本课时", "走班另排学科","班级人数"], start=6):
        cls.cell(1, j, header)
    for i in range(1, 26):
        cls.cell(i+1, 5).value = ("政史地" if i <= 4 else "物化生" if i <= 19 or i == 23
                                 else "物化地" if i <= 22 else "物化政")
        cls.cell(i+1, 6, int(i <= 13))
        cls.cell(i+1, 7, int(i > 13))
        cls.cell(i+1, 8, "单" if i % 2 else "双")
        cls.cell(i+1, 11, 40)
    cls["I24"] = 0
    cls["J24"] = "政治"
    for row in std.iter_rows(min_row=2):
        if row[0].value in ("政治", "物理"):
            row[2].value = 1
    for name in ["信息", "通用技术", "心理"]:
        std.append([name, 0, 0])
    times = wb.create_sheet("走班时间")
    times.append(["独立时间ID","周次数","连排节数","参与班级","固定时段","紧接时段"])
    times.append(["W1",4,1,"C03,C04,C13,C24","周二6、周三6、周四2、周五7"])
    times.append(["W2",4,1,"C03,C04,C20,C23",None,"W1"])
    groups = wb.create_sheet("走班教学班")
    groups.append(["教学班ID","独立时间","学科","来源班级","人数","教室","任课教师","留班学科","并入班级ID"])
    teacher = {s:t for t, _, s, *_ in list(wb["教师"].values)[1:]}
    groups.append(["G1","W1","地理","C04",15,None,None,"政治","C03"])
    groups.append([None,None,None,"C13",7,None,None,"生物"])
    groups.append(["G2","W1","生物","C03",12,"走班2",teacher["生物"],"地理"])
    groups.append(["G3","W1","政治","C03",6,None,None,None,"C24"])
    groups.append(["G4","W2","政治","C23",9,None,None,"生物","C03"])
    groups.append(["G5","W2","地理","C03",12,None,None,"政治","C20"])
    groups.append(["G6","W2","生物","C04",8,"走班1",teacher["生物"],"地理"])
    wb.save(folder / "input.xlsx")
    wb.close()
    rules = [{"type":"class_fixed_subject","class":"C23","day":4,"period":8,"subject":"政治"}]
    (folder / "requirements.txt").write_text(json.dumps({"version":1,"constraints":rules}),"utf8")
    (folder / "hard_limits.json").write_text(json.dumps({"solver":{
        "num_plans":1,"min_plans":1,"max_time_seconds":60,"teacher_candidate_k":5}}),"utf8")


def run(folder, command):
    src, dest = folder / "input", folder / "output"
    src.mkdir()
    dest.mkdir()
    make_fixture(src)
    subprocess.run([*command, str(src), str(dest), "grade_smoke"], check=True,
                   stdout=subprocess.DEVNULL, timeout=150)
    status = json.loads((dest / "status.json").read_text("utf8"))
    assert status["plans"], status["message"]
    result = dest / "result.xlsx"
    assert verify_xlsx(src, result) == 0
    wb = load_workbook(result)
    sheet = wb["方案1"]
    rows = list(sheet.values)
    assert sheet.sheet_properties.pageSetUpPr.fitToPage
    assert sheet.page_setup.orientation == "landscape"
    assert str(sheet.page_setup.paperSize) == str(sheet.PAPERSIZE_A3)
    assert sheet.page_setup.fitToWidth == sheet.page_setup.fitToHeight == 1
    assert sheet.row_dimensions[16].height >= 45 and sheet["E16"].alignment.wrap_text
    groups = {r[0]: r for r in list(wb["走班表1"].values)[1:]}
    assert groups["G1"][4] == 22 and groups["G1"][8] == "C03"
    assert groups["G1"][9] == "C04 政治 25人、C13 生物 33人"
    assert groups["G2"][9] == "C03 地理 22人"
    wb.close()
    assert len(rows) == 46
    assert all(rows[d * 9 + 9][2:27] == ("体育活动",)*25 for d in range(5))
    assert set(rows[0][27:]) == {"走班1","走班2"}
    for d, k in [(2,6),(3,6),(4,2),(5,7)]:
        a, b = rows[(d-1)*9+k:(d-1)*9+k+2]
        assert a[4].startswith("地理（本班）\n生物 → 走班2\n政治 → ") and a[25] == "政治"
        assert b[4].startswith("政治（本班）\n地理 → ") and b[21] == "地理"
        assert b[24].startswith("生物（本班）\n政治 → ")
        assert a[rows[0].index("走班2")] == b[rows[0].index("走班1")] == "生物"
    assert rows[35][24] == "政治" and rows[35][23] == "校本课"
    for i in range(1,26):
        col = [r[i+1] for r in rows[1:]]
        assert col.count("信息") == int(i <= 13) and col.count("通用技术") == int(i > 13)
        label = "心理（单）\n自习（双）" if i % 2 else "心理（双）\n自习（单）"
        assert col.count(label) == 1
    with pymupdf.open(dest / "result.pdf") as doc:
        assert len(doc) == 2, f"总览和整周课表应该各占一页，实际共 {len(doc)} 页"
        page = doc[1]
        assert (round(page.rect.width), round(page.rect.height)) == (1191, 842)
        text = page.get_text()
        assert text.count("体育活动") == 125 and text.count("第8节") == 5
        assert all(f"周{d}" in text for d in "一二三四五")
        assert text.count("（本班）") == 24 and text.count("→") == 28
    print("整周 A3 横向单页通过")
    print("25 班复合场景通过")


if __name__ == "__main__":
    cmd = [sys.argv[1]] if len(sys.argv) > 1 else [sys.executable, str(ENGINE / "engine.py")]
    if len(sys.argv) > 2:
        folder = Path(sys.argv[2])
        folder.mkdir()
        run(folder, cmd)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            run(Path(tmp), cmd)
