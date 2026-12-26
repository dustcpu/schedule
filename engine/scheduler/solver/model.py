# -*- coding: utf-8 -*-
"""CP-SAT 建模层：硬约束 + 软约束惩罚项。

硬约束（对应 v1 基线）：
  H1 每格唯一   每班每天每节恰好排一门（自习作为普通格参与）
  H2 周课时     每班每科节数 == input.xlsx 需求
  H3 教师冲突   同一教师同一天同一节最多带 1 个班
  H4 固定课     指定 (天,节) 强制为指定学科（班会/研究性学习/校本课）
  H5 连堂       连堂学科在其连堂日恰好排 N 个连续块，且该天该科节次必须落在块内
  H6 分科       由 input.xlsx 的班级「选科」+ 课时标准决定各班的学科集合（数据层生效）
  H7 作息       节次→时钟由 config.compute_period_labels 计算（已修正 R2 午休缺失）

软约束（加权惩罚进目标函数，权重可在 hard_limits.json 的 soft_weights 配置）：
  S1 主科分散      语数英等主科每天不超过 2 节
  S2 体育不排首末  体育课不排第 1 节与当天最后一节
  S3 教师日均均衡  教师每日课时尽量接近其日均
  S4 首节主科      第 1 节优先排主科（奖励，负惩罚）
  S5 自习后置      自习尽量排在下午
"""
import math
import re
from dataclasses import dataclass, field
from typing import Dict, List, Tuple, Any

from ortools.sat.python import cp_model

from ..config import Config, NUM_DAYS, SELF_STUDY, ARTS_SUBJECTS
from ..data.load import Problem, NO_TEACHER_SUBJECTS

# 变量键：(班级ID, 学科, 天(1-based), 节次(1-based))
Key = Tuple[str, str, int, int]

PE_SUBJECT = "体育"
CORE_PER_DAY_LIMIT = 2  # S1：主科每天最多节数


def class_ranks(classes):
    """优化目标和结果评分使用相同的班号，非数字结尾时沿用输入顺序。"""
    ranks = {}
    for i, ci in enumerate(classes):
        match = re.search(r"(\d+)\s*$", str(ci.id))
        ranks[ci.id] = int(match.group(1)) if match else i
    return ranks


@dataclass
class SoftGroup:
    """一组软约束惩罚项。

    权重**不在建模时固化**，而是留到目标层再乘，这样同一份模型可以为
    每套方案换一套权重（方案差异化的关键）。
    """
    key: str
    exprs: List[Any] = field(default_factory=list)
    sign: int = 1  # +1 惩罚 / -1 奖励


@dataclass
class ModelBundle:
    model: cp_model.CpModel
    x: Dict[Key, Any]
    terms: List[Tuple[int, Any]] = field(default_factory=list)
    soft_terms: Dict[str, SoftGroup] = field(default_factory=dict)
    problem: Problem = None
    cfg: Config = None
    subjects_by_class: Dict[str, List[str]] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)
    # ---- P0：教师成为决策变量 ----
    y: Dict[Tuple[str, str, str], Any] = field(default_factory=dict)   # (班级,学科,教师)
    z: Dict[Tuple[str, str, str, int, int], Any] = field(default_factory=dict)  # z = x AND y
    cand_of: Dict[Tuple[str, str], List[str]] = field(default_factory=dict)     # (班级,学科)->候选
    cand_pairs_of_t: Dict[str, List[Tuple[str, str]]] = field(default_factory=dict)  # 教师->候选课程
    zs_by_td: Dict[Tuple[str, int], List[Any]] = field(default_factory=dict)    # (教师,天)->z
    week_total_of_t: Dict[str, Any] = field(default_factory=dict)      # 教师周课时 IntVar
    count_bounds: Dict[str, Tuple[int, int]] = field(default_factory=dict)
    # ---- 走班（2026-10-09）----
    # g[(独立时间ID, 天, 起始节)] = 该独立时间从这一节开始连排若干节
    g: Dict[Tuple[str, int, int], Any] = field(default_factory=dict)

    def objective_expr(self, weights: Dict[str, int]):
        """按给定权重档位组装目标表达式；全部为 0 时返回 None。"""
        expr = None
        for key, g in self.soft_terms.items():
            w = int(weights.get(key, 0) or 0)
            if w and g.exprs:
                term = w * g.sign * sum(g.exprs)
                expr = term if expr is None else expr + term
        return expr


def apply_objective(bundle: ModelBundle, weights: Dict[str, int]) -> None:
    """按给定权重档位重设目标函数（覆盖式）。

    CpModel.Minimize() 内部会先清空旧目标，因此可以在同一个模型上反复调用，
    为每套方案换一个优化目标，无需重建模型（25 班建模成本只付一次）。
    """
    try:
        bundle.model.clear_objective()
    except AttributeError:
        pass  # 老版本 ortools 没有该 API，Minimize 本身也会覆盖
    expr = bundle.objective_expr(weights)
    bundle.model.Minimize(expr if expr is not None else 0)


