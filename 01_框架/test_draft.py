"""P1(9) 草稿治理回归测试：隔离 / 来源检查 / 审批 / 驳回 / 撤销 / 合并。

用临时库跑，绝不碰主库。用法：
    python test_draft.py
"""
import os
import subprocess
import sys
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.join(HERE, "pheromone_engine.py")
sys.path.insert(0, HERE)

import pheromone_engine as m  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def cli(db, *args):
    r = subprocess.run([sys.executable, ENGINE, "--db", db, *args],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def fresh(tmp):
    db = os.path.join(tmp, f"t{len(os.listdir(tmp))}.db")
    return db


def main():
    tmp = tempfile.mkdtemp(prefix="drafttest_")

    # 1 来源检查：没有 origin 必须拒绝，且不得落草稿
    db = fresh(tmp)
    code, out = cli(db, "grow", "测试节点A", "什么时候用A")
    st = m.Store(db)
    check("无 origin 被拒(退出码 2)", code == 2, f"exit={code}")
    check("无 origin 不落草稿", len(st.list_drafts("all")) == 0)
    check("无 origin 不碰节点池", len(st.all_nodes()) == 0)
    st.close()

    # 2 正常生成草稿：只进隔离区
    code, out = cli(db, "grow", "测试节点A", "什么时候用A",
                    "--body", "正文A", "--origin", "run#1 用户原话")
    st = m.Store(db)
    drafts = st.list_drafts("all")
    check("带 origin 生成草稿", code == 0 and len(drafts) == 1, f"exit={code} n={len(drafts)}")
    check("草稿状态 pending", drafts and drafts[0]["status"] == "pending")
    check("草稿未入节点池", len(st.all_nodes()) == 0, f"nodes={len(st.all_nodes())}")
    did = drafts[0]["id"]
    st.close()

    # 3 审批才入池
    code, out = cli(db, "approve", str(did))
    st = m.Store(db)
    nodes = st.all_nodes()
    d = st.get_draft(did)
    check("审批后新建节点", code == 0 and len(nodes) == 1, f"exit={code} n={len(nodes)}")
    check("审批留痕 created", d["status"] == "approved" and d["action"] == "created")
    check("正文不丢", nodes and nodes[0]["body"] == "正文A", nodes[0]["body"] if nodes else "")
    nid = nodes[0]["id"] if nodes else None

    # 4 重复审批必须拒
    code, out = cli(db, "approve", str(did))
    check("重复审批被拒", code == 1, f"exit={code}")

    # 5 撤销：新建的节点变 dead，草稿 rolled_back
    code, out = cli(db, "undo", str(did))
    node = st.get_node(nid)
    d = st.get_draft(did)
    check("撤销后可回滚", code == 0 and d["status"] == "rolled_back", f"exit={code}")
    check("撤销后节点下线", node and node["status"] == "dead", node["status"] if node else "")
    st.close()

    # 6 驳回：pending 才能驳，驳回后不可审批
    db2 = fresh(tmp)
    cli(db2, "grow", "测试节点B", "什么时候用B", "--origin", "doc x.md")
    st = m.Store(db2)
    did2 = st.list_drafts()[0]["id"]
    st.close()
    code, _ = cli(db2, "reject", str(did2), "--reason", "重复知识")
    st = m.Store(db2)
    d = st.get_draft(did2)
    check("驳回成功并记原因", code == 0 and d["status"] == "rejected" and d["reason"], d["reason"])
    st.close()
    code, _ = cli(db2, "approve", str(did2))
    check("已驳回不可审批", code == 1, f"exit={code}")

    # 7 相似合并：草稿命中已有节点则建议合并，审批时合并且不丢字段
    db3 = fresh(tmp)
    cli(db3, "add", "采购前的价格核查", "买东西前先查历史价", "--body", "原始正文")
    st = m.Store(db3)
    base = st.all_nodes()[0]["id"]
    st.close()
    code, out = cli(db3, "grow", "采购前的价格核查（补充）", "买东西前先查历史价",
                    "--body", "补充正文", "--origin", "run#9 复盘")
    st = m.Store(db3)
    d = st.list_drafts()[0]
    check("相似命中给出合并建议", d["merge_target"] == base,
          f"target={d['merge_target']} base={base} sim={d['sim']:.3f}")
    st.close()
    code, _ = cli(db3, "approve", str(d["id"]))
    st = m.Store(db3)
    node = st.get_node(base)
    d = st.get_draft(d["id"])
    check("审批执行合并", code == 0 and d["action"] == "merged" and d["node_id"] == base,
          f"action={d['action']}")
    check("合并保留原正文", bool(node["body"]), node["body"][:20])
    check("合并未新增节点", len(st.all_nodes()) == 1, f"nodes={len(st.all_nodes())}")
    st.close()

    # 8 force_new 覆盖合并建议
    db4 = fresh(tmp)
    cli(db4, "add", "价格核查", "查历史价", "--body", "x")
    cli(db4, "grow", "价格核查", "查历史价", "--origin", "dup")
    st = m.Store(db4)
    did4 = st.list_drafts()[0]["id"]
    st.close()
    code, _ = cli(db4, "approve", str(did4), "--force-new")
    st = m.Store(db4)
    check("--force-new 强制新建", code == 0 and len(st.all_nodes()) == 2,
          f"nodes={len(st.all_nodes())}")
    st.close()

    print("\n" + "=" * 60)
    print(f"通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
