"""事件图片：存本机目录，库里只记元数据。

每个事件最多 3 张原图（首次 / 最新 / 恢复），带框的图用到时临时画。服务器只有一块盘，
还跑着模型网关，所以图片目录有硬上限，由这里自己控制。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import logging
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

from . import clock, crypto, db, outbox
from .config import ImageConfig

log = logging.getLogger(__name__)

KINDS = ("first", "latest", "recovery")
GB = 1024 ** 3
_FONTS = ("/usr/share/fonts/wqy-microhei/wqy-microhei.ttc", "/usr/share/fonts/wqy-zenhei/wqy-zenhei.ttc",
          "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", "/System/Library/Fonts/PingFang.ttc")


# 天问工单还没结的事件，图片不清：天问那边引用的是我们的链接
_NO_OPEN_ORDER = ("NOT EXISTS (SELECT 1 FROM ai_inspection_order o WHERE o.event_id=i.event_id "
                  "AND o.is_closed=0 AND o.state<>'cancelled')")


class StorageFull(RuntimeError):
    """图片空间到上限，暂停收图；现场稍后重传"""


class BadImage(ValueError):
    pass


class Store:
    def __init__(self, cfg: ImageConfig, url_secret: str, public_base: str, api_prefix: str):
        self.cfg = cfg
        self.root = Path(cfg.root)
        self._secret = url_secret
        self._base = public_base.rstrip("/") + api_prefix
        self.disk_usage = shutil.disk_usage    # 测试里替换

    # ── 容量 ──
    def used_bytes(self, conn) -> int:
        return int(db.scalar(conn, "SELECT COALESCE(SUM(size_bytes),0) FROM ai_inspection_event_image "
                                   "WHERE state='ready'") or 0)

    def disk_ratio(self) -> float:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            u = self.disk_usage(str(self.root))
            return u.used / float(u.total)
        except OSError:
            return 0.0

    def quota_bytes(self) -> int:
        return int(self.cfg.quota_gb * GB)

    def accepting(self, conn) -> Tuple[bool, str]:
        used = self.used_bytes(conn)
        if used >= self.quota_bytes() * self.cfg.hard_ratio:
            return False, "图片目录已用到上限的 %d%%" % int(self.cfg.hard_ratio * 100)
        if self.disk_ratio() >= self.cfg.disk_hard_ratio:
            return False, "服务器磁盘已用 %d%% 以上" % int(self.cfg.disk_hard_ratio * 100)
        return True, ""

    # ── 写 ──
    def save(self, conn, event: dict, kind: str, raw: bytes, *, taken_at: dt.datetime,
             boxes: Optional[list] = None) -> dict:
        if kind not in KINDS:
            raise BadImage("图片类型只能是 first/latest/recovery")
        if not raw or len(raw) > self.cfg.max_upload_mb * 1024 * 1024:
            raise BadImage("图片为空或超过 %dMB" % self.cfg.max_upload_mb)
        digest = hashlib.sha256(raw).hexdigest()
        cur = db.one(conn, "SELECT * FROM ai_inspection_event_image WHERE event_id=%s AND kind=%s",
                     (event["event_id"], kind))
        if cur and cur["state"] == "ready" and cur["sha256"] == digest:
            if kind != "first":
                db.update(conn, "ai_inspection_event_image",
                          {"taken_at": taken_at, "created_at": clock.now()}, "id=%s", (cur["id"],))
                cur = db.one(conn, "SELECT * FROM ai_inspection_event_image WHERE id=%s", (cur["id"],))
            self._touch_event(conn, event["event_id"])
            return dict(cur, duplicate=True)          # 现场网络不稳重复传的同一张
        if kind == "first" and cur and cur["state"] == "ready":
            self._touch_event(conn, event["event_id"])
            return dict(cur, duplicate=True)          # 首次图是证据，不让换
        ok, why = self.accepting(conn)
        if not ok:
            raise StorageFull(why)
        data, width, height = self._normalize(raw)
        day = event["first_alarm_at"]
        rel = "%04d/%02d/%02d/%s_%s.jpg" % (day.year, day.month, day.day, event["event_id"], kind)
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(".%s.%s.tmp" % (path.name, uuid.uuid4().hex))
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)                         # 先落盘再登记，不会出现库里有、盘上只有半张
        values = {
            "state": "ready", "rel_path": rel, "taken_at": taken_at, "width": width, "height": height,
            "boxes_json": json.dumps(boxes, ensure_ascii=False) if boxes else None,
            "size_bytes": len(data), "sha256": digest, "fs_file_token": "", "fs_image_key": "",
            "expire_at": self._expiry(event), "deleted_at": None,
        }
        if cur:
            upd = dict(values, created_at=clock.now()) if kind != "first" else values
            db.update(conn, "ai_inspection_event_image", upd, "id=%s", (cur["id"],))
        else:
            db.insert(conn, "ai_inspection_event_image",
                      dict(values, event_id=event["event_id"], kind=kind, created_at=clock.now()), ignore=True)
        row = db.one(conn, "SELECT * FROM ai_inspection_event_image WHERE event_id=%s AND kind=%s",
                     (event["event_id"], kind))
        self._touch_event(conn, event["event_id"])
        return dict(row, duplicate=False)

    def _touch_event(self, conn, event_id: str) -> None:
        """存图不改事件的更新时间的话，看板只按那个时间增量投影，晚到的图就永远补不上去。"""
        db.update(conn, "ai_inspection_event", {"updated_at": clock.now()}, "event_id=%s", (event_id,))

    def _normalize(self, raw: bytes) -> Tuple[bytes, int, int]:
        """长边缩到上限、统一成 JPEG。框坐标是 0~1000 的相对值，缩图不影响。"""
        try:
            img = Image.open(io.BytesIO(raw))
            img.load()
        except Exception as e:  # noqa: BLE001
            raise BadImage("不是有效的图片") from e
        if img.mode != "RGB":
            img = img.convert("RGB")
        edge = max(img.size)
        if edge > self.cfg.max_edge:
            scale = self.cfg.max_edge / float(edge)
            img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=self.cfg.jpeg_quality, optimize=True)
        return buf.getvalue(), img.width, img.height

    def _expiry(self, event: dict) -> Optional[dt.datetime]:
        if event.get("status") != "closed" or not event.get("closed_at"):
            return None                               # 未关闭的事件不参与清理
        days = self.cfg.keep_misjudge_days if event.get("is_misjudge") else self.cfg.keep_closed_days
        return event["closed_at"] + dt.timedelta(days=days)

    def set_expiry(self, conn, event: dict) -> None:
        """事件关闭时调用：给它的图片定到期日"""
        db.update(conn, "ai_inspection_event_image", {"expire_at": self._expiry(event)},
                  "event_id=%s AND state='ready'", (event["event_id"],))

    # ── 读 ──
    def get_row(self, conn, event_id: str, kind: str) -> Optional[dict]:
        return db.one(conn, "SELECT * FROM ai_inspection_event_image WHERE event_id=%s AND kind=%s "
                            "AND state='ready'", (event_id, kind))

    def ready(self, conn, event_id: str) -> dict:
        return {r["kind"]: r for r in db.query(
            conn, "SELECT * FROM ai_inspection_event_image WHERE event_id=%s AND state='ready'", (event_id,))}

    def read(self, row: dict, marked: bool = False) -> bytes:
        data = (self.root / row["rel_path"]).read_bytes()
        boxes = json.loads(row["boxes_json"]) if row.get("boxes_json") else []
        return draw_boxes(data, boxes, self.cfg.jpeg_quality) if marked and boxes else data

    # ── 对外链接 ──
    def signed_url(self, event_id: str, kind: str, marked: bool = True, ttl_sec: Optional[int] = None) -> str:
        exp = int(time.time()) + int(ttl_sec or self.cfg.url_ttl_sec)
        m = 1 if marked else 0
        sig = crypto.sign(self._secret, f"{event_id}/{kind}/{m}/{exp}")
        return f"{self._base}/img/{event_id}/{kind}.jpg?m={m}&exp={exp}&sig={sig}"

    def verify(self, event_id: str, kind: str, marked: int, exp: int, sig: str) -> bool:
        if exp < time.time():
            return False
        return crypto.same(crypto.sign(self._secret, f"{event_id}/{kind}/{marked}/{exp}"), sig or "")

    # ── 清理 ──
    def _remove(self, conn, row: dict) -> None:
        try:
            (self.root / row["rel_path"]).unlink()
        except FileNotFoundError:
            pass
        # 只标记，不删行：看板仍能看到这个事件曾经有图
        db.update(conn, "ai_inspection_event_image", {"state": "deleted", "deleted_at": clock.now(),
                                                      "size_bytes": 0}, "id=%s", (row["id"],))

    def purge_expired(self, conn) -> int:
        rows = db.query(conn, "SELECT i.id, i.rel_path FROM ai_inspection_event_image i WHERE i.state='ready' "
                              "AND i.expire_at IS NOT NULL AND i.expire_at<=%s AND " + _NO_OPEN_ORDER +
                              " LIMIT 5000", (clock.now(),))
        for r in rows:
            self._remove(conn, r)
        return len(rows)

    def enforce_quota(self, conn) -> dict:
        """容量兜底：到软线就提前删最早关闭的事件的图，直到降到目标线。"""
        quota = self.quota_bytes()
        used, disk = self.used_bytes(conn), self.disk_ratio()
        over_quota = used >= quota * self.cfg.soft_ratio
        over_disk = disk >= self.cfg.disk_soft_ratio
        result = {"used_bytes": used, "disk_ratio": round(disk, 3), "removed": 0}
        if not over_quota and not over_disk:
            return result
        target = quota * self.cfg.target_ratio
        protect = clock.now() - dt.timedelta(days=self.cfg.protect_days)
        while used > target:
            rows = db.query(conn, "SELECT i.id, i.rel_path, i.size_bytes FROM ai_inspection_event_image i "
                                  "JOIN ai_inspection_event e ON e.event_id=i.event_id "
                                  "WHERE i.state='ready' AND e.status='closed' AND e.closed_at<%s AND "
                                  + _NO_OPEN_ORDER + " ORDER BY e.closed_at, i.id LIMIT 200", (protect,))
            if not rows:
                break
            for r in rows:
                self._remove(conn, r)
                used -= int(r["size_bytes"])
                result["removed"] += 1
                if used <= target:
                    break
        result["used_bytes"] = used
        stamp = clock.now().strftime("%Y%m%d")
        accepting, why = self.accepting(conn)
        if not accepting:
            outbox.ops_alert(conn, f"img-hard:{stamp}",
                             f"⚠ 巡检图片已暂停接收：{why}。事件和派单不受影响，图片留在现场等待补传。")
        else:
            outbox.ops_alert(conn, f"img-soft:{stamp}",
                             "巡检图片空间接近上限：图片 %.1fGB / 限额 %.0fGB，磁盘已用 %d%%，已提前清理 %d 张旧图。"
                             % (used / GB, self.cfg.quota_gb, int(disk * 100), result["removed"]))
        return result

    def purge_orphans(self, conn) -> int:
        """盘上有、库里没有的文件，以及超过 1 小时的临时文件"""
        if not self.root.exists():
            return 0
        known = {r["rel_path"] for r in db.query(
            conn, "SELECT rel_path FROM ai_inspection_event_image WHERE state='ready'")}
        removed, cutoff = 0, time.time() - 3600
        for path in self.root.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(self.root).as_posix()
            if rel in known or path.stat().st_mtime > cutoff:
                continue                              # 刚写完、还没登记的不动
            path.unlink()
            removed += 1
        return removed


def _font(size: int):
    for p in _FONTS:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:  # noqa: BLE001
                continue
    return None


def draw_boxes(data: bytes, boxes: List[dict], quality: int = 80) -> bytes:
    """boxes: [{"label": "垃圾", "box_2d": [x1, y1, x2, y2]}]，坐标 0~1000"""
    img = Image.open(io.BytesIO(data)).convert("RGB")
    w, h = img.size
    draw = ImageDraw.Draw(img)
    line = max(2, round(max(w, h) / 400))
    font = _font(max(14, round(h / 40)))
    for b in boxes:
        try:
            x1, y1, x2, y2 = [float(v) for v in (b.get("box_2d") or [])[:4]]
        except (TypeError, ValueError, AttributeError):
            continue
        rect = [x1 / 1000 * w, y1 / 1000 * h, x2 / 1000 * w, y2 / 1000 * h]
        if rect[2] <= rect[0] or rect[3] <= rect[1]:
            continue
        draw.rectangle(rect, outline=(255, 0, 0), width=line)
        label = str(b.get("label") or "")
        if label and font is not None:      # 没有中文字体就只画框，不画一排方块
            draw.text((rect[0] + line, max(0, rect[1] - font.size - 2)), label, fill=(255, 0, 0), font=font)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def make_store(cfg) -> Store:
    from .config import API_PREFIX
    if not cfg.api.url_secret:
        raise RuntimeError("未配置 AI_INSPECTION_URL_SECRET，拒绝启动（用 manage gen-keys 生成）")
    return Store(cfg.image, cfg.api.url_secret, cfg.api.public_base, API_PREFIX)
