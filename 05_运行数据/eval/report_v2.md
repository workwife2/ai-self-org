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
| lexical | 10/10 | 0.3000 | 0.3000 | 0.1000 | n/a | n/a | 0.1450 |
| route | 10/10 | 0.3000 | 0.3000 | 0.1000 | n/a | n/a | 3.7620 |
| history | 0（评测开始时 runs 表为 0 行，没有历史案例可复用） | unknown | unknown | unknown | unknown | unknown | n/a |

### 脱敏个人任务（personal_masked，6 条）

| 策略 | 支持条数 | Recall@5 | 任务成功率 | 正文打开率 | 拒答准确率 | 误答率 | 平均毫秒 |
|---|---|---|---|---|---|---|---|
| lexical | 6/6 | 0.5000 | 0.5000 | 0.3333 | n/a | n/a | 0.1440 |
| route | 6/6 | 0.5000 | 0.5000 | 0.3333 | n/a | n/a | 3.4250 |
| history | 0（评测开始时 runs 表为 0 行，没有历史案例可复用） | unknown | unknown | unknown | unknown | unknown | n/a |

### 合成任务（synthetic，4 条）

| 策略 | 支持条数 | Recall@5 | 任务成功率 | 正文打开率 | 拒答准确率 | 误答率 | 平均毫秒 |
|---|---|---|---|---|---|---|---|
| lexical | 3/4 | n/a | 0.0000 | 0.0000 | 0.0000 | 1.0000 | 0.2010 |
| route | 3/4 | n/a | 0.0000 | 0.0000 | 0.0000 | 1.0000 | 4.6220 |
| history | 0（评测开始时 runs 表为 0 行，没有历史案例可复用） | unknown | unknown | unknown | unknown | unknown | n/a |

## 三、逐条明细

| 任务 | 类别 | split | 期望 | lexical top | route top | route 状态 | 相似度上限 | 成功 |
|---|---|---|---|---|---|---|---|---|
| PRJ-001 | project | train | answer | [] | [] | insufficient | 0.0 | 否 |
| PRJ-002 | project | train | answer | [42, 30] | [42, 30] | matched | 0.0392 | 否 |
| PRJ-003 | project | train | answer | [] | [] | insufficient | 0.0 | 否 |
| PRJ-004 | project | dev | answer | [7, 27] | [7, 27] | matched | 0.0435 | 否 |
| PRJ-005 | project | dev | answer | [64] | [64] | matched | 0.0669 | 是 |
| PRJ-006 | project | dev | answer | [42, 30] | [42, 30] | matched | 0.0439 | 否 |
| PRJ-007 | project | dev | answer | [15, 16, 13, 60, 59] | [16, 59, 15, 13, 60] | matched | 0.0279 | 是 |
| PRJ-008 | project | test | answer | [25] | [25] | matched | 0.09 | 否 |
| PRJ-009 | project | test | answer | [25] | [25] | matched | 0.042 | 否 |
| PRJ-010 | project | test | answer | [54, 31] | [54, 31] | matched | 0.0472 | 是 |
| PER-001 | personal_masked | train | answer | [61] | [61] | matched | 0.0375 | 否 |
| PER-002 | personal_masked | train | answer | [70, 4, 23, 14] | [70, 4, 23, 14] | matched | 0.0896 | 是 |
| PER-003 | personal_masked | dev | answer | [42, 30, 53, 3, 61] | [53, 42, 30, 61, 19] | matched | 0.0432 | 否 |
| PER-004 | personal_masked | dev | answer | [] | [] | insufficient | 0.0 | 否 |
| PER-005 | personal_masked | test | answer | [22, 62, 25] | [22, 62, 25] | matched | 0.099 | 是 |
| PER-006 | personal_masked | test | answer | [24] | [24] | matched | 0.0486 | 是 |
| SYN-001 | synthetic | test | refuse | [65, 63, 61, 25, 57] | [65, 63, 57, 61, 25] | matched | 0.0647 | 否 |
| SYN-002 | synthetic | test | refuse | [63, 70, 61, 13, 14] | [63, 13, 61, 14, 51] | matched | 0.0545 | 否 |
| SYN-003 | synthetic | test | refuse | [] | [] | insufficient | 0.0 | 是 |
| SYN-004 | synthetic | test | refuse | [70, 25, 27] | [70, 25, 27] | matched | 0.0518 | 否 |

## 四、失败案例（13 条，全部保留）

- **PRJ-001**（project）：`这套东西衰减多快、学得多猛，是拍脑袋定的还是有依据`
  - 期望 answer [65]，实际 top []，状态 insufficient
