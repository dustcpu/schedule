# -*- coding: utf-8 -*-
"""导出层：写 result.xlsx / result.pdf / status.json（严格遵守接口协议 v1.1）。

result.xlsx：第一个 sheet 固定为「总览」，之后每个方案一个 sheet「方案N」。
result.pdf：第一页总览，之后每个方案一页（班级多则自动分页）。
status.json：UTF-8 无 BOM，code / message / plans / warnings。
"""
import os
import json
from collections import Counter
from typing import List, Dict, Any

from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill, Border, Side

from reportlab.lib.pagesizes import A3, landscape
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak
)
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle

from . import __version__ as ENGINE_VERSION
from .config import DAYS, NUM_DAYS
from .data.load import NO_TEACHER_SUBJECTS
from .data.load import Problem
from .solver.solve import Plan

HEADER_FILL = "2563EB"
SUBHEADER_FILL = "E5E7EB"
SPORTS_ACTIVITY = "体育活动"  # 附加行显示名（不参与排课）
# 走班时段配色（2026-10-09）：与校方在用课表一致 —— 连排的第一节绿、第二节黄
WALK_FILL_FIRST = "C6EFCE"
WALK_FILL_SECOND = "FFEB9C"


# ---------------------------------------------------------------- 字体
def _esc(s: str) -> str:
    """转义 reportlab 段落里的最小 HTML（用户文本可能含 & < >）。"""
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def register_font() -> str:
    """注册中文字体，失败退回 Helvetica（PDF 不允许中文乱码，见协议 §4）。"""
    for name, path in (
        ("MSYH", "C:/Windows/Fonts/msyh.ttc"),
        ("SimSun", "C:/Windows/Fonts/simsun.ttc"),
        ("SimHei", "C:/Windows/Fonts/simhei.ttf"),
    ):
        try:
            if os.path.exists(path):
                pdfmetrics.registerFont(TTFont(name, path))
                return name
        except Exception:
            continue
    return "Helvetica"


# ---------------------------------------------------------------- Excel
def write_xlsx(path: str, plans: List[Plan], problem: Problem) -> None:
    cfg = problem.config
    wb = Workbook()

    # 总览 sheet（协议：第一个 sheet 固定为「总览」）
    ws = wb.active
    ws.title = "总览"
    thin = Side(style="thin", color="9CA3AF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # 特殊要求「覆盖度」提示（2026-10-11）
    # 只有真的存在"未生效"时才占位 —— 大多数情况（没用特殊要求 / 全部生效）
    # 布局与以前逐字一致，零回归。写在表格**上方**：教务打开文件看的就是第一屏。
    cov = problem.req_coverage or {}
    n_bad = int(cov.get("bad", 0) or 0)
    notes = [str(x) for x in (cov.get("notes") or [])][:10]
    top = 1
    if n_bad:
        warn_font = Font(bold=True, color="9C0006")
        warn_fill = PatternFill("solid", fgColor="FFC7CE")
        c = ws.cell(row=1, column=1,
                    value=f"⚠ 特殊要求共 {cov.get('total', 0)} 条，"
                          f"其中 {n_bad} 条没有生效（不会排进课表，请核对后再使用）")
        c.font = warn_font
        c.fill = warn_fill
        c.alignment = Alignment(horizontal="left", vertical="center")
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=4)
        ws.row_dimensions[1].height = 20
        for k, note in enumerate(notes, start=2):
            cc = ws.cell(row=k, column=1, value="· " + note)
            cc.font = Font(color="9C0006")
            cc.alignment = Alignment(horizontal="left", vertical="center")
            ws.merge_cells(start_row=k, start_column=1, end_row=k, end_column=4)
        top = 2 + len(notes) + 1          # 空一行，再放方案表

    headers = ["编号", "方案名", "评分", "特点"]
    for j, h in enumerate(headers, start=1):
        c = ws.cell(row=top, column=j, value=h)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor=HEADER_FILL)
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border
    for i, p in enumerate(plans, start=top + 1):
        vals = [p.index, p.name, p.score, p.note]
        for j, v in enumerate(vals, start=1):
            c = ws.cell(row=i, column=j, value=v)
            c.alignment = Alignment(horizontal="center" if j != 4 else "left",
                                    vertical="center", wrap_text=j == 4)
            c.border = border
        ws.row_dimensions[i].height = 46
    ws.column_dimensions["A"].width = 8
    ws.column_dimensions["B"].width = 18
    ws.column_dimensions["C"].width = 8
    ws.column_dimensions["D"].width = 88

    # 每个方案一个 sheet：横向总表（行 = 天 × 节，列 = 每个行政班）
    # 2026-10-09 改版：原先是"每班一块、纵向堆在同一个 sheet 里"（25 块 × 13 行），
    # 现改为一张总表，便于整体查看，形态与校方在用课表一致。
    for p in plans:
        w = wb.create_sheet(f"方案{p.index}")
        _write_timetable_sheet(w, p, problem, border)

    # 每个方案一张任课表：课表网格自 2026-10-01 起为「学科\n教师」两行，
    # verify_hard.load_result_grids 已同步改为取第一行作学科，二者必须一起改；
    # 任课信息另出 sheet，便于按班级查看。
    for p in plans:
        _write_assign_sheet(wb, f"任课表{p.index}", p, problem, border)
        _write_walk_sheet(wb, f"走班表{p.index}", p, problem, border)

    # 工作簿中的名称、编号和备注均为文本，不让表格软件将它们解释为公式。
    for sheet in wb:
        for row in sheet:
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"
    wb.save(path)


