ALTER TABLE dash_source
  ADD COLUMN last_checked_at DATETIME NULL COMMENT '最近成功检查 revision 的时间',
  ADD COLUMN last_full_sync_at DATETIME NULL COMMENT '最近完整核对成功时间';

ALTER TABLE dash_record
  ADD KEY idx_point_created (site_id, point_code, src_created_at);

-- 分离白名单与本地账号人工授权，避免重建白名单时删除本地权限。
UPDATE dash_grant g
  JOIN dash_user u ON u.id=g.user_id
  JOIN dash_whitelist w ON w.open_id=u.open_id
    AND w.site_id <=> g.site_id AND w.scene <=> g.scene
   SET g.origin='allow'
 WHERE g.origin='manual' AND g.role_label<>'管理员';
