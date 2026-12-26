"""仅用于基准测试。解回调计数不代表枚举过的全部不同可行课表。"""
from itertools import combinations
from statistics import mean, median
from time import monotonic

from ortools.sat.python import cp_model


class _Events(cp_model.CpSolverSolutionCallback):
    def __init__(self, start):
        super().__init__()
        self.start = start
        self.events = []

    def on_solution_callback(self):
        self.events.append({"at_s": round(monotonic() - self.start, 6),
                            "objective": self.ObjectiveValue(),
                            "bound": self.BestObjectiveBound()})


class SearchTrace:
    """同一套方案可能先固定、再联合、再精修。按调用分别记账。"""
    def __init__(self):
        self.start = monotonic()
        self.attempts = []
        self._pending = {}
        self._accepted = []

    def search(self, solver, model, index, profile, phase):
        params = solver.parameters
        callback = _Events(self.start)
        started = monotonic()
        status = solver.Solve(model, callback)
        row = dict(index=index, profile=profile, phase=phase, accepted=False,
                   fixed=bool(params.fix_variables_to_their_hinted_value),
                   budget_s=round(params.max_time_in_seconds, 6),
                   seed=params.random_seed, workers=params.num_search_workers,
                   status=solver.StatusName(status), seconds=round(monotonic() - started, 6),
                   branches=solver.NumBranches(), conflicts=solver.NumConflicts(),
                   events=callback.events)
        if status in (cp_model.FEASIBLE, cp_model.OPTIMAL):
            # 只在当前搜索的目标与可行域内比较，固定任课的界不能外推到联合模型。
            value, bound = solver.ObjectiveValue(), solver.BestObjectiveBound()
            row.update(objective=value, bound=bound, absolute_gap=abs(value - bound))
            self._pending[solver] = row
        self.attempts.append(row)
        return status

    def accept(self, solver, bundle, weights):
        # 软件评分没有直接计入相邻带班等偏好。按建模时的符号和权重拆出实际目标。
        row = self._pending[solver]
        terms = {}
        for key, group in bundle.soft_terms.items():
            weight = int(weights.get(key, 0) or 0)
            if weight and group.exprs:
                value = solver.Value(sum(group.exprs))
                terms[key] = dict(raw=value, weighted=group.sign * weight * value)
        if abs(sum(t["weighted"] for t in terms.values()) - row["objective"]) > 1e-6:
            raise ValueError("目标分项与求解器目标不一致")
        row.update(accepted=True, terms=terms)
        self._accepted.append(row)
        self._pending.clear()

    def score(self, profile, total, metrics, sub):
        # 求解器按求得顺序评分，之后才按总分重排。不同档位可能同分。
        row = self._accepted.pop(0)
        if row["profile"] != profile:
            raise ValueError("评分与已选方案的顺序不符")
        row.update(score=total, metrics=metrics, sub_scores=sub)

    def summary(self):
        times = [e["at_s"] for row in self.attempts for e in row["events"]]
        return dict(first_s=min(times, default=None), callbacks=len(times),
                    attempts=self.attempts)


def difference(left, right):
    keys = left.keys() | right.keys()
    if not keys:
        return None
    return round(100 * sum(left.get(k) != right.get(k) for k in keys) / len(keys), 4)


def describe(plans, target, errors):
    """逐套复核。无解与校验失败时不以零分冒充质量，不完整的批次单独标记。"""
    if len(plans) != len(errors):
        raise ValueError("缺少逐套校验结果")
    valid = [p for p, e in zip(plans, errors) if not e]
    pairs = [dict(indices=[a.index, b.index], grid_pct=difference(a.grid, b.grid),
                  assign_pct=difference(a.assign, b.assign))
             for a, b in combinations(valid, 2)]
    scores = [p.score for p in valid]
    return dict(target=target, generated=len(plans), valid=len(valid),
                complete=len(valid) == len(plans) == target,
                plans=[dict(index=p.index, profile=p.profile, score=p.score, errors=len(e))
                       for p, e in zip(plans, errors)],
                best=max(scores, default=None), worst=min(scores, default=None),
                mean=round(mean(scores), 4) if scores else None, pairs=pairs)