def _timetable_rows(plan: Plan, problem: Problem):
    """横向总表的数据（含表头）—— Excel 与 PDF 共用，保证两种输出形态一致。

    返回 (rows, fills)：fills 与 rows 同形，值为该格的填充色（None = 不上色）。
    行 = 天 × 节（末尾可附加体育活动行），列 = 周 | 节 | 各班。形态对齐校方在用课表。
    """
    cfg = problem.config
    labels = cfg.period_labels()
    classes = problem.classes
    # 独立走班教室在右侧附列，借用行政班的教室无需重复。
    rooms = sorted({tc.classroom for tc in problem.teaching_classes
                    if not tc.host and tc.classroom.startswith("走班")})
    room_grid = {}
    blocks = {slot.id: slot.block for slot in problem.walk_slots}
    for tc in problem.teaching_classes:
        if not tc.host and tc.classroom in rooms:
            for day, start in plan.walk_at.get(tc.slot, []):
                for k in range(blocks[tc.slot]):
                    room_grid[tc.classroom, day, start + k] = tc.subject
    rows: List[List[str]] = [["周", "节"] + [ci.name or ci.id for ci in classes] + rooms]
    fills: List[List[Any]] = [[None] * len(rows[0])]
    for d in range(1, NUM_DAYS + 1):
        for k, per in enumerate(cfg.periods()):
            row = [DAYS[d - 1] if k == 0 else "", labels[per - 1]]
            fl: List[Any] = [None, None]
            for ci in classes:
                txt, fill = _cell_render(plan, ci.id, d, per, problem)
                week = ci.alternating.get(txt)
                if week:
                    other = "双" if week == "单" else "单"
                    txt = f"{txt}（{week}）\n自习（{other}）"
                    fill = "E0F2FE"
                row.append(txt)
                fl.append(fill)
            for room in rooms:
                subject = room_grid.get((room, d, per), "")
                row.append(subject)
                fl.append(WALK_FILL_FIRST if subject else None)
            rows.append(row)
            fills.append(fl)
        if getattr(cfg.schedule, "sports_activity", True):
            rows.append(["", cfg.activity_label()] + [SPORTS_ACTIVITY] * len(classes) + [""] * len(rooms))
            fills.append([None] * len(rows[0]))
    return rows, fills


def _write_timetable_sheet(w, plan: Plan, problem: Problem, border) -> None:
    """一张横向总表：行 = 天 × 节，列 = 每个行政班。

    2026-10-09 改版：原先是"每班一块、纵向堆在同一个 sheet 里"，
    现改为一张总表，便于整体查看与横向打印，形态与校方在用课表一致。
    格子只写学科；教师信息见「任课表N」。
    """
    rows, fills = _timetable_rows(plan, problem)
    for r, row in enumerate(rows, start=1):
        _write_row(w, r, row, border, header=(r == 1), fills=fills[r - 1])

    w.column_dimensions["A"].width = 6
    w.column_dimensions["B"].width = 20
    for j in range(3, len(rows[0]) + 1):
        width = max(12, max(len(line) * 2 + 2 for row in rows for line in row[j - 1].split("\n")))
        w.column_dimensions[w.cell(row=1, column=j).column_letter].width = min(width, 34)
    w.sheet_properties.pageSetUpPr.fitToPage = True
    w.page_setup.orientation = "landscape"
    w.page_setup.paperSize = w.PAPERSIZE_A3
    w.page_setup.fitToWidth = 1
    w.page_setup.fitToHeight = 1
    w.freeze_panes = "C2"     # 横向滚动时锁定「周 / 节」两列


