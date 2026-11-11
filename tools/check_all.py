"""Gate 0 统一验收入口：check + 五套测试按文档顺序串行执行。

用法: python tools/check_all.py [--json out.json]
退出码: 0 = 全部通过；1 = 有失败；2 = 环境或文件缺失
"""
import json
import os
import platform
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
FW = ROOT / "01_框架"
ENGINE = FW / "pheromone_engine.py"
SUITES = ["test_txn.py", "test_draft.py", "test_regression.py",
          "test_cli_contract.py", "test_from_pick.py", "test_feedback_contract.py",
          "test_route_status.py", "test_undo_feedback.py",
          "test_feedback_auto_contract.py", "test_settle_event_contract.py",
          "test_autolog_e2e.py", "test_gate_judge.py",
          "test_real_result_chain.py", "test_task_runner.py",
          "test_tool_status.py", "test_eval_tasks.py",
          "test_route_causality.py", "test_run_outcome.py"]
EXPECTED = {"test_txn.py": 14, "test_draft.py": 19, "test_regression.py": 38,
            "test_cli_contract.py": 20, "test_from_pick.py": 27,
            "test_feedback_contract.py": 48, "test_route_status.py": 24,
            "test_undo_feedback.py": 31, "test_feedback_auto_contract.py": 17,
            "test_settle_event_contract.py": 18, "test_autolog_e2e.py": 39,
            "test_gate_judge.py": 29, "test_real_result_chain.py": 17,
            "test_task_runner.py": 42, "test_tool_status.py": 18,
            "test_eval_tasks.py": 52,
            "test_route_causality.py": 16, "test_run_outcome.py": 19}
def purge_pycache():
    # 测试运行会留 __pycache__，不清掉就会变成敏感项扫描的假命中
    removed = 0
    for d in ROOT.rglob("__pycache__"):
        if not d.is_dir():
            continue
        for f in d.iterdir():
            try:
                f.unlink()
            except OSError:
                pass
        try:
            d.rmdir()
            removed += 1
        except OSError:
            pass
    return removed


CHECK_KEYS = ["schema_version", "integrity_check", "节点", "边", "运行记录",
              "工具调用", "其中待外部执行", "已回填", "反馈溯源", "大小"]


def run(args, cwd, timeout=600):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    t0 = time.time()
    p = subprocess.run([sys.executable] + args, cwd=str(cwd), timeout=timeout,
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       env=env)
    return p.returncode, (p.stdout or "") + (p.stderr or ""), round(time.time() - t0, 2)


def parse_check(out):
    got = {}
    for line in out.splitlines():
        s = line.strip()
        for k in CHECK_KEYS:
            if s.startswith(k) and k not in got:
                got[k] = s.split(":", 1)[1].strip() if ":" in s else s
    return got


def count(out):
    p = len([l for l in out.splitlines() if l.strip().startswith("PASS")])
    f = len([l for l in out.splitlines() if l.strip().startswith("FAIL")])
    s = [l.strip() for l in out.splitlines()
         if l.strip().startswith("SKIP") or l.strip().startswith("跳过")]
    m = re.search(r"通过\s*[:：]?\s*(\d+)", out)
    n = re.search(r"失败\s*[:：]?\s*(\d+)", out)
    if p == 0 and m:
        p = int(m.group(1))
    if f == 0 and n:
        f = int(n.group(1))
    # 解析不出通过数就是解析失败，绝不静默按 0 再拿去比期望值
    parsed = p > 0 or f > 0 or bool(s) or m is not None
    return p, f, s, parsed


def judge(total_fail, total_skip, suite_problems,
          check_exit, integrity, git_ok, dirty, unparsed=0, missing=0):
    """三态判定：硬失败 -> FAIL，有跳过 -> SKIPPED，全绿 -> PASS。

    跳过永远不等于通过；SKIPPED 的退出码也不是 0。
    指标解析不到同样是硬失败：看不见的判据比红灯更危险。
    """
    hard_bad = (unparsed > 0 or missing > 0 or total_fail > 0 or suite_problems > 0
                or check_exit != 0 or integrity != "ok"
                or not git_ok or bool(dirty))
    if hard_bad:
        return "FAIL"
    if total_skip > 0:
        return "SKIPPED"
    return "PASS"


VERDICT_EXIT = {"PASS": 0, "FAIL": 1, "SKIPPED": 3}


def probe(path):
    """用门禁同一套 count/judge 只跑一个套件，专门证明跳过不会被判成通过。"""
    pth = Path(path).resolve()
    code, out, sec = run([str(pth)], pth.parent)
    p, fl, sk, parsed = count(out)
    if not parsed:
        flag = "UNPARSED"
    elif sk:
        flag = "SKIPPED"
    elif code == 0 and fl == 0:
        flag = "OK"
    else:
        flag = "MISMATCH"
    print(f"[probe] {pth.name} exit={code} pass={p} fail={fl} skip={len(sk)} -> {flag}")
    for line in sk[:10]:
        print(f"  {line}")
    verdict = judge(fl, len(sk), 0 if flag in ("OK", "SKIPPED") else 1, 0, "ok", True, [],
                    unparsed=0 if parsed else 1)
    print(f"[结论] {verdict}")
    return VERDICT_EXIT[verdict]


