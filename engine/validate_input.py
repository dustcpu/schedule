# -*- coding: utf-8 -*-
"""输入文件校验：新格式（教师 / 班级 / 课时标准 / 任课安排）。

旧的 3-sheet 格式（班级 / 教师 / 课程）已不再支持，检测到会直接给出提示。
"""
import json
import sys
import os


def validate(path, hard_limits=None, requirements=""):
    from collections import Counter
    from scheduler.data.load import load_excel_problem, DataError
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
        }
        if stats["ambiguous_names"]:
            warnings.append("存在同名人员或班级，请在特殊要求中使用编号。")
        if not p.assignment_count:
            warnings.append("没有预设任课安排，未指定的课程将自动分配教师。")
        warnings.extend(w for w in p.warnings if not w.startswith("新格式：") and "由排课引擎在排课的同时" not in w)
        warnings.extend(check_problem(p))
    except DataError as e:
        errors.append(str(e))
    except Exception as e:
        errors.append(f"读取或校验失败，请检查工作簿及设置（{type(e).__name__}）")
    return {"valid": not errors, "errors": errors, "warnings": warnings, "stats": stats}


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
