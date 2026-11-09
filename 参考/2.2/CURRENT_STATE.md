# CURRENT_STATE.md · Gate 0 现场状态

> 本文件由 2026-11-07 本轮命令输出生成，不抄旧报告。
> 复现命令见文末；任何数字与你的机器不一致，先查环境，再怀疑代码。
> 重新生成方式：`python tools/check_all.py --json 05_运行数据\baseline\check_all_20261107.json`
> **2026-11-07 22:15 更新（Gate 1 六卡之后）**：测试 **218 项 / 八套**（14/19/38/19/27/46/24/31）；§8 的扫描表是 Gate 0 时点记录。

## 1. 环境

| 项 | 值 |
|---|---|
| 平台 | Windows-11-10.0.26200-SP0 |
| Python | 3.12.10（`C:\Users\XIAOMI\AppData\Local\Programs\Python\Python312\python.exe`） |
| SQLite | 3.49.1 |
| 第三方依赖 | 零（只用标准库） |

## 2. Git

| 项 | 值 |
|---|---|
| 分支 | main |
| 基线提交 | `0afb84d`（本轮 Gate 0 提交在其后） |
| 工作树 | 本轮提交后为干净 |

## 3. 主库 `01_框架\pheromone.db`

| 项 | 值 |
|---|---|
| 文件大小 | 98,304 字节（check 报 96.0 KB） |
| schema_version | 5 |
| integrity_check | ok |
| 逻辑指纹 | `78b4f81413c995c00595f723a23213930f51a946465bcd6c4041c1b5f9410d54` |
| nodes | 75（status 全 active） |
| edges | 76 |
| runs | 6 |
| tool_calls | 8（待外部执行 7、已回填 0） |
| events | 0 |
| params | 21 |
| 反馈溯源 | 无已反馈运行 |

**注**：文件字节哈希每次连接都会变（引擎连接时无条件写 `PRAGMA user_version`，只动 100 字节文件头）。实测：测试前后差异 **6 字节**，偏移 26/27、94/95、98/99，逻辑指纹与表计数完全一致。**判断是否被写脏请用逻辑指纹，不要用文件哈希。**

## 4. 备份

| 项 | 值 |
|---|---|
| 路径 | `05_运行数据\baseline\pheromone_baseline_20261107.db` |
| 备份方式 | SQLite backup API + `wal_checkpoint(TRUNCATE)` |
| 备份 SHA-256 | `d98ca9b43954114a48bf255e8d86de3e6993529fb37e8175d1f48059b90c9754` |
| 逻辑指纹 | `78b4f814…`（与源库一致，`logical_match: true`） |
| integrity_check | ok |
| 恢复方式 | 停掉所有连接 → 覆盖 `01_框架\pheromone.db` → 复算逻辑指纹应等于上值 |

## 5. `check` 原始输出（两跑一致）

```text
库: E:\自组织_skills_2.0\01_框架\pheromone.db
schema_version: 5
integrity_check: ok
节点: {'active': 75}
边: 76
运行记录: 6
工具调用: 8
  其中待外部执行: 7  已回填: 0
反馈溯源: 无已反馈运行
大小: 96.0 KB
```

两次输出 `fc /b` 比对：**找不到差异**。

## 6. 测试矩阵（按文档顺序串行）

| 顺序 | 套件 | 通过 | 失败 | 期望 | 退出码 | 耗时 |
|---|---|---|---|---|---|---|
| 1 | test_txn.py | 13 | 0 | 13 | 0 | 0.46s |
| 2 | test_draft.py | 19 | 0 | 19 | 0 | 6.01s |
| 3 | test_regression.py | 38 | 0 | 38 | 0 | 14.85s |
| 4 | test_cli_contract.py | 19 | 0 | 19 | 0 | 6.11s |
| 5 | test_from_pick.py | 27 | 0 | 27 | 0 | 4.33s |
| — | **合计** | **116** | **0** | **116** | 全 0 | 31.76s |

一条命令复现：`python tools\check_all.py`（退出码 0 = 全绿）。
测试后主库逻辑指纹仍为 `78b4f814…` —— **主库未被测试写入**。

