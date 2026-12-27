"""Gate 0 统一验收入口：check + 五套测试按文档顺序串行执行。

用法: python tools/check_all.py [--json out.json]
退出码: 0 = 全部通过；1 = 有失败；2 = 环境或文件缺失
"""
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# 门禁主进程 import 引擎也不许写 .pyc，否则工作树被 __pycache__ 污染、跑完又得清理
sys.dont_write_bytecode = True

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
          "test_route_causality.py", "test_run_outcome.py",
          "test_run_steps.py", "test_gate_hygiene.py",
          "test_credit_assignment.py", "test_feedback_simulation.py",
          "test_production_reachability.py", "test_real_task_capture.py",
          "test_feedback_mechanism.py", "test_small_candidates.py",
          "test_selftest_safety.py",
          "test_pilot_learning_red.py", "test_pilot_learning_green.py",
          "test_negative_feedback_ui.py", "test_task_card_ledger.py",
          "test_schema_migrate_contract.py", "test_attribution_ledger.py",
          "test_attribution_ledger_contract.py", "test_node_creation.py",
          "test_path_reuse.py", "test_path_compress.py",
          "test_hardening_detail.py", "test_hardening_governance.py",
          "test_hardening_fingerprint.py", "test_hardening_e2e.py",
          "test_switch_gate.py", "test_6b_switch_matrix.py",
          "test_6b_confirm_concurrency.py", "test_6b_rollback.py",
          "test_6b_mcp_session.py", "test_6b_compress_boundary.py",
          "test_6b_growth_baseline.py", "test_6b_learning_write_gate.py",
          "test_auto_learn_switch.py", "test_auto_learn_switch_wiring.py",
          "test_auto_learn_s1.py", "test_auto_learn_s2.py",
          "test_auto_learn_s3.py", "test_auto_learn_control.py"]
EXPECTED = {"test_txn.py": 14, "test_draft.py": 19, "test_regression.py": 38,
            "test_cli_contract.py": 70, "test_from_pick.py": 27,
            "test_feedback_contract.py": 48, "test_route_status.py": 24,
            "test_undo_feedback.py": 31, "test_feedback_auto_contract.py": 17,
            "test_settle_event_contract.py": 18, "test_autolog_e2e.py": 39,
            "test_gate_judge.py": 29, "test_real_result_chain.py": 17,
            "test_task_runner.py": 52, "test_tool_status.py": 18,
            "test_eval_tasks.py": 52,
            "test_route_causality.py": 22, "test_run_outcome.py": 19,
            "test_run_steps.py": 24, "test_gate_hygiene.py": 60,
            "test_credit_assignment.py": 46,
            "test_feedback_simulation.py": 54,
            "test_production_reachability.py": 9,
            "test_real_task_capture.py": 63,
            "test_feedback_mechanism.py": 7,
            "test_small_candidates.py": 20,
            "test_selftest_safety.py": 38,
            "test_pilot_learning_red.py": 4,
            "test_pilot_learning_green.py": 17,
            "test_negative_feedback_ui.py": 21,
            "test_task_card_ledger.py": 50,
            "test_schema_migrate_contract.py": 8,
            "test_attribution_ledger.py": 33,
            "test_attribution_ledger_contract.py": 9,
            "test_node_creation.py": 49, "test_path_reuse.py": 26,
            "test_path_compress.py": 36,
            "test_hardening_detail.py": 9, "test_hardening_governance.py": 4,
            "test_hardening_fingerprint.py": 6, "test_hardening_e2e.py": 8,
            "test_switch_gate.py": 17, "test_6b_switch_matrix.py": 26,
            "test_6b_confirm_concurrency.py": 16, "test_6b_rollback.py": 14,
            "test_6b_mcp_session.py": 39, "test_6b_compress_boundary.py": 7,
            "test_6b_growth_baseline.py": 9, "test_6b_learning_write_gate.py": 22,
            "test_auto_learn_switch.py": 6,
            "test_auto_learn_switch_wiring.py": 30,
            "test_auto_learn_s1.py": 29,
            "test_auto_learn_s2.py": 19,
            "test_auto_learn_s3.py": 8,
            "test_auto_learn_control.py": 24}

# 预注册协议冻结后的指纹：结果一旦落盘，协议即只读；改一个字门禁当场红
PROTOCOL_SHA256 = "a40c6855a00f2f801a7031e63ef338b8bc5885f33a1764910089f6ee0ec8b128"
PROTOCOL_PATH = ROOT / "05_运行数据" / "P3-02B_protocol_frozen.json"

