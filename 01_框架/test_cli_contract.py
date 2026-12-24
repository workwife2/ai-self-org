"""P0-0 契约测试：--db 只有一种写法、库隔离、demo 不碰主库、备份恢复。

只走 CLI 黑盒 + 文件系统事实，不 import 引擎内部函数（除一条：确认 DB_PATH 解析结果）。
"""
import ctypes
import ctypes.wintypes as wintypes
import json
import os
import shutil
import sqlite3
import subprocess
import sys
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.join(HERE, "pheromone_engine.py")
MAIN_DB = os.path.join(HERE, "pheromone.db")
PY = sys.executable

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"{'PASS' if ok else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def run(args, cwd=HERE, timeout=300):
    p = subprocess.run([PY, ENGINE] + args, cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def run_split(args, cwd=HERE, timeout=300):
    p = subprocess.run([PY, ENGINE] + args, cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    return p.returncode, (p.stdout or ""), (p.stderr or "")


def main_mtime():
    return os.path.getmtime(MAIN_DB) if os.path.exists(MAIN_DB) else None


tmp = tempfile.mkdtemp(prefix="cli_")
other_cwd = tempfile.mkdtemp(prefix="cwd_")
main_before = main_mtime()
main_existed_before = os.path.exists(MAIN_DB)

try:
    # 1. 根级 --db 生效：库落在指定路径，且只有那一个文件被创建
    db1 = os.path.join(tmp, "a.db")
    code, out = run(["--db", db1, "add", "--title", "T", "--trigger", "触发器 同义词"])
    check("--db 写在子命令前可运行", code == 0 and os.path.exists(db1), f"exit={code}")
    check("--db 指定库不落主库", main_mtime() == main_before)

    # 2. --db 写在子命令后：必须被拒，不能静默落到主库
    db2 = os.path.join(tmp, "b.db")
    code, out = run(["add", "--title", "T2", "--trigger", "触发器2", "--db", db2])
    check("--db 写在子命令后被拒", code != 0 and "unrecognized" in out.lower(),
          f"exit={code} out={out.strip()[:80]}")
    check("被拒时未创建该库", not os.path.exists(db2))
    check("被拒时未污染主库", main_mtime() == main_before)

    # 3. 不加 --db：默认库固定在脚本目录，与当前工作目录无关
    probe = (
        "import sys, json; sys.path.insert(0, r'%s');"
        "import pheromone_engine as m; print(json.dumps(str(m.DB_PATH)))" % HERE
    )
    p = subprocess.run([PY, "-c", probe], cwd=other_cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    resolved = json.loads(p.stdout.strip()) if p.returncode == 0 else ""
    check("默认库锚定脚本目录（不随 cwd 漂移）",
          os.path.normcase(os.path.abspath(resolved)) == os.path.normcase(os.path.abspath(MAIN_DB)),
          resolved)

    # 4. 换目录跑 ls：读到的必须是同一个库（输出逐字相同）；用临时隔离库，不打开默认库
    iso_db = os.path.join(tmp, "cwd_iso.db")
    code_i, _ = run(["--db", iso_db, "add", "--title", "异地探针", "--trigger", "异地 探针"])
    code_h, out_h = run(["--db", iso_db, "ls"], cwd=HERE)
    code_o, out_o = run(["--db", iso_db, "ls"], cwd=other_cwd)
    check("异地 cwd 跑 ls 仍指向同一库",
          code_i == 0 and code_h == 0 and code_o == 0 and out_h == out_o and "异地探针" in out_h,
          f"exit={code_i}/{code_h}/{code_o} len={len(out_h)}/{len(out_o)}")

    # 5. --db 指向不存在的多层目录：自动建目录后可用（Store 里 mkdir parents）
    missing = os.path.join(tmp, "no_such_dir", "deep", "c.db")
    code, out = run(["--db", missing, "add", "--title", "深路径", "--trigger", "深 路径"])
    check("--db 多级新目录自动创建", code == 0 and os.path.exists(missing) and "Traceback" not in out,
          f"exit={code}")

    # 6. demo 只在临时目录写库：跑完源码目录不留文件、不动主库
    baseline = main_mtime()
    demo_db = os.path.join(tmp, "demo_run.db")
    before_tree = sorted(os.listdir(HERE))
    before_demo = main_mtime()
    code, out = run(["--db", demo_db, "demo"])
    after_demo = main_mtime()
    check("demo 可跑通且库落临时目录", code == 0 and os.path.exists(demo_db), f"exit={code}")
    check("demo 不碰主库、不在源码目录留文件",
          after_demo == before_demo and sorted(os.listdir(HERE)) == before_tree,
          f"{before_demo}->{after_demo} 新增={set(os.listdir(HERE)) - set(before_tree)}")

    # 7. demo 显式 --db：已存在则拒跑，--force 才覆盖
    code, out = run(["--db", db1, "demo"])
    check("demo 对已存在库默认拒跑", code != 0 and "拒绝" in out, f"exit={code}")
    code, out = run(["--db", db1, "demo", "--force"])
    check("demo --force 可覆盖", code == 0, f"exit={code}")

    # 8. 备份 → 删库 → 恢复 → 数据还在
    src = os.path.join(tmp, "src.db")
    run(["--db", src, "add", "--title", "备份验证", "--trigger", "备份 恢复 验证"])
    bak = os.path.join(tmp, "src.bak.db")
    code, out = run(["--db", src, "backup", "--out", bak])
    check("备份成功且文件存在", code == 0 and os.path.exists(bak), f"exit={code}")
    conn = sqlite3.connect(bak)
    n_bak = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
    conn.close()
    check("备份内容非空", n_bak >= 1, f"nodes={n_bak}")
    os.remove(src)
    code, out = run(["--db", src, "restore", "--from", bak])
    conn = sqlite3.connect(src)
    n_restored = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
    conn.close()
    check("恢复后数据完整", code == 0 and n_restored == n_bak, f"exit={code} nodes={n_restored}")

    # 9. 拿坏文件恢复：必须先校验再动手，拒绝并保留原库
    bad = os.path.join(tmp, "bad.db")
    with open(bad, "wb") as f:
        f.write(b"not a database at all" * 100)
    before = os.path.getsize(src)
    code, out = run(["--db", src, "restore", "--from", bad])
    check("坏备份被拒", code != 0, f"exit={code} out={out.strip()[:80]}")
    check("坏备份被拒后原库未受损", os.path.getsize(src) == before,
          f"{before}->{os.path.getsize(src)}")

    # 10. check 在恢复后的库上通过
    code, out = run(["--db", src, "check"])
    check("check 通过", code == 0 and ("ok" in out.lower() or "完整性" in out), f"exit={code}")

    # 11. §8-10 这些 --db 命令全程没碰主库（快照取自 demo 之前，本套全程不打开默认库）
    check("--db 命令全程未写主库", main_mtime() == baseline, f"{baseline}->{main_mtime()}")

    # 12. 第 4 项已改用临时隔离库，全程不打开默认库；这里核对默认库存在性一字未动。
    check("主库存在性与开跑前一致", os.path.exists(MAIN_DB) == main_existed_before,
          f"before={main_existed_before} after={os.path.exists(MAIN_DB)}")

    # 13-21. 数据库打不开时的错误边界：stderr + 固定退出码 2，绝不吐 traceback
    def run_split(argv):
        p = subprocess.run([PY, ENGINE] + argv, cwd=HERE, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=300)
        return p.returncode, p.stdout or "", p.stderr or ""

    # 父路径是普通文件：makedirs 必然失败，且不该留下任何库文件
    blocker = os.path.join(tmp, "blocker.txt")
    with open(blocker, "w", encoding="utf-8") as f:
        f.write("not a dir")
    dead_db = os.path.join(blocker, "x.db")
    code, so, se = run_split(["--db", dead_db, "ls"])
    check("dbfail 退出码=2", code == 2, f"exit={code}")
    check("dbfail stdout 无 traceback", "Traceback" not in so, so.strip()[:80])
    check("dbfail stderr 无 traceback", "Traceback" not in se, se.strip()[:80])
    check("dbfail stderr 说明原因", "数据库" in se, se.strip()[:120])
    check("dbfail 错误不写 stdout", not so.strip(), so.strip()[:80])
    check("dbfail 没留半截库", not os.path.exists(dead_db))
    check("dbfail 没留 -wal/-shm",
          not any(os.path.exists(dead_db + s) for s in ("-wal", "-shm", "-journal")))

    # 坏库文件：不是 SQLite，必须拒绝且原文件一字不改
    corrupt = os.path.join(tmp, "corrupt.db")
    with open(corrupt, "wb") as f:
        f.write(b"this is not a sqlite database" * 50)
    with open(corrupt, "rb") as f:
        corrupt_before = f.read()
    code, so, se = run_split(["--db", corrupt, "ls"])
    check("baddb 退出码=2", code == 2, f"exit={code}")
    check("baddb 无 traceback", "Traceback" not in so + se, (so + se).strip()[:80])
    with open(corrupt, "rb") as f:
        check("baddb 原文件未被改写", f.read() == corrupt_before)
    check("baddb 无 -wal/-shm 残留",
          not any(os.path.exists(corrupt + s) for s in ("-wal", "-shm", "-journal")))

    # 目录当库路径：SQLite 打不开目录，同样走统一边界
    code, so, se = run_split(["--db", tmp, "ls"])
    check("dbdir 退出码=2", code == 2, f"exit={code}")
    check("dbdir 无 traceback", "Traceback" not in so + se, (so + se).strip()[:80])

    # 22-31. 四个子命令的数据库错误行为必须一致（旧版 ls/route/add 吐 traceback 且 exit=1，check 是 exit=2）
    codes = {"ls": code}
    for name, argv in (("route", ["route", "测试查询"]),
                       ("add", ["add", "测试标题", "测试触发"]),
                       ("check", ["check"])):
        c0, s0, e0 = run_split(["--db", dead_db] + argv)
        codes[name] = c0
        check(f"{name} 退出码=2 与 ls 一致", c0 == 2, f"exit={c0}")
        check(f"{name} 无 traceback", "Traceback" not in s0 + e0, (s0 + e0).strip()[:80])
        check(f"{name} stderr 说明原因",
              e0.strip().startswith("数据库无法使用") and str(dead_db) in e0,
              e0.strip()[:120])
    check("四个子命令数据库错误码一致（全为 2）", set(codes.values()) == {2}, str(codes))

    # 32-52. 全 CLI 错误矩阵：多类不可用库 × 四个子命令，统一 stderr / 退出码 / 无 traceback
    # 真实 ACL 拒绝写这一路在本机被安全策略挡住（不许改文件权限），
    # 这里用三类操作系统层拒绝：父路径是文件、目录当库、非法路径字符与设备名。
    classes = {
        "父路径是文件": dead_db,
        "坏库字节": corrupt,
        "目录当库": tmp,
        "非法字符": os.path.join(tmp, "bad<>name.db"),
        "设备名": "NUL",
    }
    subs = {"ls": ["ls"], "route": ["route", "测试查询"],
            "add": ["add", "测试标题", "测试触发"], "check": ["check"]}
    for cname, cpath in classes.items():
        for sname, argv in subs.items():
            c, so, se = run_split(["--db", cpath] + argv)
            ok = (c == 2 and se.strip().startswith("数据库无法使用")
                  and "Traceback" not in so + se and not so.strip())
            check(f"矩阵 {cname}×{sname}：exit=2、stderr 统一、无 traceback、stdout 空",
                  ok, f"exit={c} out={so.strip()[:60]} err={se.strip()[:80]}")
    check("矩阵覆盖含 ls 的全部四个子命令", set(subs) == {"ls", "route", "add", "check"})

    # 53-58. 「拒绝访问」类：文件被独占打开（ShareMode=0），二次打开必被 OS 拒
    # 注：Windows 下 deny-read ACL 连 icacls /reset 都会被拒，会留下撤不掉的残障，
    # 故用独占句柄造同级别的操作系统拒绝，释放即恢复。
    acl_db = os.path.join(tmp, "denied.db")
    run_split(["--db", acl_db, "add", "权限标题", "权限触发"])
    holder = None
    denied = False
    if os.path.exists(acl_db):
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                    wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                    wintypes.HANDLE]
        holder = k32.CreateFileW(acl_db, 0x80000000 | 0x40000000, 0, None, 3, 0x80, None)
        invalid = wintypes.HANDLE(-1).value
        if holder not in (None, invalid):
            try:
                with open(acl_db, "rb") as fh:
                    fh.read(1)
                denied = False
            except OSError:
                denied = True
    check("拒绝访问真实生效（独占期间文件打不开）", denied, f"denied={denied}")
    if denied:
        for sname, argv in subs.items():
            c, so, se = run_split(["--db", acl_db] + argv)
            ok = (c == 2 and se.strip().startswith("数据库无法使用")
                  and "Traceback" not in so + se and not so.strip())
            check(f"无权限×{sname}：exit=2、stderr 统一、无 traceback、stdout 空",
                  ok, f"exit={c} out={so.strip()[:60]} err={se.strip()[:80]}")
    released = False
    if holder not in (None, wintypes.HANDLE(-1).value):
        ctypes.WinDLL("kernel32").CloseHandle(holder)
    try:
        with open(acl_db, "rb") as fh:
            fh.read(1)
        released = True
    except OSError:
        released = False
    check("释放独占后可再次打开（用例不留残障）", released)

finally:
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.rmtree(other_cwd, ignore_errors=True)

print("=" * 60)
print(f"通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
if FAIL:
    print("失败项：" + "；".join(FAIL))
sys.exit(0 if not FAIL else 1)
