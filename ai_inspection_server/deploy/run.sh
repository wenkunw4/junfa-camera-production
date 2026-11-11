#!/bin/bash
# 按 systemd 的方式读环境变量文件（不经过 shell 展开），再执行运维命令
# 用法：/opt/ai-inspection/run.sh overview
cd /opt/ai-inspection/src
exec /opt/ai-inspection/.venv/bin/python - "$@" <<"PY"
import os, sys, runpy
for line in open("/opt/ai-inspection/env", encoding="utf-8"):
    line = line.rstrip("\n")
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        os.environ[k] = v
sys.argv = ["app.manage"] + sys.argv[1:]
sys.path.insert(0, os.getcwd())
runpy.run_module("app.manage", run_name="__main__")
PY
