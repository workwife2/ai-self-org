# 自组织 Skills 3.0 当前状态

> 建立日期：2026-11-09
> 来源：2.x 已提交代码 `902177f`
> 3.0 Git 基线：`d12eac6`
> 状态：**阶段 0 完成；P1-01、P1-01A、P1-02、P1-03 完成；P1-04 MCP 本地接入完成；P1-05 真实数据闭环完成；P1-06 真实任务评测基础完成；P1-07 评测题去泄漏与 best_similarity 可观测化完成；P1-08 拒答判据对照实验完成（结论：现有特征不足以定阈值，生产默认未改）；P1-08R known-only 与五臂因果对照完成（结论：排序层无可测增量）；P2-01 runs 任务结果字段完成（outcome / verified_by / duration_ms / corrections，schema_version=9）；P2-01A 门禁卫生补验完成（跑前/跑后双快照、测试卫生、未登记套件扫描、双跑一致性入口）；P2-01B 门禁忽略文件盲区修复完成（tree_snapshot 覆盖 ignored 文件，15 条红测试）；P2-01C 门禁忽略目录内部变化检测完成（文件系统清单快照 fs_manifest/diff_manifest，16 条红测试）；P2-02 检查点轨迹完成（run_steps 表、add_run_step/list_run_steps、set_run_outcome 一致性，schema_version=10，20 条红测试）；P2-02A 真接线完成（task_runner 的 read_task/read_task_request/recover_stale 三路径落 step 与 outcome、核心门禁去掉 MCP 依赖、check_mcp 25→27 项，24 条红测试，574/574）；P2-02B 失败路径与可移植性完成（CLI 数据库错误统一经 DBError 落 stderr + 退出码 2、task/check/backup/eval 四处缺失库出口归一、ls/route/add/check 四子命令一致性守卫、test_route_causality 不再直连源库、probe_environment 五项能力与 BLOCKED=4，610/610）。核心仍零第三方依赖，MCP 为可选隔离适配器。**

## 阶段 0 进度

| 卡片 | 内容 | 状态 | 证据 |
|---|---|---|---|
| P0-01 | 独立基线 | 完成 | `04_证据/P0-01_基线核对记录.md` |
| P0-02 | 干净测试夹具 | 完成 | `04_证据/P0-02_测试基线.md` |
| P0-03 | 可信门禁 | 完成 | `04_证据/P0-03_可信门禁.md` |

## 阶段 1 进度

| 卡片 | 内容 | 状态 | 证据 |
|---|---|---|---|
| P1-01 | 显式工具状态机 | 完成 | `04_证据/P1-01_工具状态机.md` |
| P1-01A | 验收可复现性 | 完成 | `04_证据/P1-01A_验收可复现性.md` |
| P1-02 | 真实结果链 | 完成 | `04_证据/P1-02_真实结果链.md` |
| P1-03 | 业务真实调用点与独立工作库 | 完成 | `04_证据/P1-03_真实事件证据.md` |
| P1-03·补 | 门禁解析守卫进套件（独立提交 `ba19385`） | 完成 | `01_框架/test_gate_judge.py`（29 项） |
| P1-04 | MCP 本地接入与权限边界 | 完成 | `04_证据/P1-04_MCP接入.md` |
| P1-05 | MCP 使用真实脱敏数据闭环 | 完成 | `04_证据/P1-05_真实本地数据闭环.md` |
| P1-06 | 真实任务评测基础（20 条分层任务） | 完成，效果未证明 | `04_证据/P1-06_真实任务评测基础.md` |
| P1-07 | 评测题去泄漏与 best_similarity 可观测化 | 完成 | `04_证据/P1-07_评测题去泄漏与best_similarity.md` |
| P1-08 | 拒答判据对照实验（v3 题面 32 条，7 条规则离线对照） | 完成，结论为「现有特征不足以定阈值」，生产默认未改 | `05_运行数据/eval/refusal_study.md` |
| P1-08R | known-only 查询范数 + 五臂检索因果对照 | 完成，结论为「排序层没有可测增量」，生产默认未改 | `05_运行数据/eval/route_causality.md` |
| P2-01 | runs 任务结果字段（outcome / verified_by / duration_ms / corrections） | 完成，schema 8 → 9 | `04_证据/P2-01_任务结果字段.md` |
| P2-01A | 门禁卫生补验（双快照 / 测试卫生 / 未登记扫描 / 双跑一致性） | 完成 | `04_证据/P2-01A_门禁卫生.md` |
| P2-01B | 门禁忽略文件盲区修复（tree_snapshot 覆盖 ignored） | 完成 | `04_证据/P2-01B_门禁忽略文件盲区.md` |
| P2-01C | 门禁忽略目录内部变化检测（文件系统清单快照） | 完成 | `04_证据/P2-01C_门禁忽略目录内部变化.md` |
| P2-02 | 检查点轨迹（run_steps 表 / add_run_step / list_run_steps / set_run_outcome 一致性） | 完成，schema 9 → 10 | `04_证据/P2-02_检查点轨迹.md` |
| P2-02A | 真接线与核心门禁去依赖（task_runner 三路径落 step/outcome、核心套件脱离 MCP、check_mcp 断言 get_run.steps） | 完成，schema 仍 10 | `04_证据/P2-02A_真实任务轨迹.md` |
| P2-02B | 失败路径与可移植性（CLI 数据库错误边界、四处缺失库出口归一、四子命令一致性、测试脱离源库、门禁环境探针与 BLOCKED=4） | 完成，schema 仍 10 | `04_证据/P2-02B_失败路径与可移植性.md` |
| P3-01 | 终点反馈分层（路径均分 / used_ids / 检查点分段 / 路径级统计模型 / Beta-Binomial 五种归因离线对照） | 完成，结论为「无法决定」，生产 `record_feedback` 与信息素参数未改 | `04_证据/P3-01_终点反馈分层.md`、`05_运行数据/eval/credit_assignment.md` |
| P3-02 | 三档控制实验（五种信用分配策略在信息素层面的离线对照，3 seed × 100 重复，配对 bootstrap） | 完成，结论为「无法选出唯一候选」：五种方法全部满足 P1-P5，生产未改 | `04_证据/P3-02_三档控制实验.md`、`05_运行数据/P3-02_feedback_simulation.json` |

