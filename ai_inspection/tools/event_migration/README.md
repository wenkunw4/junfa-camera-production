# 飞书业务表迁移工具

2026-11-15起，飞书巡检推送不再收集工单处理和AI误判反馈。

当前反馈入口停用工具为 `retire_feedback.py`，默认只读预览；加 `--apply`
才执行已确认范围的变更。生产执行前先看本次方案和逐表动作清单。

新增地块使用项目 `.claude/skills/onboard-inspection-site/scripts/onboard.py`
及当前线上模板。接入脚本会检查：所有通知无反馈按钮、反馈表单未分享、反馈回写停用。
如果失败，先核查模板，不要重新打开分享或反馈流程。

以下为历史一次性配置入口，已停用其命令行执行，不能用于新的接入或重试：

- `prepare_business_v13.py`
- `monitor_cutover_v292.py` 的历史切换监控命令（保留可导入的接口辅助函数）
- `create_phase2_business_20261029.py`
- `activate_phase2_business_20261030.py` 的 `apply`
- `onboard_shuijing_20261030.py`
- `onboard_yidun_a16_20261104.py`
- `onboard_songshan_phase2_20261104.py`

这些文件保留原实现供审计；模块中的通用只读/数据映射函数可继续被已有工具导入。
历史卡片、反馈记录与关联字段不在本次删除范围，表级权限与看板也不在本次修改范围。
