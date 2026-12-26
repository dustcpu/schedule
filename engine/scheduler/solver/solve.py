# -*- coding: utf-8 -*-
"""求解层：多次求解生成多套方案（no-good cut），并给出评分与特征描述。

多解策略：每求出一个解，就加一条 no-good 约束禁止完全复刻，再求下一个，
直到凑够目标套数（协议要求 3-8 套）或无解/超时。
"""
import math
import os
import time
from dataclasses import dataclass, field
from typing import Dict, List, Tuple, Any, Optional

from ortools.sat.python import cp_model

from ..config import NUM_DAYS, SELF_STUDY, resolve_profiles
from ..data.load import Problem
from ..score import absolute_score
from .model import ModelBundle, PE_SUBJECT, apply_objective

# (班级ID, 天, 节) -> 学科
Grid = Dict[Tuple[str, int, int], str]

# 兜底：resolve_profiles 异常返回空时才用到
PLAN_NAMES = [
    "均衡方案", "主科优先方案", "自习后置方案",
    "教师均衡方案", "分散方案", "体育错峰方案", "紧凑方案", "宽松方案",
]

# 全局求解预算（秒）。外壳超时是 10 分钟（main.rs ENGINE_TIMEOUT），
# 这里留约 3 分钟给导出与进程退出，避免被强杀。
GLOBAL_BUDGET = 420.0


# 任课解：(班级ID, 学科) -> 教师ID
Assign = Dict[Tuple[str, str], str]


@dataclass
class Plan:
    index: int
    name: str
    score: float
    note: str
    grid: Grid = field(default_factory=dict)
    profile: str = ""   # 该方案所用的权重档位名，保证「名副其实」
    assign: Assign = field(default_factory=dict)   # 求解器决定的任课（P0）
    # 走班（2026-10-09）：独立时间ID -> 该方案里落位的 [(天, 起始节), ...]
    walk_at: Dict[str, List[Tuple[int, int]]] = field(default_factory=dict)


def _extract_assign(sol_y: Dict[Any, int]) -> Assign:
    """从 y 的解里提取任课：每门课取值为 1 的那位教师。"""
    return {(cid, s): t for (cid, s, t), v in sol_y.items() if v == 1}


def _extract_grid(sol: Dict[Any, int]) -> Grid:
    grid: Grid = {}
    for (cid, s, d, per), v in sol.items():
        if v == 1:
            grid[(cid, d, per)] = s
    return grid


def _extract_walk_at(sol_g: Dict[Any, int]) -> Dict[str, List[Tuple[int, int]]]:
    """走班落位：独立时间ID -> [(天, 起始节), ...]（2026-10-09）。"""
    out: Dict[str, List[Tuple[int, int]]] = {}
    for (sid, d, per), v in (sol_g or {}).items():
        if v == 1:
            out.setdefault(sid, []).append((d, per))
    for lst in out.values():
        lst.sort()
    return out


