# -*- coding: utf-8 -*-
"""硬约束自检：验证求解结果是否真的满足 H1-H5（跑通 ≠ 正确）。

用法:
    python verify_hard.py <输入目录> [方案序号]                 # 重新求解后自检
    python verify_hard.py <输入目录> --xlsx <result.xlsx>       # 校验真正交付出去的那份文件

注意：默认模式是「重新求解再校验」，校验的是内存里刚算出来的方案，
      不等于 result.xlsx 里那一份（求解带随机性）。要验证交付物请用 --xlsx。

检查项：
  H1 每格唯一且不为空
  H2 每班每科周课时 == 需求
  H3 教师冲突（同一教师同一天同一节不带多个班）
  H4 固定课落在指定 (天, 节)
  H5 连堂：连堂日该科节数 == 块长×块数，且位置连续

--xlsx 模式额外检查交付质量：
  结构（sheet 名 / 输出文件数）· 方案两两差异率 · 评分是否雷同 · warnings 是否重复
"""
import json
import re
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from scheduler.config import DAYS, NUM_DAYS
from scheduler.data.load import load_problem, NO_TEACHER_SUBJECTS
from scheduler.data.validate import validate
from scheduler.solver.model import build_model
from scheduler.solver.solve import solve_plans


def check_plan(problem, plan, *, exported=False) -> list:
    from dataclasses import replace
    if exported:
        plan = replace(plan, grid=dict(plan.grid))
    cfg = problem.config
    periods = cfg.periods()
    days = list(range(1, NUM_DAYS + 1))
    errs = []
    # 走班科目由「走班格」承载：课时与任课都在走班表里核算，
    # 常规校验（H2/H25）跳过它们（2026-10-09）
    # 只豁免实际参加走班的课程，不能按学科跳过其他班。

    # 走班格在求解结果中为空，在交付文件中必须完整列出各个去向。
    walk_cells = {}
    walk_teachers = defaultdict(list)
    walk_occupied = set()
    assigned_classes = {}
    assigned_rooms = set()
    linked = {}
    blocks = {s.id: s.block for s in problem.walk_slots}
    for group in problem.walk_slots if problem.walk_enabled else []:
        starts = plan.walk_at.get(group.id, [])
        if len(starts) != group.times_per_week or (group.starts and sorted(group.starts) != sorted(starts)):
            errs.append(f"走班 {group.id} 的次数或固定时段不符")
        if group.follows:
            expected = [(d, k + blocks[group.follows]) for d, k in plan.walk_at.get(group.follows, [])]
            if sorted(starts) != sorted(expected):
                errs.append(f"走班 {group.id} 未紧接 {group.follows}")
        if not group.starts and any(sum(day == d for day, _ in starts) > (group.times_per_week + 4) // 5 for d in days):
            errs.append(f"走班 {group.id} 同日次数过多")
        for day, start in starts:
            noon = cfg.schedule.morning_periods
            if start <= noon < start + group.block - 1 or (group.follows and start == noon + 1):
                errs.append(f"走班 {group.id} 跨午休")
            for per in range(start, start + group.block):
                if day not in days or per not in periods or (group.id, day, per) in walk_occupied:
                    errs.append(f"走班 {group.id} 的时段越界或重叠")
                walk_occupied.add((group.id, day, per))
                members = set(group.regular)
                for cid, subject in group.regular.items():
                    linked[cid, day, per] = subject
                for tc in problem.teaching_classes:
                    if tc.slot != group.id:
                        continue
                    if tc.classroom:
                        if (tc.classroom, day, per) in assigned_rooms:
                            errs.append(f"走班教室冲突：{tc.classroom} 周{day}第{per}节")
                        assigned_rooms.add((tc.classroom, day, per))
                    for cid in tc.source_classes:
                        members.add(cid)
                        walk_cells.setdefault((cid, day, per), []).append(f"{tc.subject} → {tc.classroom or '走班教室'}")
                    if tc.teacher_id:
                        walk_teachers[tc.teacher_id, day, per].append(tc.id)
                        for sc in problem.structured:
                            if sc.teacher != tc.teacher_id or day not in sc.days:
                                continue
                            if ((sc.type == "teacher_unavailable" and (not sc.periods or per in sc.periods))
                                    or (sc.type == "teacher_no_double_day" and group.block > 1)):
                                errs.append(f"走班 {tc.id} 与教师要求冲突：{sc.describe(problem)}")
                for cid in members:
                    if assigned_classes.setdefault((cid, day, per), group.id) != group.id:
                        errs.append(f"走班班级冲突：{cid} 周{day}第{per}节")
    for key, subject in linked.items():
        if key not in walk_cells and plan.grid.get(key) != subject:
            errs.append(f"接收班同步课不符：{key} 应上{subject}")
    # H1 每格唯一且不为空
    for ci in problem.classes:
        for d in days:
            for p in periods:
                key = ci.id, d, p
                if key in walk_cells:
                    subject = linked.get(key)
                    if exported:
                        prefix = [f"{subject}（本班）"] if subject else []
                        expected = "\n".join(prefix + walk_cells[key])
                    else:
                        expected = subject
                    if plan.grid.get(key) != expected:
                        errs.append(f"走班去向或占用错误: {ci.id} 周{d} 第{p}节")
                    if exported and subject:
                        plan.grid[key] = subject
                elif not plan.grid.get(key):
                    errs.append(f"H1 空格: {ci.id} 周{d} 第{p}节")

    # H2 周课时
    for c in problem.courses:
        if c.is_walk:
            continue
        cnt = sum(1 for (cid, _d, _p), s in plan.grid.items()
                  if cid == c.class_id and s == c.subject)
        if cnt != c.weekly:
            errs.append(f"H2 课时不符: {c.class_id} {c.subject} 期望{c.weekly} 实际{cnt}")

    # H3 教师冲突 —— 必须优先读 plan.assign（求解器决定的任课）。
    # 只读 courses.teacher_id 会在其变为 None（候选 >1 人）后使 `if t:` 恒假，
    # 导致 H3 检查被整体跳过、永远报"全部满足"（假绿）。
    assign = dict(getattr(plan, "assign", None) or {})
    if not assign:
        # 只有存在"真正的决策空间"（候选 >1 人）时才算缺失；
        # 候选恒为 1 人（全部显式指派）时回落到 teacher_id 是合法的。
        if any(c.has_teacher_decision for c in problem.courses):
            # 硬断言：有多候选课程却没有任课解，说明求解/提取链断了，必须显式报错
            errs.append(
                "H25 任课解缺失：存在多候选教师课程，但 plan.assign 为空"
                "（教师分配未纳入求解或解提取失败）")
        assign = {(c.class_id, c.subject): c.teacher_id
                  for c in problem.courses if c.teacher_id}
    slot = defaultdict(list)
    slot.update(walk_teachers)
    for (cid, d, p), s in plan.grid.items():
        t = assign.get((cid, s))
        if t:
            slot[(t, d, p)].append(cid)
    for (t, d, p), cids in slot.items():
        if len(cids) > 1:
            errs.append(f"H3 教师冲突: {t} 周{d} 第{p}节 同时带 {cids}")

    # H25 教师任职资格：每门课恰好一位教师，且在候选集内、学科匹配
    for c in problem.courses:
        if c.subject in NO_TEACHER_SUBJECTS or c.is_walk:
            continue
        if not (c.teacher_candidates or c.teacher_id):
            errs.append(f"H25 无候选教师: {c.class_id} {c.subject}")
            continue
        t = assign.get((c.class_id, c.subject))
        if not t:
            errs.append(f"H25 未指派教师: {c.class_id} {c.subject}")
        elif c.teacher_candidates and t not in c.teacher_candidates:
            errs.append(f"H25 任课不在候选集: {c.class_id} {c.subject} -> {t}")
        elif (problem.teachers.get(t) and problem.teachers[t].subject
              and problem.teachers[t].subject != c.subject):
            errs.append(f"H25 跨学科任课: {t}（任教{problem.teachers[t].subject}）"
                        f" 教 {c.class_id} 的{c.subject}")

    # H29 班主任须在本班至少任课 1 节（设置页开关，默认关）
    if getattr(cfg, "homeroom_must_teach_own", False):
        for ci in problem.classes:
            tid = (getattr(ci, "homeroom", "") or "").strip()
            if not tid or not problem.teachers.get(tid):
                continue
            subj_of_t = problem.teachers[tid].subject
            # 本班若没有他任教的学科（未开课/周课时0），这条要求不适用，
            # 加载层已告警；这里跳过，避免把"不适用"误判成"没做到"。
            if not any(c.class_id == ci.id and c.subject == subj_of_t
                       and c.subject not in NO_TEACHER_SUBJECTS and not c.is_walk
                       for c in problem.courses):
                continue
            if not any(assign.get((ci.id, c.subject)) == tid
                       and c.class_id == ci.id for c in problem.courses):
                errs.append(f"H29 班主任没教自己带的班: {ci.id} 班主任 {tid}"
                            f"（任教{subj_of_t}）")

    # H4 固定课
    for fc in cfg.fixed_classes:
        if not (1 <= fc.day <= NUM_DAYS) or fc.period not in periods:
            continue
        for ci in problem.classes:
            declared = any(c.class_id == ci.id and c.subject == fc.subject and not c.is_walk
                           for c in problem.courses)
            if not declared:
                continue
            got = plan.grid.get((ci.id, fc.day, fc.period))
            if got != fc.subject:
                errs.append(f"H4 固定课未满足: {ci.id} 周{fc.day} 第{fc.period}节 "
                            f"期望「{fc.subject}」实际「{got}」")

    # H5 连堂
    consec = cfg.consecutive
    for c in problem.courses:
        if c.is_walk or c.block_len <= 1:
            continue
        day = consec.day_of(c.subject)
        if not day:
            continue
        idx = [p for p in periods if plan.grid.get((c.class_id, day, p)) == c.subject]
        expect = c.block_len * max(1, consec.blocks_per_day)
        if len(idx) != expect:
            errs.append(f"H5 连堂节数: {c.class_id} {c.subject} 周{day} "
                        f"期望{expect} 实际{len(idx)}")
        else:
            for i in range(0, len(idx), c.block_len):
                block = idx[i:i + c.block_len]
                if block[0] <= cfg.schedule.morning_periods < block[-1] or block != list(range(block[0], block[0] + c.block_len)) or (
                        consec.allow_start_periods and block[0] not in consec.allow_start_periods):
                    errs.append(f"H5 连堂位置不符: {c.class_id} {c.subject} 周{day} 位置{block}")

    # 复核常规课的日上限、相邻节次及教师上午课时多数。
    am_pm = defaultdict(lambda: [0, 0])
    for c in problem.courses:
        if c.is_walk or c.subject == "自习":
            continue
        teacher = assign.get((c.class_id, c.subject))
        block_day = consec.day_of(c.subject) if c.block_len > 1 else None
        for d in days:
            idx = [per for per in periods if plan.grid.get((c.class_id, d, per)) == c.subject]
            if teacher:
                for per in idx:
                    am_pm[teacher][int(per > cfg.schedule.morning_periods)] += 1
            if d == block_day:
                continue
            rest = c.weekly - (c.block_len * max(1, consec.blocks_per_day) if block_day else 0)
            count = NUM_DAYS - int(bool(block_day))
            if len(idx) > max(1, (rest + count - 1) // count) or any(
                    b == a + 1 for a, b in zip(idx, idx[1:])):
                errs.append(f"H5/H36 同日排课不符: {c.class_id} {c.subject} 周{d}")
    for tid, (am, pm) in am_pm.items():
        if am <= pm:
            errs.append(f"H35 教师 {tid} 上午课时未多于下午")

    # ---- 结构化额外约束（约束转换器 → schema v1）----
    # 复核结果课表确实满足这些约束（跑通 ≠ 正确；与 model.py 的口径一一对应）
    for sc in getattr(problem, "structured", None) or []:
        if sc.type == "teacher_unavailable":
            ps = sc.periods or periods
            for d in sc.days:
                for p in ps:
                    for ci in problem.classes:
                        s = plan.grid.get((ci.id, d, p))
                        t = assign.get((ci.id, s)) if s else None
                        if t == sc.teacher:
                            errs.append(
                                f"结构化约束违反: 教师{sc.teacher} 周{d} 第{p}节"
                                f"被排在 {ci.id}（{s}），但要求该时段不排课")
        elif sc.type == "teacher_no_double_day":
            for c in problem.courses:
                if c.block_len <= 1:
                    continue
                dday = consec.day_of(c.subject)
                if dday is None or dday not in sc.days:
                    continue
                if assign.get((c.class_id, c.subject)) == sc.teacher:
                    errs.append(
                        f"结构化约束违反: 教师{sc.teacher} 教 {c.class_id} 的"
                        f"{c.subject}（连堂固定在周{dday}），但要求该天不排连堂")
        elif sc.type == "class_fixed_subject":
            if plan.grid.get((sc.class_id, sc.days[0], sc.periods[0])) != sc.subject:
                errs.append(f"班级固定课未满足：{sc.describe(problem)}")
        elif sc.type == "class_unavailable":
            ps = sc.periods or periods
            for d in sc.days:
                for p in ps:
                    got = plan.grid.get((sc.class_id, d, p))
                    if got != "自习":
                        errs.append(
                            f"结构化约束违反: {sc.class_id} 周{d} 第{p}节"
                            f"排了「{got}」，但要求不排课（只允许自习）")
        elif sc.type == "teacher_max_classes":
            n = sum(1 for v in assign.values() if v == sc.teacher)
            if n > sc.max_classes:
                errs.append(
                    f"结构化约束违反: 教师{sc.teacher}实际带 {n} 个班，"
                    f"超过上限 {sc.max_classes}")

    return errs


def load_result_assigns(path, problem):
    """解析「任课表N」sheet -> {"方案N": {(班级ID, 学科): 教师ID}}。

    单元格可能是「姓名」或「姓名(T012)」两种写法，都要能反查回教师ID。
    """
    import re
    from openpyxl import load_workbook

    name2tid = {}
    for tid, t in problem.teachers.items():
        name2tid.setdefault(t.name, tid)

    wb = load_workbook(path, data_only=True)
    out = {}
    for sn in wb.sheetnames:
        if not sn.startswith("任课表"):
            continue
        ws = wb[sn]
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            continue
        header = [("" if c is None else str(c).strip()) for c in rows[0]]
        subj_cols = [(i, h) for i, h in enumerate(header)
                     if i >= 2 and h and h not in ("班级ID", "班级名称")]
        assign = {}
        for r in rows[1:]:
            if not r or not r[0]:
                continue
            cid = str(r[0]).strip()
            for i, s in subj_cols:
                if i >= len(r) or r[i] is None:
                    continue
                raw = str(r[i]).strip()
                if not raw or raw in ("—", "-"):
                    continue
                m = re.match(r"^(.*?)\s*\(([^()]+)\)$", raw)
                if m and m.group(2) in problem.teachers:
                    assign[(cid, s)] = m.group(2)
                else:
                    tid = name2tid.get(re.sub(r"\s*\(.*\)$", "", raw))
                    if tid:
                        assign[(cid, s)] = tid
        out["方案" + sn.replace("任课表", "", 1)] = assign
    return out


def _resolve_cid(title, classes):
    """课表标题行 → 班级ID。

    export.py 写的是 f"{ci.name or ci.id}　（{选科}）"，选科为空时没有括号后缀，
    标题带后缀，不能直接当班级名用。
    """
    base = title.split("　")[0].strip()
    for c in classes:
        nm = c.name or c.id
        if title == nm or base == nm:
            return c.id
    return title


def load_result_grids(path, classes, periods):
    """从 result.xlsx 解析每个方案、每个班的课表网格。

    返回 {sheet名: {(班级标题, 天, 节): 学科}}。

    按表头解析班级列，保留多行走班去向供 check_plan 逐格核对。
    """
    from openpyxl import load_workbook

    wb = load_workbook(path, data_only=True)
    out = {}
    # 只有单、双两行都完全一致才折算为一个课时。漏标或周次颠倒会触发 H2。
    alternates = {ci.id: {f"{s}（{week}）\n自习（{'双' if week == '单' else '单'}）": s
                           for s, week in ci.alternating.items()} for ci in classes}
    for sn in wb.sheetnames:
        if not sn.startswith("方案"):
            continue
        ws = wb[sn]
        grid = {}
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            out[sn] = grid
            continue
        head = [("" if c is None else str(c)).strip() for c in rows[0]]
        cls_cols = [(i, head[i]) for i in range(2, min(len(head), 2 + len(classes))) if head[i]]
        cur_day = None
        for row in rows[1:]:
            vals = [("" if c is None else str(c)) for c in row]
            if len(vals) < 3:
                continue
            day_txt, per_txt = vals[0].strip(), vals[1].strip()
            if day_txt in DAYS:
                cur_day = DAYS.index(day_txt) + 1
            if not per_txt.startswith("第"):
                continue
            try:
                per = int(per_txt.split("节")[0].replace("第", "").strip())
            except ValueError:
                continue
            if cur_day is None or per not in periods:
                continue
            for i, title in cls_cols:
                if i >= len(vals):
                    continue
                v = vals[i].strip()
                cid = _resolve_cid(title, classes)
                labels = alternates.get(cid, {})
                if v in labels:
                    v = labels[v]
                elif v in labels.values():
                    v += "（缺少单双周标记）"
                grid[(title, cur_day, per)] = v
        out[sn] = grid
    return out


def load_walk_sheets(path):
    """读取走班表的全部明细，以免同一时段只剩一行时仍通过校验。"""
    from openpyxl import load_workbook
    wb = load_workbook(path, data_only=True)
    out = {}
    for sn in wb.sheetnames:
        if not sn.startswith("走班表"):
            continue
        rows = list(wb[sn].iter_rows(values_only=True))
        recs = []
        for r in rows[1:]:
            vals = [("" if c is None else str(c)).strip() for c in r]
            if any(vals):
                recs.append((vals + [""] * 10)[:10])
        out[sn] = recs
    wb.close()
    return out


def check_walk_sheets(xlsx_path, errs, problem=None, assigns=None):
    """核对时段、分组和教师。并入班的任课教师应与任课表一致。"""
    from collections import Counter
    groups = {tc.id: tc for tc in problem.teaching_classes} if problem else {}
    names = Counter(t.name for t in problem.teachers.values()) if problem else {}
    blocks = {s.id: s.block for s in problem.walk_slots} if problem else {}
    by_plan = {}
    for sn, recs in load_walk_sheets(xlsx_path).items():
        sheet = sn.replace("走班表", "方案", 1)
        starts = by_plan[sheet] = {}
        by_slot = defaultdict(set)
        if problem and Counter(row[0] for row in recs) != Counter(groups.keys()):
            errs.append(f"{sn} 存在缺失、重复或未登记的教学班")
        for tcid, sid, subject, sources, total, room, teacher, times, host, _ in recs:
            by_slot[sid].add(times)
            if not times:
                errs.append(f"{sn} 教学班 {tcid} 缺少上课时段")
            tc = groups.get(tcid)
            if not tc:
                continue
            expected_total = str(tc.size) if all(n for _, n in tc.sources) else ""
            expected_sources = "、".join(f"{cid} {n or '未填'}" for cid, n in tc.sources)
            if (sid, subject, sources, total, room, host) != (
                    tc.slot, tc.subject, expected_sources, expected_total, tc.classroom, tc.host):
                errs.append(f"{sn} 教学班 {tcid} 的时段编号、学科、来源、人数或去向与输入不一致")
            tid = (assigns or {}).get(sheet, {}).get((tc.host, tc.subject)) if tc.host else tc.teacher_id
            label = problem.teacher_name(tid) or "（未指定）"
            if tid and names.get(label, 0) > 1:
                label = f"{label}({tid})"
            if teacher != label:
                errs.append(f"{sn} 教学班 {tcid} 的任课教师与指定教师或接收班不一致")
            for part in times.split("；"):
                m = re.fullmatch(r"周[一二三四五] 第(\d+)(?:-(\d+))?节", part)
                if not m or int(m[2] or m[1]) - int(m[1]) + 1 != blocks[tc.slot]:
                    errs.append(f"{sn} 教学班 {tcid} 的时段格式或连排长度不符")
                    break
        for sid, times in by_slot.items():
            times = {t for t in times if t}
            if len(times) > 1:
                errs.append(
                    f"H31 独立时间「{sid}」下各教学班时段不一致（{sn}）：{sorted(times)}")
            if times:
                starts[sid] = [(DAYS.index(day) + 1, int(per)) for day, per in
                               re.findall(r"(周[一二三四五]) 第(\d+)(?:-\d+)?节", sorted(times)[0])]
    return by_plan


def verify_xlsx(in_dir, xlsx_path):
    """校验真正交付出去的那份 result.xlsx（默认模式是重新求解，验不到交付物）。"""
    from scheduler.solver.solve import Plan

    problem = load_problem(in_dir)
    cfg = problem.config
    periods = set(cfg.periods())
    classes = problem.classes

    grids = load_result_grids(xlsx_path, classes, periods)

    status_path = os.path.join(os.path.dirname(xlsx_path), "status.json")
    status = {}
    if os.path.exists(status_path):
        with open(status_path, "r", encoding="utf-8") as f:
            status = json.load(f)

    print(f"交付文件: {xlsx_path}")
    print(f"方案 sheet: {sorted(grids)}")

    errs = []
    if not grids:
        errs.append("没有任何方案工作表")
    assigns = load_result_assigns(xlsx_path, problem)
    walk_at = check_walk_sheets(xlsx_path, errs, problem, assigns)
    if set(walk_at) != (set(grids) if problem.walk_enabled else set()):
        errs.append("走班表与方案表不匹配")

    # 1) 结构：sheet 名与 plans 对应
    plans_meta = status.get("plans", [])
    if plans_meta:
        expect = {f"方案{p['index']}" for p in plans_meta}
        got = set(grids)
        if expect != got:
            errs.append(f"结构: status.json 声明 {sorted(expect)}，xlsx 实际 {sorted(got)}")

    # 把标题映射回班级ID后逐方案校验 H1-H5
    by_id = {}
    for sheet, g in grids.items():
        reg = {}
        for (title, d, per), s in g.items():
            reg[(_resolve_cid(title, classes), d, per)] = s
        by_id[sheet] = reg

    for sheet in sorted(by_id):
        reg = by_id[sheet]
        if sheet not in assigns:
            errs.append(f"{sheet} 缺少对应任课表")
        meta = next((p for p in plans_meta if f"方案{p['index']}" == sheet), {})
        plan = Plan(index=meta.get("index", 0), name=meta.get("name", sheet),
                    score=meta.get("score", 0), note=meta.get("note", ""),
                    grid=reg, assign=assigns.get(sheet, {}), walk_at=walk_at.get(sheet, {}))
        e = check_plan(problem, plan, exported=True)
        if e:
            errs.append(f"{sheet}（{plan.name}）硬约束违反 {len(e)} 处，"
                        f"例：{e[0]}")
        else:
            print(f"  ✅ {sheet}（{plan.name}，评分 {plan.score}）H1-H5 均满足")

    # 2) 方案两两差异率（协议 §4.1 要求「不同的可行方案」）
    import itertools
    sheets = sorted(by_id)
    if len(sheets) >= 2 and by_id[sheets[0]]:
        keys = list(by_id[sheets[0]].keys())
        rates = []
        for a, b in itertools.combinations(sheets, 2):
            diff = sum(1 for k in keys if by_id[a].get(k) != by_id[b].get(k))
            rates.append(diff / len(keys) * 100)
        print(f"  方案差异率: min {min(rates):.1f}%  max {max(rates):.1f}%  （验收线 ≥5%）")
        if min(rates) < 5:
            errs.append(f"方案过于雷同：最小差异率仅 {min(rates):.1f}%（要求 ≥5%）")

    # 3) 评分是否雷同
    scores = [p.get("score") for p in plans_meta]
    if scores:
        uniq = len(set(scores))
        print(f"  评分: {scores} → {uniq} 个不同值，极差 {max(scores) - min(scores):.1f}")
        if len(scores) >= 2 and uniq < 2:
            errs.append("所有方案评分完全相同，无法体现差异")

    # 4) warnings 是否重复
    ws = status.get("warnings", [])
    if ws and len(ws) != len(set(ws)):
        errs.append(f"warnings 存在重复：{len(ws)} 条中去重后仅 {len(set(ws))} 条")

    if errs:
        print(f"\n❌ 交付文件校验未通过（{len(errs)} 项）：")
        for e in errs:
            print("  -", e)
        return 1
    print("\n✅ 交付文件校验通过（结构 / H1-H5 / 差异率 / 评分 / 告警）")
    return 0


def print_grid(problem, plan, class_id):
    cfg = problem.config
    periods = cfg.periods()
    days = list(range(1, NUM_DAYS + 1))
    labels = cfg.period_labels()
    print(f"\n【{class_id} 课表】方案{plan.index}（{plan.name}，评分 {plan.score}）")
    print("        " + "".join(f"{('周' + str(d)):>8}" for d in days))
    for p in periods:
        row = "".join(f"{plan.grid.get((class_id, d, p), ''):>8}" for d in days)
        print(f"{labels[p - 1]:<16}{row}")


def main():
    if len(sys.argv) < 2:
        print("用法: python verify_hard.py <输入目录> [方案序号]")
        print("      python verify_hard.py <输入目录> --xlsx <result.xlsx>")
        return 1
    in_dir = sys.argv[1]
    args = sys.argv[2:]

    # 校验真正交付出去的那份文件（默认模式是重新求解，验不到交付物）
    if "--xlsx" in args:
        i = args.index("--xlsx")
        if i + 1 >= len(args):
            print("错误: --xlsx 后需要跟 result.xlsx 路径")
            return 1
        return verify_xlsx(in_dir, args[i + 1])

    pick = int(args[0]) if args else 1

    problem = load_problem(in_dir)
    warnings = validate(problem)
    bundle = build_model(problem)
    plans, solve_warnings, status = solve_plans(bundle)

    print(f"求解状态: {status}   方案数: {len(plans)}")
    if warnings:
        print("数据层 warnings:")
        for w in warnings:
            print("  -", w)

    if not plans:
        print("没有生成任何方案，无法校验")
        return 2

    target = next((p for p in plans if p.index == pick), plans[0])
    errs = check_plan(problem, target)

    print(f"\n=== 校验方案 {target.index}（{target.name}）===")
    if errs:
        print(f"❌ 发现 {len(errs)} 处硬约束违反：")
        for e in errs[:20]:
            print("  -", e)
        return 1
    print("✅ 全部硬约束 H1-H5 均满足")

    print_grid(problem, target, problem.classes[0].id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
