from app.model_thinking import options, resolve_item


def test_defaults_and_overrides():
    local = dict(provider="本地", model="qwen3.8:latest", base="https://chat.wy-jf.com:3000/v1/")
    assert options(local) == {"reasoning_effort": "none"}
    assert options(dict(local, base="https://example.org")) == {}
    assert options(dict(local, model="qwen3.6-flash")) == {"enable_thinking": False}
    assert options(dict(local, model="GLM-4.1V-Thinking-Flash", thinking="off", thinking_api="thinking")) == {}
    assert options(dict(local, thinking="default")) == {}
    assert options(dict(local, thinking="on", thinking_api="thinking")) == {"thinking":{"type":"enabled"}}
    items = {"one":dict(local, thinking="on")}
    assert resolve_item(local, items) == {"reasoning_effort":"medium"}
    items["two"] = dict(local, thinking="default")
    assert resolve_item(local, items) == options(local)
    assert resolve_item(local, items, "two") == {}
