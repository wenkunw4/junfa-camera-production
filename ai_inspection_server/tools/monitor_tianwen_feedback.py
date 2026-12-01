"""监控天问巡检工单的人工作业反馈。用 --init-chat 绑定目的群，之后由调度器周期执行。"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlencode

import pymysql
import requests
from PIL import Image, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import db
from app.config import FeishuConfig, load
from app.feishu import Feishu, FeishuError

STATE = Path(os.environ.get("TW_FEEDBACK_STATE_PATH") or "/var/lib/ai-inspection-tw-feedback/state.sqlite3")
IMAGE_ROOT = Path(os.environ.get("AI_INSPECTION_IMAGE_ROOT") or "/data/ai_inspection_images")
TW_BASE_URL = (os.environ.get("AI_INSPECTION_TW_BASE_URL") or "https://twhr.wy-jf.com").rstrip("/")
CHAT_NAME = "AI视频巡检运维群"
MARKERS = r"误判|误报|识别(?:错误|有误)|错报"
UNCONFIRMED = re.compile(r"(?:并非|排除|不是|不属于|非|没有|无|可能|疑似|怀疑|是否|有无|如有|若有|如果|避免|防止|以免|减少|排查是否|待核实)(?:是|存在|属于|发生)?(?:AI|系统|摄像头|监控|模型)?$", re.I)
HEADER = re.compile(r"【AI巡检\s+AIX-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}】", re.I)


def starrocks():
    return pymysql.connect(host=os.environ["TW_FEEDBACK_DB_HOST"], port=9030,
                           user=os.environ["TW_FEEDBACK_DB_USER"], password=os.environ["TW_FEEDBACK_DB_PASSWORD"],
                           database="tidb_sync_combine", charset="utf8mb4", autocommit=True,
                           cursorclass=pymysql.cursors.DictCursor, connect_timeout=8, read_timeout=60)


def feishu():
    return Feishu(FeishuConfig(app_id=os.environ["FEISHU_APP_ID"], app_secret=os.environ["FEISHU_APP_SECRET"]))


def confirmed(text):
    for m in re.finditer(MARKERS, re.sub(r"\s+", "", text), re.I):
        if not UNCONFIRMED.search(m.string[:m.start()]) and not re.match(r"[？?]|待核实|可能性", m.string[m.end():]):
            return True
    return False


# 按反馈时间回看启用后的整个区间，补晚同步的记录。当前状态取主表，反馈取人工处理、撤销及回访。
SQL = """
WITH orders AS (
    SELECT id, comm_id, incident_num, incident_content, incident_state, cancel_time, cancel_reasons
      FROM tb_incident_record WHERE incident_content LIKE '%%【AI巡检 AIX-%%'
), feedback AS (
    SELECT o.id, o.comm_id, p.deal_time AS at_time, p.incident_action AS action,
           get_json_string(cast(p.deal_content AS string),'$.content') AS note,
           get_json_string(cast(p.deal_content AS string),'$.file') AS feedback_files
      FROM orders o JOIN tb_incident_dealprocess p ON p.incident_id=o.id AND p.comm_id=o.comm_id
     WHERE p.deal_time >= %s AND p.incident_action <> '提交'
    UNION ALL
    SELECT id, comm_id, cancel_time, '撤销原因', cancel_reasons, NULL FROM orders WHERE cancel_time >= %s
    UNION ALL
    SELECT o.id,o.comm_id,r.reply_time,'回访',
           concat_ws('，',nullif(r.reply_memo,''),nullif(r.close_reply_memo,''),nullif(r.unsuccessful_reply_reasons,'')), NULL
      FROM orders o JOIN tb_incident_reply r ON o.id=r.incident_id AND o.comm_id=r.comm_id WHERE r.reply_time >= %s
)
SELECT o.id,o.comm_id,o.incident_num,o.incident_content,o.incident_state,f.at_time,f.action,f.note,f.feedback_files,
       get_json_string(cast(submit.deal_content AS string),'$.file') AS original_files
  FROM feedback f JOIN orders o ON o.id=f.id AND o.comm_id=f.comm_id
  LEFT JOIN tb_incident_dealprocess submit ON submit.incident_id=o.id AND submit.comm_id=o.comm_id AND submit.incident_action='提交'
 WHERE f.note REGEXP '误判|误报|识别错误|识别有误|错报'
 ORDER BY f.at_time, IF(f.action='撤销原因',1,0),o.id