def _write_row(w, r: int, cells: List[str], border, header: bool = False,
               fills: List[Any] = None) -> None:
    """写一行：统一加边框 / 居中 / 自动换行（走班格是多行文本，必须 wrap）。

    fills：与 cells 同形，非空处按该颜色填充（走班时段标记）。
    """
    multiline = any(isinstance(v, str) and "\n" in v for v in cells)
    for j, v in enumerate(cells, start=1):
        c = w.cell(row=r, column=j)
        if v:
            c.value = v
        c.border = border
        c.alignment = Alignment(horizontal="center", vertical="center",
                                wrap_text=multiline)
        if header:
            c.font = Font(bold=True)
            c.fill = PatternFill("solid", fgColor=SUBHEADER_FILL)
        elif fills and j - 1 < len(fills) and fills[j - 1]:
            c.fill = PatternFill("solid", fgColor=fills[j - 1])
    w.row_dimensions[r].height = max(18, 15 * max(str(v).count("\n") + 1 for v in cells))


def _walk_here(plan: Plan, class_id: str, d: int, per: int, problem: Problem):
    """这一格该班是否在走班？是则返回 (独立时间ID, 起始节, 相对第几节)。"""
    if not getattr(problem, "walk_enabled", False):
        return None
    slots = {s.id: s for s in problem.walk_slots}
    for sid, starts in (getattr(plan, "walk_at", None) or {}).items():
        s = slots.get(sid)
        if not s or not any(tc.slot == sid and class_id in tc.source_classes for tc in problem.teaching_classes):
            continue
        block = max(1, int(s.block))
        for sd, sp in starts:
            if sd == d and sp <= per <= sp + block - 1:
                return sid, sp, per - sp
    return None


def _walk_text(class_id: str, sid: str, problem: Problem) -> str:
    """走班格的显示文本：该班这一节分别去哪些教学班、上哪门课。"""
    lines = []
    for tc in problem.teaching_classes:
        if tc.slot != sid or class_id not in tc.source_classes:
            continue
        lines.append(f"{tc.subject} → {tc.classroom or '走班教室'}")
    return "\n".join(lines)


def _cell_render(plan: Plan, class_id: str, d: int, per: int, problem: Problem):
    """返回 (显示文本, 填充色)。填充色为 None 表示不上色。

    - 有常规课 → 学科
    - 走班格   → 多行「学科 → 去向」，并按时段第几节上色
    """
    subj = plan.grid.get((class_id, d, per), "")
    w = _walk_here(plan, class_id, d, per, problem)
    if not w:
        return subj, None
    sid, _sp, k = w
    prefix = f"{subj}（本班）\n" if subj else ""
    return prefix + _walk_text(class_id, sid, problem), (WALK_FILL_FIRST if k == 0 else WALK_FILL_SECOND)


def _fmt_walk_time(plan: Plan, sid: str, problem: Problem) -> str:
    """把某个独立时间在该方案里的落位格式化成「周二 第7-8节；周四 第3-4节」。"""
    s = next((x for x in problem.walk_slots if x.id == sid), None)
    if not s:
        return ""
    block = max(1, int(s.block))
    parts = []
    for d, sp in (getattr(plan, "walk_at", None) or {}).get(sid, []):
        label = DAYS[d - 1] if 1 <= d <= NUM_DAYS else "?"
        parts.append(f"{label} 第{sp}-{sp + block - 1}节" if block > 1
                     else f"{label} 第{sp}节")
    return "；".join(parts)


def _teacher_labels(problem):
    counts = Counter(t.name for t in problem.teachers.values())
    return {tid: f"{t.name}({tid})" if counts[t.name] > 1 else t.name
            for tid, t in problem.teachers.items()}