# 字节码缓存是测试运行的必然产物：不清会让敏感项扫描假命中，
# 但清掉又要留下证据——先记进 test-created，再清，报告里两边都留着。
EXCLUDE_RULES = [("__pycache__", "解释器字节码缓存，测试运行的必然产物，记录后清理")]


# 磁盘上叫 test_*.py 却不是套件的，必须在这里写明理由，不能靠放宽扫描规则绕开
NOT_SUITES = {"test_fixtures.py": "共用夹具模块，被其他套件 import，本身没有 main 入口"}


def discover_suites(fw=None):
    """磁盘上真实存在的测试文件。手写清单漏一个，门禁就静默少跑一套。"""
    return sorted(p.name for p in Path(fw or FW).glob("test_*.py"))


def unregistered(discovered, declared, not_suites=None):
    skip = set((NOT_SUITES if not_suites is None else not_suites).keys())
    return sorted(set(discovered) - set(declared) - skip)


def stale_entries(registered, discovered):
    """清单里写了、磁盘上却没有：清单自己在撒谎，同样不能放过。"""
    return sorted(set(registered) - set(discovered))


def exclude_reason(path, rules=None):
    segs = path.replace("\\", "/").split("/")
    for pat, why in (rules or EXCLUDE_RULES):
        if pat in segs:
            return why
    return ""


def hygiene_split(created, rules=None):
    """created 里哪些算测试污染源码树，哪些是有理由的排除项。"""
    bad, kept = [], []
    for p in created:
        why = exclude_reason(p, rules)
        if why:
            kept.append({"path": p, "why": why})
        else:
            bad.append(p)
    return sorted(bad), kept


def tree_snapshot(root=None):
    """(条目, 错误)。条目是 [(状态, 路径)]；-z 取原样路径，不吃中文转义。

    --ignored=matching 让被 .gitignore 忽略的新文件也进快照（状态 !!），
    否则测试留下 .tmp / 缓存会被门禁漏报成 clean。
    """
    base = Path(root or ROOT)
    r = subprocess.run(["git", "-c", f"safe.directory={base.as_posix()}",
                        "status", "--porcelain", "-z", "--untracked-files=all",
                        "--ignored=matching"],
                       cwd=str(base), capture_output=True)
    if r.returncode != 0:
        err = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        return None, (err[0] if err else "未知原因")
    items, skip = [], False
    for entry in [x for x in r.stdout.decode("utf-8", "replace").split("\0") if x]:
        if skip:  # rename/copy 条目多带一个源路径，不当新增
            skip = False
            continue
        status, path = entry[:2], entry[3:]
        if path == ".git" or path.startswith(".git/"):
            continue  # .git 内部不是工作树，不扫描
        items.append((status, path))
        if "R" in status or "C" in status:
            skip = True
    return items, ""


def split_snapshot(before, after):
    """两张快照一比：本来就脏的、测试新弄的、测试删掉的。"""
    b = [p for _s, p in before]
    a = [p for _s, p in after]
    return sorted(set(b)), sorted(set(a) - set(b)), sorted(set(b) - set(a))


def split_pre_existing_ignored(base_items):
    """跑前快照里，ignored(!!) 是用户环境、不是测试造成的，单独拆出不冤枉测试；
    其余（tracked 修改 + untracked）才是真正跑前就脏。"""
    ignored = sorted(p for s, p in base_items if s == "!!")
    rest = sorted(p for s, p in base_items if s != "!!")
    return rest, ignored


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def fs_manifest(root=None):
    """(清单, 错误)。清单是 {相对路径: {type,size,mtime_ns,sha256}}。

    Git 对「已经存在的 ignored 目录」只报目录名（!! cache/），不展开内部，
    所以光靠 git status 看不见测试往 ignored 目录里新写/改写的文件。
    这里直接走文件系统，把每个文件（含 ignored 目录内部）都记下来，
    跑前跑后一比就能发现新增、同大小改写、删除。
    """
    base = Path(root or ROOT).resolve()
    if not base.is_dir():
        return None, f"目录不存在: {base}"
    sys_tmp = Path(tempfile.gettempdir()).resolve()
    manifest = {}
    for dirpath, dirnames, filenames in os.walk(str(base)):
        cur = Path(dirpath)
        # .git 内部不是工作树；系统临时目录本身不在 root 内，但防御性跳过。
        dirnames[:] = [d for d in dirnames
                       if d != ".git"
                       and (cur / d).resolve() != sys_tmp]
        for name in filenames:
            if name.endswith(("-shm", "-wal", "-journal")):
                continue  # SQLite 打开库时的 WAL/journal 副产物，运行必然产物
            fp = cur / name
            rel = fp.relative_to(base).as_posix()
            try:
                st = fp.stat()
            except OSError:
                continue
            manifest[rel] = {"type": "file", "size": st.st_size,
                             "mtime_ns": st.st_mtime_ns, "sha256": _sha256(fp)}
        for name in dirnames:
            fp = cur / name
            rel = fp.relative_to(base).as_posix()
            try:
                st = fp.stat()
            except OSError:
                continue
            manifest[rel] = {"type": "directory", "size": 0,
                             "mtime_ns": st.st_mtime_ns, "sha256": ""}
    return manifest, ""


