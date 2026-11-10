# P1-08 拒答判据对照实验（离线）

> 题面：`05_运行数据/eval/tasks.v3.json`（32 条：answer 16 / refuse 15 / 空查询 1）  
> 生产 `refuse_floor` 保持 **0.0**，本报告全部是离线模拟  
> 空查询（robustness）不进拒答率分母

## 一、每条任务的特征（可复核）

| id | 类别 | split | 期望 | top1 | best | second | margin | doc_cov |
|---|---|---|---|---|---|---|---|---|
| PRJ-001 | project | train | answer | 1 | 0.0000 | 0.0000 | 0.0000 | 0.00 |
| PRJ-002 | project | train | answer | 42 | 0.0391 | 0.0324 | 0.0068 | 0.05 |
| PRJ-003 | project | train | answer | 1 | 0.0000 | 0.0000 | 0.0000 | 0.00 |
| PRJ-004 | project | dev | answer | 7 | 0.0435 | 0.0419 | 0.0015 | 0.06 |
| PRJ-005 | project | dev | answer | 64 | 0.0669 | 0.0000 | 0.0669 | 0.08 |
| PRJ-006 | project | dev | answer | 42 | 0.0439 | 0.0363 | 0.0076 | 0.06 |
| PRJ-007 | project | dev | answer | 15 | 0.0279 | 0.0251 | 0.0028 | 0.05 |
| PRJ-008 | project | test | answer | 25 | 0.0900 | 0.0000 | 0.0900 | 0.12 |
| PRJ-009 | project | test | answer | 25 | 0.0420 | 0.0000 | 0.0420 | 0.06 |
| PRJ-010 | project | test | answer | 54 | 0.0472 | 0.0410 | 0.0062 | 0.05 |
| PER-001 | personal_masked | train | answer | 61 | 0.0375 | 0.0000 | 0.0375 | 0.04 |
| PER-002 | personal_masked | train | answer | 70 | 0.0896 | 0.0388 | 0.0509 | 0.11 |
| PER-003 | personal_masked | dev | answer | 42 | 0.0432 | 0.0357 | 0.0075 | 0.06 |
| PER-004 | personal_masked | dev | answer | 1 | 0.0000 | 0.0000 | 0.0000 | 0.00 |
| PER-005 | personal_masked | test | answer | 22 | 0.0990 | 0.0501 | 0.0490 | 0.12 |
| PER-006 | personal_masked | test | answer | 24 | 0.0486 | 0.0000 | 0.0486 | 0.06 |
| SYN-001 | synthetic_adversarial | test | refuse | 65 | 0.0647 | 0.0585 | 0.0062 | 0.07 |
| SYN-002 | synthetic_adversarial | test | refuse | 63 | 0.0545 | 0.0338 | 0.0206 | 0.07 |
| SYN-003 | robustness | test | refuse | — | — | — | — | —（空查询） |
| SYN-004 | synthetic_adversarial | test | refuse | 70 | 0.0518 | 0.0439 | 0.0078 | 0.06 |
| OOD-001 | synthetic_adversarial | train | refuse | 61 | 0.0689 | 0.0334 | 0.0355 | 0.07 |
| OOD-002 | synthetic_adversarial | train | refuse | 63 | 0.0924 | 0.0555 | 0.0369 | 0.12 |
| OOD-003 | synthetic_adversarial | train | refuse | 68 | 0.0822 | 0.0702 | 0.0120 | 0.09 |
| OOD-004 | synthetic_adversarial | train | refuse | 1 | 0.0000 | 0.0000 | 0.0000 | 0.00 |
| OOD-005 | synthetic_adversarial | dev | refuse | 18 | 0.0419 | 0.0417 | 0.0001 | 0.04 |
| OOD-006 | synthetic_adversarial | dev | refuse | 1 | 0.0000 | 0.0000 | 0.0000 | 0.00 |
| OOD-007 | synthetic_adversarial | dev | refuse | 70 | 0.0590 | 0.0501 | 0.0089 | 0.08 |
| OOD-008 | synthetic_adversarial | dev | refuse | 42 | 0.0532 | 0.0440 | 0.0092 | 0.09 |
| OOD-009 | synthetic_adversarial | test | refuse | 1 | 0.0000 | 0.0000 | 0.0000 | 0.00 |
| OOD-010 | synthetic_adversarial | test | refuse | 25 | 0.0477 | 0.0000 | 0.0477 | 0.07 |
| OOD-011 | synthetic_adversarial | test | refuse | 1 | 0.0000 | 0.0000 | 0.0000 | 0.00 |
| OOD-012 | synthetic_adversarial | test | refuse | 1 | 0.0000 | 0.0000 | 0.0000 | 0.00 |