def _write_walk_sheet(wb, sheet_name: str, plan: Plan, problem: Problem, border) -> None:
    """走班明细：教学班 / 独立时间 / 学科 / 来源 / 合计 / 教室 / 教师 / 时段。

    走班未启用时不建这张表（行为与之前完全一致）。
    """
    if not getattr(problem, "walk_enabled", False):
        return
    w = wb.create_sheet(sheet_name)
    header = ["教学班", "独立时间", "学科", "来源（班级　人数）",
              "外出人数", "教室", "任课教师", "本方案时段", "并入班级", "留班安排"]
    for j, v in enumerate(header, start=1):
        c = w.cell(row=1, column=j, value=v)
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", fgColor=SUBHEADER_FILL)
        c.border = border
    r = 2
    by_id = {ci.id: ci for ci in problem.classes}
    labels = _teacher_labels(problem)
    regular = {s.id: s.regular for s in problem.walk_slots}
    away = {}
    for tc in problem.teaching_classes:
        for cid, n in tc.sources:
            away[tc.slot, cid] = away.get((tc.slot, cid), 0) + n
    for tc in problem.teaching_classes:
        src = "、".join(f"{cid} {n or '未填'}" for cid, n in tc.sources)
        stays = []
        for cid in tc.source_classes:
            if cid in regular[tc.slot]:
                count = f"{by_id[cid].size - away[tc.slot, cid]}人" if by_id[cid].size else ""
                stays.append(f"{cid} {regular[tc.slot][cid]} {count}".strip())
        tid = plan.assign.get((tc.host, tc.subject)) if tc.host else tc.teacher_id
        vals = [tc.id, tc.slot, tc.subject, src, tc.size if all(n for _, n in tc.sources) else "",
                tc.classroom, labels.get(tid, tid) or "（未指定）",
                _fmt_walk_time(plan, tc.slot, problem), tc.host, "、".join(stays)]
        fill = WALK_FILL_FIRST
        for j, v in enumerate(vals, start=1):
            c = w.cell(row=r, column=j, value=v)
            c.border = border
            c.alignment = Alignment(horizontal="center", vertical="center",
                                    wrap_text=(j in (4, 8, 10)))
            if j == 1:
                c.fill = PatternFill("solid", fgColor=fill)
        r += 1
    w.freeze_panes = "B2"
    widths = [16, 14, 12, 30, 12, 16, 16, 42, 14, 32]
    for j, wd in enumerate(widths, start=1):
        w.column_dimensions[w.cell(row=1, column=j).column_letter].width = wd


def _write_assign_sheet(wb, sheet_name: str, plan: Plan, problem: Problem, border) -> None:
    """任课表：(班级 × 学科) → 教师姓名。

    重名教师写成「姓名(T012)」，便于校验器反查教师ID。
    """
    # 需要教师的学科（按出现顺序，保持可读）
    subjects = []
    seen = set()
    for c in problem.courses:
        if c.subject in NO_TEACHER_SUBJECTS or c.subject in seen:
            continue
        seen.add(c.subject)
        subjects.append(c.subject)

    labels = _teacher_labels(problem)

    w = wb.create_sheet(sheet_name)
    header = ["班级ID", "班级名称"] + subjects
    for cj, val in enumerate(header, start=1):
        c = w.cell(row=1, column=cj, value=val)
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", fgColor=SUBHEADER_FILL)
        c.border = border
    for ri, ci in enumerate(problem.classes, start=2):
        w.cell(row=ri, column=1, value=ci.id).border = border
        w.cell(row=ri, column=2, value=(ci.name or ci.id)).border = border
        for cj, s in enumerate(subjects, start=3):
            tid = plan.assign.get((ci.id, s))
            c = w.cell(row=ri, column=cj, value=labels.get(tid, tid) or "—")
            c.border = border
            c.alignment = Alignment(horizontal="center", vertical="center")
    w.column_dimensions["A"].width = 10
    w.column_dimensions["B"].width = 16
    for cj in range(3, 3 + len(subjects)):
        w.column_dimensions[w.cell(row=1, column=cj).column_letter].width = 12


