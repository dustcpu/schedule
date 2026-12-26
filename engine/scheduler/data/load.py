# -*- coding: utf-8 -*-
"""数据加载层：读 input.xlsx、hard_limits.json、requirements.txt。

input.xlsx 格式（4 个 sheet，任课安排可选）：
  Sheet「教师」：教师ID | 教师姓名 | 任教学科 | 职务
  Sheet「班级」：班级ID | 班级名称 | 年级 | 班主任 | 选科（如物化生）
  Sheet「课时标准」：学科 | 选考周课时 | 非选考周课时 | 连堂节数 | 连堂日
  Sheet「任课安排」：教师ID | 班级ID | 学科（可选，默认用教师任教学科）

旧的 3-sheet 格式（班级 / 教师 / 课程）已不再支持，检测到会给出明确提示。
"""
import json
from collections import Counter
import os
import re

# 这些科目在课表上不显示教师姓名，也不需要在任课安排中指定
# （「信息」「心理」「体育」「艺术」是课表上用的**标准显示名**，用户 2026-10-01 确认）
NO_TEACHER_SUBJECTS = {"体育", "体育活动", "艺术", "音乐", "美术", "信息", "信息技术", "通用技术", "心理", "班会", "研究性学习", "校本课", "自习", "书法", "劳动", "生涯规划"}

# 问题1（2026-10-01 实测）：学校填的学科名写法五花八门（信息课/信息/信息技术…），
# 白名单是精确字符串匹配，漏一个别名就把整套排课卡死在阶段 2。
# 与其穷举别名，不如在读取入口统一归一化到**课表上要显示的那个标准名**。
#
# 标准名由用户拍板：课表上写「信息」「心理」「体育」「艺术」即可（短、好排版）。
_SUBJECT_ALIASES = {
    # → 信息（原写法是「信息技术」，2026-10-01 按用户要求改成「信息」）
    "信息技术": "信息", "信息课": "信息", "信息技术课": "信息",
    "计算机": "信息", "电脑": "信息", "计算机课": "信息",
    "心理健康": "心理", "心理课": "心理", "心理健康课": "心理",
    "体育课": "体育", "体育与健康": "体育",
    "美术课": "美术", "音乐课": "音乐", "艺术课": "艺术",
    "班会课": "班会", "自习课": "自习",
    "劳动课": "劳动", "劳技": "劳动", "劳动技术": "劳动",
    "书法课": "书法",
    "生涯规划课": "生涯规划",
    "通用技术课": "通用技术", "通用": "通用技术",
    "研究性学习课": "研究性学习",
    "校本课程": "校本课", "校本": "校本课",
}


def normalize_subject(name: str) -> str:
    """学科名归一化：常见别名/口语写法 → 标准名；未知名原样返回。"""
    if not name:
        return name
    n = str(name).strip()
    if not n:
        return n
    if n in _SUBJECT_ALIASES:
        return _SUBJECT_ALIASES[n]
    return n
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Any, Tuple

from openpyxl import load_workbook

from ..config import (
    Config, SELF_STUDY, _norm_header, NUM_DAYS,
    load_from_hard_limits,
)


class DataError(Exception):
    """输入数据错误，交由上层转成 code=2。"""


@dataclass
class ClassInfo:
    id: str
    name: str = ""
    grade: str = ""
    elective: str = ""   # 选科组合（如 物化生），决定哪些学科按「选考周课时」计
    # 「班级」sheet 的「班主任」列（教师ID）。2026-10-05 之前这一列**没被读取**，
    # 设置页的「班主任须在本班任课」开关要靠它。可能为空（没填）或写的是姓名。
    homeroom: str = ""
    # 班级表可按列覆盖年级标准。单双周的另一周固定为自习，仍占一个格子。
    weekly_overrides: Dict[str, int] = field(default_factory=dict)
    alternating: Dict[str, str] = field(default_factory=dict)
    keep_regular: set = field(default_factory=set)
    size: int = 0


@dataclass
class TeacherInfo:
    id: str
    name: str = ""
    subject: str = ""
    duty: str = ""


@dataclass
class PeriodStandard:
    subject: str
    elective_periods: int = 0
    non_elective_periods: int = 0
    block_len: int = 0
    consec_day: int = 0


@dataclass
class CourseReq:
    class_id: str
    subject: str
    teacher_id: Optional[str]
    weekly: int
    block_len: int = 0
    # 候选任课教师（有序，[0] 为贪心首选，用于求解热启动 hint）。
    # 空列表 = 该学科不需要教师（NO_TEACHER_SUBJECTS）。
    teacher_candidates: List[str] = field(default_factory=list)
    # True = 「任课安排」sheet 或「特殊要求」显式指派，候选恒为 1 人
    locked: bool = False
    # True = 这门课由「走班」承载（该班在走班时段去各自的教学班上课）。
    # 走班科目的课时由「独立时间」保证，因此**不再生成常规的 x 变量**，
    # 否则会同一天既排常规课、又排走班课，课时重复计数（2026-10-09）。
    is_walk: bool = False

    def __post_init__(self):
        # 兼容只给 teacher_id 的构造方式（只给一位教师语义上等于显式指派）
        if not self.teacher_candidates and self.teacher_id:
            self.teacher_candidates = [self.teacher_id]
            self.locked = True
        if self.teacher_id is None and len(self.teacher_candidates) == 1:
            self.teacher_id = self.teacher_candidates[0]

    @property
    def has_teacher_decision(self) -> bool:
        """是否存在真正的教师决策空间（候选 > 1）。"""
        return len(self.teacher_candidates) > 1


@dataclass
class StructuredConstraint:
    """结构化额外约束（约束转换器产出，schema v1，见 docs/约束能力清单.md）。

    与「教师指定」（文本解析）互补：教师指定走 CourseReq.locked 语义，
    其余类型在此承载，由 solver/model.py 落成 CP-SAT 约束。
    days: 1-5（周一~周五）；periods: 1..periods_per_day。
    """
    type: str                       # teacher_unavailable / teacher_no_double_day /
                                    # class_unavailable / teacher_max_classes
    teacher: str = ""
    class_id: str = ""
    subject: str = ""
    days: List[int] = field(default_factory=list)
    periods: List[int] = field(default_factory=list)   # 空 = 全天
    max_classes: int = 0
    raw: Dict[str, Any] = field(default_factory=dict)  # 原始 JSON（回显/校验用）

    def describe(self, problem: "Problem") -> str:
        """「我理解成……」人话口径（与约束转换器回显一致）。"""
        t = self.type
        tid_show = problem.teacher_name(self.teacher) + f"（{self.teacher}）" \
            if self.teacher else ""
        days_txt = "、周".join("一二三四五"[d - 1] for d in self.days)
        if t in ("teacher_unavailable", "class_unavailable", "class_fixed_subject"):
            schedule = problem.config.schedule
            slot = "全天"
            if self.periods:
                slot = "第" + "、".join(map(str, self.periods)) + "节"
                if self.periods == list(range(1, schedule.morning_periods + 1)):
                    slot = "上午"
                elif self.periods == list(range(schedule.morning_periods + 1, schedule.periods_per_day + 1)):
                    slot = "下午"
            if t == "class_fixed_subject":
                return f"班级 {self.class_id} 周{days_txt}{slot}固定上{self.subject}"
            if t == "class_unavailable":
                return f"班级 {self.class_id} 周{days_txt}{slot}排自习"
            return f"{tid_show} 周{days_txt}{slot}不排课"
        if t == "teacher_no_double_day":
            return f"{tid_show} 周{days_txt} 不排连堂"
        if t == "teacher_max_classes":
            return f"{tid_show} 最多带 {self.max_classes} 个班"
        return str(self.raw)


@dataclass
class TeachingClass:
    """走班「教学班」（2026-10-09 走班设计）。

    一个教学班由若干**来源**拼成：来源 = (行政班ID, 该班参与本教学班的人数)。
    人数只用于核对与告警，**不参与求解** —— 排课只需要知道"哪几门课同时开"，
    至于哪些学生去哪间教室，由教务自己安排。
    """
    id: str
    subject: str
    slot: str = ""            # 所属「独立时间」ID；同组必须同时开课
    sources: List[Tuple[str, int]] = field(default_factory=list)
    classroom: str = ""       # 教室：只登记与输出，不做容量校验
    teacher_id: str = ""      # 走班教师由教学班指定，留空无法验证冲突
    host: str = ""           # 并入行政班的常规课，直接复用该班的教师和时间
    staying: Dict[str, str] = field(default_factory=dict)

    @property
    def source_classes(self) -> List[str]:
        """去重后的来源行政班ID（保持出现顺序）。"""
        out: List[str] = []
        for cid, _ in self.sources:
            if cid not in out:
                out.append(cid)
        return out

    @property
    def size(self) -> int:
        return sum(n for _, n in self.sources)


@dataclass
class WalkSlot:
    """走班「独立时间」：一组教学班同时开课的时间段。

    走班不挤进常规课的排法，而是每周若干次专门时段；每次连排 block 节。
    """
    id: str
    times_per_week: int = 1
    block: int = 2                                        # 连排节数，默认 2
    classes: List[str] = field(default_factory=list)      # 参与走班的行政班
    starts: List[Tuple[int, int]] = field(default_factory=list)
    follows: str = ""
    regular: Dict[str, str] = field(default_factory=dict)  # 行政班ID → 同步的常规课


@dataclass
class Problem:
    classes: List[ClassInfo] = field(default_factory=list)
    teachers: Dict[str, TeacherInfo] = field(default_factory=dict)
    courses: List[CourseReq] = field(default_factory=list)
    requirements: str = ""
    config: Config = field(default_factory=Config)
    warnings: List[str] = field(default_factory=list)
    # (班级ID, 学科) -> 教师ID：贪心得到的预期分配。
    # 仅用于求解热启动 hint、过载校验与回退路径，不是最终排课结果。
    hint_assign: Dict[Tuple[str, str], str] = field(default_factory=dict)
    # 结构化额外约束（structured_requirements.json / requirements.txt 围栏块）
    structured: List[StructuredConstraint] = field(default_factory=list)
    # 走班（2026-10-09）：两个都为空 = 走班功能关闭，行为与之前完全一致
    walk_slots: List[WalkSlot] = field(default_factory=list)
    teaching_classes: List[TeachingClass] = field(default_factory=list)
    # 特殊要求「覆盖度」（2026-10-11）：total / ok / bad / notes。
    # 用来在结果文件里明确写出"N 条要求里几条没生效"，而不是让人从警告里自己找。
    req_coverage: Dict[str, Any] = field(default_factory=dict)
    subject_count: int = 0
    assignment_count: int = 0

    @property
    def walk_enabled(self) -> bool:
        return bool(self.walk_slots and self.teaching_classes)

    def teacher_name(self, tid: Optional[str]) -> str:
        if not tid:
            return ""
        t = self.teachers.get(tid)
        return t.name if t else tid


def _find_sheet(wb, names):
    norm = {_norm_header(s): s for s in wb.sheetnames}
    for n in names:
        if _norm_header(n) in norm:
            return wb[norm[_norm_header(n)]]
    return None


