"""PILOT-LEARN-01 绿测：record_task_outcome 最小学习闭环。"""
import json
import shutil
import sqlite3
import tempfile
import sys
import unittest
from pathlib import Path

import pheromone_engine as pe

HERE = Path(__file__).resolve().parent
REPO = HERE.parent

# 试点库不进 Git：先找仓库内（本地开发），再找仓库外的试点证据区
_PILOT_CANDIDATES = [
    REPO / "06_试点" / "pilot_workspace.db",
    REPO.parent / "PILOT-LEARN-01" / "pilot_workspace.db",
]
PILOT_DB = next((q for q in _PILOT_CANDIDATES if q.exists()), None)
PILOT_DB_MISSING = (
    "试点库缺失，绿测无法运行。已找过："
    + "、".join(str(q) for q in _PILOT_CANDIDATES)
)


def _fresh_db(tmpdir: Path) -> Path:
    if PILOT_DB is None:
        raise unittest.SkipTest(PILOT_DB_MISSING)
    dst = tmpdir / "pilot.db"
    shutil.copy2(PILOT_DB, dst)
    return dst


class GreenTestRecordTaskOutcome(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pilot_green_"))
        self.db = _fresh_db(self.tmp)
        self.st = pe.Store(self.db)
        self.eng = pe.Engine(self.st, seed=7)
        self.run_id = self.eng.route("客户合同签完后怎么归档", k=3).run_id
        self.path = [int(x) for x in json.loads(
            self.st.get_run(self.run_id)["path"] or "[]")]

    def tearDown(self):
        self.st.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _w(self, nid):
        return self.st.get_node(nid)["pheromone"]

    # 1 run_id 必须存在
    def test_01_run_must_exist(self):
        with self.assertRaises(LookupError):
            self.eng.record_task_outcome(999999, "success", "user",
                                         evidence="x", used_ids=[self.path[0]])

    # 2 枚举校验
    def test_02_enum_validation(self):
        with self.assertRaises(ValueError):
            self.eng.record_task_outcome(self.run_id, "done", "user",
                                         evidence="x", used_ids=[self.path[0]])
        with self.assertRaises(ValueError):
            self.eng.record_task_outcome(self.run_id, "success", "boss",
                                         evidence="x", used_ids=[self.path[0]])

    # 3 success/failed 必须有 evidence
    def test_03_evidence_required(self):
        for oc in ("success", "failed"):
            with self.assertRaises(ValueError):
                self.eng.record_task_outcome(self.run_id, oc, "user",
                                             evidence="   ",
                                             used_ids=[self.path[0]])

    # 4 success/failed 必须有 used_ids
    def test_04_used_ids_required(self):
        for oc in ("success", "failed"):
            with self.assertRaises(ValueError):
                self.eng.record_task_outcome(self.run_id, oc, "user",
                                             evidence="证据")

    # 5 路径外 id 拒绝
    def test_05_outside_path_rejected(self):
        outside = [i for i in range(1, 500) if i not in self.path][:1]
        with self.assertRaises(ValueError):
            self.eng.record_task_outcome(self.run_id, "success", "user",
                                         evidence="证据", used_ids=outside)

    # 6 无 run_steps 时自动补最终检查点
    def test_06_auto_final_checkpoint(self):
        self.assertEqual(self.st.list_run_steps(self.run_id), [])
        res = self.eng.record_task_outcome(
            self.run_id, "success", "user", evidence="合同归档流程已按节点执行",
            used_ids=[self.path[0]])
        steps = self.st.list_run_steps(self.run_id)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["step_index"], 1)
        self.assertEqual(steps[0]["validation"], "success")
        self.assertEqual(res["final_step_id"], steps[0]["id"])

    # 6b failed/partial 检查点填 error
    def test_06b_failed_step_has_error(self):
        self.eng.record_task_outcome(self.run_id, "failed", "tool",
                                     evidence="归档接口 500", used_ids=[self.path[0]])
        steps = self.st.list_run_steps(self.run_id)
        self.assertEqual(steps[0]["validation"], "failed")
        self.assertTrue((steps[0].get("error") or "").strip())

    # 7/8 success=1.0 failed=0.0 且权重真变
    def test_07_success_raises_weight(self):
        nid = self.path[0]
        before = self._w(nid)
        res = self.eng.record_task_outcome(
            self.run_id, "success", "user", evidence="用户确认归档完成",
            used_ids=[nid])
        self.assertTrue(res["feedback_applied"])
        self.assertEqual(res["score"], 1.0)
        self.assertGreater(self._w(nid), before)
        self.assertEqual(res["before_weights"]["nodes"][str(nid)][0], before)
        self.assertEqual(res["after_weights"]["nodes"][str(nid)][0], self._w(nid))
        run = self.st.get_run(self.run_id)
        self.assertEqual(run["outcome"], "success")
        self.assertTrue(run["fed"])
        self.assertEqual(json.loads(run["used_ids"]), [nid])

    def test_08_failed_lowers_weight(self):
        nid = self.path[0]
        before = self._w(nid)
        res = self.eng.record_task_outcome(
            self.run_id, "failed", "tool", evidence="归档接口 500",
            used_ids=[nid])
        self.assertTrue(res["feedback_applied"])
        self.assertEqual(res["score"], 0.0)
        self.assertLess(self._w(nid), before)

    # 9/10 partial、unknown 只记结果不动权重
    def test_09_partial_no_weight_change(self):
        before = {n["id"]: n["pheromone"] for n in
                  (self.st.get_node(i) for i in self.path)}
        res = self.eng.record_task_outcome(
            self.run_id, "partial", "user", evidence="只归档了一半",
            used_ids=[self.path[0]])
        self.assertFalse(res["feedback_applied"])
        after = {n["id"]: n["pheromone"] for n in
                 (self.st.get_node(i) for i in self.path)}
        self.assertEqual(before, after)
        self.assertEqual(self.st.get_run(self.run_id)["outcome"], "partial")

    def test_10_unknown_no_weight_change(self):
        before = {n["id"]: n["pheromone"] for n in
                  (self.st.get_node(i) for i in self.path)}
        res = self.eng.record_task_outcome(self.run_id, "unknown", "none")
        self.assertFalse(res["feedback_applied"])
        after = {n["id"]: n["pheromone"] for n in
                 (self.st.get_node(i) for i in self.path)}
        self.assertEqual(before, after)

    # 11 已有非 unknown 结果拒绝重复落定
    def test_11_no_double_settle(self):
        self.eng.record_task_outcome(self.run_id, "success", "user",
                                     evidence="完成", used_ids=[self.path[0]])
        with self.assertRaises(ValueError):
            self.eng.record_task_outcome(self.run_id, "failed", "user",
                                         evidence="又失败了",
                                         used_ids=[self.path[0]])

    # 12 已反馈拒绝重复加权
    def test_12_no_double_feedback(self):
        self.eng.record_task_outcome(self.run_id, "success", "user",
                                     evidence="完成", used_ids=[self.path[0]])
        self.assertTrue(self.st.get_run(self.run_id)["fed"])
        with self.assertRaises(Exception):
            self.eng.record_feedback(self.run_id, 1.0,
                                     used_ids=[self.path[0]], strict=True)

    # 13 事务性：中途失败整体回滚
    def test_13_rollback_on_failure(self):
        nid = self.path[0]
        before = self._w(nid)
        orig = self.eng.record_feedback

        def boom(*a, **kw):
            raise RuntimeError("注入失败")

        self.eng.record_feedback = boom
        with self.assertRaises(RuntimeError):
            self.eng.record_task_outcome(self.run_id, "success", "user",
                                         evidence="完成", used_ids=[nid])
        self.eng.record_feedback = orig
        self.assertEqual(self._w(nid), before)
        run = self.st.get_run(self.run_id)
        self.assertEqual(run["outcome"], "unknown")
        self.assertFalse(run["fed"])
        self.assertEqual(self.st.list_run_steps(self.run_id), [])

    # 14 返回字段齐全
    def test_14_return_shape(self):
        res = self.eng.record_task_outcome(
            self.run_id, "success", "user", evidence="完成",
            used_ids=[self.path[0]], duration_ms=1234, corrections=0)
        for key in ("run_id", "outcome", "verified_by", "feedback_applied",
                    "before_weights", "after_weights", "event_ids"):
            self.assertIn(key, res)
        self.assertTrue(res["event_ids"])
        self.assertEqual(res["run_id"], self.run_id)
        self.assertEqual(self.st.get_run(self.run_id)["duration_ms"], 1234)

    # 撤销恢复
    def test_15_undo_restores_weights(self):
        nid = self.path[0]
        before = self._w(nid)
        self.eng.record_task_outcome(self.run_id, "success", "user",
                                     evidence="完成", used_ids=[nid])
        self.assertGreater(self._w(nid), before)
        out = self.eng.undo_feedback(self.run_id)
        self.assertTrue(out["ok"])
        self.assertAlmostEqual(self._w(nid), before, places=9)

    # 事件留痕
    def test_16_events_traced(self):
        res = self.eng.record_task_outcome(
            self.run_id, "success", "user", evidence="完成",
            used_ids=[self.path[0]])
        kinds = {e["kind"] for e in self.st.list_events(self.run_id)}
        self.assertIn("run_outcome", kinds)
        self.assertTrue(all(isinstance(i, int) for i in res["event_ids"]))


if __name__ == "__main__":
    import unittest as _ut

    _suite = _ut.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    _res = _ut.TextTestRunner(verbosity=0).run(_suite)
    _ok = _res.testsRun - len(_res.failures) - len(_res.errors)
    for _t, _ in _res.failures:
        print(f"FAIL | {_t.id().split('.')[-1]} | 断言失败")
    for _t, _tb in _res.errors:
        print(f"FAIL | {_t.id().split('.')[-1]} | {_tb.strip().splitlines()[-1][:160]}")
    print(f"通过 {_ok} 项 / 失败 {len(_res.failures) + len(_res.errors)} 项")
    raise SystemExit(0 if _res.wasSuccessful() else 1)