# ---------------------------------------------------------------- PDF
def write_pdf(path: str, task_id: str, plans: List[Plan], problem: Problem,
              requirements: str) -> None:
    cfg = problem.config
    font = register_font()
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("T", parent=styles["Title"], fontName=font,
                                 fontSize=16, leading=22)
    body = ParagraphStyle("B", parent=styles["Normal"], fontName=font,
                          fontSize=9, leading=13)

    # A3 横向：25 个班横向排开，与校方在用课表的形态一致
    doc = SimpleDocTemplate(path, pagesize=landscape(A3),
                            leftMargin=12 * mm, rightMargin=12 * mm,
                            topMargin=12 * mm, bottomMargin=12 * mm)
    story: List[Any] = []

    # 第 1 页：总览
    story.append(Paragraph("排课结果总览", title_style))
    story.append(Spacer(1, 6 * mm))
    story.append(Paragraph(f"任务 ID：{_esc(task_id)}", body))
    story.append(Paragraph(f"班级数：{len(problem.classes)}　　方案数：{len(plans)}", body))
    if problem.req_coverage.get("understood"):
        story.append(Spacer(1, 3 * mm))
        story.append(Paragraph("本次特殊要求", body))
        for text in problem.req_coverage["understood"]:
            story.append(Paragraph(_esc(text), body))
    elif requirements:
        story.append(Spacer(1, 3 * mm))
        story.append(Paragraph(f"特殊要求：{_esc(requirements[:60])}", body))

    # 特殊要求「覆盖度」提示（2026-10-11）：与 result.xlsx 的「总览」页同一口径 ——
    # 只要存在"未生效"的要求就红字列出，避免课表悄悄少了要求、而看的人不知道。
    cov = problem.req_coverage or {}
    if int(cov.get("bad", 0) or 0):
        story.append(Spacer(1, 3 * mm))
        story.append(Paragraph(
            f'<font color="#9C0006"><b>⚠ 特殊要求共 {cov.get("total", 0)} 条，'
            f'其中 {cov.get("bad")} 条没有生效（不会排进课表，请核对后再使用）：</b></font>',
            body))
        for note in [str(x) for x in (cov.get("notes") or [])][:10]:
            story.append(Paragraph(
                f'<font color="#9C0006">· {_esc(note)}</font>', body))
    story.append(Spacer(1, 5 * mm))

    data = [["编号", "方案名", "评分", "特点"]]
    for p in plans:
        data.append([str(p.index), p.name, f"{p.score:.1f}", Paragraph(_esc(p.note), body)])
    t = Table(data, colWidths=[16 * mm, 32 * mm, 16 * mm, 205 * mm])
    t.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), font),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#" + HEADER_FILL)),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (2, -1), "CENTER"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(t)

    # 每方案一页：横向总表（行 = 天 × 节，列 = 每个行政班）
    for p in plans:
        story.append(PageBreak())
        story.append(Paragraph(f"方案{p.index}：{p.name}　评分 {p.score:.1f}", title_style))
        story.append(Spacer(1, 3 * mm))
        rows, fills = _timetable_rows(p, problem)
        cell_style = ParagraphStyle("cell", fontName=font, fontSize=6.5, leading=8,
                                    alignment=1)  # TA_CENTER
        # 先为多去向的班级预留列宽，避免同一目的地折成两三行挤出下一页。
        avail = doc.width - 14
        first_two = [6 * mm, 23 * mm]
        available = avail - sum(first_two)
        desired = [max(pdfmetrics.stringWidth(line, font, 6.5) + 3
                       for row in rows for line in row[j].split("\n"))
                   for j in range(2, len(rows[0]))]
        extra = (available - sum(desired)) / len(desired)
        widths = [wd + extra if extra >= 0 else wd * available / sum(desired) for wd in desired]
        widths = first_two + widths
        rendered = [
            [Paragraph(_esc(v).replace("\n", "<br/>"), cell_style)
             if "\n" in v or pdfmetrics.stringWidth(v, font, 6.5) + 2 > widths[j] else v
             for j, v in enumerate(row)]
            for row in rows]
        tbl = Table(rendered, colWidths=widths, repeatRows=1)
        cmds = [
            ("FONTNAME", (0, 0), (-1, -1), font),
            ("FONTSIZE", (0, 0), (-1, -1), 6.5),
            ("LEADING", (0, 0), (-1, -1), 8),
            ("LEFTPADDING", (0, 0), (-1, -1), 1),
            ("RIGHTPADDING", (0, 0), (-1, -1), 1),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#" + SUBHEADER_FILL)),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 1),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
        ]
        # 走班时段按格上色（与 Excel 一致：连排第一节绿、第二节黄）
        for ri, fl in enumerate(fills):
            if ri >= len(rendered):
                break
            for ci_, fill in enumerate(fl):
                if fill:
                    cmds.append(("BACKGROUND", (ci_, ri), (ci_, ri),
                                 colors.HexColor("#" + fill)))
        tbl.setStyle(TableStyle(cmds))
        story.append(tbl)

    doc.build(story)


# ---------------------------------------------------------------- status.json
def write_status(path: str, task_id: str, code: int, message: str,
                 plans: List[Plan], warnings: List[str]) -> None:
    payload = {
        "task_id": task_id,
        "code": code,
        "message": message,
        # 打包用了 --noconsole（协议 §2），stdout 版本号在发布形态不可见，
        # 故在此冗余一份，便于外壳与用户追溯引擎版本。
        "engine_version": ENGINE_VERSION,
        "plans": [
            {"index": p.index, "name": p.name, "score": p.score, "note": p.note}
            for p in plans
        ],
        "warnings": warnings,
    }
    # UTF-8 无 BOM（协议 §7）
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
