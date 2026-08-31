---
name: video-inspection-results
description: Use the 视频巡检测试 Feishu connector to inspect table schemas and safely read, create, update, or bulk-maintain video inspection result records in Feishu Bitable, including uploading inspection screenshots as attachments. Trigger for 飞书视频巡检结果、巡检记录查询、新增巡检记录、更新复核状态、上传巡检截图 or related maintenance.
---

# 飞书视频巡检结果维护

使用本插件的 MCP 工具维护飞书多维表格中的视频巡检结果。

## 操作顺序

1. 如果连接状态未知，调用 `check_feishu_connection`。
2. 如果没有 `table_id`，调用 `list_inspection_tables` 发现目标表。
3. 第一次接触一张表，或字段可能变化时，调用 `list_inspection_fields`。
4. 读取列表用 `search_inspection_records`，读取单条用 `get_inspection_record`。
5. 新增前核对字段类型和单选/多选选项，再调用 `create_inspection_record`。
6. 更新前先调用 `get_inspection_record` 核对 record_id 和当前值，再调用 `update_inspection_record`，且只提交需要变化的字段。

## 写入约束

- 不猜测 `app_token`、`table_id`、`record_id`、字段名或选项值。
- 用户用自然语言描述字段时，以 `list_inspection_fields` 的结果映射到准确字段名。
- 更新已有记录前，向用户明确将修改哪条记录和哪些字段；如果目标不唯一，继续只读查询直到唯一。
- 不提供删除能力。用户要求删除时，说明当前连接器只支持安全的查询、新增和部分更新。
- 飞书返回权限错误时，提示检查应用权限、应用版本是否发布，以及该应用是否已获得目标多维表格的文档权限。

## 结果截断

列表类工具返回 `truncated`。为 `true` 时不要当成全量结果汇报，应说明还有更多记录，
并通过收窄 `filter` 或提高 `max_records` 再查一次。

## 附件

附件字段不能直接写文件路径：

1. 先调用 `upload_inspection_attachment`，传本地文件路径。
2. 把返回的 `field_value`（形如 `[{"file_token": "..."}]`）作为该附件字段的值。
3. 再调用 `create_inspection_record` 或 `update_inspection_record` 写入。

普通附件字段用默认的 `parent_type: bitable_file`，图片字段用 `bitable_image`。
单个文件上限 20 MB。上传前向用户确认要传哪个文件——这个工具会读取本机文件并发送到飞书，
不要上传用户没有明确指定的路径。

## 批量写入

`batch_create_inspection_records` 和 `batch_update_inspection_records` 只在确实需要批量回填时使用；
单条操作一律用单条工具。批量更新前必须先查询确认这批 `record_id` 就是目标记录，
并把将要修改的记录条数和字段告诉用户。

## 查询筛选

`search_inspection_records.filter` 使用飞书查询记录接口的结构化筛选对象。例如筛选“AI判定结果”为“违规”：

```json
{
  "conjunction": "and",
  "conditions": [
    {
      "field_name": "AI判定结果",
      "operator": "is",
      "value": ["违规"]
    }
  ]
}
```

排序使用对象数组，例如按“巡检时间”倒序：

```json
[
  {"field_name": "巡检时间", "desc": true}
]
```

字段名必须来自当前目标表的字段列表，不能照抄示例后直接写入。