"""


def make_alert(row):
    content = row["incident_content"] or ""
    marker = HEADER.search(content)
    if not marker or "测试" in content[:marker.start()] or not confirmed(row["note"]):
        return None
    place, sep, reason = content[marker.end():].partition("：")
    if not sep or place.count("·") < 2 or not row["incident_num"]:
        raise ValueError("误判工单缺少业务单号、地块或点位，请核对 " + row["id"])
    site, point, category = place.rsplit("·", 2)
    half = len(site) // 2
    if half and site[:half] == site[half:]:
        site = site[:half]
    reason = reason.partition("。首次发现")[0].strip()
    return (f"【天问巡检工单误判反馈】\n工单 {row['incident_num']} 反馈误判\n"
            f"地块：{site}\n点位：{point}\n原报警（{category}）：{reason[:200]}\n"
            f"现场反馈：{row['note'][:450]}\n反馈环节：{row['action']}　天问状态码：{row['incident_state']}\n"
            f"反馈时间：{row['at_time']}")


def image_sources(files, original=False):
    """只取图片附件。天问常把 file 整体序列化成 JSON 字符串。"""
    for _ in range(2):
        if not isinstance(files, str) or not files:
            break
        try:
            files = json.loads(files)
        except ValueError:
            return []
    if not isinstance(files, dict):
        return []
    fields = [('Img', '原报警截图')] if original else [
        ('dealBeforeImg', '现场反馈（处理前）'), ('dealAfterImg', '现场反馈（处理后）'), ('Img', '现场反馈照片')]
    result = {}
    for field, label in fields:
        urls = files.get(field)
        if isinstance(urls, list):
            for url in urls:
                if isinstance(url, str) and url:
                    result.setdefault(url, label)
    return [(label, url) for url, label in result.items()]


def jpeg(raw, max_edge=1800):
    with Image.open(io.BytesIO(raw)) as im:
        if im.width * im.height > 32000000:
            raise ValueError("图片像素超过限制")
        im.draft('RGB', (max_edge, max_edge))
        im = ImageOps.exif_transpose(im)
        im.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        stream = io.BytesIO()
        im.convert("RGB").save(stream, format="JPEG", quality=87)
        return stream.getvalue()


def fetch_image(url):
    target = urlsplit(url)
    expected = urlsplit(TW_BASE_URL)
    qs = parse_qs(target.query)
    names = qs.get("fileName", [])
    if (target.scheme != expected.scheme or target.netloc != expected.netloc
            or target.path not in ('/crm/common/download', '/crm/common/download/all')
            or len(names) != 1 or not re.fullmatch(r'/[0-9]{4}/[0-9]{1,2}/[0-9]{1,2}/[a-zA-Z0-9_.-]+', names[0])):
        raise ValueError("无法识别的天问附件地址")
    safe = f"{expected.scheme}://{expected.netloc}{target.path}?" + urlencode({'fileName': names[0], 'delete': 'false'})
    with requests.get(safe, stream=True, timeout=(4, 12), allow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError(f"附件 HTTP {response.status_code}")
        buf = bytearray()
        for chunk in response.iter_content(65536):
            buf.extend(chunk)
            if len(buf) > 10 * 1024 * 1024:
                raise ValueError("附件超过 10 MB")
        return jpeg(buf)


def retained_path(content):
    event = HEADER.search(content)
    day = re.search(r"首次发现 (\d{4})-(\d{2})-(\d{2})", content)
    if event and day:
        event_id = event.group().split("AIX-")[1][:-1]
        return IMAGE_ROOT.joinpath(*day.groups(), event_id + "_first.jpg")


def picture_card(row, text, bot):
    elements = [{"tag": "div", "text": {"tag": "plain_text", "content": text.split("\n", 1)[1]}}]
    failures = []
    seen = set()

    def attach(label, content):
        digest = hashlib.sha256(content).digest()
        if digest not in seen:
            try:
                key = bot.upload_image(content)
            except (requests.RequestException, FeishuError, RuntimeError) as exc:
                failures.append(f"{label}未能上传")
                print(f"工单 {row['incident_num']} 图片上传失败：{type(exc).__name__}", file=sys.stderr)
                return
            elements.extend([{"tag": "div", "text": {"tag": "plain_text", "content": label}},
                             {"tag": "img", "img_key": key, "alt": {"tag": "plain_text", "content": label}}])
            seen.add(digest)

    for original, field in ((True, "original_files"), (False, "feedback_files")):
        sources = image_sources(row.get(field), original)
        loaded = False
        missed = 0
        for label, url in sources:
            try:
                raw = fetch_image(url)
            except (requests.RequestException, ValueError, OSError, Image.DecompressionBombError):
                missed += 1
                continue
            attach(label, raw)
            loaded = True
        if original and not loaded:
            path = retained_path(row["incident_content"])
            try:
                if path and path.is_file():
                    attach("原报警截图（中台留存）", jpeg(path.read_bytes()))
                    missed = 0
                    loaded = True
            except (OSError, ValueError, Image.DecompressionBombError):
                pass
            if not loaded and not missed:
                failures.append("未找到原报警截图")
        if missed:
            failures.append(f"{'报警' if original else '反馈'}图片有 {missed} 张未能读取")
    if failures:
        elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": "；".join(failures)}]})
    return {"config": {"wide_screen_mode": True},
            "header": {"template": "orange", "title": {"tag": "plain_text", "content": "天问巡检工单误判反馈"}},
            "elements": elements}


def sync_order_status(sr, conn, feedback, *, apply=True):
    """用建单回执 ID 精确匹配天问主表，独立于群通知的去重状态。"""
    completed = {value.strip() for value in os.getenv(
        'TW_FEEDBACK_COMPLETED_STATES', '7').split(',') if value.strip()}
    in_progress = {value.strip() for value in os.getenv(
        'TW_FEEDBACK_IN_PROGRESS_STATES', '1,2,3,4,5,6').split(',') if value.strip()}
    if completed & in_progress:
        raise ValueError('天问完成与进行中状态配置不能重叠')
    notes = {}
    for row in feedback:
        if row['note'] and confirmed(row['note']):
            notes[str(row['id'])] = row['note']
    orders = db.query(conn, "SELECT id, tw_order_id, handling_status, ai_misjudge_note "
                            "FROM ai_inspection_order WHERE channel='tianwen' AND state='created' AND tw_order_id<>''")
    changed = 0
    unknown = set()
    for start in range(0, len(orders), 500):
        batch = orders[start:start + 500]
        placeholders = ','.join(['%s'] * len(batch))
        with sr.cursor() as cur:
            cur.execute('SELECT id, incident_state FROM tb_incident_record WHERE id IN (' + placeholders + ')',
                        tuple(order['tw_order_id'] for order in batch))
            remote = {str(row['id']): str(row['incident_state']).strip() for row in cur.fetchall()}
        for order in batch:
            order_id = order['tw_order_id']
            if order_id not in remote:
                continue
            source_status = remote[order_id]
            note = notes.get(order_id)
            if note is not None:
                status = 2
            elif order['handling_status'] == 2:
                continue
            elif source_status in completed:
                status = 1
            elif source_status in in_progress:
                status = 0
            else:
                unknown.add(source_status)
                continue
            if (status, note) != (order['handling_status'], order['ai_misjudge_note']):
                if not apply:
                    changed += 1
                    continue
                changed += db.update(conn, 'ai_inspection_order',
                                     dict(handling_status=status, ai_misjudge_note=note),
                                     'id=%s AND tw_order_id=%s AND handling_status<=>%s',
                                     (order['id'], order_id, order['handling_status']))
    if apply:
        conn.commit()
    action = '已更新' if apply else '拟更新'
    print(f'{action}工单处理状态 {changed} 条，未映射的天问状态：{sorted(unknown)}')


def run(init_chat=None, check=False):
    if init_chat:
        STATE.parent.mkdir(parents=True, exist_ok=True)
    elif not STATE.is_file():
        raise RuntimeError("监控状态库缺失，请恢复原状态库")
    with contextlib.closing(sqlite3.connect(STATE, timeout=20)) as state:
        with state:
            state.execute("CREATE TABLE IF NOT EXISTS config (singleton INTEGER PRIMARY KEY, since TEXT, chat TEXT)")
            state.execute("CREATE TABLE IF NOT EXISTS sent (order_key TEXT PRIMARY KEY, message_id TEXT NOT NULL)")
        bot = feishu()
        sync_failed = False
        with contextlib.closing(starrocks()) as sr, sr.cursor() as cur:
            if init_chat:
                chat = bot.call("GET", "/im/v1/chats/" + init_chat)
                if chat.get("name") != CHAT_NAME:
                    raise ValueError("目标群名称与巡检运维群不一致")
                cur.execute("SELECT now() AS ts")
                with state:
                    state.execute("INSERT OR IGNORE INTO config VALUES (1,?,?)", (str(cur.fetchone()["ts"]), init_chat))
            since, chat = state.execute("SELECT since,chat FROM config WHERE singleton=1").fetchone()
            if init_chat and chat != init_chat:
                raise ValueError("监控已绑定其他群")
            if chat != os.environ["AI_INSPECTION_OPS_CHAT_ID"]:
                raise ValueError("迁移的目标群与中台运维群配置不一致")
            cur.execute(SQL, (since, since, since))
            rows = cur.fetchall()
            if not check and not init_chat:
                try:
                    with contextlib.closing(db.connect(load().db)) as conn:
                        sync_order_status(sr, conn, rows)
                except (pymysql.MySQLError, ValueError) as exc:
                    sync_failed = True
                    print(f'工单状态写回失败：{type(exc).__name__}', file=sys.stderr)
        count = 0
        errors = []
        for r in rows:
            key = (r["comm_id"] + "/" + r["id"]).lower()
            try:
                with state:
                    state.execute("BEGIN IMMEDIATE")
                    if state.execute("SELECT 1 FROM sent WHERE order_key=?", (key,)).fetchone():
                        continue
                    text = make_alert(r)
                    if not text or check or init_chat:
                        continue
                    uuid = hashlib.sha256(("tw-misjudge/"+chat+"/"+key).encode()).hexdigest()[:32]
                    mid = bot.send_card(chat, picture_card(r, text, bot), uuid)
                    if not mid:
                        raise RuntimeError("飞书未返回消息 ID")
                    state.execute("INSERT INTO sent VALUES (?,?)", (key, mid))
                    count += 1
            except ValueError as exc:
                errors.append(str(exc))
        print(f"启用时间 {since}；匹配到 {len(rows)} 条反馈记录；本轮已发送 {count} 条提醒")
        if errors:
            raise ValueError("；".join(dict.fromkeys(errors)))
        if sync_failed:
            raise RuntimeError('工单状态写回失败，请检查 aivideo 配置和权限')


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--init-chat", help="首次绑定已核验的巡检运维群，保留既有启用时间")
    parser.add_argument("--check", action="store_true", help="验证连接和读取反馈")
    args = parser.parse_args()
    run(args.init_chat, args.check)
