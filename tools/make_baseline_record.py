"""P0-01：生成独立基线与来源哈希核对记录（只读，不修改任一侧）。"""

import hashlib
import subprocess
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

R3 = Path(r"E:\自组织_skills_3.0")
R2 = Path(r"E:\自组织_skills_2.0")
BASE2 = "902177f"
OUT = R3 / "04_证据" / "P0-01_基线核对记录.md"

GIT = ["git", "-c", "safe.directory=*", "-c", "core.quotepath=false"]

SENSITIVE = ["pheromone.db", ".env", "picks_待填.md", "uncertain_30.json"]
SENSITIVE_GLOB = ["*.key", "*.pem", "*.pyc"]


def run(args, cwd):
    p = subprocess.run(GIT + args, cwd=str(cwd), capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "replace").strip())
    return p.stdout


def sha(b):
    return hashlib.sha256(b).hexdigest()


def sha_norm(b):
    return hashlib.sha256(b.replace(b"\r\n", b"\n")).hexdigest()


files3 = sorted(x for x in run(["ls-tree", "-r", "--name-only", "HEAD"], R3).decode("utf-8").splitlines() if x.strip())
files2 = sorted(x for x in run(["ls-tree", "-r", "--name-only", BASE2], R2).decode("utf-8").splitlines() if x.strip())

rows = []
for f in files3:
    b3 = (R3 / f).read_bytes()
    if f in files2:
        b2 = run(["show", f"{BASE2}:{f}"], R2)
        if sha(b3) == sha(b2):
            st = "一致"
        elif sha_norm(b3) == sha_norm(b2):
            st = "仅换行符差异"
        else:
            st = "内容有差异"
        rows.append((f, sha(b3), sha(b2), st, b3.count(b"\n"), b2.count(b"\n")))
    else:
        rows.append((f, sha(b3), "—", "仅 3.0 有", 0, 0))

only2 = [f for f in files2 if f not in files3]
for f in only2:
    rows.append((f, "—", sha(run(["show", f"{BASE2}:{f}"], R2)), "仅 2.x 有", 0, 0))

hit = []
for p in R3.rglob("*"):
    if not p.is_file() or ".git" in p.parts:
        continue
    if p.name in SENSITIVE or any(p.match(g) for g in SENSITIVE_GLOB):
        hit.append(str(p.relative_to(R3)))

excluded = [f for f in only2
            if Path(f).name in SENSITIVE
            or any(Path(f).match(g) for g in SENSITIVE_GLOB)
            or f.endswith(".db")]

head3 = run(["rev-parse", "--short", "HEAD"], R3).decode().strip()
head2 = run(["rev-parse", "--short", "HEAD"], R2).decode().strip()
dirty3 = run(["status", "--short"], R3).decode().strip()
dirty2 = run(["status", "--short"], R2).decode().strip()

cnt = {}
for r in rows:
    cnt[r[3]] = cnt.get(r[3], 0) + 1

code3 = [r for r in rows if r[0].endswith(".py") and r[3] != "仅 2.x 有"]
code_bad = [r for r in code3 if r[3] == "内容有差异"]

# 2.x 的框架/tools 代码是否有 3.0 未继承的
code2 = [f for f in files2 if f.endswith(".py") and (f.startswith("01_框架/") or f.startswith("tools/"))]
code3_set = {r[0] for r in rows if r[3] != "仅 2.x 有"}
missing = [f for f in code2 if f not in code3_set]

dirs2 = {}
for f in only2:
    top = f.split("/")[0] if "/" in f else "(根目录)"
    dirs2[top] = dirs2.get(top, 0) + 1

L = []
L.append("# P0-01 独立基线与来源哈希核对记录\n")
L.append("> 由 `tools/make_baseline_record.py` 生成，只读执行，不修改 3.0 源文件与 2.x 仓库。\n")
L.append("## 一、基线标识\n")
L.append(f"- 3.0 仓库：`{R3}`")
L.append(f"- 3.0 HEAD：`{head3}`")
L.append("- 3.0 工作树：干净判据为 `git status --short` 输出为空；本记录生成时工作树含本次交付物，提交后即满足。")
L.append(f"- 来源仓库：`{R2}`")
L.append(f"- 来源提交：`{BASE2}`")
L.append(f"- 2.x 当前 HEAD：`{head2}`")
L.append(f"- 2.x 工作树：{'干净' if not dirty2 else '有未提交改动'}")
L.append("- 哈希算法：SHA-256，对文件原始字节计算；另给一列 LF 归一化哈希用于区分“换行符漂移”和“内容改动”。\n")