def diff_manifest(before, after):
    """两张文件系统清单一比：新增、修改、删除。修改靠 sha256，同大小改写也发现。"""
    b = set((before or {}).keys())
    a = set((after or {}).keys())
    added = sorted(a - b)
    removed = sorted(b - a)
    modified = []
    for k in sorted(b & a):
        if before[k].get("type") != after[k].get("type"):
            modified.append(k)
            continue
        if before[k].get("sha256") != after[k].get("sha256"):
            modified.append(k)
    return added, modified, removed


def compare_reports(r1, r2):
    """同一提交跑两次：耗时可以不同，结论与计数必须一模一样。"""
    diffs = []
    for k in ("verdict", "total_pass", "total_fail", "total_skip",
              "total_unparsed", "expected_total"):
        if r1.get(k) != r2.get(k):
            diffs.append(f"{k}: {r1.get(k)} != {r2.get(k)}")
    s1 = {s.get("suite"): s.get("pass") for s in r1.get("suites", [])}
    s2 = {s.get("suite"): s.get("pass") for s in r2.get("suites", [])}
    if s1 != s2:
        diffs.append("套件逐项通过数不同")
    return diffs


def compare_cli(paths):
    """两次门禁报告的对比入口：结论与逐项计数必须一致。"""
    if len(paths) < 2:
        print("用法：check_all.py --compare A.json B.json")
        return 2
    try:
        r1 = json.loads(Path(paths[0]).read_text(encoding="utf-8"))
        r2 = json.loads(Path(paths[1]).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        # 读不到或不是 JSON：不能判成「一致」，也不能判成「不一致」
        print(f"[compare] 读不到报告 -> FAIL：{e}")
        return 2
    diffs = compare_reports(r1, r2)
    print(f"[compare] {Path(paths[0]).name} vs {Path(paths[1]).name}")
    for d in diffs:
        print("  " + d)
    print(f"[compare] {len(diffs)} 处不同")
    return 0 if not diffs else 1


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
    env["PYTHONDONTWRITEBYTECODE"] = "1"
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
          check_exit, integrity, git_ok, dirty, unparsed=0, missing=0, blocked=None):
    """四态判定：环境阻塞 -> BLOCKED，硬失败 -> FAIL，有跳过 -> SKIPPED，全绿 -> PASS。

    跳过永远不等于通过；SKIPPED 的退出码也不是 0。
    指标解析不到同样是硬失败：看不见的判据比红灯更危险。
    环境阻塞既不冒充代码失败（FAIL），也不冒充 PASS，单独给退出码 4。
    """
    if blocked:
        return "BLOCKED"
    hard_bad = (unparsed > 0 or missing > 0 or total_fail > 0 or suite_problems > 0
                or check_exit != 0 or integrity != "ok"
                or not git_ok or bool(dirty))
    if hard_bad:
        return "FAIL"
    if total_skip > 0:
        return "SKIPPED"
    return "PASS"


VERDICT_EXIT = {"PASS": 0, "FAIL": 1, "SKIPPED": 3, "BLOCKED": 4}


def write_report(report):
    """--json 给路径就落盘：BLOCKED 与正常收尾共用同一出口，写法只有一处。"""
    if "--json" not in sys.argv:
        return
    dest = Path(sys.argv[sys.argv.index("--json") + 1]).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"report: {dest}")