def _read_rows(ws, required=()):
    rows = iter(ws.iter_rows(values_only=True))
    headers = [_norm_header(h) for h in next(rows, ())]
    for aliases in required:
        if not any(name in headers for name in aliases):
            raise DataError(f"「{ws.title}」表缺少列：{aliases[0]}")
    duplicates = [h for h, n in Counter(headers).items() if h and n > 1]
    if duplicates:
        raise DataError(f"「{ws.title}」表的列名重复：{duplicates[0]}")
    out = []
    for i, row in enumerate(rows, 2):
        fields = {h: v for h, v in zip(headers, row) if h}
        if any(v is not None and str(v).strip() for v in fields.values()):
            fields[None] = i
            out.append(fields)
    return out


def _weekly_number(row, column, alias=None, sheet="课时标准"):
    value = row.get(column, row.get(alias) if alias else None)
    if value is None or str(value).strip() == "":
        return 0
    try:
        n = float(str(value).strip())
        if n.is_integer() and 0 <= n <= 1000:
            return int(n)
    except ValueError:
        pass
    raise DataError(f"「{sheet}」第 {row[None]} 行的「{column}」必须是非负整数")


def _cell_str(v):
    return "" if v is None else str(v).strip()


def _cell_int(v, default=0):
    if v is None or str(v).strip() == "":
        return default
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return default


def _load_classes(ws):
    if ws is None:
        raise DataError("input.xlsx 缺少「班级」sheet")
    rows = _read_rows(ws, [("班级ID", "班级编号"), ("班级名称", "班级"), ("年级",)])
    if not rows:
        raise DataError("「班级」sheet 为空，至少需要 1 个班级")
    out = []
    seen = set()
    for r in rows:
        cid = _cell_str(r.get("班级ID") or r.get("班级编号"))
        if not cid:
            raise DataError(f"「班级」第 {r[None]} 行缺少班级ID")
        if cid in seen:
            raise DataError(f"「班级」sheet 中班级ID 重复：{cid}")
        seen.add(cid)
        out.append(ClassInfo(
            id=cid,
            name=_cell_str(r.get("班级名称") or r.get("班级")),
            grade=_cell_str(r.get("年级")),
            elective=_cell_str(r.get("选科")),
            # 班主任列可能写 ID 也可能写姓名（教师表此时还没读，先原样存，
            # 留到 apply_homeroom_own_class 里用 _resolve_id 做容错解析）。
            homeroom=_cell_str(r.get("班主任")),
            keep_regular={normalize_subject(s) for s in _split_ids(_cell_str(r.get("走班另排学科")))},
            size=_weekly_number(r, "班级人数", sheet="班级"),
        ))
        ci = out[-1]
        for header, value in r.items():
            if not header or not header.endswith("课时") or not _cell_str(value):
                continue
            subj = normalize_subject(header[:-2])
            where = f"「班级」第 {r[None]} 行的「{header}」"
            if subj in ci.weekly_overrides:
                raise DataError(f"{where}重复设置了「{subj}」的课时，请合并同义列")
            week = _cell_str(value)
            if week in ("单", "双", "单周", "双周"):
                if subj not in NO_TEACHER_SUBJECTS or subj in (SELF_STUDY, "体育活动"):
                    raise DataError(f"{where}只能为不分配任课教师的课程设置单双周，如心理课时")
                ci.alternating[subj] = week[0]
                ci.weekly_overrides[subj] = 1
            else:
                ci.weekly_overrides[subj] = _weekly_number(r, header, sheet="班级")
    if not out:
        raise DataError("「班级」sheet 未解析到有效行（缺少「班级ID」列？）")
    if len({ci.name or ci.id for ci in out}) != len(out):
        raise DataError("班级名称重复，课表列无法区分。请为各班填写唯一班级名称。")
    return out


def _load_teachers(ws):
    if ws is None:
        raise DataError("缺少「教师」工作表")
    out = {}
    for r in _read_rows(ws, [("教师ID", "教师编号"), ("教师姓名", "姓名"), ("任教学科", "学科")]):
        tid = _cell_str(r.get("教师ID") or r.get("教师编号"))
        if not tid:
            raise DataError(f"「教师」第 {r[None]} 行缺少教师ID")
        if tid in out:
            raise DataError(f"「教师」第 {r[None]} 行教师ID 重复：{tid}")
        out[tid] = TeacherInfo(
            id=tid,
            name=_cell_str(r.get("教师姓名") or r.get("姓名")) or tid,
            subject=normalize_subject(_cell_str(r.get("任教学科") or r.get("学科"))),
            duty=_cell_str(r.get("职务")),
        )
    if not out:
        raise DataError("「教师」表没有有效数据")
    return out


def _load_period_standards(ws):
    if ws is None:
        return []
    out = []
    seen = set()
    for r in _read_rows(ws, [("学科", "科目"), ("选考周课时", "选考课时"), ("非选考周课时", "非选考课时")]):
        subj = normalize_subject(_cell_str(r.get("学科") or r.get("科目")))
        if not subj:
            raise DataError(f"「课时标准」第 {r[None]} 行缺少学科")
        if subj in seen:
            raise DataError(f"「课时标准」第 {r[None]} 行学科重复：{subj}（含同义写法）")
        seen.add(subj)
        out.append(PeriodStandard(
            subject=subj,
            elective_periods=_weekly_number(r, "选考周课时", "选考课时"),
            non_elective_periods=_weekly_number(r, "非选考周课时", "非选考课时"),
            block_len=_weekly_number(r, "连堂节数"),
            consec_day=_cell_int(r.get("连堂日"), 0),
        ))
    return out


def _load_teaching_assignments(ws):
    if ws is None:
        return []
    out = []
    for r in _read_rows(ws):
        tid = _cell_str(r.get("教师ID") or r.get("教师编号"))
        cid = _cell_str(r.get("班级ID") or r.get("班级编号"))
        if not tid or not cid:
            raise DataError(f"「任课安排」第 {r[None]} 行缺少教师ID或班级ID")
        out.append({
            "teacher_id": tid,
            "class_id": cid,
            "subject": normalize_subject(_cell_str(r.get("学科") or r.get("科目"))),
        })
    return out


# ---------------------------------------------------------------- 走班（2026-10-09）
def _split_ids(text: str) -> List[str]:
    """把「C01,C02」「C01、C02」这类写法拆成 ID 列表。"""
    if not text:
        return []
    parts = re.split(r"[,，、;；/\s]+", str(text).strip())
    return [p for p in (x.strip() for x in parts) if p]


def _load_walk_slots(ws, class_ids, warnings) -> List[WalkSlot]:
    """读「走班时间」sheet（可选）。

    列：独立时间ID | 周次数 | 连排节数 | 参与班级
    """
    if ws is None:
        return []
    out: List[WalkSlot] = []
    seen = set()
    for r in _read_rows(ws):
        i = r[None]
        sid = _cell_str(r.get("独立时间ID") or r.get("独立时间") or r.get("ID"))
        if not sid:
            raise DataError(f"「走班时间」第 {i} 行缺少独立时间ID")
        if sid in seen:
            raise DataError(f"「走班时间」第 {i} 行独立时间「{sid}」重复，请合并成一行")
        seen.add(sid)
        times = _weekly_number(r, "周次数", "每周次数", "走班时间") if _cell_str(
            r.get("周次数", r.get("每周次数"))) else 1
        block = _weekly_number(r, "连排节数", sheet="走班时间") if _cell_str(r.get("连排节数")) else 2
        if not times or not block:
            raise DataError(f"「走班时间」第 {i} 行的周次数和连排节数必须大于 0")
        starts = []
        raw = _cell_str(r.get("固定时段"))
        if raw:
            for part in re.split(r"[,，、;；\n]+", raw):
                m = re.fullmatch(r"(?:周|星期)([一二三四五])\s*第?(\d{1,2})节?", part.strip())
                if not m:
                    raise DataError(f"「走班时间」第 {i} 行的固定时段请按「周二6、周三6」填写，每次只写起始节")
                starts.append(("一二三四五".index(m[1]) + 1, int(m[2])))
            if len(starts) != times or len(set(starts)) != times:
                raise DataError(f"「走班时间」第 {i} 行应填写 {times} 个不同的固定时段，或整格留空自动安排")
        members = _split_ids(_cell_str(r.get("参与班级") or r.get("班级")))
        bad = [c for c in members if c not in class_ids]
        if bad:
            raise DataError(f"「走班时间」第 {i} 行参与班级未登记：{'、'.join(bad)}")
        out.append(WalkSlot(id=sid, times_per_week=times, block=block, classes=members, starts=starts,
                            follows=_cell_str(r.get("紧接时段"))))
    # 把已固定的任一段传给相邻各段，预检时即能指出矛盾。两段都未固定则交给求解器。
    slots = {s.id: s for s in out}
    for slot in out:
        current, chain = slot, set()
        while current.follows:
            if current.follows not in slots:
                raise DataError(f"走班 {current.id} 的「紧接时段」找不到 {current.follows}")
            if current.id in chain:
                raise DataError(f"走班 {slot.id} 的「紧接时段」形成循环，请检查先后顺序")
            chain.add(current.id)
            current = slots[current.follows]
            if slot.times_per_week != current.times_per_week:
                raise DataError(f"走班 {slot.id} 和 {current.id} 要前后相接，周次数必须相同")
    for _ in out:
        changed = False
        for s in out:
            if not s.follows:
                continue
            prev = slots[s.follows]
            if prev.starts:
                expected = [(d, k + prev.block) for d, k in prev.starts]
                if s.starts and sorted(expected) != sorted(s.starts):
                    raise DataError(f"走班 {s.id} 的固定时段没有紧接 {prev.id}，请核对或清空其中一段的固定时段")
                if not s.starts:
                    s.starts = expected
                    changed = True
            elif s.starts:
                prev.starts = [(d, k - prev.block) for d, k in s.starts]
                changed = True
        if not changed:
            break
    return out