def summarize(rows):
    """交付统计保留所有轮次。耗时、得分、差异率仅对双方交齐且导出复核通过的轮次配对。"""
    both = {r["repeat"] for r in rows if r["mode"] == "fast" and r["complete"] and r["workbook_ok"]}
    both &= {r["repeat"] for r in rows if r["mode"] == "joint" and r["complete"] and r["workbook_ok"]}
    summary = {}
    for mode in ("fast", "joint"):
        runs = [r for r in rows if r["mode"] == mode]
        paired = [r for r in runs if r["repeat"] in both]

        def central(key):
            values = [r[key] for r in paired if r[key] is not None]
            return median(values) if values else None

        def diversity(key):
            values = [p[key] for r in paired for p in r["pairs"] if p[key] is not None]
            return mean(values) if values else None

        scores = [plan["score"] for r in paired for plan in r["plans"]]
        summary[mode] = dict(
            runs=len(runs), paired=len(paired),
            passed=sum(bool(r["complete"] and r["workbook_ok"]) for r in runs),
            generated=sum(r["generated"] for r in runs), valid=sum(r["valid"] for r in runs),
            target=sum(r["target"] for r in runs),
            first_s=central("first_s"), solve_s=central("solve_s"), total_s=central("total_s"),
            callbacks=central("callbacks"), grid_pct=diversity("grid_pct"),
            assign_pct=diversity("assign_pct"), mean=mean(scores) if scores else None,
            best=max(scores, default=None), worst=min(scores, default=None))
    return summary


def report(rows):
    def fmt(value):
        return "—" if value is None else f"{value:.2f}"

    c = rows[0]["config"]
    lines = [
        f"# {rows[0]['case']} 求解对照",
        "",
        f"每轮 {c['num_plans']} 套，每套上限 {c['max_time_seconds']} 秒，设置 {c['workers']} 线程。",
        "",
        "| 模式 | 交齐且导出通过的轮数 | 生成 / 目标 | 硬约束通过 / 生成 |",
        "|---|---|---|---|",
    ]
    names = {"fast": "快速", "joint": "联合"}
    stats = summarize(rows)
    for mode, s in stats.items():
        lines.append(f"| {names[mode]} | {s['passed']} / {s['runs']} | "
                     f"{s['generated']} / {s['target']} | {s['valid']} / {s['generated']} |")
    lines += [
        "",
        f"以下只比较双方都交齐且复核通过的 {stats['fast']['paired']} 对。耗时和回调次数取中位数，"
        "得分统计覆盖配对中的所有方案，差异率取各轮内两两比较的平均值。缺少数据用 — 表示。",
        "",
        "| 模式 | 首解秒 | 求解秒 | 总秒 | 回调次数 | 最低分 | 均分 | 最高分 | 课格差异 % | 任课差异 % |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for mode, s in stats.items():
        fields = ("first_s", "solve_s", "total_s", "callbacks", "worst", "mean", "best",
                  "grid_pct", "assign_pct")
        lines.append(f"| {names[mode]} | " + " | ".join(fmt(s[k]) for k in fields) + " |")
    lines += [
        "",
        "## 全部轮次",
        "",
        "| 轮次 | 模式 | 硬约束通过 / 目标 | 导出复核 | 首解秒 | 求解秒 | 总秒 | 回调次数 | 有效方案均分 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        check = {True: "通过", False: "失败", None: "未导出"}[r["workbook_ok"]]
        lines.append(f"| {r['repeat']} | {names[r['mode']]} | {r['valid']} / {r['target']} | {check} | "
                     f"{fmt(r['first_s'])} | {fmt(r['solve_s'])} | {fmt(r['total_s'])} | "
                     f"{r['callbacks']} | {fmt(r['mean'])} |")
    accepted = [(r, a) for r in rows for a in r.get("attempts", []) if a["accepted"] and "terms" in a]
    if accepted:
        lines += [
            "",
            "## 已选方案的评分和求解目标",
            "",
            "界面总分越高越好。求解目标越低越好，只有同一偏好档位、同一输入的目标值才适合对照。"
            "目标差距是当前搜索范围内的目标值与下界之差，固定任课或时段后不能据此判断全局最优。"
            "相邻带班列为计入目标的加权惩罚。后续方案还受前面方案的差异约束。",
            "",
            "| 轮次 | 模式 | 档位 | 采纳阶段 | 总分 | 主科分散子分 | 求解目标 | 目标差距 | 相邻带班 |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        phases = {"fixed": "固定任课", "joint": "联合", "recover": "走班首解",
                  "refine": "走班精修", "reassign": "固定时段选任课", "repair": "局部调整任课"}
        for r, a in accepted:
            penalty = a["terms"].get("teacher_adjacent", {}).get("weighted", 0)
            lines.append(f"| {r['repeat']} | {names[r['mode']]} | {a['profile']} | {phases[a['phase']]} | "
                         f"{a['score']:.1f} | {fmt(a['sub_scores']['主科分散'])} | {a['objective']:.0f} | "
                         f"{a['absolute_gap']:.0f} | {penalty} |")
    lines += [
        "",
        "首解从进入求解阶段到第一次解回调。回调次数包括回退和精修，不能据此推算全部不同可行解的数量。"
        "总耗时从加载到写完结果，不含进程启动和重新读取工作簿的复核。未导出的轮次计至内存复核结束。",
    ]
    return "\n".join(lines) + "\n"
