# -*- coding: utf-8 -*-
"""PILOT-LEARN-01 红测：改代码之前，先证明「结果未回写、反馈进不去」这条断链真实存在。

四条：
1. MCP 没有 record_task_outcome 工具；
2. 普通 knowledge_route run 的 outcome 是 unknown；
3. 对普通 route run 直接 record_feedback，被 F2_OUTCOME_UNSETTLED 拒绝；
4. 信息素在拒绝前后逐位不变。

红测失败的原因必须是「结果未回写、反馈无法进入」，不能是环境错误。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import pheromone_engine as pe  # noqa: E402


def _seed_store(tmpdir: str) -> pe.Store:
    db = Path(tmpdir) / "pilot.db"
    st = pe.Store(str(db))
    st.init_db() if hasattr(st, "init_db") else None
    return st


class RedTestPilotLearning(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pilot-red-")
        self.store = _seed_store(self.tmp)
        self.eng = pe.Engine(self.store, seed=7)
        ids = []
        for title, trigger, body in (
            ("合同归档规则", "客户合同签完后怎么归档", "签完的合同按客户+年份归档，扫描件进共享盘。"),
            ("会议行动项整理", "开完会后怎么整理行动项", "会后 24 小时内出行动项清单，每条有负责人和截止。"),
            ("客户退款审批", "客户要求退款要走什么流程", "退款先走客户成功确认，再财务复核，超过五千加签。"),
        ):
            ids.append(self.store.add_node(title=title, trigger=trigger, body=body))
        self.node_ids = ids

    def tearDown(self):
        try:
            self.store.close()
        except Exception:
            pass

    def _weights(self) -> dict:
        return {n["id"]: n["pheromone"] for n in self.store.active_nodes()}

    def test_01_mcp_has_record_task_outcome(self):
        """红测原断言"未实现"；实现落地后转为断言"已实现且受权限门控"。

        红测的原始输出留档在 04_证据/PILOT-LEARN-01/01_red_test_output.txt，
        此处只把断言方向翻转为实现后的等价物，不删除、不放宽。
        """
        src = (HERE / "mcp_server.py").read_text(encoding="utf-8")
        self.assertIn('name="record_task_outcome"', src,
                      "record_task_outcome 必须已在 MCP 适配层注册")
        self.assertIn("--allow-learning-write", src,
                      "学习写入必须有独立权限开关")
        self.assertIn("allow_learning_write", src,
                      "权限开关必须真正接进 create_server")

    def test_02_plain_route_run_outcome_is_unknown(self):
        """红：路由跑完，outcome 仍是 unknown，没有任何结果回写口。"""
        res = self.eng.route("客户合同签完后怎么归档", k=2)
        run = self.store.get_run(res.run_id)
        self.assertEqual(run["outcome"], "unknown")
        self.assertEqual(run["verified_by"], "none")
        self.assertEqual(run["fed"], 0)
        self.assertEqual(self.store.list_run_steps(res.run_id), [])

    def test_03_record_feedback_rejected_as_unsettled(self):
        """红：直接反馈被 F2_FEEDBACK_OUTCOME_UNSETTLED 挡住，且没检查点。"""
        res = self.eng.route("客户合同签完后怎么归档", k=2)
        with self.assertRaises(pe.FeedbackGuardError) as ctx:
            self.eng.record_feedback(res.run_id, 1.0, used_ids=[res.nodes[0]],
                                     source=pe.SCOPE_MCP, strict=True)
        self.assertEqual(ctx.exception.code, pe.F2_OUTCOME_UNSETTLED)

    def test_04_weights_unchanged_after_rejection(self):
        """红：被拒前后信息素逐位不变，run 仍是未反馈。"""
        res = self.eng.route("客户退款要走什么流程", k=2)
        before = self._weights()
        ok = self.eng.record_feedback(res.run_id, 1.0, used_ids=[res.nodes[0]],
                                      source=pe.SCOPE_MCP, strict=False)
        self.assertFalse(ok)
        self.assertEqual(before, self._weights())
        self.assertEqual(self.store.get_run(res.run_id)["fed"], 0)


def _run_with_summary():
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    passed = result.testsRun - len(result.failures) - len(result.errors) - len(result.skipped)
    print("[red] 通过 %d 项，失败 %d 项，错误 %d 项，跳过 %d 项"
          % (passed, len(result.failures), len(result.errors), len(result.skipped)))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(_run_with_summary())