def _load_teaching_classes(ws, class_ids, slot_ids, warnings) -> List[TeachingClass]:
    """读「走班教学班」sheet（可选）。

    列：教学班ID | 独立时间 | 学科 | 来源班级 | 人数 | 教室 | 任课教师
    —— 一个教学班占多行，**一行一个来源**（第一行给出独立时间/学科/教室/教师）。

    缺少来源或时段会导致整组学生漏排，因此中止并定位到出错处。
    """
    if ws is None:
        return []
    order: List[str] = []
    acc: Dict[str, TeachingClass] = {}
    last_tcid = ""
    for r in _read_rows(ws):
        i = r[None]
        raw_id = _cell_str(r.get("教学班ID") or r.get("教学班") or r.get("ID"))
        src_cid = _cell_str(r.get("来源班级") or r.get("班级"))
        if not src_cid:
            raise DataError(f"「走班教学班」第 {i} 行缺少来源班级，请为每组外出学生填写来源班级ID")
        # ⚠️ 「教学班ID」留空 = 延续上一行的教学班（教务几乎一定会用合并单元格，
        #    openpyxl 读出来只有首行有值）。**不能直接 continue** —— 那会把整行来源丢掉，
        #    表现是「教学班只剩第一个来源班」（2026-10-09 发现并修复）。
        tcid = raw_id or last_tcid
        if not tcid:
            raise DataError(f"「走班教学班」第 {i} 行缺少教学班ID")
        last_tcid = tcid
        if tcid not in acc:
            acc[tcid] = TeachingClass(
                id=tcid,
                subject=normalize_subject(_cell_str(r.get("学科"))),
                slot=_cell_str(r.get("独立时间") or r.get("独立时间ID")),
                classroom=_cell_str(r.get("教室")),
                teacher_id=_cell_str(r.get("任课教师") or r.get("教师")),
                host=_cell_str(r.get("并入班级ID")),
            )
            order.append(tcid)
        else:
            tc = acc[tcid]
            for label, value, previous in (
                    ("独立时间", _cell_str(r.get("独立时间") or r.get("独立时间ID")), tc.slot),
                    ("学科", normalize_subject(_cell_str(r.get("学科"))), tc.subject),
                    ("教室", _cell_str(r.get("教室")), tc.classroom),
                    ("并入班级ID", _cell_str(r.get("并入班级ID")), tc.host),
                    ("任课教师", _cell_str(r.get("任课教师") or r.get("教师")), tc.teacher_id)):
                if value and value != previous:
                    raise DataError(f"「走班教学班」第 {i} 行与教学班 {tcid} 首行的{label}不一致，请核对教学班ID")
        stay = normalize_subject(_cell_str(r.get("留班学科")))
        if stay and acc[tcid].staying.setdefault(src_cid, stay) != stay:
            raise DataError(f"走班教学班第 {i} 行的留班学科与前面不一致")
        if src_cid in acc[tcid].source_classes:
            warnings.append(f"教学班 {tcid} 有多行来源 {src_cid}，已合计人数，请确认是不同学生。")
        acc[tcid].sources.append((src_cid, _weekly_number(r, "人数", sheet="走班教学班")))

    out: List[TeachingClass] = []
    for tcid in order:
        tc = acc[tcid]
        if not tc.subject:
            raise DataError(f"走班教学班「{tcid}」缺少学科")
        if tc.slot not in slot_ids:
            raise DataError(f"走班教学班「{tcid}」的独立时间「{tc.slot}」未登记，请核对「走班时间」表")
        good: List[Tuple[str, int]] = []
        bad_cls: List[str] = []
        for cid, n in tc.sources:
            if cid in class_ids:
                good.append((cid, n))
            elif cid not in bad_cls:
                bad_cls.append(cid)
        if bad_cls:
            raise DataError(f"走班教学班「{tcid}」的来源班级未登记：{'、'.join(bad_cls)}")
        if not good:
            raise DataError(f"走班教学班「{tcid}」没有来源班级")
        tc.sources = good
        out.append(tc)

    return out


def _link_walk_lessons(slots, groups, classes):
    """一个时段只记一次本班课，无论有多少个去向或外班来源。"""
    by_id = {s.id: s for s in slots}
    names = {ci.id: ci.name or ci.id for ci in classes}
    for tc in groups:
        regular = by_id[tc.slot].regular
        if tc.host:
            if tc.host not in names or tc.host in tc.source_classes:
                raise DataError(f"走班 {tc.id} 的「并入班级ID」应为已登记的其他行政班，留在本班请填「留班学科」")
            if tc.teacher_id:
                raise DataError(f"走班 {tc.id} 并入 {tc.host} 的常规课，请清空走班教师，在「任课安排」指定接收班教师")
            tc.classroom = tc.classroom or names[tc.host]
        lessons = list(tc.staying.items()) + ([(tc.host, tc.subject)] if tc.host else [])
        for cid, subj in lessons:
            if regular.setdefault(cid, subj) != subj:
                raise DataError(f"走班 {tc.slot} 中 {cid} 同时安排了「{regular[cid]}」和「{subj}」两门常规课")


def _id_key(s):
    """把 T030 / t30 / T30 归一成同一个键（前缀大写 + 数字去前导零）。"""
    m = re.match(r'^([A-Za-z]*)(\d+)$', str(s).strip())
    return (m.group(1).upper(), m.group(2).lstrip('0')) if m else None


def _ids_matching(token, ids):
    """和 token 只差前导零的那些 ID（T030 → T30）。"""
    key = _id_key(token)
    if key is None:
        return []
    return [i for i in ids if _id_key(i) == key]


def _resolve_id(token, ids):
    """ID 查找：先精确匹配，再容忍"补零/去零"的写法。

    学校的教师/班级编号常见 T30 与 T030 混写。用户照文档写 T030，而表里是 T30，
    整条特殊要求就被忽略了（2026-10-01 实测）。这里只在**唯一匹配**时才接受，
    避免把 T3 误认成 T30 或 T31。
    """
    if token in ids:
        return token
    hits = _ids_matching(token, ids)
    return hits[0] if len(hits) == 1 else None


def _explain_unparsed(line, teachers, classes):
    """给"解析不了"的一行找一句"该怎么办"的话；确定不了就返回 None。

    只报"无法解析"对用户没有帮助 —— 他明明照着文档写了（2026-10-01 实测）。
    """
    m = re.match(r'^(.+?)\s*[=教]\s*(.+)$', line)
    if not m:
        return None
    t_str = m.group(1).strip()
    rest = m.group(2).strip()

    known_names = {t.name for t in teachers.values()}
    if t_str not in teachers and t_str not in known_names and _resolve_id(t_str, list(teachers)) is None:
        near = _ids_matching(t_str, list(teachers))
        tip = f"，表里有「{near[0]}」，是不是想写它？" if near else ""
        return (f"「{t_str}」不在「教师」表里{tip}。"
                f"教师ID 要照抄「教师」表里的写法（别自己补零或去零）")

    # 教师能对上 → 问题多半出在班级
    class_ids = [c.id for c in classes]
    cm = re.match(r'^(C\d+)', rest)
    if cm:
        cid = cm.group(1)
    else:
        cid = next((c.id for c in classes if rest.startswith(c.name or c.id)), None)
    if cid is None or _resolve_id(cid, class_ids) is None:
        near = _ids_matching(rest[:4], class_ids)
        tip = f"（表里有「{near[0]}」）" if near else ""
        return (f"没能从「{rest}」里认出班级ID{tip}。"
                f"写法是 教师ID教班级ID学科（例：{t_str}教{class_ids[0] if class_ids else 'C01'}语文）")
    return None


def _parse_teacher_constraints(text, teachers, classes):
    """从额外约束文本中解析教师指定。

    返回 ({(班级ID, 学科): 教师ID}, [疑似教师指定但无法解析的行])。
    第二项供上层按协议 §6 写 warning（用户文字要求无法解析 → 忽略并提示）。
    支持：T001=C01语文 / T001教C01语文 / 张老师教高二1班语文
    """
    result = {}
    unparsed: List[str] = []
    unsupported: List[str] = []
    if not text:
        return result, unparsed, unsupported
    text = text.lstrip('\ufeff')
    teacher_counts = Counter(t.name for t in teachers.values())
    class_counts = Counter(c.name for c in classes)
    name_to_tid = {t.name: tid for tid, t in teachers.items() if teacher_counts[t.name] == 1}
    cname_to_cid = {c.name: c.id for c in classes if c.name and class_counts[c.name] == 1}
    class_ids = {c.id for c in classes}
    # 2a: 用户习惯像记笔记一样写「1.」「1、」「（1）」「①」「- 」等列表标记，
    # 不剥掉的话「1.T30教C05数学」里第一个「教」之前是「1.T30」，匹配不到教师 → 整行丢弃。
    #
    # ⚠️ 数字后面**必须跟标点**才算编号。早先的写法把标点设成可选，
    #    于是「2026年秋季作息时间」「3月1日开始执行」这种以数字开头的普通文字
    #    也被当成编号剥掉，还被下面的 2c 误报成"一条没生效的约束"（2026-10-01 实测）。
    list_mark_re = re.compile(
        r'^\s*(?:'
        r'\d{1,3}\s*[.、)）:：]'          # 1. / 1、/ 1) / 1：
        r'|[（(]\s*\d{1,3}\s*[)）]'       # （1） / (1)
        r'|[-*•]'                          # - / * / •
        r'|[①-⑳]'                         # ① ② …
        r')\s*'
    )
    # 2c 补全（2026-10-03 用户实测）：上面那两条判定都够不着**用自然语言写的要求**。
    #   用户写「T48不想周五上课」——既不含 教/=，也没写编号 → 三条都不命中 → 静默消失。
    #   用户以为生效了、实际没有，这是最糟的一种失败（比直接报错还糟）。
    #   这里补一条启发式：行里出现"星期词"或"要求动词 / 连堂词 / 数量限制词"，
    #   就当作一条要求，归入"当前不支持"并给出改写指引。**宁可多说一句，也不要静默。**
    #   （普通说明如「年级：高二」「2026年秋季作息」不含这些词，不会被误报。）
    day_word_re = re.compile(r'周[一二三四五六日天]|星期[一二三四五六日天]')
    req_hint_re = re.compile(
        r'不排|不上|没空|不空|请假|有事|外出|教研|调休|不能|禁止|避免|不要|别排|'
        r'连堂|连排|连着|双节|最多|最少|至少|不超过|上限|下限|每周|单周|双周|第\d+节|必须|尽量'
    )
    for line in text.splitlines():
        raw = line
        line = line.strip().lstrip('\ufeff')
        if not line:
            continue
        line = re.sub(r'^[指定：\s]+', '', line)
        line = list_mark_re.sub('', line)
        if not line:
            continue
        m = re.match(r'^(.+?)\s*[=教]\s*(.+)$', line)
        if not m:
            # 2c: 不再静默丢弃。区分两类未生效：
            #   含「教/=」→ 像教师指定但语法看不懂；以编号/列表标记开头 → 明显在写约束清单，
            #   但要求类型（如"某班每周加一节 X"）当前不支持。普通说明（如「年级：高二」）不打扰。
            if re.search(r'[=教]', line):
                unparsed.append(line)
            elif (list_mark_re.match(raw.strip())
                  or day_word_re.search(line)
                  or req_hint_re.search(line)):
                unsupported.append(raw.strip())
            continue
        t_str = m.group(1).strip()
        rest = m.group(2).strip()
        tid = t_str if t_str in teachers else name_to_tid.get(t_str)
        if not tid:
            # 容忍 T030 ↔ T30 这类"补零/去零"的写法差异
            tid = _resolve_id(t_str, list(teachers))
        if not tid:
            # 收严（2026-10-03）：上面那个含"教"的正则会把「本表由教务处维护」
            # 也切成「本表由教务 / 务维护」两段，左半段当然不是教师 —— 但把它报成
            # "像是教师指定"只会让人困惑。只在左半段**确实像教师**时才这么报：
            # 是 T30 / C05 这样的 ID，或"张三 / 张三老师"这样的姓名形状。
            looks_like_teacher = bool(
                re.search(r'[TCtc]\d{1,4}', t_str)
                or re.fullmatch(r'[\u4e00-\u9fa5]{2,4}老师?', t_str)
            )
            if looks_like_teacher or '=' in line:
                unparsed.append(line)
            elif day_word_re.search(line) or req_hint_re.search(line):
                unsupported.append(raw.strip())
            continue
        cid = None
        subj = normalize_subject(rest)
        cm = re.match(r'^(C\d+)\s*(.*)$', rest)
        if cm:
            cid = cm.group(1)
            subj = cm.group(2).strip()
        else:
            for cname, cid_tmp in sorted(cname_to_cid.items(), key=lambda kv: -len(kv[0])):
                if rest.startswith(cname):
                    cid = cid_tmp
                    subj = normalize_subject(rest[len(cname):].strip())
                    break
        if cid and cid not in class_ids:
            cid = _resolve_id(cid, list(class_ids))     # 同样容忍 C01 ↔ C1
        if not cid or cid not in class_ids:
            unparsed.append(line)
            continue
        # 只接受完整学科名，避免把「数学，周五不上课」误当作整条已生效。
        matched = normalize_subject(subj.removeprefix("的").rstrip("。；;"))
        if matched and teachers[tid].subject == matched and matched not in NO_TEACHER_SUBJECTS:
            if (cid, matched) in result and result[cid, matched] != tid:
                raise DataError(f"{cid} 的「{matched}」同时指定了 {result[cid, matched]} 和 {tid}，请只保留一位教师")
            result[(cid, matched)] = tid
        else:
            unparsed.append(line)
    return result, unparsed, unsupported


