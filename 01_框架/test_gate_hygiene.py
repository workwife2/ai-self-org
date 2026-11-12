# -*- coding: utf-8 -*-
"""P2-01A：门禁卫生自测（P2-01 补验，不是下一张 P2-02 检查点）。

要证明四件事：
  跑前跑后两张快照能分清「本来就脏」和「测试弄脏」；
  测试往源码树里写东西判失败，排除项必须带理由；
  磁盘上有未登记的 test_*.py 判失败，不静默漏跑；
  同一提交跑两次，结论与逐项计数必须可比。

用法：python test_gate_hygiene.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
GATE = os.path.join(os.path.dirname(HERE), "tools", "check_all.py")

PASS = []
FAIL = []


def check(name, cond, info=""):
    # 回显压成一行：套件输出里的 SKIP 行会被门禁误当成跳过
    info = str(info).replace("\n", " / ") if info else ""
    (PASS if cond else FAIL).append(name)
    print(("PASS | " if cond else "FAIL | ") + name + ((" | " + info) if info else ""))


def load_gate():
    spec = importlib.util.spec_from_file_location("gate_hygiene_under_test", GATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def git(args, cwd):
    return subprocess.run(["git"] + args, cwd=cwd, capture_output=True,
                          text=True, encoding="utf-8", errors="replace")


def main():
    g = load_gate()

    # 一、磁盘清单与登记表：手写清单漏一个，那套测试就从没被门禁跑过
    found = g.discover_suites(HERE)
    check("扫描：能扫到本套件自身", "test_gate_hygiene.py" in found, len(found))
    check("扫描：结果按名字排序", found == sorted(found))
    check("登记：磁盘上没有漏登记的测试文件",
          g.unregistered(found, g.SUITES) == [], g.unregistered(found, g.SUITES))
    check("登记：多一个未声明就报出来",
          g.unregistered(["a.py", "b.py"], ["a.py"]) == ["b.py"])
    check("登记：全都声明了就为空",
          g.unregistered(["a.py"], ["a.py", "b.py"]) == [])
    check("登记：夹具模块显式排除且写明理由",
          "test_fixtures.py" not in g.unregistered(found, g.SUITES)
          and bool(g.NOT_SUITES.get("test_fixtures.py")),
          g.NOT_SUITES.get("test_fixtures.py"))
    check("登记：清单里写了磁盘上却没有要报出来",
          g.stale_entries(["ghost.py"], ["real.py"]) == ["ghost.py"])
    check("登记：清单每一条磁盘上都有",
          g.stale_entries(g.SUITES + list(g.NOT_SUITES), found) == [],
          g.stale_entries(g.SUITES + list(g.NOT_SUITES), found))

    # 二、排除规则：排除项不算干净，但必须写明理由
    why_pyc = g.exclude_reason("01_框架/__pycache__/x.cpython-312.pyc")
    check("排除：__pycache__ 有明确理由", bool(why_pyc), why_pyc)
    check("排除：测试源文件不算排除", g.exclude_reason("01_框架/test_x.py") == "")
    check("排除：数据产物不算排除", g.exclude_reason("05_运行数据/gate.json") == "")

    bad, kept = g.hygiene_split(["01_框架/__pycache__/a.pyc", "01_框架/x.db"])
    check("卫生：源码树里冒出的 .db 判失败", bad == ["01_框架/x.db"], bad)
    check("卫生：__pycache__ 进排除清单且带理由",
          len(kept) == 1 and bool(kept[0]["why"]), kept)

    # 三、两张快照的差分
    pre, created, removed = g.split_snapshot(
        [("??", "a.txt")], [("??", "a.txt"), ("??", "b.db")])
    check("差分：跑前就脏的单独归到 pre-existing", pre == ["a.txt"], pre)
    check("差分：测试新弄的归到 test-created", created == ["b.db"], created)
    check("差分：跑前有、跑完没了归到 test-removed",
          g.split_snapshot([("??", "a.txt")], [])[2] == ["a.txt"])
    check("差分：两张都空时三组全空", g.split_snapshot([], []) == ([], [], []))

    # 四、真仓库上取快照，不是替身
    items, err = g.tree_snapshot(g.ROOT)
    check("快照：真仓库读得到状态", items is not None, err)
    check("快照：条目是 (状态, 路径) 两元组",
          items is not None and all(len(t) == 2 for t in items),
          items[:3] if items else None)

    with tempfile.TemporaryDirectory(prefix="hygiene-repo-") as tmp:
        git(["init", "-q"], tmp)
        with open(os.path.join(tmp, "dirty.txt"), "w", encoding="utf-8") as f:
            f.write("x")
        items, err = g.tree_snapshot(tmp)
        paths = [p for _s, p in (items or [])]
        check("快照：临时仓库里的未跟踪文件读得到", paths == ["dirty.txt"], paths or err)

    with tempfile.TemporaryDirectory(prefix="hygiene-nogit-") as tmp:
        items, err = g.tree_snapshot(tmp)
        check("快照：不是仓库时如实返回原因，不假装干净",
              items is None and bool(err), err)

    # 五、同一提交跑两次：耗时可以不同，结论与逐项计数必须一致
    a = {"verdict": "PASS", "total_pass": 10, "total_fail": 0, "total_skip": 0,
         "total_unparsed": 0, "expected_total": 10,
         "suites": [{"suite": "t.py", "pass": 10}]}
    check("两次跑：完全一致时无差异",
          g.compare_reports(a, dict(a, suites=[{"suite": "t.py", "pass": 10}])) == [])
    check("两次跑：结论变了要报出来",
          any("verdict" in d for d in g.compare_reports(a, dict(a, verdict="FAIL"))))
    check("两次跑：逐项通过数变了要报出来",
          any("套件" in d for d in g.compare_reports(
              a, dict(a, suites=[{"suite": "t.py", "pass": 9}]))))

    # 六、对比入口要真能跑：口头说「跑两次一致」不算，得有一条命令能用
    with tempfile.TemporaryDirectory(prefix="hygiene-cmp-") as tmp:
        p1, p2, p3 = (os.path.join(tmp, n) for n in ("a.json", "b.json", "c.json"))
        for p, rep in ((p1, a), (p2, dict(a)), (p3, dict(a, verdict="FAIL"))):
            with open(p, "w", encoding="utf-8") as f:
                json.dump(rep, f, ensure_ascii=False)
        r = subprocess.run([sys.executable, GATE, "--compare", p1, p2],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        check("入口：两份一致的报告退出 0", r.returncode == 0,
              (r.stdout or "").strip().splitlines()[-1:] or (r.stderr or "")[:80])
        r = subprocess.run([sys.executable, GATE, "--compare", p1, p3],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        check("入口：结论不同时退出 1 并指出哪一项",
              r.returncode == 1 and "verdict" in (r.stdout or ""), (r.stdout or "")[:120])

    # 七、忽略文件盲区（P2-01B）：.gitignore 忽略的文件也必须被快照看见
    with tempfile.TemporaryDirectory(prefix="hygiene-ign-") as tmp:
        git(["init", "-q"], tmp)
        with open(os.path.join(tmp, ".gitignore"), "w", encoding="utf-8") as f:
            f.write("*.tmp\n")
        # 红2：跑前没有 ignored 文件
        before, berr = g.tree_snapshot(tmp)
        check("忽略：跑前无 ignored 文件",
              before is not None and not any(s == "!!" for s, _ in before), before or berr)
        # 红3：测试在仓库根创建 left-behind.tmp
        with open(os.path.join(tmp, "left-behind.tmp"), "w", encoding="utf-8") as f:
            f.write("x")
        # 红9：嵌套 ignored 目录中的新文件也要可见
        os.makedirs(os.path.join(tmp, "nested"))
        with open(os.path.join(tmp, "nested", "deep.tmp"), "w", encoding="utf-8") as f:
            f.write("x")
        after, aerr = g.tree_snapshot(tmp)
        seen = {p: s for s, p in (after or [])}
        # 红4：第二张快照必须看到它，状态是 ignored(!!)
        check("忽略：第二张快照看到 left-behind.tmp", "left-behind.tmp" in seen, seen)
        check("忽略：left-behind.tmp 状态是 ignored(!!)",
              seen.get("left-behind.tmp") == "!!", seen.get("left-behind.tmp"))
        # 红9：嵌套 ignored 新文件可见
        check("忽略：嵌套 ignored 文件 nested/deep.tmp 可见", "nested/deep.tmp" in seen, seen)
        # 红10：.git 内部不被扫描
        git_leak = [p for p in seen if p == ".git" or p.startswith(".git/")]
        check("忽略：.git 目录不被扫描", git_leak == [], git_leak)
        # 红5：left-behind.tmp 进入 test-created
        pre, created, removed = g.split_snapshot(before or [], after or [])
        check("忽略：left-behind.tmp 进入 test-created", "left-behind.tmp" in created, created)
        # 红6：门禁 hygiene 判失败（不是排除项）
        bad, kept = g.hygiene_split(created)
        check("忽略：left-behind.tmp 判 FAIL（非排除项）", "left-behind.tmp" in bad, bad)

    # 红7、8：跑前已有 ignored 文件不冤枉；删掉留痕
    with tempfile.TemporaryDirectory(prefix="hygiene-preign-") as tmp:
        git(["init", "-q"], tmp)
        with open(os.path.join(tmp, ".gitignore"), "w", encoding="utf-8") as f:
            f.write("*.tmp\n")
        with open(os.path.join(tmp, "old.tmp"), "w", encoding="utf-8") as f:
            f.write("x")
        before, berr = g.tree_snapshot(tmp)
        _spi = getattr(g, "split_pre_existing_ignored", None)
        if _spi is None:
            check("忽略：跑前 old.tmp 进 pre-existing ignored", False, "split_pre_existing_ignored 未实现")
            check("忽略：跑前 old.tmp 不进 pre-existing dirty", False, "split_pre_existing_ignored 未实现")
        else:
            rest, pre_ignored = _spi(before or [])
            # 红7：old.tmp 只进 pre-existing ignored，不进 pre-existing dirty
            check("忽略：跑前 old.tmp 进 pre-existing ignored", pre_ignored == ["old.tmp"], pre_ignored)
            check("忽略：跑前 old.tmp 不进 pre-existing dirty", "old.tmp" not in rest, rest)
        # 红8：删掉 old.tmp 进 test-removed
        os.remove(os.path.join(tmp, "old.tmp"))
        after, _ = g.tree_snapshot(tmp)
        _, _, removed = g.split_snapshot(before or [], after or [])
        check("忽略：删掉 old.tmp 进 test-removed", "old.tmp" in removed, removed)

    # 红11：PYTHONDONTWRITEBYTECODE 在子进程生效
    with tempfile.TemporaryDirectory(prefix="hygiene-nobyte-") as tmp:
        probe = os.path.join(tmp, "probe_env.py")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("import os; print('NOBYTE=' + str(os.environ.get('PYTHONDONTWRITEBYTECODE')))\n")
        code, out, _ = g.run([probe], tmp)
        check("忽略：子进程 PYTHONDONTWRITEBYTECODE=1", "NOBYTE=1" in out, out[:80])

    # 八、已有 ignored 目录内部变化（P2-01C）
    fs_manifest = getattr(g, "fs_manifest", None)
    diff_manifest = getattr(g, "diff_manifest", None)

    # 红1/2/3/4/6/7/9：ignored 目录内部新增、同大小改写、嵌套，跑前已有文件不误判
    with tempfile.TemporaryDirectory(prefix="hygiene-igndir-") as tmp:
        git(["init", "-q"], tmp)
        with open(os.path.join(tmp, ".gitignore"), "w", encoding="utf-8") as f:
            f.write("cache/\n")
        os.makedirs(os.path.join(tmp, "cache"))
        with open(os.path.join(tmp, "cache", "old.txt"), "w", encoding="utf-8") as f:
            f.write("AAAA")
        with open(os.path.join(tmp, "cache", "keep.txt"), "w", encoding="utf-8") as f:
            f.write("KKKK")
        if fs_manifest is None:
            check("清单：ignored 目录跑前存在", False, "fs_manifest 未实现")
            check("清单：目录内已有 old.txt", False, "fs_manifest 未实现")
            check("清单：.git 内部不进入扫描", False, "fs_manifest 未实现")
        else:
            before, berr = fs_manifest(tmp)
            b_keys = list((before or {}).keys())
            check("清单：ignored 目录跑前存在",
                  before is not None and "cache" in b_keys, b_keys or berr)
            check("清单：目录内已有 old.txt", "cache/old.txt" in b_keys, b_keys)
            check("清单：.git 内部不进入扫描",
                  not any(k == ".git" or k.startswith(".git/") for k in b_keys), b_keys)
        # 测试动作：新增 new.txt、同大小改写 old.txt、新增嵌套文件，keep.txt 不动
        with open(os.path.join(tmp, "cache", "new.txt"), "w", encoding="utf-8") as f:
            f.write("BB")
        with open(os.path.join(tmp, "cache", "old.txt"), "w", encoding="utf-8") as f:
            f.write("BBBB")
        os.makedirs(os.path.join(tmp, "cache", "nested"))
        with open(os.path.join(tmp, "cache", "nested", "deep.tmp"), "w", encoding="utf-8") as f:
            f.write("C")
        if fs_manifest is None or diff_manifest is None:
            check("清单：新增 new.txt 必须发现", False, "fs_manifest/diff_manifest 未实现")
            check("清单：old.txt 同大小改写必须发现", False, "diff_manifest 未实现")
            check("清单：嵌套子目录文件必须发现", False, "diff_manifest 未实现")
            check("清单：跑前已有文件自身不判污染", False, "diff_manifest 未实现")
        else:
            after, aerr = fs_manifest(tmp)
            added, modified, removed = diff_manifest(before or {}, after or {})
            check("清单：新增 new.txt 必须发现", "cache/new.txt" in added, (added, modified, removed))
            check("清单：old.txt 同大小改写必须发现", "cache/old.txt" in modified,
                  (added, modified, removed))
            check("清单：嵌套子目录文件必须发现", "cache/nested/deep.tmp" in added,
                  (added, modified, removed))
            check("清单：跑前已有文件自身不判污染",
                  "cache/keep.txt" not in added and "cache/keep.txt" not in modified,
                  (added, modified, removed))

    # 红5：删除 old.txt 必须发现
    with tempfile.TemporaryDirectory(prefix="hygiene-igndel-") as tmp:
        git(["init", "-q"], tmp)
        with open(os.path.join(tmp, ".gitignore"), "w", encoding="utf-8") as f:
            f.write("cache/\n")
        os.makedirs(os.path.join(tmp, "cache"))
        with open(os.path.join(tmp, "cache", "old.txt"), "w", encoding="utf-8") as f:
            f.write("AAAA")
        if fs_manifest is None or diff_manifest is None:
            check("清单：删除 old.txt 必须发现", False, "fs_manifest/diff_manifest 未实现")
        else:
            before, _ = fs_manifest(tmp)
            os.remove(os.path.join(tmp, "cache", "old.txt"))
            after, _ = fs_manifest(tmp)
            added, modified, removed = diff_manifest(before, after)
            check("清单：删除 old.txt 必须发现", "cache/old.txt" in removed, (added, modified, removed))

    # 红8：ignored 目录内新增/修改文件判 hygiene failure（不是排除项）
    bad, kept = g.hygiene_split(["cache/new.txt", "cache/old.txt"])
    check("卫生：ignored 目录内变化判 hygiene failure",
          sorted(bad) == ["cache/new.txt", "cache/old.txt"], bad)

    # 红10：系统临时目录不进入扫描
    with tempfile.TemporaryDirectory(prefix="hygiene-fsroot-") as tmp:
        git(["init", "-q"], tmp)
        sys_tmp = tempfile.gettempdir()
        sentinel = os.path.join(sys_tmp, "alita_p2_01c_sentinel_zzz.txt")
        with open(sentinel, "w", encoding="utf-8") as f:
            f.write("x")
        try:
            if fs_manifest is None:
                check("清单：系统临时目录不进入扫描", False, "fs_manifest 未实现")
            else:
                man, _ = fs_manifest(tmp)
                m_keys = list((man or {}).keys())
                check("清单：系统临时目录不进入扫描",
                      not any(k.startswith(sys_tmp) or k == sentinel for k in m_keys), m_keys)
        finally:
            if os.path.exists(sentinel):
                os.remove(sentinel)

    # 红16：SQLite WAL/journal 副产物不进入清单（打开库的必然产物，不是测试写文件）
    with tempfile.TemporaryDirectory(prefix="hygiene-sqlite2-") as tmp:
        for fn in ("data.db", "data.db-shm", "data.db-wal", "data.db-journal", "keep.txt"):
            with open(os.path.join(tmp, fn), "w", encoding="utf-8") as f:
                f.write("x")
        if fs_manifest is None:
            check("清单：SQLite WAL/journal 副产物不进入清单", False, "fs_manifest 未实现")
        else:
            man, _ = fs_manifest(tmp)
            m_keys = set((man or {}).keys())
            check("清单：SQLite WAL/journal 副产物不进入清单",
                  m_keys == {"data.db", "keep.txt"}, sorted(m_keys))

    # 红11：PYTHONDONTWRITEBYTECODE=1 继续生效
    with tempfile.TemporaryDirectory(prefix="hygiene-nobyte2-") as tmp:
        probe = os.path.join(tmp, "probe_env2.py")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("import os; print('NOBYTE=' + str(os.environ.get('PYTHONDONTWRITEBYTECODE')))\n")
        code, out, _ = g.run([probe], tmp)
        check("清单：PYTHONDONTWRITEBYTECODE 继续生效", "NOBYTE=1" in out, out[:80])

    # 红12：普通未跟踪文件规则不回退
    check("清单：普通未跟踪文件规则不回退",
          g.hygiene_split(["untracked.tmp"])[0] == ["untracked.tmp"],
          g.hygiene_split(["untracked.tmp"]))

    # 红13：未登记测试扫描不回退
    check("清单：未登记测试扫描不回退",
          g.unregistered(["test_ghost.py", "test_real.py"], ["test_real.py"]) == ["test_ghost.py"])

    # 红14：双跑比较不回退
    rep_a = {"verdict": "PASS", "total_pass": 10, "total_fail": 0, "total_skip": 0,
             "total_unparsed": 0, "expected_total": 10,
             "suites": [{"suite": "t.py", "pass": 10}]}
    check("清单：双跑比较不回退",
          g.compare_reports(rep_a, dict(rep_a, suites=[{"suite": "t.py", "pass": 10}])) == [])

    # 红15：无 Git 仓库仍明确失败
    with tempfile.TemporaryDirectory(prefix="hygiene-nogit2-") as tmp:
        items, err = g.tree_snapshot(tmp)
        check("清单：无 Git 仓库仍明确失败", items is None and bool(err), err)

    # 红16-22：环境能力探针——外部能力缺失不许冒充代码失败，更不许冒充 PASS
    env_checks, env_reasons = g.probe_environment()
    check("env：正常环境不阻塞", not env_reasons,
          "、".join(env_reasons) if env_reasons else f"{len(env_checks)} 项能力")
    check("env：探针项结构完整",
          bool(env_checks) and all({"name", "ok", "detail"} <= set(c) for c in env_checks),
          str([c.get("name") for c in env_checks]))

    with tempfile.TemporaryDirectory(prefix="hygiene-envblock-") as tmp:
        blocker = os.path.join(tmp, "blocker.txt")
        with open(blocker, "w", encoding="utf-8") as f:
            f.write("x")
        _, blocked_reasons = g.probe_environment(os.path.join(blocker, "sub"))
        check("env：不可写临时目录被识别", bool(blocked_reasons),
              "、".join(blocked_reasons)[:100])

    check("env：阻塞判定为 BLOCKED",
          g.judge(0, 0, 0, 0, "ok", True, [], blocked=["临时目录不可写"]) == "BLOCKED")
    check("env：BLOCKED 退出码为 4", g.VERDICT_EXIT.get("BLOCKED") == 4,
          str(g.VERDICT_EXIT))
    check("env：阻塞不冒充跳过",
          g.judge(0, 3, 0, 0, "ok", True, []) == "SKIPPED"
          and g.judge(0, 3, 0, 0, "ok", True, [], blocked=["x"]) == "BLOCKED")
    check("env：阻塞不冒充 PASS",
          g.judge(0, 0, 0, 0, "ok", True, []) == "PASS"
          and g.judge(0, 0, 0, 0, "ok", True, [], blocked=["x"]) == "BLOCKED")

    print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
