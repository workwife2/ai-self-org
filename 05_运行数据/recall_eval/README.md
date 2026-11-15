# 召回评测标注协议（正本）

> 这个文件是 `query_labels.jsonl` 的协议正本，也是门禁的校验对象。
> 门禁会从下面 `jsonl` 代码块里**原样**提取样例去跑校验器；样例改坏，门禁直接红。
> 所以这里的样例必须始终是可校验通过的合法标注，不允许写"示意用的假数据"。

## 一、绑定关系

标注不是孤立的一张表，它绑定在一份确定的实验口径上，口径写在同一目录的 `evaluation_config.json`：

| 项 | 含义 |
|---|---|
| `active_db_path` | 评测用的真实工作库（不是 `clean_sample.db`） |
| `schema_version` | 记录标注时库的 schema 版本 |
| `node_catalog_sha256` | 所有 active 节点的 `id + title + trigger` 排序后取 SHA-256，是判断依据 |
| `labels_path` | 标注文件位置 |
| `db_sha256_aux` | 整库文件哈希，只是辅助证据；WAL 或运行数据变化不算口径变化 |

节点目录一变，旧标注立即拒绝计算（退出码 4），必须重跑 `eval_binding.py init` 并重新标注。

## 二、每行字段

| 字段 | 必填 | 说明 |
|---|---|---|
| `query` | 是 | 用户真实会问的一句话，照原话写，不润色。同一文件内不许重复。 |
| `relevant_node_ids` | 是 | 这个问题应该命中的节点 id，非空整数数组，必须是当前库里真实存在的 id。 |
| `task_type` | 是 | 短分类词：`archive` / `organize` / `lookup` / `decide` 之类。 |
| `notes` | 否 | 为什么判它相关，方便以后复核。 |
| `annotator` | 是 | 标注人自己的名字或代号。**必填，不许靠默认值**；`auto` / `system` / `ai` / `gpt` / `alita` / `model` 等机器来源一律拒绝。 |
| `annotated_at` | 是 | ISO 8601 带时区，如 `2026-11-14T10:00:00+08:00`。 |
| `source_task_id` | 否 | 对应 `real_tasks.jsonl` 里的 `task_id`。优先标真实做过的任务。 |

## 三、样例（门禁原样校验这一段）

```jsonl
{"query": "客户合同签完之后该怎么归档", "relevant_node_ids": [1], "task_type": "archive", "notes": "问的是归档动作，应命中归档节点", "annotator": "样例演示", "annotated_at": "2026-11-14T10:00:00+08:00"}
{"query": "上周的会议记录放到哪里了", "relevant_node_ids": [2], "task_type": "lookup", "notes": "找位置，属于检索类", "annotator": "样例演示", "annotated_at": "2026-11-14T10:05:00+08:00"}
{"query": "这件事要不要先问一下法务", "relevant_node_ids": [3], "task_type": "decide", "notes": "判断要不要走审批", "annotator": "样例演示", "annotated_at": "2026-11-14T10:10:00+08:00"}
```

样例里的 `relevant_node_ids` 用的是 `1/2/3`，这三个 id 在样本库和产品工作库里都存在。你标自己的数据时必须换成自己库里真实的 id。

## 四、怎么用

```bat
cd /d D:\ai_自组织\01_版本迭代\自组织_skills_3.0
set PY=D:\APP\5.2\python\bin\python.exe

rem 1. 先把评测口径绑到真实工作库（会写 evaluation_config.json）
rem    --db 是必填：指向你自己的真实工作库，不要用 clean_sample.db
%PY% tools\eval_binding.py init --db D:\路径\到你的真实工作库.db

rem 2. 人工往 query_labels.jsonl 里写标注（一行一条，不许脚本生成）

rem 3. 校验：看条数、标注人、sha256
%PY% tools\validate_recall_labels.py

rem 4. 算基线：Recall@1/3/5/10、MRR（只读，不改信息素）
%PY% tools\recall_baseline.py
```

## 五、退出码

| 码 | 含义 |
|---|---|
| 0 | 有标注且全部合格 |
| 1 | 标注不合格（缺字段、`annotator` 是机器来源、引用不存在的节点、`query` 重复） |
| 2 | 评测配置缺失或不可用 |
| 3 | 无标注，不能计算（不给 0 分、不给占位数字） |
| 4 | 节点目录指纹不一致，拒绝计算 |

## 六、纪律

1. 标注只能人填，不许脚本生成、不许 AI 代填、不许用样例冒充真实标注。
2. 空文件就是 0 条标注：校验器和基线都退出 3，只说「无标注，不能计算。」。
3. 评测库只从 `evaluation_config.json` 来，不再默认读 `clean_sample.db`；缺配置直接退出 2。
4. 评测全程只读，不写库、不建侧车文件、不动信息素。