# ---------------------------------------------------------------- 走班（2026-10-09）
def _build_walk_here(p: Problem, model, days, periods, n_per):
    """H30 / H31：独立时间落位 + 组内同时开课。

    返回 (walk_here, gd, warn)：
      walk_here[(班级, 天, 节)] = 该班这一格是否在走班（0/1 变量）
      gd[(独立时间, 天, 节)]   = 该独立时间在这一节是否上课（0/1）

    ⚠️ walk_here 交给 H1 用：「该格恰好一门课」改写成「常规课 + 走班 = 1」，
    这样 **H32（参与班在走班时段不排常规课）无需单独约束，天然成立**。
    """
    warn: List[str] = []
    if not p.walk_enabled:
        return {}, {}, {}, warn

    # H30：g[(独立时间, 天, 起始节)] = 走班从这一节开始，连排 block 节
    g: Dict[Key, Any] = {}
    noon = p.config.schedule.morning_periods
    for s in p.walk_slots:
        block = max(1, int(s.block))
        last = n_per - block + 1
        if last < 1:
            warn.append(f"独立时间「{s.id}」声明连排 {block} 节，超过一天的节数（{n_per}），"
                        f"已按整天处理。")
            block, last = n_per, 1
        vs = []
        for d in days:
            for per in periods:
                if per > last or per <= noon < per + block - 1 or (s.follows and per == noon + 1):
                    continue
                v = model.NewBoolVar(f"g_{s.id}_{d}_{per}")
                g[(s.id, d, per)] = v
                vs.append(v)
        if not vs:
            warn.append(f"独立时间「{s.id}」没有可落位的节次，已忽略该独立时间。")
            continue
        model.Add(sum(vs) == max(1, int(s.times_per_week)))
        for day, start in s.starts:
            model.Add(g[s.id, day, start] == 1)
        if not s.starts:
            for d in days:
                model.Add(sum(g[s.id, d, k] for k in periods if (s.id, d, k) in g)
                          <= math.ceil(s.times_per_week / NUM_DAYS))

    # 相接的两个独立时间可有不同的教学班、教室和任课教师。
    lengths = {s.id: s.block for s in p.walk_slots}
    for s in p.walk_slots:
        if s.follows:
            for d in days:
                for k in periods:
                    after = k + lengths[s.follows]
                    model.Add(g.get((s.follows, d, k), 0) == g.get((s.id, d, after), 0))

    # 覆盖指示 gd：某独立时间在某一节是否在上课（由"起始 + 连排"展开）
    gd: Dict[Key, Any] = {}
    for s in p.walk_slots:
        block = max(1, int(s.block))
        for d in days:
            for per in periods:
                terms = [g[(s.id, d, pp)] for pp in periods
                         if pp <= per <= pp + block - 1 and (s.id, d, pp) in g]
                if not terms:
                    continue
                if len(terms) == 1:
                    gd[(s.id, d, per)] = terms[0]
                else:
                    v = model.NewBoolVar(f"gd_{s.id}_{d}_{per}")
                    model.Add(v == sum(terms))
                    gd[(s.id, d, per)] = v

    # 同一独立时间的多次落位彼此不能重叠 —— 否则 walk_here 会取到 2，
    # 而它是 BoolVar，`sum(x) + wh == 1` 会直接不可满足（走班样本实测踩过）
    for s in p.walk_slots:
        _blk = max(1, int(s.block))
        for d in days:
            for per in periods:
                terms = [g[(s.id, d, pp)] for pp in periods
                         if pp <= per <= pp + _blk - 1 and (s.id, d, pp) in g]
                if len(terms) > 1:
                    model.AddAtMostOne(terms)

    # 不同年级或分组可以并行走班，来源班、留班和接收班均不可同时参加两组。
    resources = {}
    regular = {s.id: s.regular for s in p.walk_slots}
    for s in p.walk_slots:
        for cid in s.regular:
            resources.setdefault(("班级", cid), set()).add(s.id)
    for tc in p.teaching_classes:
        for cid in tc.source_classes:
            resources.setdefault(("班级", cid), set()).add(tc.slot)
        for kind, value in (("教师", tc.teacher_id), ("教室", tc.classroom)):
            if value:
                resources.setdefault((kind, value), set()).add(tc.slot)
    for ids in resources.values():
        if len(ids) > 1:
            for d in days:
                for per in periods:
                    model.AddAtMostOne(gd[sid, d, per] for sid in sorted(ids) if (sid, d, per) in gd)

    # 班 → 它参与的独立时间
    slots_of_class: Dict[str, set] = {}
    for tc in p.teaching_classes:
        if not tc.slot:
            continue
        for cid in tc.source_classes:
            if cid not in regular[tc.slot]:
                slots_of_class.setdefault(cid, set()).add(tc.slot)

    # H31：walk_here
    walk_here: Dict[Key, Any] = {}
    for cid, sids in slots_of_class.items():
        for d in days:
            for per in periods:
                terms = [gd[(sid, d, per)] for sid in sids if (sid, d, per) in gd]
                if not terms:
                    continue
                if len(terms) == 1:
                    walk_here[(cid, d, per)] = terms[0]
                else:
                    v = model.NewBoolVar(f"wh_{cid}_{d}_{per}")
                    model.Add(v == sum(terms))
                    walk_here[(cid, d, per)] = v

    return walk_here, gd, g, warn


