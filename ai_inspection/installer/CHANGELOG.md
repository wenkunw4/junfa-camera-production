# Changelog

> 摄像头智能巡检 v2.5.8 安装器变更日志
> 维护: 金柱 (全栈开发)

## [0.2.1] - 2026-07-02

### Changed
- Python 3.12.4 → 3.10.2 (王大人 01:21 拍板, 兼容老 OS 小区电脑)
- 教程 `docs/BUILD_EXE_GUIDE.md` 同步改 3.10.2 下载链接
- 资源说明 `deploy/README.md` 同步改 3.10.2 + 备注 Win7/8/10/11 兼容
- `build.py` 加 `sys.version_info >= (3, 10) and sys.version_info < (3, 11)` 范围检查
- `requirements.txt` 锁定 PyQt5==5.15.10 / cryptography==42.0.5 / pywin32==306

### Added
- 测试 `tests/test_python_310_compat.py` (4 个测试, 验证文档/build.py/requirements 一致性)

## [0.2.0] - 2026-07-01

### Added
- PyQt5 3-Tab GUI (9 字段, 必填校验)
- 8 步后台安装 (D 盘预检 + Fernet 加密 + NSSM 服务)
- Inno Setup 套壳 (5 步教程)
- 5 大模型厂商配置 (智谱/通义/文心/豆包/DeepSeek)
- 集成测 15 个 + 单元测 18 个 + GUI 测 12 个
