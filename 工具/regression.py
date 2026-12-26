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
from verify_hard import check_plan, check_walk_sheets, load_result_grids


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

    def test_parallel_walk_resources(self):
        times = self.book["走班时间"]
        times["E1"] = "固定时段"
        fixed = "周二6、周三6、周四2、周五7"
        times.append(["A", 4, 1, "C01", fixed])
        times.append(["B", 4, 1, "C04", fixed])
        groups = self.book["走班教学班"]
        groups.append(["A1", "A", "化学", "C01", 10, "R1", "T08"])
        groups.append(["B1", "B", "地理", "C04", 10, "R2", "T12"])
        self.parity(True)
        groups["C3"], groups["G3"] = "化学", "T08"
        self.parity(False)
        self.assertIn("同时占用教师 T08", validate(self.file)["errors"][0])
        groups["C3"], groups["G3"], groups["F3"] = "地理", "T12", "R1"
        self.parity(False)
        self.assertIn("同时占用教室 R1", validate(self.file)["errors"][0])
        # B 可移动时，应由求解器给它另找四个时段。
        times["E3"] = None
        p = self.parity(True, {"solver": {"num_plans": 1, "min_plans": 1}})
        plans, warnings, _ = solve_plans(build_model(p))
        self.assertEqual(len(plans), 1, warnings)
        a, b = (set(plans[0].walk_at[key]) for key in ("A", "B"))
        self.assertEqual((len(a), len(b)), (4, 4))
        self.assertTrue(a.isdisjoint(b))
        self.assertFalse(check_plan(p, plans[0]))

    def test_linked_walk_precheck(self):
        self.book.close()
        self.book = load_workbook(ENGINE / "test_input_walk/留班与并入.xlsx")
        self.addCleanup(self.book.close)
        p = self.parity(True)
        stats = validate(self.file)["stats"]
        self.assertEqual(stats["walk_issues"], [])
        self.assertIn("本班30人上生物，10人去C02上化学", stats["walk_review"][0])
        self.assertIn("接收C01 10人，合计50人上课", stats["walk_review"][1])
        self.assertEqual(p.walk_slots[1].starts, [(1,3),(2,4),(4,7),(5,4)])
        for tid in ("T08", "T09"):
            rule = {"type":"teacher_unavailable","teacher":tid,"days":[1],"periods":[2]}
            self.parity(False, text=json.dumps({"constraints":[rule]}))
        for sheet, cell, value in [
                ("走班教学班", "I2", "C01"), ("走班教学班", "G2", "T08"),
                ("走班教学班", "E2", 40), ("走班教学班", "E2", None),
                ("走班教学班", "H2", None), ("走班教学班", "D2", None),
                ("走班时间", "F2", "W2"), ("走班时间", "B3", 3),
                ("走班时间", "E2", "周一5、周二3、周四6、周五3")]:
            with self.subTest(sheet=sheet, cell=cell, value=value):
                target = self.book[sheet][cell]
                previous, target.value = target.value, value
                self.parity(False)
                target.value = previous
        self.book["班级"]["K2"] = None
        self.book["走班教学班"]["E2"] = None
        self.parity(True)
        self.assertNotIn("合计", validate(self.file)["stats"]["walk_review"][1])

    def test_walk_export_audit(self):
        p = load_excel_problem(ENGINE / "test_input_walk/留班与并入.xlsx",
                               hard_limits={"solver":{"num_plans":1, "min_plans":1}})
        check(p)
        plans, _, _ = solve_plans(build_model(p))
        self.assertEqual(len(plans), 1)
        out = self.file.parent / "result.xlsx"
        write_xlsx(out, plans, p)
        assigns = {"方案1": plans[0].assign}
        errors = []
        check_walk_sheets(out, errors, p, assigns)
        self.assertFalse(errors)
        with out.open("rb") as stream:
            book = load_workbook(stream)
        self.addCleanup(book.close)
        sheet = book["走班表1"]
        for address, value in [("A2", "G2"), ("E2", 9), ("G2", "其他教师"),
                               ("H2", None), ("I2", "C04")]:
            with self.subTest(address=address):
                previous = sheet[address].value
                sheet[address].value = value
                book.save(out)
                sheet[address].value = previous
                errors = []
                check_walk_sheets(out, errors, p, assigns)
                self.assertTrue(errors)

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

    def test_review_mixed_formats_and_conflicts(self):
        rule = {"type": "teacher_unavailable", "teacher": "T01", "days": [1], "periods": [6, 8]}
        text = json.dumps({"constraints": [rule]}) + '\n```json\n' + json.dumps({
            "constraints": [{"type": "teacher_max_classes", "teacher": "T01", "max": 2}]
        }) + '\n```\nT01教C01语文'
        p = self.parity(True, text=text)
        self.assertEqual(p.req_coverage["ok"], 3)
        self.assertTrue(any("第6、8节" in s for s in p.req_coverage["understood"]))
        for broken in ('{"constraints": [', '{"constraints":[]}', 'T01教C01语文，周四不上课',
                       json.dumps({"constraints": [dict(rule, period=1)]})):
            p = self.parity(True, text=broken)
            self.assertGreater(p.req_coverage["bad"], 0)
        self.parity(False, text="T01教C01语文\nT02教C01语文")
        self.book["任课安排"].append(["T02", "C01", "语文"])
        self.parity(False, text="T01教C01语文")

    def test_class_overrides(self):
        cls = self.book["班级"]
        cls["F1"], cls["F2"] = "心理课时", "双周"
        self.parity(False)
        self.book["课时标准"].append(["心理", 0, 0])
        cls["G1"], cls["G3"] = "通用课时", 1
        self.book["课时标准"].append(["通用技术", 0, 0])
        p = self.parity(True)
        self.assertEqual(p.classes[0].alternating, {"心理":"双"})
        self.assertEqual([c.class_id for c in p.courses if c.subject == "通用技术"], ["C02"])
        for invalid in (-1, 0.5, "双双"):
            cls["G3"] = invalid
            self.parity(False)
        cls["G1"], cls["G3"] = "语文课时", "单"
        self.parity(False)

    def test_fixed_walk_and_alternating_export(self):
        cls = self.book["班级"]
        cls["F1"], cls["F2"], cls["F3"] = "心理课时", "单", "双"
        self.book["课时标准"].append(["心理", 0, 0])
        rule = {"type":"class_fixed_subject","class":"C01","day":4,"period":8,"subject":"艺术"}
        text = json.dumps({"constraints":[rule]})
        self.parity(False, text=text)
        cls["G1"], cls["G2"] = "校本课时", 0
        ws = self.book["走班时间"]
        ws["E1"] = "固定时段"
        ws.append(["W1", 4, 1, "C01,C02", "周二6、周三6、周四2、周五7"])
        self.book["走班教学班"].append(["G1","W1","化学","C01",18,"R1","T08"])
        self.book["走班教学班"].append([None,None,None,"C02",19])
        self.book["走班教学班"].append(["G2","W1","地理","C01",8,"R2","T12"])
        limits = {"solver":{"workers":2,"num_plans":1,"min_plans":1,"max_time_seconds":10}}
        p = self.parity(True, limits, text)
        plans, _, _ = solve_plans(build_model(p))
        self.assertEqual(len(plans), 1)
        plan = plans[0]
        self.assertFalse(check_plan(p, plan))
        self.assertEqual(plan.grid["C01",4,8], "艺术")
        self.assertEqual(plan.grid["C02",4,8], "校本课")
        self.assertEqual(sorted(plan.walk_at["W1"]), [(2,6),(3,6),(4,2),(5,7)])
        out = self.file.parent / "result.xlsx"
        write_xlsx(out, plans, p)
        wb = load_workbook(out)
        cells = [v for row in wb["方案1"].values for v in row]
        self.assertEqual(cells.count("体育活动"), 5 * 4)
        self.assertIn("心理（单）\n自习（双）", cells)
        self.assertIn("心理（双）\n自习（单）", cells)
        self.assertEqual(cells.count("化学 → R1\n地理 → R2"), 4)
        wb.close()
        g = load_result_grids(out, p.classes, p.config.periods())["方案1"]
        self.assertEqual(sum(v == "心理" for v in g.values()), 2)
        plan.walk_at["W1"].pop()
        self.assertTrue(check_plan(p, plan))
        for bad in ("周二6、周三6", "周二6、周三6、周四8、周五7", "周二6、周三6、周四2、周五9"):
            ws["E2"] = bad
            self.parity(False, limits, text)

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
