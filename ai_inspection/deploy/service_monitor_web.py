# -*- coding: utf-8 -*-
"""Web 服务监控 (王大人 2026-07-06 10:30 拍板)
- 0 依赖 (Python 内置 http.server)
- 打开浏览器: http://127.0.0.1:8765
- 顶部: 服务状态 + 按钮 (启动/停止/重启/暂停/恢复)
- 中间: app.log / out.log / err.log 实时刷新
"""
import os
import sys
import time
import threading
import subprocess
import webbrowser
from pathlib import Path
from http.server import HTTPServer, BaseHTTPRequestHandler
import json

# ─────────────────────────────────────────
# 配置
# ─────────────────────────────────────────
INSTALL_DIR = Path(os.environ.get("AI_INSPECTION_DIR", r"D:\ai_inspection"))
SERVICE_NAME = "AiInspection"
NSSM = INSTALL_DIR / "deploy" / "nssm.exe"
LOG_FILE = INSTALL_DIR / "logs" / "app.log"
SERVICE_OUT_LOG = INSTALL_DIR / "logs" / "service.out.log"
SERVICE_ERR_LOG = INSTALL_DIR / "logs" / "service.err.log"
HOST = "127.0.0.1"
PORT = 8765

# ─────────────────────────────────────────
# NSSM 操作
# ─────────────────────────────────────────
def run_nssm(args, timeout=10):
    try:
        r = subprocess.run(
            [str(NSSM)] + args,
            capture_output=True, text=True, timeout=timeout,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
        )
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except subprocess.TimeoutExpired:
        return -1, "", "timeout"
    except Exception as e:
        return -1, "", str(e)


def service_status():
    rc, out, _ = run_nssm(["status", SERVICE_NAME])
    s = out.strip()
    if "SERVICE_RUNNING" in s: return "Running"
    if "SERVICE_PAUSED" in s: return "Paused"
    if "SERVICE_START_PENDING" in s: return "Starting"
    if "SERVICE_STOP_PENDING" in s: return "Stopping"
    if "SERVICE_STOPPED" in s: return "Stopped"
    return "Unknown"


def service_action(action):
    if action == "restart":
        run_nssm(["stop", SERVICE_NAME])
        time.sleep(2)
        run_nssm(["start", SERVICE_NAME])
    else:
        run_nssm([action, SERVICE_NAME])


# ─────────────────────────────────────────
# 日志读取
# ─────────────────────────────────────────
def tail_lines(path, n=200):
    if not path.exists():
        return [f"[WARN] log file not found: {path}"]
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()
        return lines[-n:] if len(lines) > n else lines
    except Exception as e:
        return [f"[ERROR] {e}"]


