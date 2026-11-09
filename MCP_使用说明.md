# MCP 使用说明

> MCP 是可选适配层。核心引擎仍只依赖 Python 标准库。

## 安装

使用独立虚拟环境，避免污染核心依赖：

```bat
py -m venv .venv-mcp
.venv-mcp\Scripts\python.exe -m pip install -r requirements-mcp.lock.txt
```

## 启动

默认模式只返回路由元数据与审计信息，不返回节点正文：

```bat
.venv-mcp\Scripts\python.exe 01_框架\mcp_server.py --db 05_运行数据\workspace.db
```

允许 AI 读取选中节点正文：

```bat
.venv-mcp\Scripts\python.exe 01_框架\mcp_server.py --db 05_运行数据\workspace.db --allow-context-read
```

允许 AI 记录显式反馈或读取沙箱文件：

```bat
.venv-mcp\Scripts\python.exe 01_框架\mcp_server.py --db 05_运行数据\workspace.db --allow-context-read --allow-feedback --allow-file-read
```

服务只使用 stdio，不监听网络端口。每个进程只绑定一个工作区数据库。

## MCP 客户端配置

```json
{
  "mcpServers": {
    "self-organizing-skills": {
      "command": "E:\\自组织_skills_3.0\\.venv-mcp\\Scripts\\python.exe",
      "args": [
        "E:\\自组织_skills_3.0\\01_框架\\mcp_server.py",
        "--db",
        "E:\\自组织_skills_3.0\\05_运行数据\\workspace.db",
        "--allow-context-read"
      ]
    }
  }
}
```

需要反馈或文件读取时，再显式添加：

```text
--allow-feedback
--allow-file-read
```

## 工具

| 工具 | 作用 | 默认 |
|---|---|---|
| `knowledge_route` | 路由任务，返回 run_id 和候选节点 | 可用 |
| `knowledge_read` | 读取该 run 中节点的正文、来源、版本 | 关闭 |
| `record_feedback` | 对真正使用的节点写入反馈 | 关闭 |
| `task_read_file` | 读取工作区同级沙箱内的 UTF-8 文件 | 关闭 |
| `get_run` | 查询 run、工具调用和事件链 | 可用 |
| `health` | 查询 schema、完整性和权限 | 可用 |

## 推荐调用顺序

```text
knowledge_route
→ knowledge_read
→ task_read_file（可选）
→ record_feedback（仅在明确知道 used_ids 时）
→ get_run
```

`record_feedback` 的 `used_ids` 必须属于该 run 的原路径，否则拒绝。

## 安全边界

- 不允许工具调用时另行选择数据库；
- 默认不把节点正文交给 AI；
- `knowledge_read` 必须由启动参数 `--allow-context-read` 显式开启；
- 不允许访问工作区同级 `沙箱` 之外的文件；
- 不接受相对路径和路径穿越；
- 空文件、超大文件、非 UTF-8 和读取异常都按真实失败处理；
- 越权请求记录为 `denied`；
- 执行中断可通过 `task recover` 收口为 `expired`；
- 事件只保存摘要和哈希，不保存文件正文。

## 测试

```bat
.venv-mcp\Scripts\python.exe tools\check_mcp.py
python tools\check_all.py
```

`check_mcp.py` 使用官方 MCP Client 真实启动 stdio 服务并完成工具调用；核心门禁不需要安装 MCP SDK。
