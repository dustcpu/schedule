"""本地回归测试。仅使用随代码生成的虚构样例。"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "engine"
sys.path.insert(0, str(ENGINE))

from make_sample_input import build
from scheduler.data.load import DataError, load_problem, load_excel_problem
from scheduler.data.validate import validate as check
from scheduler.solver.model import build_model
from scheduler.solver.solve import solve_plans
from scheduler.export import write_xlsx
from validate_input import validate
from verify_hard import check_plan


class Regression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.base = Path(cls.temp.name)
        cls.template = cls.base / "template.xlsx"
        build(cls.template, 4, template=True)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def setUp(self):
        self.book = load_workbook(self.template)
        self.addCleanup(self.book.close)
        folder = self.base / self._testMethodName
        folder.mkdir()
        self.file = folder / "input.xlsx"
        self.book.save(self.file)

    def parity(self, expected, limits=None, text=""):
        self.book.save(self.file)
        folder = self.file.parent
        (folder / "hard_limits.json").write_text(json.dumps(limits or {}), "utf8")
        (folder / "requirements.txt").write_text(text, "utf8")
        pre = validate(self.file, limits, text)
        self.assertEqual(expected, pre["valid"], pre["errors"])
        if expected:
            p = load_problem(folder)
            check(p)
            return p
        with self.assertRaises(DataError) as error:
            check(load_problem(folder))
        self.assertIn(str(error.exception), pre["errors"])

    def test_capacity_and_empty_fixed(self):
        p = self.parity(True, {"schedule": {"periods_per_day": 9}, "fixed_classes": []})
        self.assertEqual(p.config.fixed_classes, [])
        self.assertEqual(sum(c.weekly for c in p.courses if c.class_id == "C01"), 45)
        self.parity(False, {"schedule": {"periods_per_day": 6}, "fixed_classes": []})

    def test_blank_and_duplicate_ids(self):
        for value in ("T01", None):
            self.book["教师"]["A3"] = value
            self.parity(False)

    def test_alias_and_weekly_values(self):
        for v in (-1, 2.5, "x", "NaN"):
            self.book["课时标准"]["C2"] = v
            self.parity(False)
        self.book["课时标准"]["C2"] = 6
        self.book["课时标准"].append(["体育课", 1, 1])
        self.parity(False)

    def test_wrong_teacher(self):
        self.book["任课安排"].append(["T999", "C01", "语文"])
        self.parity(False)
        self.book["任课安排"]["A2"] = "T03"
        self.parity(False)

    def test_no_sibling_reads(self):
        (self.file.parent / "hard_limits.json").write_text("{", "utf8")
        (self.file.parent / "structured_requirements.json").write_text("{", "utf8")
        result = validate(self.file)
        self.assertTrue(result["valid"])
        self.assertFalse(any("json" in w for w in result["warnings"]))

    def test_coverage_and_alias(self):
        rule = {"type": "assign_teacher", "teacher": "T001", "class": "C1", "subject": "语文"}
        text = "T02教C02语文\n" + json.dumps({"constraints": [rule, rule]})
        p = self.parity(True, text=text)
        self.assertEqual((p.req_coverage["total"], p.req_coverage["ok"]), (2, 2))
        self.assertEqual(p.hint_assign["C01", "语文"], "T01")
        self.assertEqual(p.req_coverage["bad"], 0)

    def test_contradictions(self):
        self.parity(False, {"fixed_classes": [
            {"day": 1, "period": 1, "subject": s} for s in ("班会", "数学")]})
        self.parity(False, text=json.dumps({"constraints": [
            {"type": "class_unavailable", "class": "C01", "day": 1, "periods": [1]}]}))
        self.parity(False, {"classes": {"homeroom_must_teach_own": True}}, "T02教C01语文")

    def test_self_study_and_non_core(self):
        self.book["课时标准"].append(["自习", 1, 1, 0, 0])
        self.book["课时标准"]["D5"] = 2
        self.book["课时标准"]["E5"] = 5
        p = self.parity(True, {"consecutive": {"only_core_subjects": False}})
        self.assertEqual(p.config.consecutive.day_of("物理"), 5)
        self.assertEqual(sum(c.weekly for c in p.courses if c.class_id == "C01"), 40)
        self.assertEqual(sum(c.subject == "自习" for c in p.courses), 4)

    def test_walk_teacher_and_room(self):
        self.book["走班时间"].append(["W1", 4, 1, "C01,C02"])
        ws = self.book["走班教学班"]
        ws.append(["G1", "W1", "化学", "C01", 10, "R1", "T08"])
        ws.append(["G2", "W1", "地理", "C02", 10, "R1", "T12"])
        self.parity(False)
        ws["F3"] = "R2"
        self.parity(True)
        ws["G3"] = "T999"
        self.parity(False)

    def test_automatic_fallback_and_literal_export(self):
        # 让提示本身不可行，完整候选仍可排，检验快速模式会重试。
        p = load_excel_problem(self.file, hard_limits={"solver": {
            "workers": 2, "num_plans": 1, "min_plans": 1, "max_time_seconds": 10}})
        check(p)
        for c in p.courses:
            if c.subject == "语文":
                p.hint_assign[c.class_id, c.subject] = "T01"
        log = []
        plans, _, _ = solve_plans(build_model(p), log=log.append)
        self.assertTrue(any("转入" in line for line in log))
        self.assertEqual(len(plans), 1)
        self.assertFalse(check_plan(p, plans[0]))
        p.classes[0].name = "=1+1"
        out = self.file.parent / "result.xlsx"
        write_xlsx(out, plans, p)
        with out.open("rb") as data:
            wb = load_workbook(data)
            self.assertEqual(wb["方案1"]["C1"].data_type, "s")
            self.assertEqual(wb["方案1"]["C1"].value, "=1+1")
            wb.close()

    def test_sidecar_stdin(self):
        exe = ENGINE / "dist" / "engine.exe"
        command = [str(exe)] if exe.exists() else [sys.executable, str(ENGINE / "engine.py")]
        for expected, n in [(True, 9), (False, 6)]:
            options = {"hard_limits": {"schedule": {"periods_per_day": n}, "fixed_classes": []},
                       "requirements": "T01教C01语文"}
            proc = subprocess.run(command + ["--validate", str(self.file), "--options-stdin"],
                                  input=json.dumps(options, ensure_ascii=False).encode("utf8"),
                                  capture_output=True, timeout=90, check=True)
            result = json.loads(proc.stdout)
            self.assertEqual(result["valid"], expected, result["errors"])
            if expected:
                self.assertEqual(result["stats"]["classes"], 4)
                self.assertTrue(any("全部生效" in msg for msg in result["warnings"]))


if __name__ == "__main__":
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Regression))
    if not result.wasSuccessful():
        raise SystemExit(1)
    print("回归测试通过")