def _add_walk_teacher(p: Problem, model, zs_by_slot, gd, days, periods) -> List[str]:
    """H33：教学班的任课教师，在走班时段不能同时上常规课。

    教学班的教师必须由教务指定（走班方案里本来就写了）；没写就不参与该约束，
    并给出告警——绝不静默。
    """
    warn: List[str] = []
    if not p.walk_enabled:
        return warn
    seen_missing = 0
    for tc in p.teaching_classes:
        if tc.host or (not tc.teacher_id and tc.subject in NO_TEACHER_SUBJECTS):
            continue
        tid = tc.teacher_id
        if not tid:
            seen_missing += 1
            continue
        if tid not in p.teachers:
            warn.append(f"走班教学班「{tc.id}」的任课教师 {tid} 不在教师表里，"
                        f"该教学班不参与教师冲突约束。")
            continue
        for d in days:
            for per in periods:
                gv = gd.get((tc.slot, d, per)) if tc.slot else None
                if gv is None:
                    continue
                for zv in zs_by_slot.get((tid, d, per), ()):   # 该教师这一格的所有课
                    model.Add(zv + gv <= 1)
    if seen_missing:
        warn.append(f"有 {seen_missing} 个走班教学班没有指定任课教师，"
                    f"这些教学班不参与教师冲突约束（建议在「走班教学班」表里补上）。")
    return warn


