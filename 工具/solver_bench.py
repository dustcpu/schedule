"""同一份合成输入分别运行快速与联合模式，交替顺序，不改桌面设置。

python 工具/solver_bench.py --case normal25 --repeat 2 --out ../_测试输出/bench
"""
import argparse
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import platform
import shutil
import sys
import tempfile
from time import monotonic

import ortools

ENGINE = Path(__file__).resolve().parents[1] / "engine"
sys.path.insert(0, str(ENGINE))
from scheduler import __version__
from scheduler.data.load import load_problem
from scheduler.data.validate import validate
from scheduler.export import write_pdf, write_status, write_xlsx
from scheduler.solver.model import build_model
from scheduler.solver.solve import GLOBAL_BUDGET, solve_plans
from verify_hard import check_plan, verify_xlsx
from solver_metrics import SearchTrace, describe, report

CASES = ("normal25", "walk4", "walk25")


def fixture(folder, case):
    if case == "walk25":
        from grade_smoke import make_fixture
        make_fixture(folder)
        return
    src = {"normal25": "test_input_25_new/input.xlsx",
           "walk4": "test_input_walk/留班与并入.xlsx"}[case]
    shutil.copyfile(ENGINE / src, folder / "input.xlsx")
    (folder / "requirements.txt").write_text("", encoding="utf8")


def run_one(folder, case, repeat, mode, args):
    # 显式覆盖复合走班原验收脚本的单套预算。每次重新加载并建模，避免差异约束污染。
    settings = dict(num_plans=args.plans, min_plans=args.plans, max_time_seconds=args.seconds,
                    workers=args.workers, fast_mode=mode == "fast", teacher_candidate_k=5)
    (folder / "hard_limits.json").write_text(json.dumps({"solver": settings}), "utf8")
    start = monotonic()
    problem = load_problem(folder)
    warnings = list(problem.warnings) + validate(problem)
    loaded = monotonic()
    bundle = build_model(problem)
    proto = bundle.model.Proto()
    size = dict(variables=len(proto.variables), constraints=len(proto.constraints),
                classes=len(problem.classes), teachers=len(problem.teachers))
    trace = SearchTrace()
    plans, notes, status = solve_plans(bundle, trace=trace)
    solved = monotonic()
    errors = [check_plan(problem, p) for p in plans]
    checked = monotonic()
    result = describe(plans, args.plans, errors)
    result.update(case=case, repeat=repeat, mode=mode, config=settings, model=size,
                  last_status=status, **trace.summary())
    warnings = list(dict.fromkeys(warnings + notes))
    result.update(warnings=len(warnings), workbook_ok=None)
    if plans and not any(errors):
        # 每次使用全新的输出目录，避免超时场景读到上一次的结果。
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            write_xlsx(str(out / "result.xlsx"), plans, problem)
            write_pdf(str(out / "result.pdf"), "bench", plans, problem, problem.requirements)
            write_status(str(out / "status.json"), "bench", int(bool(warnings)), "完成",
                         plans, warnings)
            exported = monotonic()
            log = io.StringIO()
            with redirect_stdout(log):
                result["workbook_ok"] = verify_xlsx(folder, out / "result.xlsx") == 0
            if not result["workbook_ok"]:
                print(log.getvalue(), file=sys.stderr)
    else:
        exported = checked
    result.update(load_s=round(loaded-start, 6), build_s=round(trace.start-loaded, 6),
                  solve_s=round(solved-trace.start, 6), check_s=round(checked-solved, 6),
                  export_s=round(exported-checked, 6), total_s=round(exported-start, 6))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=CASES, default="normal25")
    parser.add_argument("--plans", type=int, choices=range(1, 9), default=3)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=4)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--out", type=Path, required=True, help="新建目录，不覆盖已有结果")
    args = parser.parse_args()
    if args.seconds < 5 or args.repeat < 1:
        parser.error("单套预算至少 5 秒才能启用快速路径，重复次数至少 1 次")
    args.out.mkdir(parents=True, exist_ok=False)
    env = dict(engine=__version__, python=platform.python_version(), ortools=ortools.__version__,
               cpus=os.cpu_count(), global_budget_s=GLOBAL_BUDGET)
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        fixture(folder, args.case)
        for i in range(1, args.repeat + 1):
            modes = ("fast", "joint") if i % 2 else ("joint", "fast")
            for mode in modes:
                print(f"{args.case} #{i} {mode} 求解中", flush=True)
                row = run_one(folder, args.case, i, mode, args)
                path = args.out / f"{i}-{mode}.json"
                path.write_text(json.dumps(dict(environment=env, **row), ensure_ascii=False,
                                           indent=2, allow_nan=False), "utf8")
                rows.append(row)
                print(f"复核通过 {row['valid']}/{row['target']} 套，首解 {row['first_s']} 秒，"
                      f"求解 {row['solve_s']} 秒，均分 {row['mean']}，回调 {row['callbacks']} 次，"
                      f"导出复核 {row['workbook_ok']}", flush=True)
    (args.out / "summary.md").write_text(report(rows), "utf8")
    return 0 if all(r["complete"] and r["workbook_ok"] for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
