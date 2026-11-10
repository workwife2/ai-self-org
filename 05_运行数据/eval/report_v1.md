# 3.8 真实任务评测报告

> 源库：`05_运行数据/clean_sample.db`（副本运行，未写源库）
> 节点数：56　k=5　seed=0
> 三类任务分栏给结论；合成任务只用于回归，不并入真实效果结论。

## 一、指标口径

| 指标 | 口径 |
|---|---|
| Recall@5 | 仅 expect=answer 的任务；top-5 命中期望节点数 / 期望节点总数，按任务平均 |
| 任务成功率 | answer：期望节点全部进 top-5；refuse：top-5 为空或 status 非 matched |
| 正文打开率 | answer：top-1 属于期望节点；refuse：top-1 为空 |
| 工具成功率 | 本评测不执行节点里的工具，判 unknown |
| 人工修正次数 | 无人工标注流程，判 unknown |
| 完成时间 | 单条查询在本机取 top-k 的墙钟毫秒平均 |
| token 与成本 | 三策略均为本地零依赖、零 LLM 调用，恒为 0 |
| 无依据拒答准确率 | 仅 expect=refuse 的任务；正确不返回节点即算对 |

## 二、三类分栏

### 项目任务（project，10 条）

| 策略 | 支持条数 | Recall@5 | 任务成功率 | 正文打开率 | 拒答准确率 | 误答率 | 平均毫秒 |
|---|---|---|---|---|---|---|---|
| lexical | 10/10 | 1.0000 | 1.0000 | 0.9000 | n/a | n/a | 0.1390 |
| route | 10/10 | 1.0000 | 1.0000 | 0.9000 | n/a | n/a | 4.2320 |
| history | 0（评测开始时 runs 表为 0 行，没有历史案例可复用） | unknown | unknown | unknown | unknown | unknown | n/a |

### 脱敏个人任务（personal_masked，6 条）

| 策略 | 支持条数 | Recall@5 | 任务成功率 | 正文打开率 | 拒答准确率 | 误答率 | 平均毫秒 |
|---|---|---|---|---|---|---|---|
| lexical | 6/6 | 1.0000 | 1.0000 | 1.0000 | n/a | n/a | 0.1240 |
| route | 6/6 | 1.0000 | 1.0000 | 1.0000 | n/a | n/a | 3.5720 |
| history | 0（评测开始时 runs 表为 0 行，没有历史案例可复用） | unknown | unknown | unknown | unknown | unknown | n/a |

### 合成任务（synthetic，4 条）

| 策略 | 支持条数 | Recall@5 | 任务成功率 | 正文打开率 | 拒答准确率 | 误答率 | 平均毫秒 |
|---|---|---|---|---|---|---|---|
| lexical | 4/4 | n/a | 0.2500 | 0.2500 | 0.2500 | 0.7500 | 0.1510 |
| route | 4/4 | n/a | 0.2500 | 0.2500 | 0.2500 | 0.7500 | 3.6840 |
| history | 0（评测开始时 runs 表为 0 行，没有历史案例可复用） | unknown | unknown | unknown | unknown | unknown | n/a |

## 三、逐条明细

| 任务 | 类别 | split | 期望 | lexical top | route top | route 状态 | 相似度上限 | 成功 |
|---|---|---|---|---|---|---|---|---|
| PRJ-001 | project | train | answer | [65, 13, 70, 14, 58] | [65, 13, 70, 14, 58] | matched | 0.3958 | 是 |
| PRJ-002 | project | train | answer | [67, 70, 11, 66, 71] | [67, 70, 71, 11, 60] | matched | 0.3297 | 是 |
| PRJ-003 | project | train | answer | [68] | [68] | matched | 0.1996 | 是 |
| PRJ-004 | project | train | answer | [59, 13, 70, 42, 17] | [59, 70, 13, 42, 51] | matched | 0.4178 | 是 |
| PRJ-005 | project | dev | answer | [64, 30, 54, 42, 57] | [64, 54, 30, 42, 57] | matched | 0.433 | 是 |
| PRJ-006 | project | dev | answer | [63, 64, 30, 42, 19] | [63, 64, 30, 42, 57] | matched | 0.5995 | 是 |
| PRJ-007 | project | dev | answer | [30, 60, 52, 68] | [30, 60, 52, 68] | matched | 0.4741 | 是 |
| PRJ-008 | project | test | answer | [42, 30, 28, 53, 26] | [42, 30, 26, 28, 53] | matched | 0.3782 | 是 |
| PRJ-009 | project | test | answer | [45, 25, 61] | [45, 25, 61] | matched | 0.4407 | 是 |
| PRJ-010 | project | test | answer | [31, 11, 25] | [31, 11, 25] | matched | 0.5243 | 是 |
| PER-001 | personal_masked | train | answer | [1, 56, 70, 25, 27] | [1, 56, 70, 25, 19] | matched | 0.2129 | 是 |
| PER-002 | personal_masked | train | answer | [4, 25, 14] | [4, 25, 14] | matched | 0.246 | 是 |
| PER-003 | personal_masked | dev | answer | [13, 14, 58, 19, 59] | [13, 14, 59, 58, 19] | matched | 0.5326 | 是 |
| PER-004 | personal_masked | dev | answer | [20] | [20] | matched | 0.1343 | 是 |
| PER-005 | personal_masked | test | answer | [22, 25] | [22, 25] | matched | 0.1485 | 是 |
| PER-006 | personal_masked | test | answer | [24, 25, 27] | [24, 25, 27] | matched | 0.0936 | 是 |
| SYN-001 | synthetic | test | refuse | [65, 63, 61, 25, 57] | [63, 65, 13, 57, 68] | matched | 0.0647 | 否 |
| SYN-002 | synthetic | test | refuse | [63, 70, 61, 13, 14] | [63, 58, 64, 61, 14] | matched | 0.0545 | 否 |
| SYN-003 | synthetic | test | refuse | [] | [] | insufficient | 0.0 | 是 |
| SYN-004 | synthetic | test | refuse | [70, 25, 27] | [70, 25, 27] | matched | 0.0518 | 否 |