def _scan_balanced_json(text: str):
    """扫出文本里**配对完整**的 {...} 片段并尝试解析。

    返回 ([(起, 止, 对象)]，全部花括号位置集合)。只认真正能 json.loads 成功的块，
    括号要配对、且跳过字符串里的花括号 —— 否则会把普通文字切坏。
    """
    found = []
    spans: List[Tuple[int, int]] = []
    i, n = 0, len(text or "")
    while i < n:
        if text[i] != "{":
            i += 1
            continue
        depth, j, in_str, esc = 0, i, False, False
        while j < n:
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if j >= n or depth != 0:
            i += 1
            continue
        chunk = text[i:j + 1]
        try:
            obj = json.loads(chunk)
        except Exception:
            i += 1
            continue
        if isinstance(obj, dict):
            found.append((i, j + 1, obj))
            spans.append((i, j + 1))
            i = j + 1
        else:
            i += 1
    return found, spans


def _extract_fenced_json(text: str):
    """提取文本里的 JSON 块。两种形态都认（2026-10-11 扩充）：

    ① ```json ... ``` 围栏块（裸 ``` 也认）—— 手动/旧习惯；
    ② **裸 JSON**（没有任何围栏）—— 这是「用 AI 转」提示词要求的输出形态
       （提示词里写着"不要 markdown 代码块"）。

    ⚠️ 此前只认 ①：AI 按提示词返回裸 JSON、用户原样粘回 → 一条都读不到，
       而且因为 total=0，连"未生效"汇总都不会出现，**完全静默**。
       实测确认这是主路径上的真实缺陷（2026-10-11 审计）。
       现在 ② 也会被扫出来。

    围栏改用**标记配对**扫描（2026-10-11）：原来的正则 `(.*?)` 会从第一个 `{`
    一路吃到后面某个 `}`，于是**前面一个坏块会把后面一个完好块一起吞掉**
    （实测：半截 JSON + 完整 JSON → 两块都白丢，还只有一条含糊告警）。
    现在按 ``` 标记两两配对取内容，坏块只影响它自己，粘在一起的块也能分开。

    返回 (解析结果列表, 删掉 JSON 块后的文本)。删掉是必须的：
    不删的话 JSON 的每一行都会落进"不支持"告警里变成噪音。
    """
    text = text or ""
    marks = list(re.finditer(r"```(?:json)?[ \t]*", text, re.I))
    blocks: List[str] = []
    keep: List[str] = []
    last = 0
    i = 0
    while i + 1 < len(marks):
        o, c = marks[i], marks[i + 1]
        keep.append(text[last:o.start()])
        blocks.append(text[o.end():c.start()])
        last = c.end()
        i += 2
    if i < len(marks):                # 奇数个标记 = 最后一个围栏没闭合（复制漏了结尾）
        o = marks[i]
        keep.append(text[last:o.start()])
        blocks.append(text[o.end():])
        last = len(text)
    keep.append(text[last:])
    cleaned = "".join(keep)

    parsed = []
    for b in blocks:
        b = b.strip()
        if not b:
            continue                  # 空围栏块直接跳过（不是错误）
        try:
            parsed.append(json.loads(b))
        except Exception:
            parsed.append(b)          # 解析失败的原文，交给上层告警

    if "{" in cleaned:
        # 没有围栏 → 先试整段（最常见：用户只粘了 AI 返回的那一个对象）
        stripped = (cleaned or "").strip()
        if stripped.startswith("{"):
            try:
                obj = json.loads(stripped)
                if isinstance(obj, dict):
                    return parsed + [obj], ""
            except Exception:
                pass
        # 再退一步：扫配对完整的 {…}（应对前后带说明文字、或与设置页追加的
        # 「=== 额外硬约束 ===」段混在一起的情况）
        found, spans = _scan_balanced_json(cleaned or "")
        if found:
            for i, j, obj in reversed(found):
                cleaned = cleaned[:i] + cleaned[j:]
            parsed.extend(obj for _i, _j, obj in found)
        if "{" in cleaned or "}" in cleaned:
            parsed.append("未配对或格式有误的 JSON")
    return parsed, cleaned


_STRUCTURED_TYPES = {
    "assign_teacher": {"teacher", "class", "subject"},
    "teacher_unavailable": {"teacher", "days", "periods"},
    "teacher_no_double_day": {"teacher", "days"},
    "class_unavailable": {"class", "day", "days", "periods"},
    "class_fixed_subject": {"class", "subject", "day", "period"},
    "teacher_max_classes": {"teacher", "max", "max_classes"},
}


def _validate_structured_item(item, teachers, class_ids, cfg):
    """校验一条结构化约束，合法返回 (type, 规整字段)，不合法返回 (None, 原因)。

    teachers: {教师ID: TeacherInfo}；class_ids: {班级ID}（集合）。
    """
    if not isinstance(item, dict):
        return None, "不是对象（应为 {\"type\": ...}）"
    t = item.get("type")
    if not isinstance(t, str) or t not in _STRUCTURED_TYPES:
        return None, (f"未知类型「{t}」。只支持：{'、'.join(_STRUCTURED_TYPES)}"
                      f"（宁可弃权，不要猜）")
    extra = item.keys() - _STRUCTURED_TYPES[t] - {"type"}
    if extra:
        return None, "不支持的字段：" + "、".join(sorted(extra))
    if ("day" in item and "days" in item) or ("max" in item and "max_classes" in item):
        return None, "同一项请只填写一种字段名"
    if "periods" in item and item["periods"] in (None, "", []):
        return None, "节次不能为空，全天请省略 periods"

    def _tid_ok(token):
        if isinstance(token, str) and token in teachers:
            return token
        return _resolve_id(str(token), list(teachers))

    # 写法容错（2026-10-11 审计后补）：
    # AI / 教务实际会写出的花样远多于"整数列表"——`3`、`"3"`、`"7,8"`、
    # `"6-8"`、`["周三"]`、`["星期一","星期五"]`。以前只认整数和整数列表，
    # 其余全被拒（虽然每次都报了原因，但一条要求白丢太可惜）。
    _WD = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7,
           "1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7}

    def _coerce(raw, lo, hi, name, weekday=False):
        """把各种写法归一成有序去重的整数列表。返回 (列表, 错误原因)。"""
        if raw is None or raw == "":
            return None, f"缺少 {name}"
        items = raw if isinstance(raw, list) else [raw]
        out: List[int] = []
        for it in items:
            if isinstance(it, bool):
                return None, f"{name} 里的「{it}」应为 {lo}~{hi} 的整数"
            if isinstance(it, int):
                toks = [it]
            elif isinstance(it, str):
                toks = []
                for piece in re.split(r"[,，、/;；\s]+", it.strip()):
                    if not piece:
                        continue
                    m = re.fullmatch(r"(\d+)\s*[-~－]\s*(\d+)", piece)
                    if m:                      # 区间，如 "6-8"
                        if max(map(len, m.groups())) > 5:
                            return None, f"{name} 超出范围"
                        first, last = map(int, m.groups())
                        if not lo <= first <= last <= hi:
                            return None, f"{name} 的范围应在 {lo}~{hi} 以内"
                        toks.extend(range(first, last + 1))
                        continue
                    if weekday:
                        mw = re.fullmatch(r"(?:周|星期|礼拜)?([一二三四五六日天1-7])", piece)
                        if mw:
                            toks.append(_WD[mw.group(1)])
                            continue
                    if re.fullmatch(r"\d+", piece):
                        toks.append(int(piece))
                        continue
                    hint = "，或「周三」「星期三」" if weekday else ""
                    return None, f"{name} 里的「{piece}」看不懂（应为 {lo}~{hi} 的数字{hint}）"
            else:
                return None, f"{name} 里的「{it}」应为 {lo}~{hi} 的整数"
            for v in toks:
                if not (lo <= v <= hi):
                    extra = "（本系统只排周一到周五）" if weekday and hi == NUM_DAYS else ""
                    return None, f"{name} 里的「{v}」超出 {lo}~{hi}{extra}"
                if v not in out:
                    out.append(v)
        if not out:
            return None, f"{name} 为空"
        return sorted(out), ""

    def _days(raw):
        return _coerce(raw, 1, NUM_DAYS, "days", weekday=True)

    def _periods(raw):
        if raw in (None, [], ""):
            return [], ""       # 空 = 全天
        return _coerce(raw, 1, cfg.schedule.periods_per_day, "periods")

    if t == "assign_teacher":
        tid = _tid_ok(item.get("teacher"))
        if not tid:
            return None, f"教师「{item.get('teacher')}」不在「教师」表里"
        cid = str(item.get("class") or "")
        if cid not in class_ids:
            cid2 = _resolve_id(cid, list(class_ids))
            if not cid2:
                return None, f"班级「{cid}」不在「班级」表里"
            cid = cid2
        subj = normalize_subject(str(item.get("subject") or "").strip())
        if not subj:
            return None, "缺少 subject"
        if teachers[tid].subject != subj or subj in NO_TEACHER_SUBJECTS:
            return None, f"教师 {tid} 不能担任「{subj}」，请检查任教学科"
        return ("assign_teacher", {"teacher": tid, "class": cid, "subject": subj})

    if t in ("teacher_unavailable", "teacher_no_double_day"):
        tid = _tid_ok(item.get("teacher"))
        if not tid:
            return None, f"教师「{item.get('teacher')}」不在「教师」表里"
        days, err = _days(item.get("days"))
        if err:
            return None, err
        if t == "teacher_unavailable":
            periods, err = _periods(item.get("periods"))
            if err:
                return None, err
            return (t, {"teacher": tid, "days": days, "periods": periods})
        return (t, {"teacher": tid, "days": days})

    if t in ("class_unavailable", "class_fixed_subject"):
        cid = str(item.get("class") or "")
        if cid not in class_ids:
            cid2 = _resolve_id(cid, list(class_ids))
            if not cid2:
                return None, f"班级「{cid}」不在「班级」表里"
            cid = cid2
        if t == "class_fixed_subject":
            subj = normalize_subject(_cell_str(item.get("subject")))
            days, err = _days(item.get("day"))
            periods, per_err = _periods(item.get("period"))
            if err or per_err or not subj or len(days) != 1 or len(periods) != 1:
                return None, "固定课请填写学科 subject、一天 day 和一节 period"
            return t, {"class": cid, "subject": subj, "days": days, "periods": periods}
        # 2026-10-11：原来只收 `day`（单个整数），写 days:[3,5] 时报错文案还是病句
        # （`"day " + _days(None)` → "day 缺少 days（1-5…）"）。现在两者都收，
        # 多天直接展开 —— 建模层本来就是按 days 列表逐天处理的。
        raw = item.get("days")
        if raw is None:
            raw = item.get("day")
        if raw is None:
            return None, "缺少 day（哪天不排课；1-5 表示周一到周五，多天可写 days:[3,5]）"
        days, err = _days(raw)
        if err:
            return None, f"day/days 写错了：{err}"
        periods, err = _periods(item.get("periods"))
        if err:
            return None, err
        return (t, {"class": cid, "days": days, "periods": periods})

    # teacher_max_classes
    # 2026-10-11：类型名叫 teacher_max_classes，字段却必须写 max —— AI 极易
    # 写成 max_classes，然后收到一句"max「None」应为 ≥1 的整数"（等于没说）。
    # 现在两个字段名都收，报错也说清楚是什么东西。
    mx = item.get("max")
    if mx is None:
        mx = item.get("max_classes")
    tid = _tid_ok(item.get("teacher"))
    if not tid:
        return None, f"教师「{item.get('teacher')}」不在「教师」表里"
    if isinstance(mx, str) and re.fullmatch(r"\d+", mx.strip()):
        mx = int(mx.strip())
    if not isinstance(mx, int) or isinstance(mx, bool) or mx < 1:
        return None, (f"max 应为 ≥1 的整数（这位老师最多带几个班），"
                      f"现在收到的是「{mx}」")
    return (t, {"teacher": tid, "max_classes": mx})