L.append("## 二、比对结论\n")
L.append(f"合计 {len(rows)} 项：一致 {cnt.get('一致', 0)}，仅换行符差异 {cnt.get('仅换行符差异', 0)}，"
         f"内容有差异 {cnt.get('内容有差异', 0)}，仅 3.0 有 {cnt.get('仅 3.0 有', 0)}，仅 2.x 有 {cnt.get('仅 2.x 有', 0)}。\n")
L.append(f"- 3.0 的 `.py` 文件（{len(code3)} 个）中，**内容有差异的 {len(code_bad)} 个**。")
L.append(f"- 2.x `{BASE2}` 的框架/工具代码中，3.0 未继承的：{('`' + '`、`'.join(missing) + '`') if missing else '无'}。")
if dirs2:
    L.append("- 仅 2.x 有的文件按顶层目录分布：" + "，".join(f"`{k}` {v} 项" for k, v in sorted(dirs2.items(), key=lambda x: -x[1])) + "。")
L.append("")

L.append("## 三、逐文件明细\n")
L.append("| 文件 | 3.0 SHA-256 | 2.x 902177f SHA-256 | 结论 |")
L.append("|---|---|---|---|")
for f, h3, h2, st, _, _ in rows:
    L.append(f"| `{f}` | `{h3}` | `{h2}` | {st} |")
L.append("")

L.append("## 四、个人数据与密钥扫描\n")
if hit:
    L.append("发现以下命中项，**P0-01 不通过**：\n")
    for x in hit:
        L.append(f"- `{x}`")
else:
    L.append(f"在 3.0 全目录（含未跟踪文件，排除 `.git`）中未发现以下任一类：{'、'.join(SENSITIVE + SENSITIVE_GLOB)}。")
L.append("")
if excluded:
    L.append(f"2.x `{BASE2}` 中存在但**未被 3.0 继承**的个人/运行数据文件 {len(excluded)} 项：\n")
    for f in sorted(excluded):
        L.append(f"- `{f}`")
    L.append("\n这是有意的排除动作，不是遗漏：3.0 只继承代码，不继承个人主库、私人 picks 与历史运行快照。")
L.append("")

L.append("## 五、已知风险\n")
L.append("1. **换行符漂移**：3.0 中部分继承文件在 Windows 落盘时由 LF 变为 CRLF，字节哈希与 2.x 不同但语义一致。"
         "若未固化换行策略，同一份代码在不同机器检出后哈希会变化，本记录的字节基线随之失效。是否新增 `.gitattributes` 统一策略，需所有者拍板。")
L.append("2. **本记录不证明测试可运行**：3.0 尚未建立干净夹具，任何“全绿”说法在 P0-02 完成前无效。")
L.append("3. **本记录不证明学习有效**：它只证明工程起点可追溯、未夹带个人数据。")
L.append("")

L.append("## 六、判据\n")
L.append("- 成立前提：上述命令在生成当次真实执行且返回 0。")
L.append("- 对 2.x 的全部操作仅为 `ls-tree` / `show`，未写入 2.x 任何文件。")
L.append("- 复现命令：`py tools/make_baseline_record.py`。")

OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text("\n".join(L), encoding="utf-8")

print(f"HEAD3={head3} dirty3={'Y' if dirty3 else 'N'}")
print(f"HEAD2={head2} dirty2={'Y' if dirty2 else 'N'}")
print(f"total={len(rows)} " + " ".join(f"{k}={v}" for k, v in cnt.items()))
print(f"py3_count={len(code3)} py_content_diff={len(code_bad)} missing_from_3={len(missing)}")
print(f"sensitive_hits={len(hit)}")
print(f"out={OUT}")