def _calc_metrics(sol: Dict[Any, int], bundle: ModelBundle,
                  sol_y: Optional[Dict[Any, int]] = None) -> Dict[str, float]:
    """计算方案的多维度指标。"""
    cfg = bundle.cfg
    days = list(range(1, NUM_DAYS + 1))
    core = set(cfg.consecutive.subjects)
    mp = cfg.schedule.morning_periods
    n_per = cfg.schedule.periods_per_day

    # 1. 首节主科率
    first_total = first_core = 0
    # 2. 自习后置率
    ss_total = ss_pm = 0
    # 3. 下午主科比例（越低越好，主科尽量在上午）
    pm_total = pm_core = 0
    # 4. 主科分散违反（同一天同一班主科超过2节的次数）
    core_over = 0
    # 5. 体育首末节违反
    pe_violation = 0
    pe_total = 0      # 体育课总节数（用于判断该维度是否适用）

    # 按班按天统计
    class_day_subjects: Dict[Tuple[str, int], List[str]] = {}

    for (cid, s, d, per), chosen in sol.items():
        if chosen != 1:
            continue
        class_day_subjects.setdefault((cid, d), []).append(s)

        if per == 1:
            first_total += 1
            if s in core:
                first_core += 1
        if s == SELF_STUDY:
            ss_total += 1
            if per > mp:
                ss_pm += 1
        if per > mp:
            pm_total += 1
            if s in core:
                pm_core += 1
        if s == PE_SUBJECT:
            pe_total += 1
            if per == 1 or per == n_per:
                pe_violation += 1

    # 主科分散违反
    for (cid, d), subs in class_day_subjects.items():
        core_cnt = sum(1 for s in subs if s in core)
        if core_cnt > 2:
            core_over += core_cnt - 2

    # 6. 教师日均极差
    # 优先用 y 的解（求解器决定的任课）；没有 y（回退路径）才用预分配。
    if sol_y:
        teacher_of = _extract_assign(sol_y)
    else:
        teacher_of = {(c.class_id, c.subject): c.teacher_id
                      for c in bundle.problem.courses if c.teacher_id}
    teacher_day: Dict[str, Dict[int, int]] = {}
    for (cid, s, d, per), chosen in sol.items():
        if chosen != 1:
            continue
        t = teacher_of.get((cid, s))
        if t:
            teacher_day.setdefault(t, {}).setdefault(d, 0)
            teacher_day[t][d] += 1
    spans = []
    for t, dd in teacher_day.items():
        vals = [dd.get(d, 0) for d in days]
        spans.append(max(vals) - min(vals))
    max_span = max(spans) if spans else 0
    avg_span = sum(spans) / len(spans) if spans else 0

    return {
        "first_core_rate": (first_core / first_total * 100) if first_total else 0,
        "selfstudy_pm_rate": (ss_pm / ss_total * 100) if ss_total else 0,
        "pm_core_rate": (pm_core / pm_total * 100) if pm_total else 0,
        "core_over": core_over,
        "pe_violation": pe_violation,
        "pe_total": pe_total,
        "ss_total": ss_total,
        "teacher_max_span": max_span,
        "teacher_avg_span": avg_span,
    }


def _describe(metrics: Dict[str, float], sub: Dict[str, float]) -> str:
    """根据**绝对子分**生成特点描述。

    此前用「相对排名」生成亮点，方案指标相同时会全部输出一样的亮点；
    改用绝对子分后，亮点反映该方案真实的长板。

    ⚠️ 2026-10-10 改文案（用户反馈：指标名是内部叫法、老师看不懂）：
       原来是「首节主科 62.5%，自习下午 88.0%，教师极差 3节，下午主科 21.0%，
               ★ 自习后置 88、首节主科 62」 —— ★ 那两项与前面本就是同几个指标，重复了。
       现在只保留 4 项原始指标、一律说大白话，去掉重复的 ★ 行。
       （`sub` 参数保留是为了不动调用方；若以后要加"亮点"，请注意下面这条限制。）

    ⚠️ 硬约束：**每一段只放一个数字**。前端按「，」切成标签、每段只取第一个数字，
       一段里写两个数字会被丢掉（★ 那行原来就只显示出第一个）。
       另外标签里不要出现阿拉伯数字（如"第 1 节"会先把 1 当成数值取走）——用"第一节"。
    """
    return "，".join([
        f"第一节是主科 {metrics['first_core_rate']:.1f}%",
        f"自习排在下午 {metrics['selfstudy_pm_rate']:.1f}%",
        f"下午排主科 {metrics['pm_core_rate']:.1f}%",
        f"同一教师最大日课时差 {metrics['teacher_max_span']:.0f} 节",
    ])