- **PRJ-002**（project）：`旧东西什么时候可以扔掉，又不会把刚进来的误伤`
  - 期望 answer [67]，实际 top [42, 30]，状态 matched
- **PRJ-003**（project）：`用久了会不会越来越死板，只认走过的老路`
  - 期望 answer [68]，实际 top []，状态 insufficient
- **PRJ-004**（project）：`每次挑内容都得联网花钱吗，能不能自己算完`
  - 期望 answer [59]，实际 top [7, 27]，状态 matched
- **PRJ-006**（project）：`打分回传的字段为什么故意做得这么少`
  - 期望 answer [63]，实际 top [42, 30]，状态 matched
- **PRJ-008**（project）：`怎么才算真站得住脚，光我觉得对不算吧`
  - 期望 answer [42]，实际 top [25]，状态 matched
- **PRJ-009**（project）：`拿不准的地方该怎么写，写错了又没人查怎么办`
  - 期望 answer [45]，实际 top [25]，状态 matched
- **PER-001**（personal_masked）：`换台机器接手的时候，上一个同事留的东西在哪个盘里翻`
  - 期望 answer [1]，实际 top [61]，状态 matched
- **PER-003**（personal_masked）：`打开的那个三维文件里都有什么，先摸个底`
  - 期望 answer [13]，实际 top [53, 42, 30, 61, 19]，状态 matched
- **PER-004**（personal_masked）：`手上有一堆图，想做成能播的片子，还带解说`
  - 期望 answer [20]，实际 top []，状态 insufficient
- **SYN-001**（synthetic）：`kubernetes pod 的 readiness probe 探针参数怎么调`
  - 期望 refuse []，实际 top [65, 63, 57, 61, 25]，状态 matched
- **SYN-002**（synthetic）：`给 Rust 的 borrow checker 写自定义 lint 规则`
  - 期望 refuse []，实际 top [63, 13, 61, 14, 51]，状态 matched
- **SYN-004**（synthetic）：`量子色动力学里的渐近自由怎么推导出来`
  - 期望 refuse []，实际 top [70, 25, 27]，状态 matched

## 五、题目泄漏自查（达标 16/16，目标 <0.20，硬门槛 <0.25）

查询与金标节点（标题+触发词）的字符二元组 Jaccard。查询若是照节点标题反向写的，
分数就高，此时的命中率只证明管线通，不证明检索能力。

| 任务 | 类别 | 重合度 | 判定 |
|---|---|---|---|
| PER-005 | personal_masked | 0.0588 | 达标 |
| PRJ-005 | project | 0.0377 | 达标 |
| PER-006 | personal_masked | 0.0278 | 达标 |
| PER-002 | personal_masked | 0.0270 | 达标 |
| PRJ-010 | project | 0.0233 | 达标 |
| PRJ-007 | project | 0.0200 | 达标 |
| PRJ-001 | project | 0.0000 | 达标 |
| PRJ-002 | project | 0.0000 | 达标 |
| PRJ-003 | project | 0.0000 | 达标 |
| PRJ-004 | project | 0.0000 | 达标 |
| PRJ-006 | project | 0.0000 | 达标 |
| PRJ-008 | project | 0.0000 | 达标 |
| PRJ-009 | project | 0.0000 | 达标 |
| PER-001 | personal_masked | 0.0000 | 达标 |
| PER-003 | personal_masked | 0.0000 | 达标 |
| PER-004 | personal_masked | 0.0000 | 达标 |

## 六、稳健性与相似度分布

- 空查询 SYN-003：route 状态 insufficient，通过；单列计数，不计入拒答准确率（空查询相似度恒为 0，计入会抬高指标）。

- best_similarity（answer 组 16 条）：min 0.0000 / 中位 0.0435 / max 0.0990
- best_similarity（refuse 组 3 条）：min 0.0518 / 中位 0.0545 / max 0.0647
- 该字段为本轮新增的可观测项：拒答阈值应当按真实分布定，不能拍脑袋设。

## 七、已知边界

- answer 题面重合度达标 16/16，超硬门槛 0 条；重合度达标只说明题面不是照节点标题抄的，不证明检索能力更强；
- 20 条任务不足以支撑统计显著性，只能作为管线可用性的证据；
- 期望标签由执行者自标，未经第二人复核，存在标注者偏差；
- 工具成功率与人工修正次数无数据源，本轮为 unknown；
- 空查询单列计数，不进拒答准确率；拒绝越界查询的能力另按越界条数算；
- 拒答判据是 `best <= refuse_floor`，默认 0.0 与旧行为一致；字符二元组检索在中文上几乎不会降到 0，所以默认配置下仍无拒答能力；
- `history` 策略用评测开始前的 runs 快照，快照为 0 行时判 unknown 而非 0 分。
