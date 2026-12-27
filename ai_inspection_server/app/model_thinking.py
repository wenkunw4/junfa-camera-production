"""Inspection only. Audit has its own model settings."""
from .cells import field

KEY = "vision-model-library-v1"
LINK = "巡检模型ID"


VLLM_BASE = "http://127.0.0.1:18139/v1"
LOCAL_BASE = "http://127.0.0.1:11434"


def direct(fields, items):
    item = items.get(fields.get(LINK))
    if not item or not item.get("direct"):
        return False
    current = dict(provider=field(fields, "厂商"), model=field(fields, "模型版本"),
                   base=field(fields, "接口地址"))
    return identity(current) == identity(item)


def identity(item):
    return (item["provider"].strip().lower(), item["model"].strip(), item["base"].strip().rstrip("/"))


def automatic(model, base):
    if model == "qwen3.8:latest" and base.rstrip("/") == "https://chat.wy-jf.com:3000/v1":
        return "openai"
    if model.lower() == "qwen3.6-flash":
        return "qwen"
    return ""


def options(item):
    _, model, base = identity(item)
    if item.get("direct"):
        mode = item.get("thinking")
        opts = {"think": mode == "on"} if mode in ("on", "off") else {}
        if item.get("vllm"):
            opts["vllm"] = True
        return opts
    if model.lower() == "glm-4.1v-thinking-flash":
        return {}
    auto = automatic(model, base)
    mode = item.get("thinking") or ("off" if auto else "default")
    if mode not in ("off", "on"):
        return {}
    protocol = item.get("thinking_api") or "auto"
    if protocol == "auto":
        # New API 的 Ollama 渠道可透传布尔 think，4B 不使用分级思考。
        # 仅在管理员显式选择开关时生效，保留历史配置的模型默认行为。
        if model.lower() == "qwen3.5:4b" and base == "https://chat.wy-jf.com:3000/v1":
            return {"think": mode == "on"}
        protocol = auto
    enabled = mode == "on"
    if protocol == "qwen":
        return {"enable_thinking": enabled}
    if protocol == "openai":
        return {"reasoning_effort": "medium" if enabled else "none"}
    if protocol == "thinking":
        return {"thinking": {"type": "enabled" if enabled else "disabled"}}
    return {}


def resolve(fields, items):
    current = dict(provider=field(fields, "厂商"), model=field(fields, "模型版本"),
                   base=field(fields, "接口地址"))
    return resolve_item(current, items, fields.get(LINK))


def resolve_item(current, items, key=None):
    # Standalone legacy configurations can share settings only on an unambiguous match.
    if key in items and identity(items[key]) == identity(current):
        return options(items[key])
    matches = [v for v in items.values() if not v.get("direct") and identity(v) == identity(current)]
    return options(matches[0] if len(matches) == 1 else current)