门禁现状：22 个套件、**689 项**全部通过、0 失败、0 跳过、0 解析失败、`schema_version=10`、`integrity_check=ok`、退出码 0；工作树干净时 `[结论] PASS`。P1-08 把 `test_eval_tasks.py` 从 40 项扩到 52 项；P1-08R 新增 `test_route_causality.py` 16 项；P2-01 新增 `test_run_outcome.py` 19 项（四个结果字段、事务回滚、幂等、改判留痕、schema 8→9 迁移）；P2-01A 新增 `test_gate_hygiene.py` 26 项（双快照差分、卫生判定、未登记套件扫描、`--compare` 入口）；P2-01B 新增 `test_gate_hygiene.py` 11 项（ignored 文件可见、pre-existing ignored 区分、PYTHONDONTWRITEBYTECODE 生效）；P2-01C 新增 `test_gate_hygiene.py` 16 项（fs_manifest 文件系统清单、diff_manifest 差分、ignored 目录内新增/同大小改写/删除/嵌套检测、SQLite WAL/journal 跳过）；P2-02 新增 `test_run_steps.py` 20 项（schema 9→10、run_steps 表与唯一约束、node/tool 归属校验、validation 枚举、failed/partial 带 error、幂等与拒绝覆盖、摘要截断 200、正文哨兵不进摘要、检查点不改 outcome、CLI show 与 MCP get_run 返回有序 steps、clean_sample 迁移后 0/0/0）；P2-02A 把 MCP 的 `get_run.steps` 断言移入 `check_mcp.py`（25→27 项）、`test_run_steps.py` 脱离 MCP 并加「无检查点不许落定」硬校验（20→24 项）、`test_task_runner.py` 三路径接线（42→51 项）；`check_mcp.py` 独立运行 27/27；P2-02B 把 CLI 契约 33→43（ls/route/add/check 四子命令错误行为一致性、缺失库统一走 `DBError` → stderr）、`test_gate_hygiene.py` 53→60（环境能力探针 7 项），总期望 600→610。P3-01 新增 `test_credit_assignment.py` 46 项（五种归因算法与主判据），总期望 610→656；P3-02 新增 `test_feedback_simulation.py` 33 项（仿真器对生产 `record_feedback` 逐项等价、预注册世界与参数、三档 × 3 seed × 100 重复、五项判据含配对 bootstrap 与对照有效性校验），总期望 656→689。

复现条件已收敛为「不设任何环境变量」。P1-04 变更需在当前目录和全新 Git 克隆中分别复跑 401 项核心门禁；MCP 官方客户端集成测试另行运行。

```bat
cd /d D:\ai_自组织\01_版本迭代\自组织_skills_3.0
py tools\check_all.py
```

## 已放入

