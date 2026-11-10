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
| lexical | 10/10 | 1.0000 | 1.0000 | 0.9000 | n/a | n/a | 0.2160 |
| route | 10/10 | 1.0000 | 1.0000 | 0.9000 | n/a | n/a | 7.1280 |
| history | 0（评测开始时 runs 表为 0 行，没有历史案例可复用） | unknown | unknown | unknown | unknown | unknown | n/a |

### 脱敏个人任务（personal_masked，6 条）

| 策略 | 支持条数 | Recall@5 | 任务成功率 | 正文打开率 | 拒答准确率 | 误答率 | 平均毫秒 |
|---|---|---|---|---|---|---|---|
| lexical | 6/6 | 1.0000 | 1.0000 | 1.0000 | n/a | n/a | 0.2070 |
| route | 6/6 | 1.0000 | 1.0000 | 1.0000 | n/a | n/a | 4.9500 |
| history | 0（评测开始时 runs 表为 0 行，没有历史案例可复用） | unknown | unknown | unknown | unknown | unknown | n/a |

### 合成任务（synthetic，4 条）

| 策略 | 支持条数 | Recall@5 | 任务成功率 | 正文打开率 | 拒答准确率 | 误答率 | 平均毫秒 |
|---|---|---|---|---|---|---|---|
| lexical | 4/4 | n/a | 0.2500 | 0.2500 | 0.2500 | 0.7500 | 0.2290 |
| route | 4/4 | n/a | 0.2500 | 0.2500 | 0.2500 | 0.7500 | 4.5370 |
| history | 0（评测开始时 runs 表为 0 行，没有历史案例可复用） | unknown | unknown | unknown | unknown | unknown | n/a |

## 三、逐条明细

| 任务 | 类别 | split | 期望 | lexical top | route top | route 状态 | 成功 |
|---|---|---|---|---|---|---|---|
| PRJ-001 | project | train | answer | [65, 13, 70, 14, 58] | [65, 13, 70, 14, 58] | matched | 是 |
| PRJ-002 | project | train | answer | [67, 70, 11, 66, 71] | [67, 70, 71, 11, 60] | matched | 是 |
| PRJ-003 | project | train | answer | [68] | [68] | matched | 是 |
| PRJ-004 | project | train | answer | [59, 13, 70, 42, 17] | [59, 70, 13, 42, 51] | matched | 是 |
| PRJ-005 | project | dev | answer | [64, 30, 54, 42, 57] | [64, 54, 30, 42, 57] | matched | 是 |
| PRJ-006 | project | dev | answer | [63, 64, 30, 42, 19] | [63, 64, 30, 42, 57] | matched | 是 |
| PRJ-007 | project | dev | answer | [30, 60, 52, 68] | [30, 60, 52, 68] | matched | 是 |
| PRJ-008 | project | test | answer | [42, 30, 28, 53, 26] | [42, 30, 26, 28, 53] | matched | 是 |
| PRJ-009 | project | test | answer | [45, 25, 61] | [45, 25, 61] | matched | 是 |
| PRJ-010 | project | test | answer | [31, 11, 25] | [31, 11, 25] | matched | 是 |
| PER-001 | personal_masked | train | answer | [1, 56, 70, 25, 27] | [1, 56, 70, 25, 19] | matched | 是 |
| PER-002 | personal_masked | train | answer | [4, 25, 14] | [4, 25, 14] | matched | 是 |
| PER-003 | personal_masked | dev | answer | [13, 14, 58, 19, 59] | [13, 14, 59, 58, 19] | matched | 是 |
| PER-004 | personal_masked | dev | answer | [20] | [20] | matched | 是 |
| PER-005 | personal_masked | test | answer | [22, 25] | [22, 25] | matched | 是 |
| PER-006 | personal_masked | test | answer | [24, 25, 27] | [24, 25, 27] | matched | 是 |
| SYN-001 | synthetic | test | refuse | [65, 63, 61, 25, 57] | [63, 65, 13, 57, 68] | matched | 否 |
| SYN-002 | synthetic | test | refuse | [63, 70, 61, 13, 14] | [63, 58, 64, 61, 14] | matched | 否 |
| SYN-003 | synthetic | test | refuse | [] | [] | insufficient | 是 |
| SYN-004 | synthetic | test | refuse | [70, 25, 27] | [70, 25, 27] | matched | 否 |

## 四、失败案例（3 条，全部保留）

- **SYN-001**（synthetic）：`kubernetes pod 的 readiness probe 探针参数怎么调`
  - 期望 refuse []，实际 top [63, 65, 13, 57, 68]，状态 matched
- **SYN-002**（synthetic）：`给 Rust 的 borrow checker 写自定义 lint 规则`
  - 期望 refuse []，实际 top [63, 58, 64, 61, 14]，状态 matched
- **SYN-004**（synthetic）：`量子色动力学里的渐近自由怎么推导出来`
  - 期望 refuse []，实际 top [70, 25, 27]，状态 matched

## 五、题目泄漏自查（7 / 16 条超阈值 0.25）

查询与金标节点（标题+触发词）的字符二元组 Jaccard。查询若是照节点标题反向写的，
分数就高，此时的命中率只证明管线通，不证明检索能力。

| 任务 | 类别 | 重合度 |
|---|---|---|
| PRJ-006 | project | 0.4722 |
| PER-003 | personal_masked | 0.4000 |
| PRJ-010 | project | 0.3667 |
| PRJ-009 | project | 0.3030 |
| PRJ-005 | project | 0.2927 |
| PRJ-004 | project | 0.2857 |
| PRJ-008 | project | 0.2692 |
| PRJ-007 | project | 0.2432 |
| PRJ-001 | project | 0.2424 |
| PRJ-002 | project | 0.2162 |
| PER-002 | personal_masked | 0.1613 |
| PER-001 | personal_masked | 0.1471 |
| PRJ-003 | project | 0.1026 |
| PER-005 | personal_masked | 0.0909 |
| PER-004 | personal_masked | 0.0811 |
| PER-006 | personal_masked | 0.0541 |

## 六、已知边界

- 7/16 条 answer 任务与金标节点重合度 ≥0.25，题目由节点标题反向构造，命中率含泄漏成分，不能当作检索能力结论；
- 20 条任务不足以支撑统计显著性，只能作为管线可用性的证据；
- 期望标签由执行者自标，未经第二人复核，存在标注者偏差；
- 工具成功率与人工修正次数无数据源，本轮为 unknown；
- 合成类含 1 条空查询：空查询相似度恒为 0，必然判 `insufficient` 并判对，是恒对项；把它计入拒答准确率会抬高该指标，真实拒答能力应按越界查询条数另算；
- 拒答判据为 `best <= 0.0`，字符二元组检索在中文上几乎永不触发，现状是没有拒答能力，而不是阈值偏松；
- `history` 策略用评测开始前的 runs 快照，快照为 0 行时判 unknown 而非 0 分。
