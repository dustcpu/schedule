# -*- coding: utf-8 -*-
"""输入文件校验：新格式（教师 / 班级 / 课时标准 / 任课安排）。

旧的 3-sheet 格式（班级 / 教师 / 课程）已不再支持，检测到会直接给出提示。
"""
import json
import sys
import os


def validate(path, hard_limits=None, requirements=""):
    from collections import Counter
    from scheduler.data.load import load_excel_problem, DataError, NO_TEACHER_SUBJECTS
    from scheduler.data.validate import validate as check_problem

    stats = {}
    warnings = []
    errors = []
    try:
        if not path or not os.path.isfile(path):
            raise DataError("文件不存在")
        if not str(path).lower().endswith((".xlsx", ".xlsm")):
            raise DataError("请选择 .xlsx 或 .xlsm 文件")
        p = load_excel_problem(path, hard_limits=hard_limits, requirements=requirements)
        teachers = list(p.teachers.values())
        counts = Counter(x.name for x in teachers + p.classes if x.name)
        stats = {
            "format": "新格式（课时标准）",
            "teachers": len(teachers), "classes": len(p.classes),
            "subjects": p.subject_count, "assignments": p.assignment_count,
            "example_subject": teachers[0].subject if teachers else "",
            "teacher_ids": list(p.teachers)[:3], "class_ids": [x.id for x in p.classes[:3]],
            "teacher_map": {x.name: x.id for x in teachers if x.name and counts[x.name] == 1},
            "class_map": {x.name: x.id for x in p.classes if x.name and counts[x.name] == 1},
            "ambiguous_names": [name for name, n in counts.items() if n > 1],
            "teacher_options": [[t.id, t.name, t.subject] for t in teachers
                                if t.subject and t.subject not in NO_TEACHER_SUBJECTS],
            "class_options": [[ci.id, ci.name, [c.subject for c in p.courses
                               if c.class_id == ci.id and not c.is_walk]] for ci in p.classes],
            "requirement_check": p.req_coverage,
            "class_changes": [
                f"{ci.id} " + "、".join(f"{s} {ci.alternating[s]}周" if s in ci.alternating
                                       else f"{s} {n} 节" for s, n in ci.weekly_overrides.items())
                for ci in p.classes if ci.weekly_overrides] + [
                f"{ci.id} 走班之外保留常规课：{'、'.join(sorted(ci.keep_regular))}"
                for ci in p.classes if ci.keep_regular],
            "walk_times": [
                f"{slot.id} " + ("、".join(f"周{'一二三四五'[d-1]}第{per}节起" for d, per in slot.starts)
                               or f"每周 {slot.times_per_week} 次，每次 {slot.block} 节")
                + (f"（紧接 {slot.follows}）" if slot.follows else "")
                for slot in p.walk_slots],
            "walk_review": _walk_review(p),
        }
        if stats["ambiguous_names"]:
            warnings.append("存在同名人员或班级，请在特殊要求中使用编号。")
        if not p.assignment_count:
            warnings.append("没有预设任课安排，未指定的课程将自动分配教师。")
        warnings.extend(w for w in p.warnings if not w.startswith("新格式：") and "由排课引擎在排课的同时" not in w)
        warnings.extend(check_problem(p))
        stats["walk_issues"] = [w for w in warnings if w.startswith("走班课时核对") or
                                (w.startswith("走班教学班") and "无法" in w)]
    except DataError as e:
        errors.append(str(e))
    except Exception as e:
        errors.append(f"读取或校验失败，请检查工作簿及设置（{type(e).__name__}）")
    return {"valid": not errors, "errors": errors, "warnings": warnings, "stats": stats}


def _walk_review(problem):
    """以班级为单位核对外出分组，同一时段的留班人数只算一次。"""
    review = []
    for slot in problem.walk_slots:
        group = [tc for tc in problem.teaching_classes if tc.slot == slot.id]
        for ci in problem.classes:
            outgoing = [(tc, n) for tc in group for cid, n in tc.sources if cid == ci.id]
            if not outgoing and ci.id not in slot.regular:
                continue
            lines = []
            if ci.id in slot.regular:
                count = ci.size - sum(n for _, n in outgoing)
                known = ci.size and count >= 0 and all(v for _, v in outgoing)
                n = f"{count}人" if known else ""
                lines.append(f"本班{n}上{slot.regular[ci.id]}")
                incoming = [(source, size) for tc in group if tc.host == ci.id
                            for source, size in tc.sources]
                if incoming:
                    lines.append("接收" + "、".join(
                        f"{source} {size}人" if size else f"{source}（人数未填）"
                        for source, size in incoming))
                    if known and all(size for _, size in incoming):
                        lines.append(f"合计{count + sum(size for _, size in incoming)}人上课")
            for tc, size in outgoing:
                dest = tc.host or tc.classroom or "未填教室"
                n = f"{size}人" if size else ""
                lines.append(f"{n}去{dest}上{tc.subject}")
            review.append(f"{slot.id} / {ci.id}　" + "，".join(lines))
    return review


def _emit(payload) -> None:
    """把结果按 UTF-8 写到 stdout。

    协议约定外壳按 UTF-8 读取；但 Windows 下 Python 往管道写时会退回系统
    ANSI 代码页（简体中文 = cp936），中文到外壳那边就成了乱码。
    这里直接写 UTF-8 字节，不依赖 locale / PYTHONIOENCODING 是否设对。
    """
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(data)
        buf.flush()
    else:
        sys.stdout.write(data.decode("utf-8", "replace"))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        _emit({"valid": False, "errors": ["缺少文件路径"], "warnings": [], "stats": {}})
        sys.exit(1)
    _emit(validate(sys.argv[1]))