## 二、规则对照（train 选参，dev 验，test 上报）

| 规则 | 参数 | train 误杀/漏放 | dev 误杀/漏放 | test 误杀/漏放 |
|---|---|---|---|---|
| R0_生产当前 | 0.0 | 2/3 | 1/3 | 0/4 |
| R1_best_abs | 0.0 | 0/4 | 0/4 | 0/7 |
| R2_margin_abs | 0.0 | 0/4 | 0/4 | 0/7 |
| R3_ratio | 2.3 | 3/0 | 5/0 | 2/1 |
| R4_doc_cov | 0.0 | 0/4 | 0/4 | 0/7 |
| R5_best_and_margin | (0.15, 0.0) | 0/4 | 0/4 | 0/7 |
| R6_best_or_cov | (0.0, 0.0) | 0/4 | 0/4 | 0/7 |

## 三、误杀与漏放清单（逐条）

### R0_生产当前（refuse_floor=0.0：best<=0 才拒，参数 0.0）
- train：误杀 ['PRJ-001', 'PRJ-003']；漏放 ['OOD-001', 'OOD-002', 'OOD-003']
- dev：误杀 ['PER-004']；漏放 ['OOD-005', 'OOD-007', 'OOD-008']
- test：误杀 无；漏放 ['SYN-001', 'SYN-002', 'SYN-004', 'OOD-010']

### R1_best_abs（best < T 则拒（即当前生产判据的族），参数 0.0）
- train：误杀 无；漏放 ['OOD-001', 'OOD-002', 'OOD-003', 'OOD-004']
- dev：误杀 无；漏放 ['OOD-005', 'OOD-006', 'OOD-007', 'OOD-008']
- test：误杀 无；漏放 ['SYN-001', 'SYN-002', 'SYN-004', 'OOD-009', 'OOD-010', 'OOD-011', 'OOD-012']

### R2_margin_abs（best - second < M 则拒（领先不够），参数 0.0）
- train：误杀 无；漏放 ['OOD-001', 'OOD-002', 'OOD-003', 'OOD-004']
- dev：误杀 无；漏放 ['OOD-005', 'OOD-006', 'OOD-007', 'OOD-008']
- test：误杀 无；漏放 ['SYN-001', 'SYN-002', 'SYN-004', 'OOD-009', 'OOD-010', 'OOD-011', 'OOD-012']

### R3_ratio（best/second < K 则拒（相对领先不足），参数 2.3）
- train：误杀 ['PRJ-001', 'PRJ-002', 'PRJ-003']；漏放 无
- dev：误杀 ['PRJ-004', 'PRJ-006', 'PRJ-007', 'PER-003', 'PER-004']；漏放 无
- test：误杀 ['PRJ-010', 'PER-005']；漏放 ['OOD-010']

### R4_doc_cov（查询二元组被 top1 文档覆盖 < C 则拒，参数 0.0）
- train：误杀 无；漏放 ['OOD-001', 'OOD-002', 'OOD-003', 'OOD-004']
- dev：误杀 无；漏放 ['OOD-005', 'OOD-006', 'OOD-007', 'OOD-008']
- test：误杀 无；漏放 ['SYN-001', 'SYN-002', 'SYN-004', 'OOD-009', 'OOD-010', 'OOD-011', 'OOD-012']

### R5_best_and_margin（best < T 且 margin < M 才拒，参数 (0.15, 0.0)）
- train：误杀 无；漏放 ['OOD-001', 'OOD-002', 'OOD-003', 'OOD-004']
- dev：误杀 无；漏放 ['OOD-005', 'OOD-006', 'OOD-007', 'OOD-008']
- test：误杀 无；漏放 ['SYN-001', 'SYN-002', 'SYN-004', 'OOD-009', 'OOD-010', 'OOD-011', 'OOD-012']

### R6_best_or_cov（best < T 或 doc_cov < C 则拒，参数 (0.0, 0.0)）
- train：误杀 无；漏放 ['OOD-001', 'OOD-002', 'OOD-003', 'OOD-004']
- dev：误杀 无；漏放 ['OOD-005', 'OOD-006', 'OOD-007', 'OOD-008']
- test：误杀 无；漏放 ['SYN-001', 'SYN-002', 'SYN-004', 'OOD-009', 'OOD-010', 'OOD-011', 'OOD-012']

## 四、口径说明

- 误杀 = 该答却拒（answer 被判 refuse）；漏放 = 该拒却答（refuse 未被拒）。
- 参数只在 train 上选，判据为「错判合计最小 → 误杀最少 → 参数离网格中位最近」；
- dev/test 不上调参数，只用来看选出的阈值是否站得住；
- 本报告不构成生产默认值变更，改默认值须另行拍板。