# ─────────────────────────────────────────
# HTML 页面
# ─────────────────────────────────────────
INDEX_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<title>AI Inspection Service Monitor v2.5.10</title>
<style>
  * { box-sizing: border-box; }
  body { font-family: "Segoe UI", "Microsoft YaHei", sans-serif; margin: 0; padding: 0; background: #1e1e1e; color: #d4d4d4; }
  .header { background: #2d2d30; padding: 12px 20px; border-bottom: 1px solid #3e3e42; display: flex; align-items: center; gap: 12px; }
  .header h1 { margin: 0; font-size: 16px; font-weight: 600; }
  .status { padding: 6px 14px; border-radius: 4px; font-weight: 600; font-size: 14px; }
  .Running { background: #1e7e34; color: white; }
  .Stopped { background: #c82333; color: white; }
  .Paused { background: #d39e00; color: white; }
  .Starting, .Stopping { background: #0066cc; color: white; }
  .Unknown { background: #555; color: white; }
  .actions { padding: 10px 20px; background: #252526; border-bottom: 1px solid #3e3e42; display: flex; gap: 6px; flex-wrap: wrap; }
  button { padding: 6px 14px; border: 1px solid #3e3e42; background: #0e639c; color: white; border-radius: 3px; cursor: pointer; font-size: 13px; }
  button:hover { background: #1177bb; }
  button.danger { background: #a1260d; }
  button.danger:hover { background: #c43517; }
  button.warn { background: #d39e00; }
  button.warn:hover { background: #f0b400; }
  button.refresh { background: #3e3e42; }
  button.refresh:hover { background: #555; }
  .tabs { display: flex; background: #2d2d30; border-bottom: 1px solid #3e3e42; }
  .tab { padding: 8px 18px; cursor: pointer; border-right: 1px solid #3e3e42; font-size: 13px; }
  .tab.active { background: #1e1e1e; border-bottom: 2px solid #007acc; }
  .tab:hover:not(.active) { background: #37373d; }
  .log-container { padding: 0; height: calc(100vh - 145px); overflow: auto; }
  .log-content { padding: 10px 20px; font-family: "Cascadia Code", "Consolas", monospace; font-size: 12px; line-height: 1.5; white-space: pre-wrap; word-break: break-all; }
  .log-panel { display: none; height: 100%; overflow: auto; }
  .log-panel.active { display: block; }
  .footer { background: #007acc; color: white; padding: 4px 20px; font-size: 12px; }
  .info { font-size: 12px; color: #888; margin-left: auto; }
</style>
</head>
<body>
<div class="header">
  <h1>AI Inspection Service Monitor (v2.5.10)</h1>
  <span>状态:</span>
  <span id="status" class="status Unknown">查询中</span>
  <span class="info">服务名: AiInstallation | 安装目录: D:\ai_inspection</span>
</div>

<div class="actions">
  <button onclick="act('start')">▶ 启动</button>
  <button onclick="act('stop')" class="danger">■ 停止</button>
  <button onclick="act('restart')" class="warn">↻ 重启</button>
  <button onclick="act('pause')">⏸ 暂停</button>
  <button onclick="act('resume')">▶ 恢复</button>
  <button onclick="refreshAll()" class="refresh">🔄 刷新</button>
  <button onclick="openDir()" class="refresh">📂 打开目录</button>
</div>

<div class="tabs">
  <div class="tab active" data-tab="app" onclick="switchTab('app')">app.log (主程序)</div>
  <div class="tab" data-tab="out" onclick="switchTab('out')">service.out.log</div>
  <div class="tab" data-tab="err" onclick="switchTab('err')">service.err.log</div>
</div>

<div class="log-container">
  <div id="panel-app" class="log-panel active"><pre class="log-content" id="log-app">加载中...</pre></div>
  <div id="panel-out" class="log-panel"><pre class="log-content" id="log-out">加载中...</pre></div>
  <div id="panel-err" class="log-panel"><pre class="log-content" id="log-err">加载中...</pre></div>
</div>

<div class="footer" id="footer">启动中...</div>

<script>
const REFRESH_MS = 1000;

function switchTab(name) {
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.querySelectorAll('.log-panel').forEach(p => p.classList.remove('active'));
  document.querySelector(`[data-tab="${name}"]`).classList.add('active');
  document.getElementById(`panel-${name}`).classList.add('active');
}

async function fetchJSON(url) {
  const r = await fetch(url);
  return await r.json();
}

async function refreshStatus() {
  try {
    const data = await fetchJSON('/api/status');
    const el = document.getElementById('status');
    el.className = 'status ' + data.status;
    el.textContent = data.status;
  } catch (e) {
    document.getElementById('status').textContent = 'Error';
  }
}

async function refreshLog(name) {
  try {
    const data = await fetchJSON(`/api/log/${name}?lines=200`);
    const el = document.getElementById(`log-${name}`);
    el.textContent = data.content;
    el.parentElement.scrollTop = el.parentElement.scrollHeight;
  } catch (e) {
    document.getElementById(`log-${name}`).textContent = '[ERROR] ' + e;
  }
}

function refreshAll() {
  refreshStatus();
  refreshLog('app');
  refreshLog('out');
  refreshLog('err');
  document.getElementById('footer').textContent = '最后刷新: ' + new Date().toLocaleString('zh-CN');
}

async function act(action) {
  document.getElementById('footer').textContent = '执行: ' + action + ' ...';
  try {
    const r = await fetchJSON(`/api/action?action=${action}`);
    document.getElementById('footer').textContent = r.message || '完成: ' + action;
  } catch (e) {
    document.getElementById('footer').textContent = '失败: ' + e;
  }
  setTimeout(refreshAll, 2000);
}

function openDir() {
  fetch('/api/open-dir').catch(() => {});
}

refreshAll();
setInterval(refreshAll, REFRESH_MS);
</script>
</body>
</html>"""


# ─────────────────────────────────────────
# HTTP Handler
# ─────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # 静默访问日志

    def do_GET(self):
        if self.path == "/" or self.path == "/index.html":
            self._send_html(INDEX_HTML)
        elif self.path.startswith("/api/status"):
            self._send_json({"status": service_status()})
        elif self.path.startswith("/api/log/"):
            name = self.path.split("/")[-1].split("?")[0]
            path_map = {"app": LOG_FILE, "out": SERVICE_OUT_LOG, "err": SERVICE_ERR_LOG}
            log_path = path_map.get(name, LOG_FILE)
            content = "".join(tail_lines(log_path, 200))
            self._send_json({"name": name, "content": content})
        elif self.path.startswith("/api/action"):
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            action = qs.get("action", [""])[0]
            if action in ("start", "stop", "restart", "pause", "resume"):
                service_action(action)
                self._send_json({"ok": True, "message": f"已执行: {action}"})
            else:
                self._send_json({"ok": False, "message": f"未知动作: {action}"})
        elif self.path.startswith("/api/open-dir"):
            try:
                os.startfile(str(INSTALL_DIR))
                self._send_json({"ok": True})
            except Exception as e:
                self._send_json({"ok": False, "message": str(e)})
        else:
            self.send_error(404)

    def _send_html(self, html):
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def main():
    print(f"[START] AI Inspection Service Monitor (Web UI)")
    print(f"[INFO]  install dir: {INSTALL_DIR}")
    print(f"[INFO]  Python:      {sys.executable}")
    print(f"[INFO]  listen:      http://{HOST}:{PORT}")
    print(f"[INFO]  opening browser...")

    server = HTTPServer((HOST, PORT), Handler)
    threading.Timer(1.0, lambda: webbrowser.open(f"http://{HOST}:{PORT}")).start()

    print(f"[READY] press Ctrl+C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[STOP] bye")
        server.shutdown()


if __name__ == "__main__":
    main()
