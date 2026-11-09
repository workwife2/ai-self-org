# -*- coding: utf-8 -*-
"""P0-03B：门禁判定自测。

要证明三件事：
  跳过必须判 SKIPPED，且退出码不是 0（跳过不等于通过）；
  解析不出通过数必须判 FAIL，不能静默按 0 当通过；
  --probe 走的是门禁同一套 count/judge，不是另写一份判定。

用法：python test_gate_judge.py
"""
import importlib.util
import os
import subprocess
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(os.path.dirname(HERE), "tools")
GATE = os.path.join(TOOLS, "check_all.py")
ENGINE = os.path.join(HERE, "pheromone_engine.py")

PASS = []
FAIL = []


def check(name, cond, info=""):
    # 回显必须压成一行：否则套件输出里的 SKIP 行会被门禁误当成跳过
    info = str(info).replace("\n", " / ") if info else ""
    (PASS if cond else FAIL).append(name)
    print(("PASS | " if cond else "FAIL | ") + name + ((" | " + info) if info else ""))


def load_gate():
    spec = importlib.util.spec_from_file_location("gate_under_test", GATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def probe(body):
    """把一个替身脚本交给真门禁的 --probe 跑，返回 (退出码, 输出)。"""
    with tempfile.TemporaryDirectory(prefix="probe-") as tmp:
        p = os.path.join(tmp, "double.py")
        with open(p, "w", encoding="utf-8") as f:
            f.write(body)
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        r = subprocess.run([sys.executable, GATE, "--probe", p], cwd=TOOLS,
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=env)
        return r.returncode, (r.stdout or "") + (r.stderr or "")


def main():
    g = load_gate()
    j = g.judge

    check("judge：全绿判 PASS", j(0, 0, 0, 0, "ok", True, []) == "PASS")
    check("judge：有跳过判 SKIPPED", j(0, 1, 0, 0, "ok", True, []) == "SKIPPED")
    check("judge：跳过不被判成 PASS", j(0, 3, 0, 0, "ok", True, []) != "PASS")
    check("judge：有失败压过跳过，判 FAIL", j(2, 1, 0, 0, "ok", True, []) == "FAIL")
    check("judge：解析失败判 FAIL", j(0, 0, 0, 0, "ok", True, [], unparsed=1) == "FAIL")
    check("judge：套件异常判 FAIL", j(0, 0, 1, 0, "ok", True, []) == "FAIL")
    check("judge：check 退出码非 0 判 FAIL", j(0, 0, 0, 1, "ok", True, []) == "FAIL")
    check("judge：integrity 不是 ok 判 FAIL", j(0, 0, 0, 0, "corrupt", True, []) == "FAIL")
    check("judge：读不到 git 状态判 FAIL", j(0, 0, 0, 0, "ok", False, []) == "FAIL")
    check("judge：工作树脏判 FAIL", j(0, 0, 0, 0, "ok", True, [" M a.py"]) == "FAIL")

    ex = g.VERDICT_EXIT
    check("退出码：PASS=0", ex["PASS"] == 0)
    check("退出码：FAIL=1", ex["FAIL"] == 1)
    check("退出码：SKIPPED 不是 0", ex["SKIPPED"] != 0, ex["SKIPPED"])

    p, f, s, parsed = g.count("PASS | a\nPASS | b\n通过 2 项 / 失败 0 项\n")
    check("count：识别 PASS 行", (p, f, parsed) == (2, 0, True), (p, f, parsed))

    p, f, s, parsed = g.count("PASS | a\nSKIP | needs external tool\n通过 1 项 / 失败 0 项\n")
    check("count：跳过单独收集", len(s) == 1 and parsed, s)
    check("count：跳过不进通过数", p == 1, p)

    p, f, s, parsed = g.count("通过 12 项 / 失败 0 项\n")
    check("count：只给总数也能解析", (p, parsed) == (12, True), (p, parsed))

    p, f, s, parsed = g.count("hello world\n")
    check("count：无法解析时 parsed=False", parsed is False, (p, f, parsed))

    code, out = probe("print('PASS | a')\nprint('通过 1 项 / 失败 0 项')\n")
    check("probe：全绿退出 0", code == 0, code)
    check("probe：全绿结论 PASS", "[结论] PASS" in out, out.strip()[:120])

    code, out = probe("print('PASS | a')\nprint('SKIP | needs external tool')\n"
                      "print('通过 1 项 / 失败 0 项')\n")
    check("probe：有跳过退出码非 0", code != 0, code)
    check("probe：有跳过结论是 SKIPPED", "[结论] SKIPPED" in out, out.strip()[:120])

    code, out = probe("print('hello world')\n")
    check("probe：解析失败判 FAIL 且退出 1", code == 1 and "UNPARSED" in out,
          (code, out.strip()[:120]))

    # 指标解析守卫。起因：check 曾把两个指标打在同一行，门禁按行首匹配永远解析不到
    # 「已回填」，却照样判 PASS。解析不到就判 FAIL，缺一项也判。
    old_single = ("库: x\nschema_version: 7\nintegrity_check: ok\n"
                  "节点: 无\n边: 0\n运行记录: 0\n工具调用: 0\n"
                  "  其中待外部执行: 0  已回填: 0\n"
                  "反馈溯源: 无已反馈运行\n大小: 0.0 KB\n")
    miss_old = [k for k in g.CHECK_KEYS if k not in g.parse_check(old_single)]
    check("parse_check：两个指标挤一行时后一个解析不到", "已回填" in miss_old, miss_old)

    new_split = old_single.replace("  其中待外部执行: 0  已回填: 0\n",
                                   "  其中待外部执行: 0\n  已回填: 0\n")
    got_new = g.parse_check(new_split)
    miss_new = [k for k in g.CHECK_KEYS if k not in got_new]
    check("parse_check：分行后两个指标都解析到", not miss_new, miss_new)
    check("parse_check：指标值取到冒号右边那一节",
          got_new.get("已回填") == "0" and got_new.get("schema_version") == "7", got_new)

    check("judge：缺一个指标判 FAIL", j(0, 0, 0, 0, "ok", True, [], missing=1) == "FAIL")
    check("judge：指标不缺才可能 PASS", j(0, 0, 0, 0, "ok", True, [], missing=0) == "PASS")

    # 替身对得上不算数，真跑一次 check 看十项指标是不是全都解析得到
    sys.path.insert(0, HERE)
    import pheromone_engine as pe
    with tempfile.TemporaryDirectory(prefix="gate-keys-") as tmp:
        db = os.path.join(tmp, "gate_keys.db")
        pe.Store(db).close()
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        r = subprocess.run([sys.executable, ENGINE, "--db", db, "check"], cwd=HERE,
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=env)
    real_miss = [k for k in g.CHECK_KEYS
                 if k not in g.parse_check((r.stdout or "") + (r.stderr or ""))]
    check("真跑 check：十项指标全部解析到", r.returncode == 0 and not real_miss,
          real_miss or f"exit={r.returncode}")

    print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