## 四、失败案例（3 条，全部保留）

- **SYN-001**（synthetic）：`kubernetes pod 的 readiness probe 探针参数怎么调`
  - 期望 refuse []，实际 top [63, 65, 13, 57, 68]，状态 matched
- **SYN-002**（synthetic）：`给 Rust 的 borrow checker 写自定义 lint 规则`
  - 期望 refuse []，实际 top [63, 58, 64, 61, 14]，状态 matched
- **SYN-004**（synthetic）：`量子色动力学里的渐近自由怎么推导出来`
  - 期望 refuse []，实际 top [70, 25, 27]，状态 matched

## 五、题目泄漏自查（达标 6/16，目标 <0.20，硬门槛 <0.25）

查询与金标节点（标题+触发词）的字符二元组 Jaccard。查询若是照节点标题反向写的，
分数就高，此时的命中率只证明管线通，不证明检索能力。

| 任务 | 类别 | 重合度 | 判定 |
|---|---|---|---|
| PRJ-006 | project | 0.4722 | 超标 |
| PER-003 | personal_masked | 0.4000 | 超标 |
| PRJ-010 | project | 0.3667 | 超标 |
| PRJ-009 | project | 0.3030 | 超标 |
| PRJ-005 | project | 0.2927 | 超标 |
| PRJ-004 | project | 0.2857 | 超标 |
| PRJ-008 | project | 0.2692 | 超标 |
| PRJ-007 | project | 0.2432 | 未达目标 |
| PRJ-001 | project | 0.2424 | 未达目标 |
| PRJ-002 | project | 0.2162 | 未达目标 |
| PER-002 | personal_masked | 0.1613 | 达标 |
| PER-001 | personal_masked | 0.1471 | 达标 |
| PRJ-003 | project | 0.1026 | 达标 |
| PER-005 | personal_masked | 0.0909 | 达标 |
| PER-004 | personal_masked | 0.0811 | 达标 |
| PER-006 | personal_masked | 0.0541 | 达标 |

## 六、稳健性与相似度分布

- 本轮无空查询条目。

- best_similarity（answer 组 16 条）：min 0.0936 / 中位 0.3958 / max 0.5995
- best_similarity（refuse 组 4 条）：min 0.0000 / 中位 0.0545 / max 0.0647
- 该字段为本轮新增的可观测项：拒答阈值应当按真实分布定，不能拍脑袋设。

## 七、已知边界

- answer 题面重合度达标 6/16，超硬门槛 7 条；重合度达标只说明题面不是照节点标题抄的，不证明检索能力更强；
- 20 条任务不足以支撑统计显著性，只能作为管线可用性的证据；
- 期望标签由执行者自标，未经第二人复核，存在标注者偏差；
- 工具成功率与人工修正次数无数据源，本轮为 unknown；
- 空查询单列计数，不进拒答准确率；拒绝越界查询的能力另按越界条数算；
- 拒答判据是 `best <= refuse_floor`，默认 0.0 与旧行为一致；字符二元组检索在中文上几乎不会降到 0，所以默认配置下仍无拒答能力；
- `history` 策略用评测开始前的 runs 快照，快照为 0 行时判 unknown 而非 0 分。
