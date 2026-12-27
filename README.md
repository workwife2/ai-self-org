# AI Self-Organization 5.0（自组织 Skills 5.0）

一个跑在自己电脑上的「会自己学、自己改路」的智能体框架。它把每次任务怎么做的记成一条路径，同一个任务做成两次就自动转正，第三次做同类任务时自己走熟路，失败一次就自动退回候选重新攒票。

当前版本：`5.0-cf84da1-20261227`　最终提交：`cf84da16bcad6d11df09c5f2735f6f3b5de88cf2`

## 这是什么

- **自动学习控制层**：任务成功后自动记下「任务指纹 + 走过的节点路径」作为候选；两张不同任务卡、两个不同 run 都成功后自动转正；转正后下次同类任务自动采用已验证路径，并真的按那条路径执行（`runs.path`、`tool_calls`、`run_steps` 都指向它）。
- **失败自动退**：走了自动采用的路径却失败，只把候选降回 candidate，保留节点不新建；旧票作废，要重新攒够两张不同任务卡的新成功才复转。
- **一个总开关**：`auto_learn_enabled`，默认关；用 `store.set_auto_learn(True)` 或命令行 `auto-learn --on` 打开，打开后覆盖四个旧开关的有效判定，但不动它们的存值。
- **可验证**：55 套 / 1421 项自动化测试全过（退出码 0），并有从发布包解压后跑的真实三任务黑盒复验。

## 怎么下载

1. 打开本仓库右侧 **Releases**，下载最新附件 `AI_SelfOrg_5.0_cf84da1_20261227.zip`。
2. 校验 SHA256（Windows PowerShell）：

```powershell
Get-FileHash .\AI_SelfOrg_5.0_cf84da1_20261227.zip -Algorithm SHA256
```

应为 `e240a87439feb7b02e37288affd37f0062827b10aec40e94a4112c4309db86b8`。

3. 解压到任意目录，例如 `D:\ai_自组织\05_已安装\自组织Skills_5.0\`。

## 怎么用

```powershell
cd <解压目录>\product\01_框架
python -B tools\check_all.py            # 全量门禁，期望 55 套 / 1421 项 PASS
python -B tools\check_engine_lock.py    # 引擎锁校验，期望 VERDICT=PASS
python -B tools\resolve_engine.py       # 引擎解析，输出 F2-ROUTE-01 实际路径
python -B tools\run_gate.py             # 跑完整闸门
```

在代码里打开自动学习：

```python
from pheromone_engine import Store
st = Store("你的库.db")
st.set_auto_learn(True)   # 只写 params.auto_learn_enabled，默认 False
```

命令行等价：`python pheromone_engine.py auto-learn --on` / `--off`。

## 仓库里有什么

| 目录 / 文件 | 内容 |
|---|---|
| `01_框架/` | 核心代码：`pheromone_engine.py`、`task_runner.py`、`auto_learn.py`、`path_reuse.py`、`node_creation.py`、`path_compress.py`、`attribution_ledger.py`、`mcp_server.py` |
| `01_框架/test_auto_learn_*.py` | 自动学习控制层 6 个新增套件（6 + 30 + 29 + 19 + 8 + 24 项） |
| `tools/` | 门禁与校验脚本：`check_all.py`、`check_engine_lock.py`、`resolve_engine.py`、`run_gate.py` |
| `04_证据/` | 逐票红绿原文与 diff |
| `05_运行数据/` | 样例库 `clean_sample.db`（不含任何真实数据） |
| `MCP_使用说明.md` | 怎么把本框架接成 MCP 服务给 ALITA 用 |
| `产品介绍.md`、`产品总目标.md` | 产品定位与目标 |

## 验证记录

- 全量门禁：55 套 / 1421 项，失败 0，退出码 0（提交 `cf84da1`）
- 真实三任务黑盒复验（从发布包解压运行）：任务 1 建候选（1 票）、任务 2 补票自动转正、任务 3 自动采用路径 P 并真实执行，32 项断言全 PASS
- 引擎锁：`f2_feedback_loop`、`f3_main` 与 3.0 main 均指向 `cf84da1`

## 许可与反馈

本仓库为个人项目，未声明开源许可，默认保留所有权利；引用请注明出处。问题请开 Issues。