def main():
    if "--probe" in sys.argv:
        return probe(sys.argv[sys.argv.index("--probe") + 1])
    report = {"python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version,
              "platform": platform.platform(), "checks": [], "suites": []}
    if not ENGINE.exists():
        print(f"missing: {ENGINE}")
        return 2

    # 门禁自己不许往仓库里建库：check 固定跑在一次性临时库上
    sys.path.insert(0, str(FW))
    import pheromone_engine as pe
    with tempfile.TemporaryDirectory(prefix="gate-check-") as tmp:
        gate_db = Path(tmp) / "gate_check.db"
        factory = pe.Store(gate_db)
        factory.close()
        code, out, sec = run([str(ENGINE), "--db", str(gate_db), "check"], FW)
    ck = parse_check(out)
    missing = [k for k in CHECK_KEYS if k not in ck]
    report["checks"].append({"cmd": "pheromone_engine.py check", "exit": code,
                             "seconds": sec, "values": ck, "missing": missing})
    print(f"[check] exit={code} {sec}s")
    for k in CHECK_KEYS:
        print(f"  {k}: {ck.get(k, '(未输出)')}")
    if missing:
        print(f"[check] 指标解析不到 {len(missing)} 项：{'、'.join(missing)}"
              f" -> 判 FAIL（引擎输出与门禁解析对不上，不当作通过）")

    total_pass = total_fail = total_skip = total_unparsed = 0
    for name in SUITES:
        f = FW / name
        if not f.exists():
            print(f"missing suite: {f}")
            return 2
        code, out, sec = run([str(f)], FW)
        p, fl, sk, parsed = count(out)
        total_pass += p
        total_fail += fl
        total_skip += len(sk)
        exp = EXPECTED[name]
        # 跳过不是通过；解析不出通过数是解析失败，不是 0 分
        if not parsed:
            flag = "UNPARSED"
            total_unparsed += 1
        elif sk:
            flag = "SKIPPED"
        elif code == 0 and fl == 0 and p == exp:
            flag = "OK"
        else:
            flag = "MISMATCH"
        report["suites"].append({"suite": name, "exit": code, "pass": p, "fail": fl,
                                 "skipped": len(sk), "skip_reasons": sk,
                                 "expected": exp, "seconds": sec, "status": flag,
                                 "parsed": parsed})
        print(f"[{name}] exit={code} pass={p} fail={fl} skip={len(sk)} expected={exp} {sec}s -> {flag}")
        if flag == "UNPARSED":
            print("  解析不出通过数：该套件输出里既没有 PASS/FAIL 行，也没有「通过 N 项」总数")
        for line in sk[:10]:
            print(f"  {line}")
        if flag in ("MISMATCH", "UNPARSED"):
            tail = "\n".join([l for l in out.splitlines() if l.strip().startswith("FAIL")][:10])
            if tail:
                print("  " + tail.replace("\n", "\n  "))

    # 仓库可能落在可移动盘上，git 会判 dubious ownership。只给这一次调用放行，
    # 不改全局配置。读不到状态就判门禁失败，绝不当成「干净」——看不见的判据比红灯更危险。
    tree = subprocess.run(["git", "-c", f"safe.directory={ROOT.as_posix()}",
                           "status", "--porcelain", "--untracked-files=all"],
                          cwd=str(ROOT), capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    git_ok = tree.returncode == 0
    dirty = [l.strip() for l in (tree.stdout or "").splitlines() if l.strip()] if git_ok else []
    report["worktree_dirty"] = dirty
    report["worktree_checked"] = git_ok
    if not git_ok:
        why = ((tree.stderr or "").strip().splitlines() or ["未知原因"])[0]
        print(f"[worktree] 读不到 git 状态 -> FAIL：{why}")
    else:
        print(f"[worktree] {'clean' if not dirty else 'DIRTY: ' + ' | '.join(dirty)}")

    report["total_pass"] = total_pass
    report["total_fail"] = total_fail
    report["total_skip"] = total_skip
    report["total_unparsed"] = total_unparsed
    report["expected_total"] = sum(EXPECTED.values())
    # 跳过单独计，永远不进 total_pass；有跳过就不是 PASS
    ok = (total_fail == 0 and total_skip == 0 and total_unparsed == 0
          and all(s["exit"] == 0 for s in report["suites"])
          and all(s["status"] == "OK" for s in report["suites"])
          and report["checks"][0]["exit"] == 0 and ck.get("integrity_check") == "ok"
          and not missing and git_ok and not dirty)
    verdict = judge(total_fail, total_skip,
                    sum(1 for s in report["suites"]
                        if s["exit"] != 0 or s["status"] in ("MISMATCH", "UNPARSED")),
                    report["checks"][0]["exit"], ck.get("integrity_check"),
                    git_ok, dirty, unparsed=total_unparsed, missing=len(missing))
    report["verdict"] = verdict
    print(f"[合计] 通过 {total_pass} / 期望 {report['expected_total']} "
          f"/ 失败 {total_fail} / 跳过 {total_skip} / 解析失败 {total_unparsed}")
    if verdict == "SKIPPED":
        print(f"[结论] SKIPPED —— 有 {total_skip} 项跳过，跳过不算通过")
    else:
        print(f"[结论] {verdict}")

    purged = purge_pycache()
    print(f"[hygiene] __pycache__ 已清理 {purged} 处")

    if "--json" in sys.argv:
        dest = Path(sys.argv[sys.argv.index("--json") + 1]).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"report: {dest}")
    return VERDICT_EXIT[verdict]


if __name__ == "__main__":
    sys.exit(main())