def solve_plans(bundle: ModelBundle, log=None) -> Tuple[List[Plan], List[str], str]:
    """返回 (方案列表, 求解过程 warnings, 最终状态字符串)。

    log: 可选回调（engine.py 传 elog），用于逐方案进度输出（问题3 引擎侧，2026-10-01）——
    否则阶段 4 是全程最长的黑盒，外壳与用户无法区分「在算」和「卡死」。
    """
    cfg = bundle.cfg
    warnings: List[str] = list(bundle.warnings)
    # (解x, 解y, 方案名, 解g)
    raw: List[Tuple[Dict[Any, int], Dict[Any, int], str, Dict[Any, int]]] = []

    target = max(cfg.solver.min_plans, min(cfg.solver.max_plans, cfg.solver.num_plans))

    # 汉明距离下限：要求后一套方案至少与前一套相差 k 格。
    # 因 H1 保证每格恰好一门课，「变成 0 的原 1 变量个数」就等于「变化的格数」，
    # 所以改成 -k 天然等价于「差异 ≥ k 格」，无需引入辅助变量。
    n_cells = len(bundle.problem.classes) * len(cfg.periods()) * NUM_DAYS
    k = max(2, math.ceil(0.05 * n_cells))

    profiles = resolve_profiles(target)
    if not profiles:
        profiles = [(nm, {}) for nm in PLAN_NAMES[:target]]
        warnings.append("权重档位配置异常，已回退为默认命名")

    last_status = "UNKNOWN"
    deadline = time.monotonic() + GLOBAL_BUDGET
    # 先试用负载均衡的任课提示，仍由完整模型验证所有硬约束。提示不可行时
    # 必须退回联合求解，不能将这个子问题的 INFEASIBLE 当作全局无解。
    fast = cfg.solver.fast_mode and bool(bundle.y) and not cfg.solver.assign_nogood
    workers = max(1, min(int(cfg.solver.workers), os.cpu_count() or 1, 8))

    for i, (pname, weights) in enumerate(profiles):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            warnings.append("已到总时限，停止生成更多方案")
            break
        budget = min(float(cfg.solver.max_time_seconds), remaining / (len(profiles) - i))

        # 每套方案换一个优化目标 —— 这是方案真正产生差异的关键
        # （此前所有方案共用同一目标，只靠「禁止完全相同」区分，
        #   求解器返回的是次优孪生解，实测 5 套只差 0.2%）
        apply_objective(bundle, weights)

        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = budget
        solver.parameters.num_search_workers = workers
        # 固定但各档不同的种子：进一步打散搜索路径，同时保证结果可复现
        solver.parameters.random_seed = 1000 + 37 * i

        if log:
            log(f"  方案 {i + 1}/{len(profiles)}「{pname}」求解中（本套预算 {budget:.0f} 秒）...")
        started = time.monotonic()
        status = None
        if fast and budget >= 5:
            solver.parameters.fix_variables_to_their_hinted_value = True
            solver.parameters.max_time_in_seconds = min(9.0, budget * 0.35)
            status = solver.Solve(bundle.model)
            if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                # 这个分配已失败，后续档位不再重复尝试。
                fast = False
                if log:
                    log("  快速任课未匹配，转入教师与时段联合求解")
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            solver.parameters.fix_variables_to_their_hinted_value = False
            solver.parameters.max_time_in_seconds = max(0.01, budget - (time.monotonic() - started))
            # 走班时贪心分配常会撞上同步课。先找一组实际可行的任课，再固定任课优化时段。
            recover = (cfg.solver.fast_mode and bundle.problem.walk_enabled and bool(bundle.y)
                       and not cfg.solver.assign_nogood and budget >= 5)
            solver.parameters.stop_after_first_solution = recover
            status = solver.Solve(bundle.model)
            if recover and status in (cp_model.FEASIBLE, cp_model.OPTIMAL):
                bundle.model.clear_hints()
                for v in bundle.y.values():
                    if solver.Value(v):
                        bundle.model.AddHint(v, 1)
                fast = True
                left = budget - (time.monotonic() - started)
                if left >= 1 and status != cp_model.OPTIMAL:
                    refine = cp_model.CpSolver()
                    refine.parameters.num_search_workers = workers
                    refine.parameters.random_seed = 1000 + 37 * i
                    refine.parameters.max_time_in_seconds = min(7.0, left)
                    refine.parameters.fix_variables_to_their_hinted_value = True
                    refined = refine.Solve(bundle.model)
                    if (refined in (cp_model.FEASIBLE, cp_model.OPTIMAL)
                            and refine.ObjectiveValue() < solver.ObjectiveValue()):
                        solver = refine
                        status = cp_model.FEASIBLE
        elif status == cp_model.OPTIMAL:
            status = cp_model.FEASIBLE  # 子问题的最优不等于整体最优
        solved_ok = status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
        if log:
            log(f"  方案 {i + 1}/{len(profiles)}「{pname}」"
                f"{'完成' if solved_ok else '未求出，跳过'}（用时 {time.monotonic() - started:.1f} 秒）")
        if status == cp_model.OPTIMAL:
            last_status = "OPTIMAL"
        elif status == cp_model.FEASIBLE:
            last_status = "FEASIBLE"
        elif status == cp_model.INFEASIBLE:
            last_status = "INFEASIBLE"
            # 开了「班主任须在自己班任课」时给一句可操作的提示 —— 它是硬约束，
            # 而这条开关在设置页里，用户很难自己联想到。
            hint = ("（提示：本次开着「班主任须在自己班任课」，它是硬约束，"
                    "可先在设置里关掉它再试一次）"
                    if getattr(cfg, "homeroom_must_teach_own", False) else "")
            warnings.append(
                f"方案「{pname}」无可行解（约束过严，或与已生成方案的差异要求冲突），"
                f"已跳过{hint}")
            # 换权重不会改变可行域，后续只会再增加差异约束。
            break
        elif status == cp_model.MODEL_INVALID:
            raise ValueError("模型参数无效，请检查设置")
        else:  # UNKNOWN
            last_status = "UNKNOWN"
            warnings.append(f"方案「{pname}」在 {budget:.0f} 秒内未求出可行解，已跳过")
            continue

        # 只保留选中项，多个方案无需各自保存数万条零值。
        sol = {key: 1 for key, v in bundle.x.items() if solver.Value(v)}
        sol_y = {key: 1 for key, v in bundle.y.items() if solver.Value(v)}
        sol_g = {key: 1 for key, v in bundle.g.items() if solver.Value(v)}
        raw.append((sol, sol_y, pname, sol_g))

        # no-good：下一套方案至少要与本套相差 k 格
        ones = [bundle.x[key] for key, v in sol.items() if v == 1]
        if ones:
            bundle.model.Add(sum(ones) <= len(ones) - min(k, len(ones)))

        # 任课也要有差异（默认关闭）：否则多套方案课表不同、任课却可能完全一样
        if getattr(cfg.solver, "assign_nogood", False) and sol_y:
            k_y = max(1, round(0.03 * len(sol_y)))
            yones = [bundle.y[key] for key, v in sol_y.items() if v == 1]
            if yones:
                bundle.model.Add(sum(yones) <= len(yones) - min(k_y, len(yones) - 1))

        if len(raw) >= target:
            break
        if time.monotonic() > deadline:
            warnings.append("求解已接近总时限，停止生成更多方案")
            break

    if not raw:
        return [], warnings, last_status

    # 评分：绝对质量分（所有方案用同一把尺子，不再按相对排名）
    n_classes = len(bundle.problem.classes)
    plans: List[Plan] = []
    for sol, sol_y, pname, sol_g in raw:
        m = _calc_metrics(sol, bundle, sol_y)
        score, sub = absolute_score(m, cfg, n_classes)
        plans.append(Plan(
            index=0,
            name=pname,          # 名字绑定权重档位，保证「名副其实」
            score=score,
            note=_describe(m, sub),
            grid=_extract_grid(sol),
            profile=pname,
            assign=_extract_assign(sol_y),
            walk_at=_extract_walk_at(sol_g),
        ))

    # 按评分排序（高分在前），只改编号、不改名字
    plans.sort(key=lambda p: -p.score)
    for i, p in enumerate(plans):
        p.index = i + 1

    if len(plans) < cfg.solver.min_plans:
        warnings.append(
            f"约束较严或时限较紧，仅生成 {len(plans)} 套方案（期望 {cfg.solver.min_plans} 套以上）"
        )

    return plans, warnings, last_status