def load_structured_constraints(in_dir, requirements_text, teachers, classes, cfg,
                                warnings):
    """读取结构化约束（双通道）：
      ① 输入目录可选文件 structured_requirements.json（约束转换器 --out 产出）；
      ② requirements.txt 里的 ```json 围栏块（转换器产出，可粘贴进「特殊要求」框）。

    返回 (constraints, assign_overrides, 清理后的 requirements 文本, 覆盖度统计)。
    每条独立校验，不合法只丢那条并给出原因（协议 §8：无法解析 → 忽略 + 告警）。

    覆盖度统计 cov（2026-10-11 新增）键：total / ok / failed / unrecognized / notes。
    它是为了回答一个此前答不上来的问题：**这轮教务提的要求，到底几条生效了？**
    """
    constraints: List[StructuredConstraint] = []
    assign_overrides: Dict[Tuple[str, str], str] = {}
    sources: List[Tuple[str, Any]] = []
    class_ids = {c.id for c in classes}
    cov: Dict[str, Any] = {"total": 0, "ok": 0, "failed": 0,
                           "unrecognized": 0, "notes": []}

    def _bad(why: str, note: str = "") -> None:
        """记一条"这段没能生效"：同时进警告与覆盖度统计（2026-10-11）。
        以前这些路径有的只告警、有的什么都不说，口径不统一 → 教务看不出总数。
        """
        cov["total"] += 1
        cov["failed"] += 1
        cov["notes"].append(note or why)
        warnings.append(f"特殊要求未生效：{why}")

    # 「标记配对」取块后，每段围栏内容都会走到下面的解析；
    # 解析不出来就变成字符串 → 被 _bad 记一笔，不会再出现"有围栏却悄无声息"。
    fenced, cleaned = _extract_fenced_json(requirements_text)
    for i, data in enumerate(fenced, 1):
        sources.append((f"第{i}段 JSON", data))
    path = os.path.join(in_dir, "structured_requirements.json") if in_dir else None
    if path and os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                sources.append(("structured_requirements.json", json.load(f)))
        except Exception as e:
            _bad(f"structured_requirements.json 解析失败，已忽略：{e}")

    for label, data in sources:
        if isinstance(data, str):
            _bad(f"{label} 里那段不是合法 JSON，已忽略"
                 f"（常见原因：复制时漏了字符、或 AI 返回被截断）",
                 f"不是合法 JSON：{data.strip()[:60]}")
            continue
        if not isinstance(data, dict):
            _bad(f"{label} 格式不对（应为 {{\"version\":…, \"constraints\":[…]}}），已忽略")
            continue
        version = data.get("version", 1)
        if type(version) is not int or version != 1:
            _bad(f"{label} 的 version={version}，本引擎只认 v1，该块已忽略")
            continue

        # ★ 2026-10-11 修的漏口：AI 诚实交回的 `unrecognized` 必须读出来。
        #   提示词里**是我们自己**要求它「认不出、不属于这 5 类的一律原句放进
        #   unrecognized，绝对不要编造」—— 结果引擎从来不读这个字段：
        #   AI 报了警、软件把报警丢了 → 教务以为全都生效了。
        #   这是最糟的失败方式（比直接报错还糟）：课表少做了一条要求却看不出来。
        unrecognized = data.get("unrecognized") or []
        if not isinstance(unrecognized, list):
            _bad(f"{label} 的 unrecognized 不是列表")
            unrecognized = []
        for raw in unrecognized:
            txt = str(raw).strip()
            if not txt:
                continue
            cov["total"] += 1
            cov["unrecognized"] += 1
            cov["notes"].append(f"AI 说它转不了：{txt}")
            warnings.append(
                f"特殊要求未生效：AI 未能转换「{txt}」")

        items = data.get("constraints")
        if items is None:
            # 原来这里直接 continue —— 若 AI 把所有要求都判成 unrecognized、
            # 只返回 unrecognized，整块会被**完全静默**丢掉。现在必须说话。
            if not (data.get("unrecognized") or []):
                _bad(f"{label} 里既没有 constraints 也没有 unrecognized，该块已忽略"
                     f"（AI 返回的内容可能不完整，建议重转一次）")
            continue
        if not isinstance(items, list):
            _bad(f"{label} 的 constraints 不是列表，已忽略")
            continue
        if not items and not unrecognized:
            _bad(f"{label} 中没有任何要求，请检查是否漏粘了内容")
        for idx, item in enumerate(items, 1):
            cov["total"] += 1
            t, fields = _validate_structured_item(item, teachers, class_ids, cfg)
            if t is None:
                cov["failed"] += 1
                show = json.dumps(item, ensure_ascii=False)
                show = show if len(show) <= 60 else show[:60] + "…"
                cov["notes"].append(f"{label} 第{idx}条：{fields}（{show}）")
                warnings.append(
                    f"特殊要求未生效：{label} 第{idx}条写法不合法 —— {fields}（{show}）")
                continue
            if t == "assign_teacher":
                key = (fields["class"], fields["subject"])
                if key in assign_overrides and assign_overrides[key] != fields["teacher"]:
                    raise DataError(f"{key[0]} 的「{key[1]}」同时指定了 {assign_overrides[key]} 和 "
                                    f"{fields['teacher']}，请只保留一位教师")
                elif key not in assign_overrides:
                    cov["ok"] += 1
                else:
                    cov["total"] -= 1
                assign_overrides[key] = fields["teacher"]
                continue
            constraints.append(StructuredConstraint(
                type=t, teacher=fields.get("teacher", ""),
                class_id=fields.get("class", ""),
                subject=fields.get("subject", ""),
                days=fields.get("days", []),
                periods=fields.get("periods", []),
                max_classes=fields.get("max_classes", 0),
                raw=dict(item),
            ))

    # 跨通道去重（同一约束写两遍只生效一次）
    seen, uniq = set(), []
    for c in constraints:
        key = json.dumps({"type": c.type, "teacher": c.teacher,
                          "class": c.class_id, "days": c.days, "subject": c.subject,
                          "periods": c.periods, "max": c.max_classes},
                         sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(c)
    # 去重掉的那些不再单独算一条要求（否则汇总里的"未生效"会凭空多出来）
    cov["total"] -= (len(constraints) - len(uniq))
    cov["ok"] += len(uniq)
    return uniq, assign_overrides, cleaned, cov


def apply_structured_double_bans(courses, structured, teachers, cfg, warnings,
                                 hint_assign):
    """教师连堂禁日 → 候选收缩：连堂日按学科固定，禁该日的连堂 = 禁整科任课。

    直接把该教师移出相关课程的候选集——H26 的下界（lo=1 对称性破除）、贪心
    hint 与求解空间随之自然收缩；若改在模型层用 b+y≤1 表达，会与 H26 的
    lo=1 相撞导致假性无解（2026-10-03 小模型实测）。
    """
    for sc in structured or []:
        if sc.type != "teacher_no_double_day":
            continue
        t_name = teachers[sc.teacher].name if sc.teacher in teachers else sc.teacher
        d_name = "、周".join("一二三四五"[d - 1] for d in sc.days)
        removed: List[str] = []
        emptied: Optional[CourseReq] = None
        emptied_day = 0
        for c in courses:
            if (c.subject in NO_TEACHER_SUBJECTS or c.block_len <= 1
                    or sc.teacher not in (c.teacher_candidates or [])):
                continue
            dday = cfg.consecutive.day_of(c.subject)
            if dday is None or dday not in sc.days:
                continue
            c.teacher_candidates = [t for t in c.teacher_candidates if t != sc.teacher]
            if not c.teacher_candidates:
                emptied = c
                emptied_day = dday
                break
            c.teacher_id = (c.teacher_candidates[0]
                            if len(c.teacher_candidates) == 1 else None)
            hint_assign[(c.class_id, c.subject)] = c.teacher_candidates[0]
            removed.append(f"{c.class_id}「{c.subject}」")
        if emptied is not None:
            d = "一二三四五"[emptied_day - 1]
            if emptied.locked:
                raise DataError(
                    f"结构化约束冲突：{t_name}（{sc.teacher}）不想周{d}上连堂，"
                    f"但该学科连堂固定在周{d}，而 {emptied.class_id} 的"
                    f"「{emptied.subject}」已显式指定给他任教，两条要求无法同时满足。"
                    f"请取消其中一条")
            raise DataError(
                f"班级 {emptied.class_id} 的「{emptied.subject}」所有候选教师都要求"
                f"周{d}不排连堂，而该学科连堂固定在周{d}，无人可任课。"
                f"请调整结构化约束（约束转换器对这类冲突有预警），或为该学科增加教师")
        if removed:
            show = "、".join(removed[:4]) + ("…" if len(removed) > 4 else "")
            warnings.append(
                f"结构化约束生效：{t_name}（{sc.teacher}）周{d_name}不排连堂，"
                f"已将其移出 {len(removed)} 门课程的候选：{show}")


def apply_homeroom_own_class(courses, classes, teachers, cfg, warnings):
    """H29 班主任须在本班任课：把班主任补进「本班 + 他任教学科」那门课的候选集。

    由设置页「班主任必须在自己担任班主任的班上任课」开关控制（cfg.homeroom_must_teach_own），
    **默认关**，关着时行为与旧版完全一致。

    这里只负责"让 y 变量存在"——"至少 1 节"由建模层写 sum(y[...]) >= 1。
    班主任若不在候选集里，模型里就没有对应的 0/1 变量，那条约束无从表达。

    顺带把 ClassInfo.homeroom 归一成教师ID（表里那列可能写的是姓名），
    供建模层与 verify_hard 直接使用；解析不了的置空（上面已给出具体原因）。
    """
    if not getattr(cfg, "homeroom_must_teach_own", False):
        return
    by_key = {(c.class_id, c.subject): c for c in courses}
    added = 0
    no_teacher, no_subject, no_course = [], [], []
    for ci in classes:
        raw = (getattr(ci, "homeroom", "") or "").strip()
        if not raw:
            continue
        tid = raw if raw in teachers else _resolve_id(raw, list(teachers))
        if not tid:                       # 表里那列写的是姓名的情况
            matches = [t.id for t in teachers.values() if t.name == raw]
            if len(matches) > 1:
                raise DataError(f"班级 {ci.id} 的班主任姓名有重名，请改填教师ID")
            tid = matches[0] if matches else None
        ci.homeroom = tid or ""           # 归一；解析不了就置空，避免下游重复告警
        if not tid:
            no_teacher.append(f"{ci.id}（{raw}）")
            continue
        subj = (teachers[tid].subject or "").strip()
        if not subj:
            no_subject.append(f"{ci.id}（{tid} 未填任教学科）")
            continue
        c = by_key.get((ci.id, subj))
        if c is None or subj in NO_TEACHER_SUBJECTS:
            no_course.append(f"{ci.id} 的「{subj}」")
            continue
        if getattr(c, "locked", False):
            # 两条硬要求不能互相覆盖。
            if c.teacher_id != tid:
                raise DataError(f"班级 {ci.id} 的「{subj}」已指定给 {c.teacher_id}，"
                                f"与班主任 {tid} 必须教本班冲突。请修改任课安排或关闭班主任任课开关。")
            continue
        cands = list(c.teacher_candidates or [])
        if tid not in cands:
            cands.append(tid)
            c.teacher_candidates = cands
            added += 1
    # 班主任已经占用了一部分任课名额。按这个事实重排剩余课程的候选，
    # 避免同科班主任集中时，截断后的候选恰巧全是已经满负荷的教师。
    fixed = {ci.id: ci.homeroom for ci in classes if ci.homeroom in teachers}
    affected = {teachers[tid].subject for tid in fixed.values()} - NO_TEACHER_SUBJECTS
    for subject in sorted(affected):
        pool = [t for t in teachers if teachers[t].subject == subject]
        load = dict.fromkeys(pool, 0)
        free = []
        for c in courses:
            if c.subject != subject:
                continue
            tid = c.teacher_id if c.locked else fixed.get(c.class_id)
            if tid in load:
                load[tid] += c.weekly
                c.teacher_candidates = [tid]
                c.teacher_id = tid
            else:
                free.append(c)
        for c in free:
            cands = sorted(pool, key=lambda t: (load[t], t))[:max(1, len(c.teacher_candidates))]
            c.teacher_candidates = cands
            c.teacher_id = cands[0] if len(cands) == 1 else None
            load[cands[0]] += c.weekly
    if added:
        warnings.append(
            f"班主任必须教自己带的班：已把 {added} 位班主任补进其本班课程的候选")
    for items, why in (
        (no_teacher, "「班主任」在教师表里找不到"),
        (no_subject, "班主任没有任教学科"),
        (no_course, "班主任所任教的学科在其本班没有课时"),
    ):
        if items:
            show = "、".join(items[:5]) + ("…" if len(items) > 5 else "")
            warnings.append(f"「班主任必须教自己带的班」对以下班级无法生效（{why}）：{show}")


def _pick_candidates(subj, teachers_by_subject, teacher_load, k: int,
                     prefer: Optional[str] = None,
                     load_cap: Optional[int] = None,
                     add_weekly: int = 0) -> List[str]:
    """按 (当前负载, 教师ID) 升序取前 k 位同学科教师。

    教师ID 作为并列时的兜底排序键，保证候选顺序可复现。

    prefer / load_cap / add_weekly（2026-10-11 新增，教务 反馈"老师优先连着教两个班"）：
    若 prefer（**相邻班**已经在教这门课的那位老师）**加上这门课之后**仍不超过
    load_cap，就把他排到第一位并保证进入候选。这让贪心热启动天然产出
    "一位老师带相邻的几个班"，求解器从一个好起点出发 —— 只靠软权重
    （teacher_adjacent）是不够的：实测 60 秒预算下相邻率会在 45%~91% 之间乱跳。
    ⚠️ 只影响**候选顺序与 hint**，不限制求解器选谁（AddExactlyOne 覆盖全部候选）。
    """
    cands = list(teachers_by_subject.get(subj, []))
    if not cands:
        return []
    cands.sort(key=lambda t: (teacher_load.get(t, 0), t))
    if (prefer and prefer in cands
            and (load_cap is None
                 or teacher_load.get(prefer, 0) + add_weekly <= load_cap)):
        cands.remove(prefer)
        cands.insert(0, prefer)
    return cands[:k]


def _repair_candidate_coverage(courses, teachers, k: int, teacher_load, warnings):
    """保证每位教师至少出现在 1 条课程的候选里，避免结构性闲置。

    贪心取前 K 位时，若某学科教师数 > 课程数 × K，就会有教师一次都没被选中，
    求解器无论怎么选都轮不到他（必然闲置）。这里把他补进"候选整体最忙"的那门课。
    """
    appears = {}
    for c in courses:
        for t in c.teacher_candidates:
            appears[t] = appears.get(t, 0) + 1

    k_max = k + 1
    added = []
    for tid, t in teachers.items():
        if not t.subject or t.subject in NO_TEACHER_SUBJECTS or tid in appears:
            continue
        pool = [c for c in courses
                if c.subject == t.subject and not c.locked
                and len(c.teacher_candidates) < k_max]
        if not pool:
            continue
        # 塞进「候选整体最忙」的那门课：给最忙的人多一个可替代选项，收益最大
        pool.sort(key=lambda c: (-sum(teacher_load.get(x, 0)
                                      for x in c.teacher_candidates), c.class_id))
        pool[0].teacher_candidates.append(tid)
        appears[tid] = 1
        added.append((tid, pool[0].class_id))

    if added:
        warnings.append(
            f"有 {len(added)} 位教师在初始候选里一次都没出现，已强制纳入候选"
            f"（避免该教师本周完全无课）")
    return added


def _generate_courses_new(classes, teachers, standards, assignments, warnings,
                          teacher_constraints=None, candidate_k: int = 3):
    class_ids = {c.id for c in classes}
    assignment_map = {}
    for a in assignments:
        tid = a["teacher_id"]
        cid = a["class_id"]
        subj = a["subject"]
        if tid not in teachers or cid not in class_ids:
            raise DataError(f"「任课安排」中教师ID {tid} 或班级ID {cid} 未登记，请核对编号")
        subj = subj or teachers[tid].subject
        if not subj or subj != teachers[tid].subject:
            raise DataError(f"「任课安排」中 {tid} 的任教学科与「{subj}」不符")
        if (cid, subj) in assignment_map and assignment_map[cid, subj] != tid:
            raise DataError(f"「任课安排」中 {cid} 的「{subj}」指定了不同教师")
        assignment_map[(cid, subj)] = tid
    if teacher_constraints:
        for key, tid in teacher_constraints.items():
            if key in assignment_map and assignment_map[key] != tid:
                raise DataError(f"{key[0]} 的「{key[1]}」在任课安排中指定了 {assignment_map[key]}，"
                                f"特殊要求指定了 {tid}，请统一后再排课")
        assignment_map.update(teacher_constraints)

    teachers_by_subject = {}
    for tid, t in teachers.items():
        if t.subject:
            teachers_by_subject.setdefault(t.subject, []).append(tid)

    subj_map = {"物": "物理", "化": "化学", "生": "生物", "政": "政治", "史": "历史", "地": "地理"}

    # ---- Pass A：先算出每条课程的课时需求（此时还不决定教师）----
    demands: List[Tuple[ClassInfo, PeriodStandard, int]] = []
    weekly_of: Dict[Tuple[str, str], int] = {}
    for ci in classes:
        elective_set = set()
        unknown = ci.weekly_overrides.keys() - {s.subject for s in standards}
        if unknown:
            subj = sorted(unknown)[0]
            raise DataError(f"班级 {ci.id} 填了「{subj}课时」，请先在「课时标准」添加学科「{subj}」或核对列名")
        if ci.elective:
            for ch in ci.elective:
                if ch in subj_map:
                    elective_set.add(subj_map[ch])
        for std in standards:
            subj = std.subject
            weekly = std.elective_periods if subj in elective_set else std.non_elective_periods
            weekly = ci.weekly_overrides.get(subj, weekly)
            if subj in ci.alternating and std.block_len > 1:
                raise DataError(f"班级 {ci.id} 的「{subj}」与自习隔周交替，不能同时设置连堂")
            if weekly <= 0:
                continue
            demands.append((ci, std, weekly))
            weekly_of[(ci.id, subj)] = weekly

    # ---- Pass B：显式指派（「任课安排」sheet / 「特殊要求」）的课时先记账 ----
    # 修复：此前只在「自动分配」分支累加负载（teacher_load），显式指派的课时不计入，
    # 于是已被指派多班的教师仍被贪心当成最闲的人反复选中 → 超载 → H3 冲突 → 整表无解。
    teacher_load = {tid: 0 for tid in teachers}
    for (cid, subj), tid in assignment_map.items():
        if tid in teacher_load:
            teacher_load[tid] += weekly_of.get((cid, subj), 0)

    for (cid, subj) in assignment_map:
        if (cid, subj) not in weekly_of or subj in NO_TEACHER_SUBJECTS:
            warnings.append(f"{cid} 的「{subj}」没有课时或无需任课教师，该指定未生效")

    # ---- Pass C：逐条生成候选教师（不再"定死"一人）----
    # 教师带相邻班（2026-10-11）：给贪心 hint 加"相邻班优先续带"的偏好。
    #   fair[s] = ceil(该学科总周课时 / 该学科教师数) —— 一位老师"应分到"的周课时。
    #   只要上一位（**相邻班**）的负载还没超过 fair，就优先让他继续带，
    #   于是同一位老师天然拿到**连续的几个班**（语数英 2 个、小科 4 个左右）。
    _subj_weekly: Dict[str, int] = {}
    for _ci, _std, _wk in demands:
        if _std.subject not in NO_TEACHER_SUBJECTS:
            _subj_weekly[_std.subject] = _subj_weekly.get(_std.subject, 0) + _wk
    fair_cap: Dict[str, int] = {}
    for _s, _tot in _subj_weekly.items():
        _n = max(1, len(teachers_by_subject.get(_s, ())))
        fair_cap[_s] = max(1, -(-_tot // _n))          # ceil

    def _rank(cid: str) -> int:
        m = re.search(r"(\d+)\s*$", str(cid))
        return int(m.group(1)) if m else 0

    courses: List[CourseReq] = []
    hint_assign: Dict[Tuple[str, str], str] = {}
    auto_assigned = 0
    last_of_subj: Dict[str, Tuple[int, str]] = {}       # 学科 -> (上一个班的序号, 教师)
    for ci, std, weekly in demands:
        subj = std.subject
        if subj in NO_TEACHER_SUBJECTS:
            cands, locked = [], False
        else:
            tid = assignment_map.get((ci.id, subj))
            if tid:                                   # 显式指派：收缩为 1 人并锁定
                cands, locked = [tid], True
                # 显式指派已在 Pass B 统一记账。
            else:                                     # 自动：产出 K 位有序候选
                prev = last_of_subj.get(subj)
                prefer = (prev[1] if prev and _rank(ci.id) - prev[0] == 1 else None)
                cands = _pick_candidates(subj, teachers_by_subject,
                                         teacher_load, candidate_k,
                                         prefer=prefer,
                                         load_cap=fair_cap.get(subj),
                                         add_weekly=weekly)
                locked = False
                if cands:
                    teacher_load[cands[0]] = teacher_load.get(cands[0], 0) + weekly
                    auto_assigned += 1
                last_of_subj[subj] = (_rank(ci.id), cands[0] if cands else "")
        if cands:
            hint_assign[(ci.id, subj)] = cands[0]
        courses.append(CourseReq(
            class_id=ci.id, subject=subj,
            teacher_id=(cands[0] if len(cands) == 1 else None),
            weekly=weekly, block_len=std.block_len,
            teacher_candidates=cands, locked=locked,
        ))

    # ---- Pass D：候选覆盖修复，消灭结构性闲置 ----
    _repair_candidate_coverage(courses, teachers, candidate_k, teacher_load, warnings)

    if auto_assigned > 0:
        warnings.append(
            f"有 {auto_assigned} 条课程未指定教师，已按学科与工作量各生成 "
            f"至多 {candidate_k} 位初始候选教师，由排课引擎在排课的同时决定最终任课"
            f"（每门课恰好 1 位教师）。如需固定某位教师，"
            f"可在「特殊要求」中输入（格式：T001教C01语文）。"
        )
    return courses, hint_assign



def load_problem(in_dir):
    # 目录不存在 / 读不到：转成 DataError，给出教务老师看得懂的提示。
    # 否则会抛 FileNotFoundError 走通用崩溃路径，用户只看到一句"引擎内部出错"。
    try:
        entries = sorted(os.listdir(in_dir))
    except OSError as e:
        # Windows 的 strerror 自带句号，去掉免得变成「路径。。」
        reason = (e.strerror or str(e)).rstrip("。. ")
        raise DataError(
            f"读不到输入目录「{in_dir}」：{reason}。"
            f"请确认该目录存在，且里面放着 input.xlsx。"
        ) from e

    xlsx_path = None
    for fn in entries:
        if fn.lower().startswith("input.") and fn.lower().endswith((".xlsx", ".xlsm")):
            xlsx_path = os.path.join(in_dir, fn)
            break
    if xlsx_path is None:
        raise DataError("输入目录里没有 input.xlsx")

    return load_excel_problem(xlsx_path, in_dir=in_dir)


def load_excel_problem(xlsx_path, *, in_dir=None, hard_limits=None, requirements=""):
    """直接预检单个工作簿时，绝不读取它旁边的文本或配置文件。"""
    try:
        wb = load_workbook(xlsx_path, data_only=True, read_only=True)
    except Exception as e:
        # 常见于：文件正被 Excel 打开占用、或者文件已损坏
        raise DataError(
            f"打不开「{os.path.basename(xlsx_path)}」：{e}。"
            f"请先关闭正在打开该文件的 Excel，或换一个没被占用的文件。"
        ) from e
    try:
        return _read_problem(wb, in_dir, hard_limits, requirements)
    finally:
        wb.close()


def _read_problem(wb, in_dir, hard_limits, requirements):
    warnings_list = []

    # 格式判定放在最前面：旧格式（班级/教师/课程 3 个 sheet）已不再支持，
    # 要先明说，不要让用户看到「缺少课时标准 sheet」或「缺少班级 sheet」
    # 这种指错方向的报错。
    # 识别旧格式只能用「课程」——「课时」是「课时标准」的别名，用它判定会误判。
    period_ws = _find_sheet(wb, ["课时标准", "课时", "period_standards"])
    if period_ws is None:
        if any(tuple(map(_cell_str, row)) == ("周", "节") for row in
               wb.active.iter_rows(max_row=6, max_col=2, values_only=True)):
            raise DataError("这是已排好的打印课表。请点「下载输入模板」，填写教师、班级和课时标准。"
                            "仅凭课表无法确定任课教师、选科和走班分组。")
        legacy = _find_sheet(wb, ["课程", "课程表", "courses"])
        if legacy is not None:
            raise DataError(
                "检测到旧格式输入（班级/教师/课程），本版本已不再支持。"
                "请改用新格式：教师 / 班级 / 课时标准 / 任课安排（任课安排可选），"
                "可从软件「下载模板」获取新格式模板后重新填写。")
        raise DataError(
            "input.xlsx 缺少「课时标准」sheet。新格式需要："
            "教师 / 班级 / 课时标准（任课安排可选）。")

    classes = _load_classes(_find_sheet(wb, ["班级", "班级表", "classes"]))
    teachers = _load_teachers(_find_sheet(wb, ["教师", "教师表", "teachers"]))

    # 配置要早于课程生成：候选教师数 K 由 solver 配置决定
    hl_path = os.path.join(in_dir, "hard_limits.json") if in_dir else None
    try:
        if hl_path and os.path.exists(hl_path):
            with open(hl_path, "r", encoding="utf-8-sig") as f:
                hard_limits = json.load(f)
        cfg = load_from_hard_limits(hard_limits or {})
        for fc in cfg.fixed_classes:
            fc.subject = normalize_subject(fc.subject)
    except (OSError, ValueError, TypeError, AttributeError) as e:
        raise DataError(f"排课设置读取失败，请检查 hard_limits.json：{e}") from e

    # 候选教师数：关闭教师决策时强制为 1（等价预分配，全链路回退）
    candidate_k = int(getattr(cfg.solver, "teacher_candidate_k", 3) or 3)
    if not getattr(cfg.solver, "teacher_decision", True):
        candidate_k = 1
    candidate_k = max(1, min(5, candidate_k))

    # 先读 requirements —— 教师指定必须在「生成课程」时就参与负载记账，
    # 否则已指派的教师会被贪心当成最闲的人继续压课（会导致整表无解）。
    req_path = os.path.join(in_dir, "requirements.txt") if in_dir else None
    if req_path and os.path.exists(req_path):
        try:
            with open(req_path, "r", encoding="utf-8-sig") as f:
                requirements = f.read().strip()
        except (OSError, UnicodeError) as e:
            raise DataError("无法读取特殊要求，请保存为 UTF-8 文本") from e
    # 结构化约束（双通道）：① 输入目录可选文件 structured_requirements.json
    # ② requirements.txt 里的 ```json 围栏块（约束转换器产出）。
    # 必须在解析教师指定之前做——围栏块要从文本里剥掉，assign 类要并入指定任课。
    structured_reqs, assign_struct, requirements, req_cov = load_structured_constraints(
        in_dir, requirements, teachers, classes, cfg, warnings_list)
    teacher_constraints, unparsed_specs, unsupported_specs = _parse_teacher_constraints(
        requirements, teachers, classes)
    for key, tid in assign_struct.items():
        if key in teacher_constraints and teacher_constraints[key] != tid:
            raise DataError(
                f"同一门课（{key[0]} {key[1]}）在文本与结构化约束里指定了不同教师"
                f"（{teacher_constraints[key]} / {tid}），请只保留一位教师")
        teacher_constraints[key] = tid

    standards = _load_period_standards(period_ws)
    if not cfg.consecutive.only_core_subjects:
        for std in standards:
            if std.block_len > 1 and cfg.consecutive.day_of(std.subject) is None:
                if not 1 <= std.consec_day <= NUM_DAYS:
                    raise DataError(f"「{std.subject}」要求连堂，请在课时标准填写连堂日（1 到 5）")
                cfg.consecutive.extra_days[std.subject] = std.consec_day
    assignments = _load_teaching_assignments(
        _find_sheet(wb, ["任课安排", "任课", "teaching_assignments"]))

    # 走班（2026-10-09）：两张 sheet 都是可选的。
    # 都没有 = 走班功能整体关闭，行为与之前完全一致。
    # ⚠️ 启用判据是「两张表都有内容」（见 Problem.walk_enabled）→ 这里的提示必须用同一口径，
    #    否则只填一张时会打印"已启用"、实际却什么都没发生（2026-10-10 修）。
    cls_ids = [ci.id for ci in classes]
    _walk_ws = _find_sheet(wb, ["走班时间", "独立时间", "walk_slots"])
    _tc_ws = _find_sheet(wb, ["走班教学班", "教学班", "teaching_classes"])
    walk_slots = _load_walk_slots(_walk_ws, cls_ids, warnings_list)
    teaching_classes = _load_teaching_classes(
        _tc_ws, cls_ids, [s.id for s in walk_slots], warnings_list)
    if walk_slots and teaching_classes:
        _link_walk_lessons(walk_slots, teaching_classes, classes)
        warnings_list.append(
            f"走班已启用：{len(walk_slots)} 个独立时间、{len(teaching_classes)} 个教学班"
            f"（留班和接收班同步上常规课，全班外出时常规课让位）。")
    elif (_walk_ws is not None and _read_rows(_walk_ws)) or (_tc_ws is not None and _read_rows(_tc_ws)):
        # ⚠️ 这里用「表存不存在」判断，不能只用 walk_slots/teaching_classes 是否为空：
        #    只填「走班教学班」时，它的独立时间指向不存在的「走班时间」→ 条目被逐条丢掉，
        #    两个列表都空，那样就什么都不会提示（2026-10-10 实测踩到）。
        lack = [n for n, ws in (("「走班时间」", _walk_ws), ("「走班教学班」", _tc_ws)) if ws is None]
        why = ("这两张表还缺：" + "、".join(lack)) if lack else \
              "两张表都在，但内容没被认出来（原因见下面那几条提示）"
        raise DataError(f"走班数据不完整：{why}。请填写走班时间和走班教学班，不走班时请清空两张表的数据行。")
    if not standards:
        raise DataError("「课时标准」sheet 为空，无法排课")

    # N1（2026-10-01 实测）：「选考周课时」列只对出现在班级选科组合里的学科生效；
    # 语数英等必考学科不在任何选科组合里 → 恒用「非选考周课时」。选考≠非选考时静默不生效，
    # 教务改了数字以为改成功了。这里显式提醒。
    _subj_map = {"物": "物理", "化": "化学", "生": "生物", "政": "政治", "史": "历史", "地": "地理"}
    used_elective_subjects = set()
    for ci in classes:
        for ch in (ci.elective or ""):
            if ch in _subj_map:
                used_elective_subjects.add(_subj_map[ch])
    n1_warned = False
    for std in standards:
        if (not n1_warned and std.subject not in used_elective_subjects
                and std.elective_periods != std.non_elective_periods
                and std.elective_periods > 0):
            warnings_list.append(
                f"学科「{std.subject}」不在任何班级的选科组合中，「选考周课时」({std.elective_periods}) 不会生效，"
                f"实际按「非选考周课时」({std.non_elective_periods}) 排课；如需调整请改「非选考周课时」列。")
            n1_warned = True  # 同类提醒只发一次，避免刷屏

    # 单次生成：教师指定一次传入，避免重复调用导致负载账本重置与告警重复
    courses, hint_assign = _generate_courses_new(
        classes, teachers, standards, assignments, warnings_list,
        teacher_constraints, candidate_k=candidate_k)
    warnings_list.append(f"新格式：{len(standards)} 门学科标准，生成 {len(courses)} 条课程")

    # 统一应用教师指定：生成课程时已套用（此处幂等），
    # 但仍要保留——它承担两个用户可见职责：
    #   ① 输出「已解析 N 条、成功应用 M 条」；
    #   ② 对匹配不到的指定按协议 §6 给出 skipped 告警，避免静默丢弃。
    applied, skipped = 0, []
    understood = []
    if teacher_constraints:
        for (cid, subj), tid in teacher_constraints.items():
            hit = [c for c in courses if c.class_id == cid and c.subject == subj]
            if not hit or subj in NO_TEACHER_SUBJECTS:
                skipped.append(f"{tid}教{cid}{subj}")
                continue
            c = hit[0]
            # 必须收缩候选集为 1 人：只改 teacher_id 会被求解器的 y 变量覆盖
            c.teacher_candidates = [tid]
            c.teacher_id = tid
            c.locked = True
            hint_assign[(cid, subj)] = tid
            applied += 1
            understood.append(f"{tid} 教 {cid} 的{subj}")
        warnings_list.append(
            f"已从额外约束中解析 {len(teacher_constraints)} 条教师指定，成功应用 {applied} 条。")
        if skipped:
            show = "、".join(skipped[:5]) + ("…" if len(skipped) > 5 else "")
            warnings_list.append(f"以下教师指定在课程表中找不到对应条目，已忽略：{show}")

    # 同一班同一科有时同时有走班分组和全班常规课，须由教务明确勾选保留。
    walk_keys = {(cid, tc.subject) for tc in teaching_classes for cid in tc.source_classes}
    opened = {(c.class_id, c.subject) for c in courses}
    linked = {(cid, subj) for slot in walk_slots for cid, subj in slot.regular.items()}
    for cid, subj in sorted(linked - opened):
        raise DataError(f"{cid} 走班时要在本班上「{subj}」，请先给该班设置这门课的常规课时")
    for ci in classes:
        for subj in sorted(ci.keep_regular):
            key = ci.id, subj
            if key not in walk_keys or key not in opened:
                raise DataError(f"班级 {ci.id} 的「走班另排学科」填了「{subj}」，请同时填写该科的走班教学班和常规课时")
            walk_keys.remove(key)
    walk_keys -= linked
    # 走班由教学班表独立指定任课，不应让常规班级的指定被静默覆盖。
    locked_courses = {(c.class_id, c.subject) for c in courses if c.locked}
    for cid, subject in sorted(walk_keys & locked_courses):
        raise DataError(f"{cid} 的「{subject}」已走班，请只在「走班教学班」表中指定任课教师。"
                        "若还需全班上课，请在「班级」的「走班另排学科」列填写该科")
    for ci in classes:
        for subj in ci.alternating:
            if (ci.id, subj) in walk_keys or (ci.id, subj) in linked:
                raise DataError(f"班级 {ci.id} 的「{subj}」已走班，不能再与自习隔周交替")
    regular = [c for c in courses if (c.class_id, c.subject) not in walk_keys]
    # H29 班主任须在本班任课（设置页开关，默认关）。
    # 必须放在"教师指定"之后：被显式指定给别人的课不能覆盖，这里只补候选。
    apply_homeroom_own_class(regular, classes, teachers, cfg, warnings_list)
    if cfg.homeroom_must_teach_own:
        for c in courses:
            if c.teacher_candidates:
                hint_assign[c.class_id, c.subject] = c.teacher_candidates[0]

    # 结构化约束·教师连堂禁日：见 apply_structured_double_bans（独立成函数，
    # 供手工构造 Problem 的测试复用同一条收缩逻辑）。
    apply_structured_double_bans(regular, structured_reqs, teachers, cfg,
                                 warnings_list, hint_assign)

    if unparsed_specs:
        # 尽量说清"该怎么办"，而不是只丢一句"无法解析"：
        # 用户 2026-10-01 照着书写规范写，结果被忽略，且看不出哪里写错了。
        explained = 0
        for line in unparsed_specs:
            if explained >= 3:
                break
            why = _explain_unparsed(line, teachers, classes)
            if why:
                warnings_list.append(f"「{line}」没生效：{why}")
                explained += 1
        if explained == 0:
            show = "、".join(unparsed_specs[:3]) + ("…" if len(unparsed_specs) > 3 else "")
            warnings_list.append(
                f"额外约束中有 {len(unparsed_specs)} 行像是教师指定但无法解析，已忽略：{show}"
                f"（正确写法：教师ID教班级ID学科，例如 T30教C05英语）")
        if len(unparsed_specs) > explained:
            warnings_list.append(
                f"另有 {len(unparsed_specs) - explained} 行教师指定没能解析，已忽略。")

    if unsupported_specs:
        # 用户 2026-10-03 实测：写「T48不想周五上课」时这行被静默丢弃，用户只能靠
        # "结果好像少了点什么"去猜。这里补上告警，并把"该改成什么"一次说清。
        show = "；".join(unsupported_specs[:3]) + ("…" if len(unsupported_specs) > 3 else "")
        warnings_list.append(
            f"额外约束中有 {len(unsupported_specs)} 行没有生效：{show}。"
            f"请用主界面「添加要求」点选，或按书写规范填写。")

    if structured_reqs:
        _kind_names = {"teacher_unavailable": "教师不可用",
                       "teacher_no_double_day": "教师连堂禁日",
                       "class_unavailable": "班级不可用",
                       "class_fixed_subject": "班级固定课",
                       "teacher_max_classes": "教师带班数上限"}
        kinds: Dict[str, int] = {}
        for c in structured_reqs:
            kinds[c.type] = kinds.get(c.type, 0) + 1
        detail = "、".join(f"{_kind_names[k]} {n} 条" for k, n in sorted(kinds.items()))
        warnings_list.append(
            f"已接收 {len(structured_reqs)} 条结构化约束（{detail}），"
            f"建模时生效并逐条回显；校验器会对其复核")

    # ---- 特殊要求「覆盖度」汇总（2026-10-11）----
    # 为什么要有这一行：此前"哪条要求没生效"只散落在若干条警告里，教务得一条条读，
    # 很容易漏（尤其"必须做什么"那类要求没生效 → 课表悄悄违反要求却看不出来）。
    # 现在给出一个明确数字，并且会被写进 result.xlsx 的「总览」页。
    req_bad_notes: List[str] = list(req_cov.get("notes") or [])
    req_bad_notes += [f"像是教师指定但没看懂：{x}" for x in unparsed_specs]
    req_bad_notes += [f"这类自然语言目前不支持：{x}" for x in unsupported_specs]
    req_bad_notes += [f"没有可指派的课程：{x}" for x in skipped]
    req_total = (int(req_cov.get("total", 0)) - len(assign_struct) + len(teacher_constraints)
                 + len(unparsed_specs) + len(unsupported_specs))
    req_ok = int(req_cov.get("ok", 0)) - len(assign_struct) + applied
    req_bad = max(0, req_total - req_ok)
    if req_total:
        if req_bad:
            warnings_list.append(
                f"特殊要求汇总：共 {req_total} 条 —— 生效 {req_ok} 条、未生效 {req_bad} 条。"
                f"未生效的要求不会被排进课表，请核对后再使用。")
        else:
            warnings_list.append(f"特殊要求汇总：共 {req_total} 条，全部生效。")

    p = Problem(classes=classes, teachers=teachers, courses=courses,
                subject_count=len(standards), assignment_count=len(assignments),
                requirements=requirements, config=cfg, warnings=warnings_list,
                hint_assign=hint_assign, structured=structured_reqs,
                walk_slots=walk_slots, teaching_classes=teaching_classes,
                req_coverage={"total": req_total, "ok": req_ok, "bad": req_bad,
                              "notes": req_bad_notes})
    _post_process(p)
    p.req_coverage["understood"] = understood + [sc.describe(p) for sc in p.structured]
    return p


def _walk_cells_of(p, cid: str) -> int:
    """该班每周被走班占用的格数（参与多个独立时间则相加）。

    ⚠️ 自习补位必须扣掉它 —— 走班格已被"走班"占住、不能再排常规课；
    不扣的话参与班的常规课时会超过可用格数，直接判无解（2026-10-09 走班样本实测）。
    """
    slots = {s.id: s for s in p.walk_slots}
    total, seen = 0, set()
    for tc in p.teaching_classes:
        if cid not in tc.source_classes or tc.slot in seen:
            continue
        seen.add(tc.slot)
        s = slots.get(tc.slot)
        if s and cid not in s.regular:
            total += max(1, int(s.times_per_week)) * max(1, int(s.block))
    return total


def _apply_walk(p):
    """走班：把走班科目的课程标成 is_walk，并做一次课时核对。

    走班科目的课时由「独立时间」承载（同组教学班同时开课），所以这些课不再
    生成常规 x 变量；否则同一天会既排常规课、又排走班课，课时重复计数。
    """
    if not p.walk_enabled:
        return
    per_class: Dict[str, set] = {}
    keep = {ci.id: ci.keep_regular for ci in p.classes}
    linked = {(cid, subj) for s in p.walk_slots for cid, subj in s.regular.items()}
    for tc in p.teaching_classes:
        for cid in tc.source_classes:
            if tc.subject not in keep[cid] and (cid, tc.subject) not in linked:
                per_class.setdefault(cid, set()).add(tc.subject)

    marked = 0
    for c in p.courses:
        if c.subject in per_class.get(c.class_id, set()):
            c.is_walk = True
            marked += 1

    # 课时核对：走班提供的课时 vs 课时标准里的周课时（不一致只告警，不阻断）
    slot_len = {s.id: s.times_per_week * s.block for s in p.walk_slots}
    for cid, subjs in sorted(per_class.items()):
        for subj in sorted(subjs):
            need = next((c.weekly for c in p.courses
                         if c.class_id == cid and c.subject == subj), 0)
            ids = sorted({tc.slot for tc in p.teaching_classes
                          if tc.subject == subj and cid in tc.source_classes})
            if len(ids) > 1:
                detail = "、".join(f"{sid} 每周 {slot_len[sid]} 节" for sid in ids)
                p.warnings.append(
                    f"走班课时核对：{cid} 的「{subj}」分布在多个时段（{detail}）。"
                    "请确认每组学生的实际周课时，系统无法从人数判断各时段是否为同一批学生。")
                continue
            got = slot_len[ids[0]]
            if need and got and need != got:
                p.warnings.append(
                    f"走班课时核对：{cid} 的「{subj}」标准是每周 {need} 节，"
                    f"同一独立时间安排了 {got} 节，不再另排常规课。若需保留常规课，"
                    f"请在「班级」的「走班另排学科」列填「{subj}」。")
    if marked:
        p.warnings.append(
            f"走班：{marked} 条走班科目的课程改由走班时段承载，常规课表不再重复排。")


def _post_process(p):
    cfg = p.config
    grid = cfg.grid_size()
    _apply_walk(p)

    if cfg.consecutive.only_core_subjects:
        core = set(cfg.consecutive.subjects)
        for c in p.courses:
            if c.subject not in core and c.block_len > 0:
                p.warnings.append(f"班级 {c.class_id} 的「{c.subject}」连堂已自动取消")
                c.block_len = 0

    if cfg.solver.self_study_fill:
        for ci in p.classes:
            study = next((c for c in p.courses if c.subject == SELF_STUDY
                          and c.class_id == ci.id and not c.is_walk), None)
            # 走班课（is_walk）不由常规课表承载、走班格也已被占住，两者都要扣掉
            used = sum(c.weekly for c in p.courses
                       if c.class_id == ci.id and not getattr(c, "is_walk", False))
            rest = grid - used - _walk_cells_of(p, ci.id)
            if rest > 0 and study:
                study.weekly += rest
                p.warnings.append(f"班级 {ci.id} 剩余 {rest} 节已合并到自习课时")
            elif rest > 0:
                p.courses.append(CourseReq(
                    class_id=ci.id, subject="自习", teacher_id=None,
                    weekly=rest, block_len=0))