def build_model(p: Problem) -> ModelBundle:
    cfg = p.config
    model = cp_model.CpModel()
    periods = cfg.periods()                       # [1..8]
    days = list(range(1, NUM_DAYS + 1))           # [1..5]
    n_per = cfg.schedule.periods_per_day

    # ---------- 学科 / 课时 / 教师 索引 ----------
    subjects_by_class: Dict[str, List[str]] = {ci.id: [] for ci in p.classes}
    req: Dict[Tuple[str, str], int] = {}
    teacher_of: Dict[Tuple[str, str], Any] = {}
    block_len_of: Dict[Tuple[str, str], int] = {}
    for c in p.courses:
        if getattr(c, "is_walk", False):
            continue      # H34：走班课由「独立时间」承载，不生成常规 x 变量
        subjects_by_class.setdefault(c.class_id, []).append(c.subject)
        req[(c.class_id, c.subject)] = c.weekly
        teacher_of[(c.class_id, c.subject)] = c.teacher_id
        block_len_of[(c.class_id, c.subject)] = c.block_len

    # ---------- 决策变量 x[(班级, 学科, 天, 节)] ----------
    x: Dict[Key, Any] = {}
    for cid, subs in subjects_by_class.items():
        for s in subs:
            for d in days:
                for per in periods:
                    x[(cid, s, d, per)] = model.NewBoolVar(f"x_{cid}_{s}_{d}_{per}")

    warnings: List[str] = []

    # ---------- H30 / H31 走班：独立时间落位 + 组内同时开课 ----------
    # 必须在 H1 之前算出来：walk_here 要并入"每格恰好一门课"的等式。
    walk_here, gd_, g_, _wm = _build_walk_here(p, model, days, periods, n_per)
    warnings.extend(_wm)
    # 留班及接收班仍在常规课表中，复用 x、y 和 z 对应的周课时、任课与教师冲突约束。
    for group in p.walk_slots:
        for cid, subject in group.regular.items():
            for d in days:
                for per in periods:
                    if (group.id, d, per) in gd_:
                        model.Add(gd_[group.id, d, per] <= x[cid, subject, d, per])

    # ---------- H1 每格唯一（走班格：常规课 + 走班 = 1）----------
    for cid, subs in subjects_by_class.items():
        for d in days:
            for per in periods:
                terms = [x[(cid, s, d, per)] for s in subs]
                wh = walk_here.get((cid, d, per))
                if wh is None:
                    model.AddExactlyOne(terms)
                else:
                    # H32 由此天然成立：走班时该格不再有常规课
                    model.Add(sum(terms) + wh == 1)

    # ---------- H2 周课时 ----------
    for (cid, s), n in req.items():
        model.Add(sum(x[(cid, s, d, per)] for d in days for per in periods) == n)

    # ---------- 教师候选索引（P0）----------
    # 只为「需要教师」且「有候选」的课程建索引；NO_TEACHER_SUBJECTS 不参与。
    cand_of: Dict[Tuple[str, str], List[str]] = {}
    cand_pairs_of_t: Dict[str, List[Tuple[str, str]]] = {}
    for c in p.courses:
        # 走班课由教学班承载（任课教师写在教学班表里），不参与 y/z 教师决策；
        # 否则这里会为它建 y/z，而 x 并不存在 → KeyError（走班样本实测）
        if c.subject in NO_TEACHER_SUBJECTS or getattr(c, "is_walk", False):
            continue
        cands = [t for t in (c.teacher_candidates or []) if t in p.teachers]
        if not cands:
            warnings.append(
                f"班级 {c.class_id} 的「{c.subject}」没有可用任课教师，该课程不参与教师冲突约束")
            continue
        cand_of[(c.class_id, c.subject)] = cands
        for t in cands:
            cand_pairs_of_t.setdefault(t, []).append((c.class_id, c.subject))

    # ---------- H25 教师任职资格 + H3' 教师冲突（P0）----------
    # y[(班级,学科,教师)] = 1 表示该门课由该教师任教。
    # (a) 只能教自己学科：由 y 的定义域保证 —— 候选本身就只来自同学科教师。
    # (b) 每门课恰好一位教师：AddExactlyOne。
    y: Dict[Tuple[str, str, str], Any] = {}
    for (cid, s), cands in cand_of.items():
        vs = []
        for t in cands:
            v = model.NewBoolVar(f"y_{cid}_{s}_{t}")
            y[(cid, s, t)] = v
            vs.append(v)
        model.AddExactlyOne(vs)

    # 每门课只选一个 y。由 sum(z) == x 且 z -> y 可得每个 z == x AND y。
    # 单候选直接复用 x，避免按班级、科目、节次重复创建变量。
    z: Dict[Tuple[str, str, str, int, int], Any] = {}
    zs_by_slot: Dict[Tuple[str, int, int], List[Any]] = {}
    zs_by_td: Dict[Tuple[str, int], List[Any]] = {}
    for (cid, s), cands in cand_of.items():
        for d in days:
            for per in periods:
                xv = x[cid, s, d, per]
                terms = []
                for t in cands:
                    zv = xv
                    if len(cands) > 1:
                        zv = model.NewBoolVar("")
                        model.AddImplication(zv, y[cid, s, t])
                        terms.append(zv)
                    z[cid, s, t, d, per] = zv
                    zs_by_slot.setdefault((t, d, per), []).append(zv)
                    zs_by_td.setdefault((t, d), []).append(zv)
                if terms:
                    model.Add(sum(terms) == xv)

    for (_t, _d, _per), lst in zs_by_slot.items():
        model.AddAtMostOne(lst)      # 同一教师同一天同一节最多带 1 个班

    # ---------- H33 走班教师：走班时段不排常规课 ----------
    warnings.extend(_add_walk_teacher(p, model, zs_by_slot, gd_, days, periods))

    # ---------- H26 教师带班数上下界（对称性破除 + 减少闲置）----------
    # 13 位语文教师对 25 个班完全对称，求解器会在等价解上白耗；
    # 限制带班数可剪掉"1 人带 6 班、6 人闲置"的整个对称子空间。
    count_bounds = {}
    if getattr(cfg.solver, "balance_class_count", True) and cand_of:
        count_by_subject: Dict[str, int] = {}
        pool_by_subject: Dict[str, set] = {}
        for (cid, s), cands in cand_of.items():
            count_by_subject[s] = count_by_subject.get(s, 0) + 1
            pool_by_subject.setdefault(s, set()).update(cands)
        locked_keys = {(c.class_id, c.subject) for c in p.courses if c.locked}

        # 结构化"教师不可用"涉及的教师：下界放宽为 0。连堂学科被 H5c 强制
        # "非连堂日每天恰好 1 节"时，整日禁排某天 = 该科不可教，lo=1 会制造
        # 假性无解（2026-10-03 小模型实测）。下界只是启发式，放宽不影响正确性。
        unavail_teachers = {sc.teacher
                            for sc in (getattr(p, "structured", None) or [])
                            if sc.type == "teacher_unavailable"}
        linked_subjects = {subj for slot in p.walk_slots for subj in slot.regular.values()}

        for t, pairs in cand_pairs_of_t.items():
            ti = p.teachers.get(t)
            s = ti.subject if ti else None
            if not s or s not in count_by_subject:
                continue
            n_course = count_by_subject[s]
            n_teacher = len(pool_by_subject.get(s, ()))
            # 留班课时与走班同步，部分教师需兼带其他班才能满足上午课时要求。
            # 不强制每位候选都带常规班，避免把均衡分配的启发式变成假性无解。
            lo = 1 if (n_course >= n_teacher and t not in unavail_teachers and s not in linked_subjects) else 0
            hi = math.ceil(n_course / max(1, n_teacher)) + 1
            # 显式指派可突破上界，否则会与用户意图冲突导致无解
            locked_n = sum(1 for pair in pairs if pair in locked_keys)
            hi = max(hi, locked_n)
            upper = max(lo, min(hi, len(pairs)))
            count_bounds[t] = (lo, upper)
            n_t = model.NewIntVar(lo, upper, f"n_{t}")
            model.Add(n_t == sum(y[(cid, ss, t)] for (cid, ss) in pairs))

    # ---------- H29 班主任须在本班至少任课 1 节（设置页开关）----------
    # 只有当"教师分配纳入求解"（存在 y）时才表达得了；候选的补充在
    # load.apply_homeroom_own_class 里做（那把班主任补进本班课程候选）。
    if getattr(cfg, "homeroom_must_teach_own", False):
        if not cand_of:
            warnings.append(
                "已勾选「班主任须在自己班上任课」，但本次排课未启用教师分配决策，本条未生效")
        else:
            covered, uncovered = 0, 0
            for ci in p.classes:
                tid = (getattr(ci, "homeroom", "") or "").strip()
                if not tid:
                    continue
                vs = [y[(ci.id, s, tid)] for s in subjects_by_class.get(ci.id, [])
                      if (ci.id, s, tid) in y]
                if not vs:
                    uncovered += 1        # 原因已在加载层逐类告警，这里只报个数
                    continue
                model.Add(sum(vs) >= 1)
                covered += 1
            if covered:
                # ⚠️ 措辞必须是"建了约束"，不能说"都排到了" —— 这里是**建模阶段**，
                # 求解还没开始；2026-10-16 实测出现过"这句说已生效、随后 INFEASIBLE"
                # 的矛盾（班主任全集中在同一门连堂学科时）。
                warnings.append(
                    f"班主任必须教自己带的班：已为 {covered} 个班加上硬约束"
                    f"（要求班主任在本班至少上 1 节正式课，班会的固定课不计）")
            if uncovered:
                warnings.append(
                    f"班主任必须教自己带的班：另有 {uncovered} 个班没能覆盖"
                    f"（原因见上面的告警）")

    # 回退路径：无候选（如全部显式指派、或未启用教师决策）时保留常量分组
    by_teacher: Dict[str, List[Tuple[str, str]]] = {}
    if not cand_of:
        for (cid, s), t in teacher_of.items():
            if t:
                by_teacher.setdefault(t, []).append((cid, s))
        for t, pairs in by_teacher.items():
            for d in days:
                for per in periods:
                    model.AddAtMostOne(x[(cid, s, d, per)] for (cid, s) in pairs)

    # ---------- H4 固定课 ----------
    for fc in cfg.fixed_classes:
        if not (1 <= fc.day <= NUM_DAYS) or fc.period not in periods:
            warnings.append(f"固定课「{fc.subject}」的天/节次({fc.day},{fc.period})超出范围，已忽略")
            continue
        hit = 0
        for cid, subs in subjects_by_class.items():
            if fc.subject in subs:
                model.Add(x[(cid, fc.subject, fc.day, fc.period)] == 1)
                hit += 1
        # hit == 0 时不重复告警：数据层 validate.py 已统一提示「固定课未出现在课程表」

    # ---------- H5 连堂 ----------
    consec = cfg.consecutive
    # 连堂起始格变量按 (班级, 学科, 天) 归档，供「教师连堂禁日」等结构化约束引用
    b_starts: Dict[Tuple[str, str, int], Dict[int, Any]] = {}
    for (cid, s), blen in block_len_of.items():
        if blen <= 1:
            continue
        day = consec.day_of(s)
        if day is None:
            warnings.append(
                f"班级 {cid} 的「{s}」设置了连堂，但该学科不在连堂规则内，已按普通课时排"
            )
            continue
        if not (1 <= day <= NUM_DAYS):
            continue
        max_start = n_per - blen + 1
        candidates = [p0 for p0 in range(1, max_start + 1)]
        allowed = [p0 for p0 in candidates if not p0 <= cfg.schedule.morning_periods < p0 + blen - 1
                   and (not consec.allow_start_periods or p0 in consec.allow_start_periods)]

        B: Dict[int, Any] = {}
        for p0 in allowed:
            v = model.NewBoolVar(f"b_{cid}_{s}_{day}_{p0}")
            B[p0] = v
            for k in range(blen):
                if p0 + k in periods:
                    model.AddImplication(v, x[(cid, s, day, p0 + k)])
        b_starts[(cid, s, day)] = B
        model.Add(sum(B.values()) == max(1, consec.blocks_per_day))

        # 该天该科的每一节都必须落在某个块内（杜绝零星单节）
        for per in periods:
            covering = [B[p0] for p0 in allowed if p0 <= per <= p0 + blen - 1]
            if covering:
                model.Add(x[(cid, s, day, per)] == sum(covering))
            else:
                model.Add(x[(cid, s, day, per)] == 0)

    # ---------- H5b 禁止相邻排课（杜绝"伪连堂"） ----------
    # 规格：一门课一周只允许一次连堂，且必须落在它的指定连堂日（由 H5 保证）。
    # 因此相邻排课的禁则要覆盖所有学科：
    #   · 非连堂学科（blen<=1、自习除外）：任何一天都不得相邻排课
    #   · 连堂学科（blen>1）：指定日交给 H5（恰好一个连堂块），
    #     其余各天一律不得相邻排课 —— 否则语数英会在别的天再长出一个连堂，
    #     违反"一周只有一次连堂"。
    for (cid, s), blen in block_len_of.items():
        if s == SELF_STUDY:
            continue  # 自习允许连续
        desig = consec.day_of(s) if blen > 1 else None
        for d in days:
            if desig is not None and d == desig:
                continue  # 指定日由 H5 处理
            for per in range(1, n_per):  # per 和 per+1 相邻
                model.Add(x[(cid, s, d, per)] + x[(cid, s, d, per + 1)] <= 1)

    # ---------- H5c 连堂学科：非指定日每天至多 cap 节 ----------
    # 规格：周课时扣掉连堂块之后，余下的节数应在其余各天均匀铺开，
    # 使课表呈"每天一节 + 指定日连堂"，而不是挤在少数几天。
    #
    # cap 按周课时推算，保证永远可行：
    #   cap = ceil((周课时 - 连堂块节数) / 非指定日天数)
    #   周课时 6、连堂 2、其余 4 天  -> cap = 1（每天恰好一节）
    #   周课时 7、连堂 2、其余 4 天  -> cap = 2（否则无解，故自动放宽并告警）
    for (cid, s), blen in block_len_of.items():
        if blen <= 1:
            continue
        desig = consec.day_of(s)
        if desig is None:
            continue  # 非连堂规则内的学科，H5 已告警并按普通课时处理
        other_days = [d for d in days if d != desig]
        if not other_days:
            continue
        rest = req[(cid, s)] - blen * max(1, consec.blocks_per_day)
        cap = max(1, math.ceil(rest / len(other_days)))
        if cap > 1:
            warnings.append(
                f"班级 {cid} 的「{s}」周课时 {req[(cid, s)]} 节，"
                f"扣除连堂 {blen} 节后仍有 {rest} 节，"
                f"无法做到其余每天至多 1 节（已放宽为每天至多 {cap} 节）"
            )
        for d in other_days:
            model.Add(sum(x[(cid, s, d, per)] for per in periods) <= cap)

    # ---------- H35 教师上午课要多于下午课（2026-10-11，教务 反馈）----------
    # 诉求：老师们想早点下班。一周里每位**有课**的教师，上午（1~morning_periods）
    # 的课时数必须严格多于下午的课时数。
    #   · 只对有候选课（能进入 y/z）的教师生效；体育/艺术/班会/研究性学习/校本课
    #     等在 NO_TEACHER_SUBJECTS 里，本来就不参与教师决策，不受影响。
    #   · 用 teach（本周是否上课）做门控：一位课都没分到的教师不受本条约束，
    #     否则会把「0 节也要上午多」当硬要求、直接判无解。
    if cand_of:
        mp_ = cfg.schedule.morning_periods
        for t, pairs in cand_pairs_of_t.items():
            teach = model.NewBoolVar(f"teach_{t}")
            model.AddMaxEquality(teach, [y[(cid, s, t)] for (cid, s) in pairs])
            am = [z[(cid, s, t, d, per)] for (cid, s) in pairs
                  for d in days for per in periods if per <= mp_]
            pm = [z[(cid, s, t, d, per)] for (cid, s) in pairs
                  for d in days for per in periods if per > mp_]
            # teach=1 → 上午 - 下午 >= 1；teach=0 → 0 >= 0 恒成立
            model.Add(sum(am) - sum(pm) >= teach)
    else:
        warnings.append(
            "「教师上午课要多于下午课」未生效：本次排课没有启用教师分配决策")

    # ---------- H36 同一天同一科至多 cap 节（消除"大天窗"，2026-10-11）----------
    # 教务 反馈：一天里同一科排两节、中间却隔好几节（如第 2、7 节）不能出现。
    # 非连堂科目（物化生政史地、术科等）本来就是 4~5 节/周，一天一节正好铺开；
    # 语数英交给 H5 / H5c（连堂日照旧 2 节、其余天 1 节），这里不重复管。
    # cap 按周课时推算，保证永远数得过来：cap = ceil(周课时 / 5)。
    # 周课时 <= 5 时 cap = 1（彻底没有天窗）；>5 才会放宽并告警（绝不静默）。
    for (cid, s), blen in block_len_of.items():
        if s == SELF_STUDY or blen > 1:
            continue
        cap = max(1, math.ceil(req[(cid, s)] / NUM_DAYS))
        if cap > 1:
            warnings.append(
                f"班级 {cid} 的「{s}」周课时 {req[(cid, s)]} 节，"
                f"超过一周 {NUM_DAYS} 天、无法做到每天至多 1 节（已放宽为每天至多 {cap} 节）"
            )
        for d in days:
            model.Add(sum(x[(cid, s, d, per)] for per in periods) <= cap)

    # ---------- 结构化额外约束（约束转换器 → schema v1，见 docs/约束能力清单.md） ----------
    # 逐条落成 CP-SAT 约束并回显「已生效」——绝不静默（评估文档 §7 配套要求）。
    # 可行性预检（全员禁连堂、锁定超上限等）在阶段2 validate.py 已秒级拒绝。
    for sc in getattr(p, "structured", None) or []:
        pairs = cand_pairs_of_t.get(sc.teacher, []) if sc.teacher else []
        if sc.type in ("teacher_unavailable", "teacher_no_double_day"):
            slots = {tc.slot for tc in p.teaching_classes if tc.teacher_id == sc.teacher}
            if sc.type == "teacher_no_double_day":
                slots &= {slot.id for slot in p.walk_slots if slot.block > 1}
            for sid in slots:
                for d in sc.days:
                    for per in sc.periods or periods:
                        if (sid, d, per) in gd_:
                            model.Add(gd_[sid, d, per] == 0)
            if slots and not pairs:
                warnings.append(f"走班约束已生效：{sc.describe(p)}")
                continue
        if sc.type in ("teacher_unavailable", "teacher_no_double_day",
                       "teacher_max_classes") and not pairs:
            warnings.append(
                f"结构化约束未生效：{sc.describe(p)}（该教师没有进入任何课程的候选集）")
            continue

        if sc.type == "teacher_unavailable":
            # H4（教师不可排时段）：该教师的每门候选课在禁排格不能由他上
            ds = sc.days or list(days)
            ps = sc.periods or list(periods)
            for (cid, s) in pairs:
                for d in ds:
                    for per in ps:
                        model.Add(x[(cid, s, d, per)] + y[(cid, s, sc.teacher)] <= 1)
            warnings.append(f"结构化约束已生效：{sc.describe(p)}")

        elif sc.type == "teacher_no_double_day":
            # 教师的候选课里，连堂日落在禁日的：连堂起始格与任课互斥
            # ——语义后果是该教师不担任该学科任课（连堂日按学科固定）。
            hit = 0
            for (cid, s) in pairs:
                if block_len_of.get((cid, s), 0) <= 1:
                    continue
                dday = consec.day_of(s)
                if dday is None or dday not in sc.days:
                    continue
                B = b_starts.get((cid, s, dday))
                if not B:
                    continue
                for bv in B.values():
                    model.Add(bv + y[(cid, s, sc.teacher)] <= 1)
                hit += 1
            if hit:
                warnings.append(f"结构化约束已生效：{sc.describe(p)}"
                                f"（涉及 {hit} 门候选课）")
            else:
                warnings.append(
                    f"结构化约束未在模型层产生额外限制：{sc.describe(p)}"
                    f"（候选已收缩、该教师无相关课程，或连堂不落在禁日）")

        elif sc.type == "class_fixed_subject":
            model.Add(x[sc.class_id, sc.subject, sc.days[0], sc.periods[0]] == 1)
            warnings.append(f"结构化约束已生效：{sc.describe(p)}")

        elif sc.type == "class_unavailable":
            # 直接指定自习，H1 同时排除常规课和走班。
            for d in sc.days:
                for per in sc.periods or periods:
                    model.Add(x[sc.class_id, SELF_STUDY, d, per] == 1)
            warnings.append(f"结构化约束已生效：{sc.describe(p)}")

        elif sc.type == "teacher_max_classes":
            # 叠加在 H26 的自动推导上下界之上（n_t == sum(y)，此处再收紧）
            model.Add(sum(y[(cid, s, sc.teacher)] for (cid, s) in pairs)
                      <= sc.max_classes)
            warnings.append(f"结构化约束已生效：{sc.describe(p)}")

    # ---------- 软约束 ----------
    # 辅助变量**无条件创建**（不再按权重 > 0 门控），权重只在目标层生效，
    # 这样换权重档位时不会因为变量缺失而无法重设目标。
    # 默认权重全 > 0，故默认档位下模型规模与此前完全一致。
    soft_terms: Dict[str, SoftGroup] = {
        "spread_core": SoftGroup("spread_core"),
        "pe_not_first_last": SoftGroup("pe_not_first_last"),
        "teacher_balance": SoftGroup("teacher_balance"),
        "core_morning_first": SoftGroup("core_morning_first", sign=-1),
        "selfstudy_afternoon": SoftGroup("selfstudy_afternoon"),
        # 新增：文档 S5 / S16 / S12，以及 S18 教师周课时极差均衡
        "core_morning": SoftGroup("core_morning"),
        "arts_afternoon": SoftGroup("arts_afternoon"),
        "no_stack": SoftGroup("no_stack"),
        "teacher_week_balance": SoftGroup("teacher_week_balance"),
        # 2026-10-11 新增：教师尽量带相邻班（教务 反馈）
        "teacher_adjacent": SoftGroup("teacher_adjacent"),
    }
    w = cfg.soft
    core_subjects = set(consec.subjects)

    # S1 主科分散：主科每天不超过 CORE_PER_DAY_LIMIT 节
    for cid, subs in subjects_by_class.items():
        for s in subs:
            if s not in core_subjects:
                continue
            for d in days:
                cnt = model.NewIntVar(0, n_per, f"cnt_{cid}_{s}_{d}")
                model.Add(cnt == sum(x[(cid, s, d, per)] for per in periods))
                over = model.NewIntVar(0, n_per, f"ovr_{cid}_{s}_{d}")
                model.Add(over >= cnt - CORE_PER_DAY_LIMIT)
                soft_terms["spread_core"].exprs.append(over)

    # S2 体育不排第 1 节 / 最后一节
    last = n_per
    for cid, subs in subjects_by_class.items():
        if PE_SUBJECT not in subs:
            continue
        for d in days:
            soft_terms["pe_not_first_last"].exprs.append(x[(cid, PE_SUBJECT, d, 1)])
            soft_terms["pe_not_first_last"].exprs.append(x[(cid, PE_SUBJECT, d, last)])

    # S3 教师日均均衡：超出日均上限的部分计罚
    # 改造：total/cap 由预分配常量改为依赖 y 的变量，daily 改用 z（x AND y）。
    # 否则预分配不均衡时 cap 会把不均衡"合法化"（实测 36 人被压到 12 节/周却罚不下去）。
    grid = cfg.grid_size()
    week_total_of_t: Dict[str, Any] = {}
    for t, pairs in cand_pairs_of_t.items():
        # 周课时 = Σ y[课,教师] × 该课周课时（常量 × BoolVar，合法线性项）
        total = model.NewIntVar(0, grid, f"tt_{t}")
        model.Add(total == sum(req[(cid, s)] * y[(cid, s, t)] for (cid, s) in pairs))
        week_total_of_t[t] = total

        # cap = ceil(total / NUM_DAYS)：用两条线性约束实现（AddDivisionEquality 是 floor）
        # 下界必须是 0：教师可能一位课都没分到（total=0），此时 ceil(0/5)=0，
        # 若把下界设成 1 会与 cap*5 <= total+4 矛盾，直接让整个模型无解。
        cap = model.NewIntVar(0, grid, f"cap_{t}")
        model.Add(cap * NUM_DAYS >= total)
        model.Add(cap * NUM_DAYS <= total + NUM_DAYS - 1)

        for d in days:
            daily = model.NewIntVar(0, n_per, f"tl_{t}_{d}")
            model.Add(daily == sum(zs_by_td.get((t, d), [])))
            over = model.NewIntVar(0, n_per, f"tov_{t}_{d}")
            model.Add(over >= daily - cap)
            soft_terms["teacher_balance"].exprs.append(over)

    # S4 首节主科（奖励 → 负惩罚）
    for cid, subs in subjects_by_class.items():
        for s in subs:
            if s not in core_subjects:
                continue
            for d in days:
                soft_terms["core_morning_first"].exprs.append(x[(cid, s, d, 1)])

    # S5 自习后置：上午（<= 上午节数）的自习计罚
    mp = cfg.schedule.morning_periods
    for cid, subs in subjects_by_class.items():
        if SELF_STUDY not in subs:
            continue
        for d in days:
            for per in periods:
                if per <= mp:
                    soft_terms["selfstudy_afternoon"].exprs.append(
                        x[(cid, SELF_STUDY, d, per)])

    # 文档 S5 主科优先上午：惩罚排在下午的主科（与只奖励第 1 节的 S4 互补）
    for cid, subs in subjects_by_class.items():
        for s in subs:
            if s not in core_subjects:
                continue
            for d in days:
                for per in periods:
                    if per > mp:
                        soft_terms["core_morning"].exprs.append(x[(cid, s, d, per)])

    # 文档 S16 术科排下午：惩罚排在上午的术科
    for cid, subs in subjects_by_class.items():
        for s in subs:
            if s not in ARTS_SUBJECTS:
                continue
            for d in days:
                for per in periods:
                    if per <= mp:
                        soft_terms["arts_afternoon"].exprs.append(x[(cid, s, d, per)])

    # 文档 S12 同科不堆叠：同班同科同天超过 2 节的部分计罚
    # 跳过主科（已由 S1 spread_core 覆盖）与连堂指定日（与 H5 自相矛盾）
    for (cid, s), _blen in block_len_of.items():
        if s in core_subjects:
            continue
        desig = consec.day_of(s) if _blen > 1 else None
        for d in days:
            if desig is not None and d == desig:
                continue
            cnt = model.NewIntVar(0, n_per, f"sk_{cid}_{s}_{d}")
            model.Add(cnt == sum(x[(cid, s, d, per)] for per in periods))
            over = model.NewIntVar(0, n_per, f"sko_{cid}_{s}_{d}")
            model.Add(over >= cnt - CORE_PER_DAY_LIMIT)
            soft_terms["no_stack"].exprs.append(over)

    # 新增 S18 教师周课时极差均衡：惩罚 (最大周课时 - 最小周课时)。
    # 这才是真正的"课量均衡" —— S3 只管日均且 cap 会自适应，管不住周总量。
    if week_total_of_t:
        wmax = model.NewIntVar(0, grid, "wmax")
        wmin = model.NewIntVar(0, grid, "wmin")
        for _t, tot in week_total_of_t.items():
            model.Add(wmax >= tot)
            model.Add(wmin <= tot)
        span = model.NewIntVar(0, grid, "wspan")
        model.Add(span >= wmax - wmin)
        soft_terms["teacher_week_balance"].exprs.append(span)

    # ---------- 新增：教师尽量带相邻班（软约束，2026-10-11 教务 反馈）----------
    # 背景：一位老师通常带 2 个班。带相邻两个班时，"同一教师同一天同一节最多带
    # 1 个班"（H3）天然把两个班的连堂挤到不同时段，课表上就不会再出现
    # 「三个连着的班连堂撞在同一时间」；而且老师换教室也更近。
    #
    # 建模：对每位老师，取其**所带班级班号**的上界 hi / 下界 lo，
    # 惩罚 hi - lo - (所带班数 - 1)，即"比最紧凑的排法多跨出去多少"：
    #   带 C12、C13  → 跨 1，减 1 → 罚 0
    #   带 C01、C13  → 跨 12，减 1 → 罚 11
    # 只带 1 个班（或 0 个）的老师不建变量（谈不上相邻）。
    # y 不存在时（回退到预分配）整块跳过。
    if cand_of:
        rank_of = class_ranks(p.classes)
        n_rank = max(1, (max(rank_of.values()) + 1) if rank_of else 1)

        by_t_class: Dict[str, Dict[str, List[Tuple[str, str]]]] = {}
        for t, pairs in cand_pairs_of_t.items():
            for (cid, s) in pairs:
                by_t_class.setdefault(t, {}).setdefault(cid, []).append((cid, s))

        for t, per_class in by_t_class.items():
            if len(per_class) < 2:
                continue
            hi = model.NewIntVar(0, n_rank, f"chigh_{t}")
            lo = model.NewIntVar(0, n_rank, f"clow_{t}")
            selected = []
            for cid, pairs_c in per_class.items():
                v = model.NewBoolVar(f"ct_{t}_{cid}")
                model.AddMaxEquality(v, [y[(c, s, t)] for (c, s) in pairs_c])
                selected.append(v)
                r = rank_of.get(cid, 0)
                model.Add(hi >= r * v)
                model.Add(lo <= r + n_rank * (1 - v))
            # 未带班时惩罚也应为零，不能靠让教师闲置赚取负分。
            gap = model.NewIntVar(0, n_rank, f"cgap_{t}")
            model.Add(gap >= hi - lo - sum(selected) + 1)
            soft_terms["teacher_adjacent"].exprs.append(gap)

    # 热启动：把贪心得到的预期分配作为 hint，保证加 y 后的解不比改造前差。
    # hint 是模型属性，对后续各权重档位的 Solve 都生效。
    for (cid, s), cands in cand_of.items():
        h = p.hint_assign.get((cid, s))
        if h in cands:
            model.AddHint(y[(cid, s, h)], 1)
        elif cands:
            model.AddHint(y[(cid, s, cands[0])], 1)

    bundle = ModelBundle(
        count_bounds=count_bounds,
        model=model,
        x=x,
        soft_terms=soft_terms,
        problem=p,
        cfg=cfg,
        subjects_by_class=subjects_by_class,
        warnings=warnings,
        y=y,
        z=z,
        cand_of=cand_of,
        cand_pairs_of_t=cand_pairs_of_t,
        zs_by_td=zs_by_td,
        week_total_of_t=week_total_of_t,
        g=g_,
    )
    # 默认档位：用配置里的权重，行为与改造前完全一致
    apply_objective(bundle, {
        "spread_core": w.spread_core,
        "pe_not_first_last": w.pe_not_first_last,
        "teacher_balance": w.teacher_balance,
        "core_morning_first": w.core_morning_first,
        "selfstudy_afternoon": w.selfstudy_afternoon,
        "core_morning": w.core_morning,
        "arts_afternoon": w.arts_afternoon,
        "no_stack": w.no_stack,
        "teacher_week_balance": w.teacher_week_balance,
        "teacher_adjacent": w.teacher_adjacent,
    })
    return bundle