- `01_框架\`：引擎、核心、自动记录和现有测试源码，另含合成夹具 `test_fixtures.py`；
- `tools\`：检查、快照、路径扫描等工程脚本；
- `05_运行数据\clean_sample.db`：已脱敏样本库；
- `05_运行数据\eval\`：20 条评测任务清单、评测报告 JSON 与 Markdown（P1-06）；
- `参考\`：2.x 状态、架构、运行说明和 3.0 讨论文件；
- `04_证据\`：P0 至 P1-04 的验收记录；
- `01_框架\mcp_server.py`：官方 MCP SDK 隔离适配器；
- `requirements-mcp.txt` / `requirements-mcp.lock.txt`：可选 MCP 依赖与固定锁；
- 产品介绍、产品目标和具体工程阶段说明。

脱敏样本 `clean_sample.db` 为 56 节点、58 边、0 runs、0 events，`integrity_check=ok`。

## 特意未放入

- 个人主库 `pheromone.db`；
- 行为采集数据；
- `picks_待填.md`、`uncertain_30.json` 等含个人任务推导的评测材料；
- `__pycache__`、`demo.db`、历史备份和临时数据库。

## 当前不可直接宣称

- 门禁全绿只证明代码符合断言，不证明产品对用户有用；
- 真实学习效果、verdict 仍不能从 2.x 继承；
- `events≥1` 只说明账本里真有了一条业务事件，不等于系统已经学会信息素权重；
- P1-07 起，评测题面按真实问法重写：v2 泄漏达标 16/16、最大重合度 0.0588；v1 仍留档备查（6/16 达标、7 条超 0.25），复跑须加 `--allow-leak` 且结果不得当基线；
- v2 实测 route 成功率：项目类 0.3000、脱敏个人类 0.5000、合成类 0.0000。这组数字说明当前检索对同义改写几乎没有泛化，不能当作「检索已可用」；
- 越界拒答 0/3：三条越界查询的 best_similarity 均大于 0，默认 `refuse_floor=0.0` 下全部走 matched。系统当前**没有拒答能力**，这是事实，不是阈值偏松；
- `best_similarity` 已写入 `runs` 并随 RouteResult 返回，但只有 20 条任务的分布，还不足以定阈值；
- 合成任务只用于回归，不进真实效果结论；其拒答准确率 25% 反映越界查询目前会被误答，不是产品结论；
- `history` 策略在样本库 runs=0 时不可评估，报告判 unknown，不是 0 分；
- MCP 默认只返回路由元数据；正文读取、`record_feedback` 和沙箱文件读取必须分别显式授权；
- MCP 已支持 `knowledge_route/read/feedback/task_read_file/get_run/health`；
- MCP stdout 只输出协议消息，日志走 stderr。
- 已从 `clean_sample.db` 复制真实工作库并跑通路由、正文读取、反馈、真实文件工具和事件回溯。

## 下一步

P3-02 已完成：五种终点信用分配策略在信息素层面的离线对照跑完，三档 × 3 seed × 100 重复，仿真器对生产 `record_feedback` 逐项等价。结论是**五种方法全部满足 P1-P5，无法选出唯一候选**——这一卡只证明「反馈如果进信息素，三档能稳定排开且不新增错误强化」，既不证明哪种归因更好，也没有接生产。按合同下一张讨论 **P3-03 行为弱标签与显式结果校准**。其余待拍板事项（优先级由用户定）：

1. 结果谁来写：`set_run_outcome` 现在只能由调用方显式调用，没有任何生产路径会自动落定结果。接哪条（MCP 工具 / task_runner / 人工回填）必须先定，否则四个字段永远是 unknown；
2. `verified_by=tool` 的口径：什么算工具自证（退出码 0？产物真的存在且非空？），需要写死，否则又退回「工具成功 = 任务成功」；
3. 拒答能力：P1-08 已证明在现有表示上做不到，须单独一卡、单独提交，并附误杀清单；
4. 检索泛化：v2 掉到 0.30/0.50，说明字面二元组检索撑不住同义问法；换检索表示是更大的算法变更，须先有第二人复核的题面；
5. 评测样本扩到 60 条以上并引入第二标注者，否则 32 条（含 12 条单标注 OOD）只能当管线证据；
6. `history` 策略需真实历史才有意义，样本库 runs=0 时永远 unknown；
7. 提交身份仍是 `Codex <codex@local>`，是否统一成 ALITA 待定；
8. `3.0` 目录内发现一份未跟踪的 `自组织_skills_2.0/` 副本（含独立 `.git`），已加进 `.gitignore` 保持工作树干净，去留待用户定。
