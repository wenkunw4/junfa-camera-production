"""Run locally on the Docker host in a maintenance window. No image pulls or volume deletion."""
import argparse
import http.client
import json
import socket
import subprocess
import time
import urllib.request

MODEL = "qwen3.8:latest"
OLD = "ollama-before-inspection-p2"
NEW = "ollama-inspection-p2"
MARK = "inspection.parallel.source"


def docker(*args):
    return subprocess.check_output(["docker", "-H", "unix:///var/run/docker.sock", *args]).decode().strip()


def inspect(name):
    return json.loads(docker("container", "inspect", name))[0]


class Engine(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(45)
        self.sock.connect("/var/run/docker.sock")


def prepare(old):
    cfg, host = old["Config"].copy(), old["HostConfig"].copy()
    labels = dict(cfg.get("Labels") or {})
    if "com.docker.compose.project" in labels or host.get("AutoRemove") or MARK in labels:
        raise RuntimeError("Managed, auto-remove or already upgraded container. No changes.")
    if host["NetworkMode"] not in ("host", "bridge", "default"):
        raise RuntimeError("Custom network requires original deployment definition.")
    env = dict(entry.split("=", 1) for entry in cfg["Env"] if "=" in entry)
    root = env.get("OLLAMA_MODELS") or "/root/.ollama/models"
    mounts = old["Mounts"]
    if not any(root == m["Destination"] or root.startswith(m["Destination"].rstrip("/") + "/") for m in mounts):
        raise RuntimeError("Model storage is not mounted. Refusing to replace container.")
    targets = {s.split(":")[1] for s in host.get("Binds") or [] if ":" in s}
    targets.update(m["Target"] for m in host.get("Mounts") or [] if m.get("Source"))
    if any(m["Destination"] not in targets for m in mounts) or host.get("VolumesFrom"):
        raise RuntimeError("Unresolved mount. No changes.")
    if env.get("OLLAMA_NUM_PARALLEL", "0") not in ("0", "1"):
        raise RuntimeError("Parallelism already configured. No changes.")
    labels[MARK] = old["Id"]
    env["OLLAMA_NUM_PARALLEL"] = "2"
    cfg.update(Image=old["Image"], Labels=labels, HostConfig=host,
               Env=[k+"="+v for k,v in env.items()])
    return cfg


def restore(old, current):
    if (current["Config"].get("Labels") or {}).get(MARK) != old["Id"]:
        raise RuntimeError("Backup mismatch")
    if current["State"]["Running"]:
        docker("stop", "-t", "45", current["Id"])
    if current["Name"] == "/ollama":
        docker("rename", current["Id"], NEW)
    if inspect(old["Id"])["Name"] != "/ollama":
        docker("rename", old["Id"], "ollama")
    policy = current["HostConfig"]["RestartPolicy"]
    restart = policy["Name"] or "no"
    if restart == "on-failure" and policy.get("MaximumRetryCount"):
        restart += ":" + str(policy["MaximumRetryCount"])
    docker("update", "--restart=no", current["Id"])
    docker("update", "--restart="+restart, old["Id"])
    docker("start", old["Id"])
    print("Original container started. Check docker exec ollama ollama ps")


def probe():
    for _ in range(30):
        try:
            docker("exec", "ollama", "ollama", "list")
            break
        except subprocess.CalledProcessError:
            time.sleep(2)
    else:
        raise RuntimeError("Ollama not ready")
    body = dict(model=MODEL, messages=[dict(role="user", content="Reply with OK")],
                reasoning_effort="none", stream=False, max_tokens=64)
    req = urllib.request.Request("http://127.0.0.1:11434/v1/chat/completions",
                                 json.dumps(body).encode(), {"Content-Type":"application/json"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=150) as response:
        msg = json.load(response)["choices"][0]["message"]
    if not msg.get("content") or msg.get("reasoning") or msg.get("reasoning_content") or "<think>" in msg["content"]:
        raise RuntimeError("No usable response or reasoning still returned")
    ps = docker("exec", "ollama", "ollama", "ps")
    print(ps)
    if not any(line.startswith(MODEL+" ") and "100% GPU" in line for line in ps.splitlines()):
        raise RuntimeError("Model not fully GPU resident")


def main(action):
    if action == "rollback":
        return restore(inspect(OLD), inspect("ollama"))
    old = inspect("ollama")
    cfg = prepare(old)
    names = docker("ps", "-a", "--format", "{{.Names}}").splitlines()
    if not old["State"]["Running"] or OLD in names or NEW in names:
        raise RuntimeError("Container stopped or backup name occupied")
    print("Original image", old["Image"], "network", cfg["HostConfig"]["NetworkMode"])
    print(docker("exec", "ollama", "ollama", "ps"))
    if action == "check":
        print("Preflight OK. No changes.")
        return
    engine = Engine("localhost")
    engine.request("POST", "/containers/create?name="+NEW, json.dumps(cfg),
                   {"Content-Type":"application/json"})
    response = engine.getresponse()
    if response.status != 201:
        raise RuntimeError("Docker create failed, original untouched: HTTP %d" % response.status)
    candidate = inspect(json.load(response)["Id"])
    def mounts(container):
        return sorted(json.dumps(m, sort_keys=True) for m in container["Mounts"])
    if mounts(candidate) != mounts(old):
        raise RuntimeError("Mount mismatch. Original untouched.")
    try:
        docker("update", "--restart=no", old["Id"])
        docker("stop", "-t", "45", old["Id"])
        docker("rename", old["Id"], OLD)
        docker("rename", candidate["Id"], "ollama")
        docker("start", candidate["Id"])
        probe()
    except BaseException:
        restore(old, inspect(candidate["Id"]))
        raise
    print("OLLAMA_NUM_PARALLEL=2. Verify real image throughput through New API.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["check", "apply", "rollback"], nargs="?", default="check")
    main(parser.parse_args().action)
