# P1-04 MCP 接入验收证据

> 生成日期：2026-11-10  
> 状态：MCP 适配器与权限边界已实现，效果学习仍未证明。

## 官方 SDK

- 包：`mcp==2.3.0`
- 依赖清单：`requirements-mcp.txt`
- 完整锁文件：`requirements-mcp.lock.txt`
- 核心引擎不导入 MCP SDK。

## 工具发现

官方 MCP Client 发现六个工具：

```text
get_run
health
knowledge_read
knowledge_route
record_feedback
task_read_file
```

## 端到端调用

已验证：

- `knowledge_route` 返回 `run_id`、候选和证据；
- `knowledge_read` 在显式 `--allow-context-read` 后返回正文、来源和版本；
- `record_feedback` 显式 used_ids，记录来源 `mcp`；
- 路径外的 used_id 被拒绝；
- `task_read_file` 真实读取沙箱文件并形成 run/node/call/event；
- 越界读取记录为 `denied`；
- `get_run` 可以回溯工具与事件；
- 默认权限下 context read、feedback 和 file read 均拒绝；
- stdout 只承载 MCP 协议，服务日志走 stderr。

## 预期结果

```text
MCP 集成测试：25 项通过
核心全量门禁：401 项通过
schema_version: 7
integrity_check: ok
```

## 明确未验证

- 负载、并发客户端和长时间运行；
- `expired` 的真实 MCP 超时来源（核心状态迁移已单测）；
- 跨平台文件权限行为；
- 真实 AI 客户端的行为质量和任务收益。
