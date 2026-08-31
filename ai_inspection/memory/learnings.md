# Learnings

## mock OpenAI 工厂类（不 mock 实例）
**问题**: BaseAIProvider 切 KEY 时会 `OpenAI(api_key=...)` 重建 client。
如果用 `patch.object(provider._client.chat.completions, "create", ...)`，
切 KEY 后新 client 不在 mock 范围内，会触发真实网络调用。

**解法**: patch `OpenAI` 工厂类本身（`patch.object(module, "OpenAI", factory)`）。
工厂每次返回带 side_effect 的 mock client。

**关键技巧 - per-key side_effects**:
```python
def factory(api_key="", **kw):
    c = MagicMock()
    c.api_key = api_key
    if isinstance(per_key, dict):
        c.chat.completions.create = MagicMock(side_effect=per_key.get(api_key, []))
    else:
        c.chat.completions.create = MagicMock(side_effect=per_key)
    return c
```

列表共享会让所有 KEY 共享同一组 side_effects（按调用顺序消耗），
多个 KEY 切换时容易耗尽。dict 模式按 KEY 隔离 side_effects 更稳定。

## MagicMock side_effect 耗尽会抛 StopIteration
**症状**: 测试报 `ZhipuError: 调用异常:`。
**原因**: `side_effect=[...]` 列表用完后再调用，MagicMock 抛 StopIteration，
被外层 `except Exception` 捕获，映射到 ZhipuError。
**修复**: 提供足够的 side_effect 项，或用 function-based side_effect。

## 多 KEY 池设计
- 启动时 `random.randint(0, len-1)` 选 1 个 KEY（避免雪崩）
- 限流器 / 信号量按 KEY 独立：`dict[key, TokenBucket]` / `dict[key, Semaphore]`
- 429/5xx 触发切 KEY：每个 KEY 自己的 `max_retries` 次重试耗尽才切
- 所有 KEY 都失败 → 抛 `AllKeysExhaustedError`（不无限重试）
- 单 KEY 模式（v2.3 兼容）：pool_size=1 时仍抛原异常（不抛 AllKeysExhaustedError）

## 不在 chat 中把架构改动讲完才动手
王大人在 60+ 小区项目里三次反复调整方向：
1. 改单 base → 混合 base（主 base + 小区 base）
2. 混合 base → 单 base + 多进程（最终还是 60+ 进程）
教训：先问清部署规模再动手设计数据结构。

## v2.4 部署架构（最终版）
- 60+ 小区独立部署（局域网不互通）
- 5-10 个飞书 base × 60+ 进程
- 每进程读 1 个 base（inspection_unit 过滤自己小区）
- 5-10 个智谱 KEY / 进程（启动随机选 1 个）
- systemd `@.service` 模板：60+ 进程共享一个 service 文件
- v2.4 取消混合 base 架构（所有表在同一 base）
