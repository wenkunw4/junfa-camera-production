"""点位照片使用 MySQL 持久化，供中台导入和管理后台共用。"""
import io
import logging
import re
from collections import defaultdict
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from PIL import Image, ImageOps

from . import db

TABLE = "ai_inspection_point_photo"
FIELD = "点位照片"
MAX_BYTES = 12 * 1024 * 1024
MAX_FEISHU_BYTES = 50 * 1024 * 1024
log = logging.getLogger(__name__)


def encode_photo(raw: bytes, max_bytes=MAX_BYTES) -> bytes:
    """保存适合浏览预览的 JPEG，去除原图中的 EXIF 等元数据。"""
    if not raw or len(raw) > max_bytes:
        raise ValueError(f"请选择 {max_bytes // 1024 ** 2} MB 以内的图片")
    try:
        with Image.open(io.BytesIO(raw), formats=("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF")) as source:
            source.draft("RGB", (1920, 1920))
            if source.width * source.height > 40_000_000:
                raise ValueError("图片分辨率过高")
            image = ImageOps.exif_transpose(source)
            image.thumbnail((1920, 1920))
            rgb = Image.new("RGB", image.size, "white")
            rgba = image.convert("RGBA")
            rgb.paste(rgba, mask=rgba.getchannel("A"))
            output = io.BytesIO()
            rgb.save(output, "JPEG", quality=85, optimize=True)
            return output.getvalue()
    except (OSError, Image.DecompressionBombError, SyntaxError) as exc:
        raise ValueError("无法读取图片，请使用 JPG、PNG 或 WebP 等图片格式") from exc


def thumbnail_photo(raw: bytes) -> bytes:
    with Image.open(io.BytesIO(raw), formats=("JPEG",)) as image:
        image.draft("RGB", (160, 120))
        image.thumbnail((160, 120))
        output = io.BytesIO()
        image.save(output, "JPEG", quality=80)
        return output.getvalue()


def attachments(cell):
    if cell is None:
        return {}
    if isinstance(cell, dict):
        cell = cell.get("value")
    if not isinstance(cell, list):
        raise ValueError("点位照片不是附件列表")
    tokens = [item.get("file_token") if isinstance(item, dict) else None for item in cell]
    if any(not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", token)
           for token in tokens):
        raise ValueError("点位照片附件缺少有效标识")
    return {token: parse_qs(urlsplit(item.get("url") or "").query).get("extra", [""])[0]
            for token, item in zip(tokens, cell)}


def insert(conn, record_id, image, position, token=""):
    photo_id = uuid4().hex
    db.insert(conn, TABLE, dict(point_record_id=record_id, photo_id=photo_id,
                                feishu_token=token, sort_order=position, content=image))
    return photo_id


def sync_from_feishu(conn, rows, fetch):
    """点位配置已发布后再下载。某个附件失败时保留该点位上一次完整的照片。"""
    current = defaultdict(dict)
    for row in db.query(conn, "SELECT f.point_record_id,f.feishu_token,f.photo_id,f.sort_order "
                              "FROM ai_inspection_point_photo f JOIN ai_inspection_point p "
                              "ON p.record_id=f.point_record_id WHERE p.is_deleted=0 AND p.photos_managed=0 "
                              "ORDER BY f.sort_order,f.id"):
        current[row["point_record_id"]][row["feishu_token"]] = row
    managed = {row["record_id"] for row in db.query(
        conn, "SELECT record_id FROM ai_inspection_point WHERE photos_managed=1 AND is_deleted=0")}
    updated = failed = 0
    for row in rows:
        record_id = row["record_id"]
        if record_id in managed:
            continue
        old = current.get(record_id, {})
        try:
            source = attachments(row["fields"].get(FIELD))
            tokens = list(source)
            if list(old) == tokens:
                continue
            new_images = {token: encode_photo(fetch(token, max_bytes=MAX_FEISHU_BYTES, extra=source[token]),
                                              max_bytes=MAX_FEISHU_BYTES)
                          for token in tokens if token not in old}
            with db.transaction(conn):
                point = db.one(conn, "SELECT photos_managed FROM ai_inspection_point "
                                     "WHERE record_id=%s AND is_deleted=0 FOR UPDATE", (record_id,))
                if not point or point["photos_managed"]:
                    continue
                for token in old.keys() - set(tokens):
                    db.execute(conn, "DELETE FROM ai_inspection_point_photo WHERE photo_id=%s", (old[token]["photo_id"],))
                for position, token in enumerate(tokens):
                    if token in new_images:
                        insert(conn, record_id, new_images[token], position, token)
                    elif old[token]["sort_order"] != position:
                        db.update(conn, TABLE, {"sort_order": position}, "photo_id=%s", (old[token]["photo_id"],))
            updated += 1
        except Exception as exc:
            failed += 1
            log.warning("点位照片同步失败，保留已保存照片：point=%s type=%s", record_id, type(exc).__name__)
    return updated, failed