def probe_environment(tmp_dir=None):
    """环境能力探针：环境缺东西就报 BLOCKED，不许混成代码失败。

    返回 (checks, reasons)：checks 逐项记录能力与细节，reasons 只装【阻塞级】缺口。
    tmp_dir 显式给定时只验那个目录（测试造只读/不可写场景用）。
    """
    checks, reasons = [], []

    def add(name, ok, detail, blocking=False):
        checks.append({"name": name, "ok": bool(ok), "detail": str(detail)})
        if not ok and blocking:
            reasons.append(f"{name}：{detail}")

    add("python", sys.version_info >= (3, 9), sys.version.split()[0])
    add("sqlite", True, sqlite3.sqlite_version)
    add("engine", ENGINE.exists(), str(ENGINE), blocking=True)
    add("git", shutil.which("git") is not None,
        shutil.which("git") or "未找到 git", blocking=True)

    base = Path(tmp_dir) if tmp_dir else Path(tempfile.gettempdir())
    probe_file = base / f".env_probe_{os.getpid()}"
    try:
        base.mkdir(parents=True, exist_ok=True)
        probe_file.write_text("probe", encoding="utf-8")
        probe_file.unlink()
        add("temp_writable", True, str(base), blocking=True)
    except OSError as exc:
        add("temp_writable", False, f"{base}（{exc.__class__.__name__}）", blocking=True)
    finally:
        if probe_file.exists():
            try:
                probe_file.unlink()
            except OSError:
                pass
    return checks, reasons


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
    if "--compare" in sys.argv:
        return compare_cli(sys.argv[sys.argv.index("--compare") + 1:])
    report = {"python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version,
              "platform": platform.platform(), "checks": [], "suites": []}
    if not ENGINE.exists():
        print(f"missing: {ENGINE}")
        return 2

    # 环境能力先探：缺的是环境就报 BLOCKED，不许混成代码失败，更不许混成 PASS
    env_checks, env_reasons = probe_environment()
    report["env_checks"] = env_checks
    report["env_blocked"] = env_reasons
    print(f"[env] 能力 {len(env_checks)} 项，阻塞 {len(env_reasons)} 项"
          + ("：" + "、".join(env_reasons) if env_reasons else "（正常）"))
    if env_reasons:
        report["verdict"] = "BLOCKED"
        print("[结论] BLOCKED —— 环境阻塞，不是代码失败，也不冒充 PASS")
        write_report(report)
        return VERDICT_EXIT["BLOCKED"]

    # 跑测试前先照一张工作树基线：跑完后才分得清「本来就脏」和「测试弄脏」
    base_items, base_err = tree_snapshot()
    base_manifest, base_manifest_err = fs_manifest()
    report["worktree_baseline"] = None if base_items is None else len(base_items)
    if base_items is None:
        print(f"[worktree] 跑前读不到 git 状态 -> FAIL：{base_err}")
    else:
        print(f"[worktree] 跑前基线 {len(base_items)} 条"
              + ("（pre-existing dirty）" if base_items else "（干净）"))

    # 手写清单会漏登记：磁盘上有、门禁里没有，等于那套测试从没被门禁跑过
    discovered = discover_suites(FW)
    pending = unregistered(discovered, SUITES)
    stale = stale_entries(list(SUITES) + list(NOT_SUITES), discovered)
    report["suites_discovered"] = discovered
    report["suites_unregistered"] = pending
    report["suites_stale"] = stale
    report["suites_not_suites"] = NOT_SUITES
    if pending:
        print(f"[suites] 发现 {len(pending)} 个未登记套件 -> 判 FAIL：{'、'.join(pending)}")
    if stale:
        print(f"[suites] 清单里 {len(stale)} 项磁盘上不存在 -> 判 FAIL：{'、'.join(stale)}")
    if not pending and not stale:
        print(f"[suites] 磁盘 {len(discovered)} 个测试文件：{len(SUITES)} 个已登记，"
              f"{len(NOT_SUITES)} 个显式排除（均写明理由）")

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

    # 预注册协议冻结后的指纹进闸：结果落盘后协议只读，改一个字立刻红
    proto_sha = hashlib.sha256(PROTOCOL_PATH.read_bytes()).hexdigest() if PROTOCOL_PATH.exists() else ""
    proto_ok = proto_sha == PROTOCOL_SHA256
    report["checks"].append({"cmd": "预注册协议 sha256", "exit": 0 if proto_ok else 1,
                             "seconds": 0.0,
                             "values": {"sha256": proto_sha, "expected": PROTOCOL_SHA256},
                             "missing": [] if proto_sha else ["protocol"]})
    print(f"[protocol] {'sha256 一致' if proto_ok else 'sha256 不一致或缺失'} {proto_sha[:16]}")
    check_exit = 0 if all(c["exit"] == 0 for c in report["checks"]) else 1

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

    # 跑完再照第二张：两张一比，才分得清「本来就脏」和「测试新弄脏的」
    after_items, after_err = tree_snapshot()
    after_manifest, after_manifest_err = fs_manifest()
    git_ok = after_items is not None and base_items is not None
    # 跑前就有的 ignored 文件是环境，不冤枉测试，单独拆出
    pre_existing, pre_existing_ignored = split_pre_existing_ignored(base_items or [])
    _, created, removed = split_snapshot(base_items or [], after_items or [])
    bad_new, excluded_new = hygiene_split(created)
    # 文件系统清单：补上 git status 看不见的 ignored 目录内部变化
    fs_added, fs_modified, fs_removed = diff_manifest(base_manifest or {}, after_manifest or {})
    fs_changes = sorted(set(fs_added + fs_modified + fs_removed))
    fs_bad, fs_excluded = hygiene_split(fs_changes)
    report["worktree_pre_existing"] = pre_existing
    report["worktree_pre_existing_ignored"] = pre_existing_ignored
    report["worktree_test_created"] = created
    report["worktree_test_removed"] = removed
    report["worktree_hygiene_violations"] = bad_new
    report["worktree_excluded"] = excluded_new
    report["worktree_fs_added"] = fs_added
    report["worktree_fs_modified"] = fs_modified
    report["worktree_fs_removed"] = fs_removed
    report["worktree_fs_violations"] = fs_bad
    report["worktree_fs_excluded"] = fs_excluded
    # 判 FAIL 的只有两种：跑前就脏（不含 ignored）、测试往源码树里写东西。排除项要留证据，不算掩盖。
    dirty = sorted(set(pre_existing + bad_new + fs_bad))
    report["worktree_dirty"] = dirty
    report["worktree_checked"] = git_ok
    if not git_ok:
        print(f"[worktree] 读不到 git 状态 -> FAIL：{after_err or base_err}")
    elif not (pre_existing or pre_existing_ignored or created or removed or fs_changes):
        print("[worktree] clean")
    else:
        if pre_existing_ignored:
            print(f"[worktree] pre-existing ignored {len(pre_existing_ignored)} 条（跑前被忽略的环境，不冤枉测试）")
        if pre_existing:
            print(f"[worktree] pre-existing dirty {len(pre_existing)} 条（跑前就有，不是测试弄的）："
                  f"{' | '.join(pre_existing[:20])}")
        if created:
            print(f"[worktree] test-created {len(created)} 条（跑完新增）："
                  f"{' | '.join(created[:20])}")
        for e in excluded_new[:5]:
            print(f"[worktree] 排除项 {e['path']}：{e['why']}")
        if removed:
            print(f"[worktree] test-removed {len(removed)} 条（跑前有、跑完没了）："
                  f"{' | '.join(removed[:20])}")
        if bad_new:
            print(f"[worktree] 测试卫生失败 {len(bad_new)} 条（测试往源码树里写了东西，"
                  f"不当事后删除就抹平）：{' | '.join(bad_new[:20])}")
        elif created:
            print("[worktree] 新增全部落在排除项内：已记录并清理，报不算干净，也不算掩盖")
        if fs_added:
            print(f"[worktree] fs 新增 {len(fs_added)} 条（含 ignored 目录内部）：{' | '.join(fs_added[:20])}")
        if fs_modified:
            print(f"[worktree] fs 修改 {len(fs_modified)} 条（同大小改写靠 hash 发现）：{' | '.join(fs_modified[:20])}")
        if fs_removed:
            print(f"[worktree] fs 删除 {len(fs_removed)} 条：{' | '.join(fs_removed[:20])}")
        if fs_bad:
            print(f"[worktree] fs 卫生失败 {len(fs_bad)} 条（测试动了 ignored 目录内部）：{' | '.join(fs_bad[:20])}")

    report["total_pass"] = total_pass
    report["total_fail"] = total_fail
    report["total_skip"] = total_skip
    report["total_unparsed"] = total_unparsed
    report["expected_total"] = sum(EXPECTED.values())
    # 跳过单独计，永远不进 total_pass；有跳过就不是 PASS
    ok = (total_fail == 0 and total_skip == 0 and total_unparsed == 0
          and all(s["exit"] == 0 for s in report["suites"])
          and all(s["status"] == "OK" for s in report["suites"])
          and check_exit == 0 and ck.get("integrity_check") == "ok"
          and not missing and git_ok and not dirty and not pending and not stale)
    verdict = judge(total_fail, total_skip,
                    sum(1 for s in report["suites"]
                        if s["exit"] != 0 or s["status"] in ("MISMATCH", "UNPARSED"))
                    + (1 if pending else 0) + (1 if stale else 0),
                    check_exit, ck.get("integrity_check"),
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
        write_report(report)
    return VERDICT_EXIT[verdict]


if __name__ == "__main__":
    sys.exit(main())
