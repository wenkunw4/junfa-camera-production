"""一次性回填天问处理状态，默认只预览，不发送飞书通知。"""
import argparse
import contextlib
import os
from pathlib import Path

from dotenv import dotenv_values
from monitor_tianwen_feedback import SQL, db, load, starrocks, sync_order_status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hub-env", required=True, type=Path)
    parser.add_argument("--monitor-env", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    required = {
        args.hub_env: ("AI_INSPECTION_DB_HOST", "AI_INSPECTION_DB_USER", "AI_INSPECTION_DB_PASS"),
        args.monitor_env: ("TW_FEEDBACK_DB_HOST", "TW_FEEDBACK_DB_USER", "TW_FEEDBACK_DB_PASSWORD"),
    }
    for path, keys in required.items():
        if not path.is_file():
            parser.error(f"配置文件不存在：{path}")
        values = dotenv_values(path)
        missing = [key for key in keys if not values.get(key)]
        if missing:
            parser.error(f"{path.name} 缺少配置：{', '.join(missing)}")
        prefix = "TW_FEEDBACK_" if path == args.monitor_env else "AI_INSPECTION_DB_"
        os.environ.update({key: value for key, value in values.items() if key.startswith(prefix) and value})
    config = load().db
    if config.database != "aivideo":
        parser.error("目标库须是 aivideo")
    with contextlib.closing(db.connect(config)) as conn:
        since = db.scalar(conn, "SELECT MIN(sent_at) FROM ai_inspection_order "
                                "WHERE channel='tianwen' AND state='created' AND tw_order_id<>''")
        if since is None:
            print("没有可回填的天问派单记录")
            return
        with contextlib.closing(starrocks()) as source:
            with source.cursor() as cursor:
                cursor.execute(SQL, (since, since, since))
                feedback = cursor.fetchall()
            sync_order_status(source, conn, feedback, apply=args.apply)


if __name__ == "__main__":
    main()
