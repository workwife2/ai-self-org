#!/usr/bin/env python3
"""Local browser launcher for the self-organizing knowledge workspace."""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pheromone_engine as pe


APP_VERSION_FALLBACK = "3.36"   # 版本信息.txt 读不到时才用它
MAX_BODY = 2 * 1024 * 1024


def install_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _detect_version() -> str:
    """版本号只认安装目录的版本信息.txt，读不到用内置值。"""
    try:
        text = (install_dir() / "版本信息.txt").read_text(encoding="utf-8")
        for line in text.splitlines():
            s = line.strip()
            if not s.startswith("版本"):
                continue
            for sep in ("：", ":"):
                if sep in s:
                    v = s.split(sep, 1)[1].strip()
                    if v:
                        return v
    except Exception:
        pass
    return APP_VERSION_FALLBACK


APP_VERSION = _detect_version()
APP_NAME = "自组织 Skills " + APP_VERSION


class AppState:
    def __init__(self, db_path: Path, base: Path | None = None):
        self.base = base or install_dir()
        self.db_path = db_path.resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        (self.db_path.parent / "沙箱").mkdir(exist_ok=True)
        (self.base / "备份").mkdir(exist_ok=True)
        store = pe.Store(str(self.db_path))
        store.close()
        self.token = secrets.token_urlsafe(24)
        pe.register_app_token(str(self.db_path), self.token)

    def _store(self) -> pe.Store:
        return pe.Store(str(self.db_path))

    def user_confirm(self, data: dict[str, Any]) -> dict[str, Any]:
        store = self._store()
        try:
            run_id = data.get("run_id")
            node_id = data.get("node_id")
            if "actor" in data:
                store.add_event(run_id if isinstance(run_id, int) else None,
                                node_id if isinstance(node_id, int) else None,
                                "user_confirm_rejected", pe.SCOPE_SHADOW, 0.0,
                                json.dumps({"v": 1, "reason": "forged_actor"}, ensure_ascii=False))
                raise ValueError("确认必须来自受信入口，不能自带 actor")
            eid = store.record_user_confirm(int(run_id), node_id, data.get("content"),
                                            app_token=self.token)
            return {"ok": True, "event_id": int(eid)}
        finally:
            store.close()

    def status(self) -> dict[str, Any]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            counts = {}
            for table in ("nodes", "edges", "runs", "tool_calls", "events"):
                counts[table] = int(
                    conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                )
            schema = int(conn.execute("PRAGMA user_version").fetchone()[0])
            integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        finally:
            conn.close()
        return {
            "app": APP_NAME,
            "database": str(self.db_path),
            "schema_version": schema,
            "integrity": integrity,
            "counts": counts,
            "mcp_executable": str(self.base / "自组织SkillsMCP.exe"),
        }

    def add_node(self, title: str, trigger: str, body: str, tool: str) -> dict[str, Any]:
        if not title.strip() or not trigger.strip():
            raise ValueError("标题和触发词不能为空")
        store = self._store()
        try:
            node_id = store.add_node(title.strip(), trigger.strip(), body.strip(),
                                     tool.strip())
            return {"ok": True, "node_id": node_id}
        finally:
            store.close()

    def route(self, query: str, k: int) -> dict[str, Any]:
        if not query.strip():
            raise ValueError("查询不能为空")
        store = self._store()
        try:
            result = pe.Engine(store).route(query.strip(), k=max(1, min(int(k), 20)))
            nodes = []
            for pos, node in enumerate(result.nodes):
                nodes.append({
                    "id": node["id"],
                    "title": node["title"],
                    "trigger": node["trigger"],
                    "body": node["body"],
                    "tool": node["tool"],
                    "pheromone": round(float(node["pheromone"]), 4),
                    "score": round(float(result.scores[pos]), 6),
                })
            return {
                "ok": True,
                "run_id": result.run_id,
                "status": result.status,
                "best_similarity": round(float(result.best_similarity), 6),
                "nodes": nodes,
            }
        finally:
            store.close()

    def feedback(self, run_id: int, score: float, used_ids: list[int]) -> dict[str, Any]:
        store = self._store()
        try:
            ok = pe.Engine(store).record_feedback(
                run_id, score, used_ids=used_ids, source=pe.SCOPE_USER
            )
            return {"ok": bool(ok)}
        finally:
            store.close()

    def backup(self) -> dict[str, Any]:
        target = self.base / "备份" / f"workspace_{time.strftime('%Y%m%d_%H%M%S')}.db"
        source = sqlite3.connect(self.db_path)
        dest = sqlite3.connect(target)
        try:
            source.backup(dest)
            check = dest.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            dest.close()
            source.close()
        if check != "ok":
            raise RuntimeError(f"备份完整性检查失败：{check}")
        return {"ok": True, "path": str(target)}

    def mcp_config(self) -> dict[str, Any]:
        return {
            "mcpServers": {
                "self-organizing-skills": {
                    "command": str(self.base / "自组织SkillsMCP.exe"),
                    "args": [
                        "--db", str(self.db_path),
                        "--allow-context-read",
                        "--allow-file-read",
                        "--allow-feedback",
                        "--allow-learning-write",
                    ],
                }
            }
        }


HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>自组织 Skills 3.33</title>
<style>
:root{--ink:#14213d;--blue:#2563eb;--sky:#eaf2ff;--line:#d8e1f0;--ok:#087f5b;--warn:#b45309}
*{box-sizing:border-box}body{margin:0;background:#f4f7fb;color:var(--ink);font:15px/1.55 "Microsoft YaHei",system-ui,sans-serif}
header{background:linear-gradient(130deg,#173b7a,#2563eb);color:white;padding:26px max(20px,calc((100vw - 1080px)/2))}
h1{margin:0 0 5px;font-size:28px}.sub{opacity:.82}main{max-width:1080px;margin:22px auto;padding:0 18px;display:grid;gap:18px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:18px}.card{background:white;border:1px solid var(--line);border-radius:14px;padding:18px;box-shadow:0 8px 20px #173b7a0d}
h2{margin:0 0 12px;font-size:19px}.status{display:grid;grid-template-columns:repeat(5,1fr);gap:8px;margin-bottom:14px}
.pill{background:var(--sky);border-radius:10px;padding:10px;text-align:center}.pill b{display:block;font-size:20px;color:var(--blue)}
label{display:block;font-weight:600;margin:10px 0 5px}input,textarea{width:100%;border:1px solid #bfcbe0;border-radius:9px;padding:10px;font:inherit;background:#fff}
textarea{min-height:86px;resize:vertical}button{border:0;border-radius:9px;padding:10px 15px;background:var(--blue);color:#fff;font:inherit;font-weight:700;cursor:pointer;margin:12px 8px 0 0}
button.secondary{background:#e7edf7;color:var(--ink)}button:disabled{opacity:.45;cursor:default}.msg{min-height:22px;margin-top:10px;color:var(--ok)}.error{color:#b42318!important}
.result{border:1px solid var(--line);border-radius:12px;padding:13px;margin-top:12px}.result h3{margin:0 0 6px;font-size:17px}.meta{color:#667085;font-size:13px}.body{white-space:pre-wrap;margin-top:8px;max-height:190px;overflow:auto}
.empty{color:#667085;text-align:center;padding:30px}.config{white-space:pre-wrap;background:#111827;color:#d1fae5;padding:14px;border-radius:10px;overflow:auto}
.footer{text-align:center;color:#667085;font-size:13px;padding:0 0 28px}@media(max-width:760px){.grid{grid-template-columns:1fr}.status{grid-template-columns:repeat(2,1fr)}}
</style>
</head>
<body>
<header><h1>自组织 Skills 3.33</h1><div class="sub">本地数据 · 本地连接 · 显式授权</div></header>
<main>
<section class="card">
  <h2>本地工作区</h2>
  <div id="status" class="status"></div>
  <div class="meta" id="dbpath"></div>
  <button class="secondary" onclick="refresh()">刷新</button>
  <button class="secondary" onclick="backup()">备份数据库</button>
  <button class="secondary" onclick="openFolder()">打开工作目录</button>
  <button class="secondary" onclick="quitApp()">退出程序</button>
  <div class="meta">用完请点「退出程序」再关浏览器，后台服务才会停止；数据在每次保存、查询、反馈后已经写入磁盘。</div>
</section>
<section class="card">
  <h2>添加一条知识</h2>
  <label>标题</label><input id="title" placeholder="例如：合同归档规则">
  <label>触发词</label><input id="trigger" placeholder="用户可能怎样提到它">
  <label>正文（只保存在本机）</label><textarea id="body"></textarea>
  <label>工具名（可留空）</label><input id="tool" placeholder="可选">
  <button id="addBtn" onclick="addNode()">保存到本地</button><span id="addMsg" class="msg"></span>
</section>
<section class="card">
  <h2>查找知识</h2>
  <label>你现在要做什么？</label><input id="query" placeholder="用自然语言描述任务">
  <button id="routeBtn" onclick="route()">开始查找</button><span id="routeMsg" class="msg"></span>
  <div id="results" class="empty">结果会显示在这里</div>
</section>
<section class="card">
  <h2>连接你的 AI</h2>
  <p>把下面的配置复制到支持 MCP 的 AI 客户端。默认只返回路由信息，正文读取需要配置中的 <code>--allow-context-read</code>。</p>
  <button onclick="showConfig()">生成连接配置</button>
  <button class="secondary" onclick="copyConfig()">复制配置</button>
  <pre id="config" class="config" hidden></pre>
</section>
</main>
<div class="footer">关闭此窗口不会删除本地数据。程序只监听本机 127.0.0.1。</div>
<script>
const TOKEN = "__APP_TOKEN__";
let lastResult = null, configText = "", feedbackLocked = false;
const esc = s => String(s ?? "");
async function api(path, opt={}){
  opt.headers = Object.assign({"X-App-Token":TOKEN,"Content-Type":"application/json"}, opt.headers||{});
  const r = await fetch(path, opt);
  const data = await r.json();
  if(!r.ok || data.ok === false) throw new Error(data.error || "请求失败");
  return data;
}
async function refresh(){
  try{
    const s=await api("/api/status");
    document.getElementById("status").innerHTML =
      `<div class="pill"><b>${s.counts.nodes}</b>知识</div><div class="pill"><b>${s.counts.runs}</b>查询</div>`+
      `<div class="pill"><b>${s.counts.events}</b>事件</div><div class="pill"><b>${s.schema_version}</b>版本</div>`+
      `<div class="pill"><b>${s.integrity}</b>完整性</div>`;
    document.getElementById("dbpath").textContent = "数据文件：" + s.database;
  }catch(e){document.getElementById("dbpath").textContent=e.message}
}
async function addNode(){
  const b=document.getElementById("addBtn"), m=document.getElementById("addMsg");
  b.disabled=true;m.className="msg";m.textContent="正在保存…";
  try{
    const d=await api("/api/add",{method:"POST",body:JSON.stringify({
      title:document.getElementById("title").value,
      trigger:document.getElementById("trigger").value,
      body:document.getElementById("body").value,
      tool:document.getElementById("tool").value})});
    m.textContent=`已保存，知识编号 ${d.node_id}`;
    document.getElementById("title").value="";
    document.getElementById("trigger").value="";
    document.getElementById("body").value="";
    document.getElementById("tool").value="";
    refresh();
  }catch(e){m.className="msg error";m.textContent=e.message}finally{b.disabled=false}
}
async function route(){
  const b=document.getElementById("routeBtn"), m=document.getElementById("routeMsg");
  b.disabled=true;m.className="msg";m.textContent="正在本地查找…";
  try{
    lastResult=await api("/api/route",{method:"POST",body:JSON.stringify({
      query:document.getElementById("query").value,k:5})});
    m.textContent = lastResult.nodes.length ? `找到 ${lastResult.nodes.length} 条候选` : "没有找到可用知识";
    render(lastResult);refresh();
  }catch(e){m.className="msg error";m.textContent=e.message}finally{b.disabled=false}
}
function render(d){
  feedbackLocked=false;
  const root=document.getElementById("results");
  if(!d.nodes.length){root.className="empty";root.textContent="没有找到可用知识。可以补充知识后重试。";return}
  root.className="";root.innerHTML="";
  d.nodes.forEach(n=>{
    const div=document.createElement("div");div.className="result";
    div.innerHTML=`<h3></h3><div class="meta"></div><div class="body"></div>`;
    div.querySelector("h3").textContent=`#${n.id} ${n.title}`;
    div.querySelector(".meta").textContent=`匹配分 ${n.score.toFixed(4)} · 信息素 ${n.pheromone.toFixed(2)} · 触发词：${n.trigger}`;
    div.querySelector(".body").textContent=n.body||"（没有正文）";
    const good=document.createElement("button");good.textContent="这条有用";good.onclick=()=>feedback(n.id,1);
    const bad=document.createElement("button");bad.textContent="这条不对";bad.onclick=()=>feedback(n.id,0);
    div.appendChild(good);div.appendChild(bad);root.appendChild(div);
  });
}
function setFeedbackButtons(disabled){document.querySelectorAll("#results .result button").forEach(b=>{b.disabled=disabled})}
async function feedback(id,score){
  if(!lastResult||feedbackLocked)return;
  const runId=lastResult.run_id;
  feedbackLocked=true;setFeedbackButtons(true);
  const m=document.getElementById("routeMsg");m.className="msg";m.textContent="正在记录反馈…";
  try{
    const d=await api("/api/feedback",{method:"POST",body:JSON.stringify({run_id:runId,score,used_ids:[id]})});
    if(!d||d.ok!==true)throw new Error("反馈未被接受");
    if(!lastResult||lastResult.run_id!==runId)return;
    m.className="msg";m.textContent="反馈已记录";
  }catch(e){
    if(!lastResult||lastResult.run_id!==runId)return;
    feedbackLocked=false;setFeedbackButtons(false);
    m.className="msg error";m.textContent=e.message||"反馈失败";
  }
}
async function backup(){
  try{const d=await api("/api/backup",{method:"POST",body:"{}"});document.getElementById("dbpath").textContent="备份完成："+d.path}
  catch(e){alert(e.message)}
}
async function openFolder(){try{await api("/api/open-folder",{method:"POST",body:"{}"})}catch(e){alert(e.message)}}
async function quitApp(){try{await api("/api/shutdown",{method:"POST",body:"{}"})}catch(e){}document.body.innerHTML="<main><section class=\"card\"><h2>已退出</h2><p>后台服务已停止，数据已经保存在 work\\workspace.db。可以直接关闭这个页面。</p></section></main>"}
async function showConfig(){
  try{const d=await api("/api/config");configText=JSON.stringify(d,null,2);const p=document.getElementById("config");p.hidden=false;p.textContent=configText}
  catch(e){alert(e.message)}
}
async function copyConfig(){
  if(!configText)await showConfig();if(!configText)return;
  try{await navigator.clipboard.writeText(configText);document.getElementById("config").textContent="已复制。\n\n"+configText}
  catch(e){const p=document.getElementById("config");p.hidden=false;p.textContent=configText}
}
refresh();
</script>
</body></html>
"""
HTML = HTML.replace("自组织 Skills 3.33", "自组织 Skills " + APP_VERSION)
HTML = HTML.replace("SelfOrganizingSkills/3.33", "SelfOrganizingSkills/" + APP_VERSION)


class Handler(BaseHTTPRequestHandler):
    server_version = "SelfOrganizingSkills/" + APP_VERSION

    @property
    def app(self) -> AppState:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        try:
            with (self.app.base / "运行日志.txt").open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {fmt % args}\n")
        except Exception:
            pass

    def _allowed(self, parsed) -> bool:
        supplied = self.headers.get("X-App-Token", "")
        if not supplied:
            supplied = parse_qs(parsed.query).get("token", [""])[0]
        return secrets.compare_digest(supplied, self.app.token)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > MAX_BODY:
            raise ValueError("请求内容为空或过大")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("请求必须是 JSON 对象")
        return data

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/":
            if not self._allowed(parsed):
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "无效的本地会话"})
                return
            body = HTML.replace("__APP_TOKEN__", self.app.token).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if not self._allowed(parsed):
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "无效的本地会话"})
            return
        try:
            if parsed.path == "/api/status":
                self._send_json(HTTPStatus.OK, self.app.status())
            elif parsed.path == "/api/config":
                self._send_json(HTTPStatus.OK, self.app.mcp_config())
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "接口不存在"})
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if not self._allowed(parsed):
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "无效的本地会话"})
            return
        try:
            data = self._read_json()
            if parsed.path == "/api/add":
                result = self.app.add_node(
                    str(data.get("title", "")), str(data.get("trigger", "")),
                    str(data.get("body", "")), str(data.get("tool", "")),
                )
            elif parsed.path == "/api/route":
                result = self.app.route(str(data.get("query", "")), int(data.get("k", 5)))
            elif parsed.path == "/api/feedback":
                result = self.app.feedback(
                    int(data["run_id"]), float(data["score"]),
                    [int(x) for x in data.get("used_ids", [])],
                )
            elif parsed.path == "/api/backup":
                result = self.app.backup()
            elif parsed.path == "/api/open-folder":
                os.startfile(self.app.db_path.parent)  # type: ignore[attr-defined]
                result = {"ok": True}
            elif parsed.path == "/api/user-confirm":
                result = self.app.user_confirm(data)
            elif parsed.path == "/api/shutdown":
                result = {"ok": True}
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "接口不存在"})
                return
            self._send_json(HTTPStatus.OK, result)
        except (ValueError, KeyError, TypeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})


def run_server(state: AppState, port: int, open_browser: bool) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.app = state  # type: ignore[attr-defined]
    url = f"http://127.0.0.1:{server.server_port}/?token={state.token}"
    (state.base / "启动地址.txt").write_text(url + "\n", encoding="utf-8")
    if open_browser:
        threading.Timer(0.35, lambda: webbrowser.open(url)).start()
    server.serve_forever()


SELFTEST_DIR_PREFIX = "self-organizing-skills-selftest-"
COUNTER_TABLES = ("nodes", "edges", "runs", "events", "tool_calls", "run_steps")


def _readonly_counts(db_path: Path) -> dict[str, int] | None:
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        counts: dict[str, int] = {}
        for table in COUNTER_TABLES:
            try:
                counts[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            except sqlite3.Error:
                counts[table] = 0
        return counts
    finally:
        conn.close()


def nonempty_reason(db_path: Path) -> str | None:
    if not db_path.exists():
        return None
    try:
        size = db_path.stat().st_size
    except OSError:
        return "目标数据库无法读取。"
    if size == 0:
        return None
    counts = _readonly_counts(db_path)
    if counts is None:
        return "目标文件已有内容但不是可读的数据库。"
    if sum(counts.values()) > 0:
        detail = " / ".join(f"{k}={v}" for k, v in counts.items())
        return f"目标数据库已有数据（{detail}）。"
    return None


def remove_tree(path: Path) -> None:
    for _ in range(5):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.2)


def selftest(db_path: Path | None, force_write: bool = False,
             base: Path | None = None) -> int:
    result_base = base or install_dir()
    result_base.mkdir(parents=True, exist_ok=True)
    work_root: Path | None = None
    if db_path is None:
        work_root = Path(tempfile.mkdtemp(prefix=SELFTEST_DIR_PREFIX))
        work_db = work_root / "selftest.db"
        run_base = work_root
        is_temp = True
        forced = False
    else:
        work_db = db_path
        run_base = result_base
        is_temp = False
        forced = bool(force_write)
        if not force_write:
            reason = nonempty_reason(work_db)
            if reason:
                result = {
                    "ok": False,
                    "refused": True,
                    "version": APP_VERSION,
                    "db": str(work_db),
                    "temp": False,
                    "forced": False,
                    "reason": reason,
                    "hint": "默认自检不会写入已有数据的库；要检查程序请不带 --db 用临时库，"
                            "确实要往这条库写测试数据才加 --force-selftest-write。",
                }
                text = json.dumps(result, ensure_ascii=False)
                (result_base / "自检结果.json").write_text(text + "\n", encoding="utf-8")
                print(text)
                return 2
    try:
        state = AppState(work_db, base=run_base)
        one = state.add_node("启动测试", "如何确认程序能启动", "本地工作区已就绪。", "")
        routed = state.route("怎么确认能启动", 5)
        backup = state.backup()
        result = {
            "ok": one["ok"] and routed["ok"] and backup["ok"],
            "refused": False,
            "version": APP_VERSION,
            "db": str(state.db_path),
            "temp": is_temp,
            "forced": forced,
            "node_id": one["node_id"],
            "route_status": routed["status"],
            "route_nodes": len(routed["nodes"]),
            "backup": backup["path"],
        }
        text = json.dumps(result, ensure_ascii=False)
        (result_base / "自检结果.json").write_text(text + "\n", encoding="utf-8")
        print(text)
        return 0 if result["ok"] else 1
    finally:
        if work_root is not None:
            remove_tree(work_root)


def write_config(db_path: Path) -> int:
    state = AppState(db_path)
    target = state.base / "AI连接配置.json"
    target.write_text(
        json.dumps(state.mcp_config(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(target)
    return 0


def explain_failure(exc: BaseException, db_path: Path) -> str:
    text = str(exc)
    lowered = text.lower()
    # pheromone_engine 把底层 sqlite 错误包成自己的 DBError，必须单独识别
    db_error = isinstance(exc, getattr(pe, "DBError", ()))
    if isinstance(exc, PermissionError):
        reason = "程序没有权限写入这个位置。"
        hint = "请把整个文件夹解压到你自己的目录（例如桌面、文档或 D 盘）后重试，"
        hint += "不要放在 C:\\Program Files 或只读盘里。"
    elif isinstance(exc, (NotADirectoryError, FileExistsError)) or "winerror 183" in lowered:
        reason = "数据路径上有一个同名的普通文件挡住了，程序没法在那里建文件夹。"
        hint = "把挡路的那个文件改名或移走，再重新启动；也可以换一个数据位置。"
    elif isinstance(exc, FileNotFoundError):
        reason = "数据位置所在的文件夹不存在，也无法自动创建。"
        hint = "请换一个已经存在、并且能写入的文件夹。"
    elif (isinstance(exc, sqlite3.DatabaseError) or db_error) and "not a database" in lowered:
        reason = "这个文件不是有效的数据库文件，可能被别的程序改过或拷贝时损坏了。"
        hint = "把它移到别处留档，程序会重新建一个空库；或者换一个新的 .db 路径。"
    elif db_error or isinstance(exc, sqlite3.OperationalError):
        reason = "数据库打不开：路径无效、文件被别的程序占用，或文件格式不对。"
        hint = "请确认没有其他程序正在使用它，再换一个能写入的路径重试。"
    else:
        reason = "准备本地数据时出错。"
        hint = "请把整个文件夹解压到你自己的目录后重试。"
    return (
        "启动失败。\n\n"
        f"数据位置：{db_path}\n"
        f"原因：{reason}\n"
        f"怎么办：{hint}\n\n"
        "完整技术细节写在同目录的 运行日志.txt 里。"
    )


def report_failure(exc: BaseException, db_path: Path, interactive: bool) -> None:
    message = explain_failure(exc, db_path)
    base = install_dir()
    try:
        (base / "启动错误.txt").write_text(message, encoding="utf-8")
    except Exception:
        message += "\n（启动错误.txt 写不进去，请检查文件夹权限。）"
    try:
        with (base / "运行日志.txt").open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} 启动失败\n")
            f.write(traceback.format_exc())
            f.write("\n")
    except Exception:
        pass
    if sys.stderr is not None:
        try:
            print(message, file=sys.stderr)
        except Exception:
            pass
    if interactive:
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, message, f"{APP_NAME} 启动失败", 0x10)
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--db", default="")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--force-selftest-write", action="store_true")
    parser.add_argument("--write-config", action="store_true")
    args = parser.parse_args(argv)
    default_db = install_dir() / "work" / "workspace.db"
    db_path = Path(args.db).expanduser() if args.db else default_db
    if not db_path.is_absolute():
        db_path = (Path.cwd() / db_path).resolve()
    interactive = not (args.selftest or args.write_config or args.db or args.no_browser)
    try:
        if args.selftest:
            # 只有显式给 --db 才动那条库；默认自检一律走临时库
            return selftest(db_path if args.db else None, args.force_selftest_write)
        if args.write_config:
            return write_config(db_path)
        state = AppState(db_path)
        run_server(state, args.port, not args.no_browser)
        return 0
    except Exception as exc:
        report_failure(exc, db_path, interactive)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
