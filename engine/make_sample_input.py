# -*- coding: utf-8 -*-
"""生成最小可用测试 input.xlsx（协议 §10 要求算法团队交付一份供外壳联调）。

用法: python make_sample_input.py <输出路径.xlsx> [班级数]

新格式（4 个 sheet，「任课安排」可选）：
  教师 | 班级 | 课时标准 | 任课安排（可选）
本脚本**故意不生成「任课安排」**，用来覆盖「不指定教师、由引擎决定任课」这条路径。

说明：数据全部为占位符（团队约定不写真实教师/学生姓名），教师用 T01/T02… 编号。
"""
import sys

from openpyxl import Workbook

# (学科, 选考周课时, 非选考周课时, 连堂节数, 连堂日, 教师数)
# 连堂日 = 第几天连堂（1=周一…5=周五）；连堂只在第 1-2 节或第 4-5 节。
STANDARDS = [
    ("语文", 6, 6, 2, 3, 2),
    ("数学", 6, 6, 2, 2, 2),
    ("英语", 6, 6, 2, 4, 2),
    ("物理", 5, 0, 0, 0, 1),
    ("化学", 4, 0, 0, 0, 1),
    ("生物", 4, 0, 0, 0, 1),
    ("政治", 4, 0, 0, 0, 1),
    ("历史", 4, 0, 0, 0, 1),
    ("地理", 4, 0, 0, 0, 1),
    ("体育", 2, 2, 0, 0, 1),
    ("艺术", 1, 1, 0, 0, 1),
    ("班会", 1, 1, 0, 0, 0),
    ("研究性学习", 1, 1, 0, 0, 0),
    ("校本课", 1, 1, 0, 0, 0),
]

# 选科组合（字符须是 物/化/生/政/史/地 之一），依次分配给各班
ELECTIVES = ["物化生", "物化地", "政史地", "史地生"]


def build(path: str, n_classes: int = 4, *, template: bool = False, walk: bool = False) -> None:
    wb = Workbook()

    # ---- 教师 ----
    ws = wb.active
    ws.title = "教师"
    ws.append(["教师ID", "教师姓名", "任教学科", "职务"])
    # 先按学科铺开教师，再回填班主任：班主任取前 n_classes 位，且必须真实存在
    teacher_ids = []          # [(教师ID, 学科)]
    tid = 1
    for subj, _, _, _, _, cnt in STANDARDS:
        for _ in range(cnt):
            t = f"T{tid:02d}"
            ws.append([t, f"教师{tid:02d}", subj, None])
            teacher_ids.append((t, subj))
            tid += 1
    if n_classes > len(teacher_ids):
        raise SystemExit(f"班级数不能超过教师数 {len(teacher_ids)}")

    # ---- 班级 ----
    ws = wb.create_sheet("班级")
    ws.append(["班级ID", "班级名称", "年级", "班主任", "选科"])
    for i in range(n_classes):
        ws.append([
            f"C{i + 1:02d}",
            f"高二({i + 1})班",
            "高二",
            teacher_ids[i][0],                    # 班主任
            ELECTIVES[i % len(ELECTIVES)],
        ])

    # ---- 课时标准 ----
    ws = wb.create_sheet("课时标准")
    ws.append(["学科", "选考周课时", "非选考周课时", "连堂节数", "连堂日"])
    for subj, elec, non_elec, block, day, _ in STANDARDS:
        ws.append([subj, elec, non_elec, block, day])

    # ---- 自检：每班周课时合计不得超过 5 天 × 8 节 = 40 ----
    subj_map = {"物": "物理", "化": "化学", "生": "生物",
                "政": "政治", "史": "历史", "地": "地理"}
    for i in range(n_classes):
        chosen = {subj_map[ch] for ch in ELECTIVES[i % len(ELECTIVES)] if ch in subj_map}
        total = sum((elec if subj in chosen else non_elec)
                    for subj, elec, non_elec, _, _, _ in STANDARDS)
        if total > 40:
            raise SystemExit(f"班级 C{i + 1:02d} 周课时合计 {total} 超过 40，请调低课时标准")

    if template or walk:
        # 随程序交付的工作簿从零生成，不复制任何历史文件、作者元数据或隐藏内容。
        from openpyxl.comments import Comment
        from openpyxl.styles import Alignment, Font, PatternFill
        wb.properties.creator = "排课助手"
        for name, header in (
            ("任课安排", ["教师ID", "班级ID", "学科"]),
            ("走班时间", ["独立时间ID", "周次数", "连排节数", "参与班级"]),
            ("走班教学班", ["教学班ID", "独立时间", "学科", "来源班级", "人数", "教室", "任课教师"]),
        ):
            wb.create_sheet(name).append(header)
        if walk:
            if n_classes != 4:
                raise ValueError("走班演示使用 4 个行政班")
            wb["走班时间"].append(["W01", 4, 1, "C01,C02"])
            wb["走班教学班"].append(["G01", "W01", "化学", "C01", 20, "R01", "T08"])
            wb["走班教学班"].append([None, None, None, "C02", 18])
        for sheet in wb:
            sheet.freeze_panes = "B2"
            sheet.sheet_view.showGridLines = True
            sheet.row_dimensions[1].height = 28
            sheet.sheet_properties.tabColor = "146C69" if sheet.max_row > 1 else "4974AA"
            for c in sheet[1]:
                sheet.column_dimensions[c.column_letter].width = 21
                c.fill = PatternFill("solid", fgColor=sheet.sheet_properties.tabColor.rgb)
                c.font = Font(name="微软雅黑", size=11, color="FFFFFF", bold=True)
                c.alignment = Alignment(horizontal="center", vertical="center")
            for i in range(2, sheet.max_row + 1):
                sheet.row_dimensions[i].height = 21
                for c in sheet[i]:
                    c.alignment = Alignment(horizontal="center", vertical="center")
                    if i % 2 == 0:
                        c.fill = PatternFill("solid", fgColor="EAF4F3")
        for sheet, cell, note in (
            ("教师", "A1", "前 3 张工作表为虚构示例。正式排课请替换示例行，保留首行。教师编号不可重复。"),
            ("班级", "D1", "建议使用教师ID。开启班主任教本班时，请核对其任教学科和班级课时。"),
            ("课时标准", "C1", "语文、数学、英语等必修科目按本列课时排课。每周课时须为非负整数。"),
            ("课时标准", "E1", "周一到周五填 1 到 5。语数英按软件设置，其他科目须取消仅语数英允许连堂。"),
            ("任课安排", "A1", "可留空。例：T01、C01、语文，分别填在 A、B、C 列。"),
            ("走班时间", "A1", "可留空。例：W01、4、1、C01,C02。独立时间ID须与走班教学班一致。"),
            ("走班教学班", "A1", "可留空。例：G01、W01、化学、C01、20、R01、T08。每个来源班级填一行。"),
        ):
            wb[sheet][cell].comment = Comment(note, "排课助手")
    wb.save(path)
    print(f"已生成 {path}（{n_classes} 个班，{len(teacher_ids)} 位教师，未指定常规任课）")


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "sample_input.xlsx"
    n = int(sys.argv[2]) if len(sys.argv) > 2 and not sys.argv[2].startswith("--") else 4
    build(out, n, template="--template" in sys.argv, walk="--walk" in sys.argv)