## 7. 干净样本库 `05_运行数据\clean_sample.db`

| 项 | 值 |
|---|---|
| 来源 | 主库（只读连接） |
| 节点 | 75 → 保留 56 / 剔除 19 |
| 剔除类别 | 他-（身份）、他在做-（在办事项）、反感-（偏好）、协作-（协作偏好）、跨设备-（设备标识，含用户名/盘符/卷标） |
| 边 | 76 → 保留 58 / 剔除 18（随节点剔除） |
| params | 21（算法参数，非个人信息） |
| 使用痕迹 | runs / tool_calls / events / drafts / merge_conflicts / node_versions 全部为空 |
| 机器标识扫描 | XIAOMI / ESD-USB / YZ\ / C:\Users **0 命中** |
| integrity_check | ok |
| 清单 | `05_运行数据\clean_sample_manifest.json`（含逐条剔除 id 与理由） |

## 8. 陈旧说法扫描（`python tools\scan_stale.py`）

| 模式 | 命中 | 状态 |
|---|---|---|
| 旧绝对路径（可执行） | 76 处 / 7 文件 → **0** | 已修复，见 `06_审计\Gate0_文档差异清单_20261107.md` |
| 旧绝对路径（历史快照） | 8 处 / 5 文件 | 冻结不清洗 |
| 旧绝对路径（故意警告句） | 5 处 / 3 文件 | 已改写为“已完成替换” |
| 不带版本的 python 命令 | 3 处 | 全是 shebang 行，Windows 忽略，无害 |
| 旧阈值 0.85 | 8 处 | 属迁移代码与测试断言，正常 |
| 旧 schema 4 | 4 处 | 只在历史审计文档 |
| 旧测试总数 88 项 | 4 处 | 只在历史审计文档 |
| 当前 218 项 | 见 §3 | 以 `check_all.py` 实测为准 |
| 节点数 75 | 12 处 | 与实测一致 |

## 9. 已知缺陷（本轮发现，未修，留给 Gate 1）

1. **`demo.db` 被版本控制跟踪，但测试会删掉重建。**
   证据：`01_框架\test_cli_contract.py:82-86` — 先 `os.remove(demo_db)` 再 `run(["demo"])`。
   后果：每次全绿之后工作树必然出现 `demo.db` 被修改，`git status` 不再干净，“再跑一次结果一致”在文件层面不成立。
   处置：本轮仅停止跟踪（`.gitignore` 加入 demo.db），把测试改到临时目录属 Gate 1。
2. **引擎每次连接写 `PRAGMA user_version`**，导致主库文件哈希必变。
   证据：提交 `0afb84d` 的根因定位；本轮 6 字节差异实测。
   处置：判据改用逻辑指纹；是否取消该写入属 Gate 1 评估（会影响 schema 升级逻辑）。
3. **`00_交接总览_从这里开始.md` 第 22 条与代码矛盾。**
   文档说“`demo` 会清空主库”，但 `test_cli_contract.py:89` 断言 `demo 不碰主库`（前后 mtime 相等）。
   处置：已在本轮改写该条为“`demo` 默认写脚本目录的 `demo.db`，不碰主库；只在临时副本上验证”。

## 10. 复现命令（三条）

```bash
cd /d E:\自组织_skills_2.0
"C:\Users\XIAOMI\AppData\Local\Programs\Python\Python312\python.exe" tools\check_all.py
"C:\Users\XIAOMI\AppData\Local\Programs\Python\Python312\python.exe" tools\scan_stale.py
```

## 11. 本轮没做的（别当成已验证）

- 未做跨机器复现（只有本机证据）。
- 未改任何业务逻辑、阈值、k、随机种子。
- 未触碰 Gate 1 的六项行为修复（`used_ids`、0.5 中性、拒答、撤销、布尔 score、事件 scope）。
- `verdict` 仍为 **tie**：75 个节点信息素全 1.0、`events` 0 行真实反馈。任何“信息素让检索更准”的说法此刻都不成立。
