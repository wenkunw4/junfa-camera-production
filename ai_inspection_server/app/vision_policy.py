"""Optional, bounded, per-site image comparison. Never manufacture an AI result."""
from collections import Counter
from dataclasses import dataclass, field
import logging

from . import frame_change
from io import BytesIO
from time import monotonic
from threading import Lock

from PIL import Image, ImageChops, ImageStat

# Only controls resizing and optional spillover, never comparison.
ROUTINE = frozenset(("20260624002-PARK", "20260624003"))


def routine(codes):
    return bool(codes) and ROUTINE.issuperset(codes)


def similar(previous, current):
    if previous.size != current.size:
        return False
    delta = ImageChops.difference(previous, current)
    # Reject global drift and localized changes. Compare to last actual normal frame.
    if ImageStat.Stat(delta).mean[0] > 1.5:
        return False
    mask = delta.point(lambda x: 255 if x > 14 else 0)
    tiles = mask.resize((40, 24), Image.Resampling.BOX)
    return tiles.point(lambda x: x if x > 8 else 0).getbbox() is None


@dataclass
class FrameSample:
    when: float
    codes: tuple
    size: tuple
    planes: tuple
    source: tuple | None = None
    reference: tuple | None = None
    anchor: tuple | None = None
    decision: str = "无基准"
    fine: tuple = ()
    past: tuple = ()
    glyphs: Counter = field(default_factory=Counter)


class FramePolicy:
    def __init__(self, mode="off", edge=0, clock=monotonic):
        self.mode = mode
        self.edge = edge
        self.clock = clock
        self.history = {}
        self.lock = Lock()

    def discard(self, point):
        with self.lock:
            self.history.pop(point, None)

    def prepare(self, point, data, codes):
        with self.lock:
            old = self.history.pop(point, None)
        resize = self.edge and routine(codes)
        compare = self.mode in ("shadow", "skip")
        if not resize and not compare:
            return data, None, False
        try:
            with Image.open(BytesIO(data)) as image:
                if image.width * image.height > 16000000:
                    return data, None, False
                sample = None
                match = False
                if compare:
                    # Retain full thumbnail luminance and smaller colour planes.
                    thumb = image.resize((320, 192), Image.Resampling.BOX)
                    light, blue, red = thumb.convert("YCbCr").split()
                    if ImageStat.Stat(light).stddev[0] >= 12:
                        planes = (light, blue.resize((80, 48), Image.Resampling.BOX),
                                  red.resize((80, 48), Image.Resampling.BOX))
                        now = self.clock()
                        sample = FrameSample(now, tuple(codes), image.size, planes)
                        sample.fine = (frame_change.pack(blue), frame_change.pack(red))
                        if old:
                            if old.codes != sample.codes or old.size != sample.size:
                                sample.decision = "配置或尺寸变化"
                            else:
                                try:
                                    current = planes + sample.fine
                                    prior = old.planes + old.fine
                                    sample.glyphs = old.glyphs.copy()
                                    sample.past = (*old.past[-1:], frame_change.pack(old.planes[0]))
                                    sample.decision = frame_change.compare(
                                        prior, current, old.past, sample.glyphs)
                                    if sample.decision == "未变" and old.anchor:
                                        if frame_change.compare(old.anchor, current, history=old.glyphs.copy()) != "未变":
                                            sample.decision = "累积变化"
                                    if sample.decision == "未变":
                                        match = True
                                        sample.reference = old.source
                                        sample.anchor = old.anchor or prior
                                except Exception:
                                    logging.getLogger(__name__).exception("画面比对异常，继续分析")
                                    sample.decision = "比对异常"
                if resize and max(image.size) > self.edge:
                    image.thumbnail((self.edge, self.edge), Image.Resampling.LANCZOS)
                    buf = BytesIO()
                    image.convert("RGB").save(buf, "JPEG", quality=88)
                    data = buf.getvalue()
                return data, sample, match
        except (OSError, ValueError, Image.DecompressionBombError):
            return data, None, False

    def normal(self, point, sample):
        if sample is not None:
            sample.anchor = sample.reference = None
            self.remember(point, sample)

    def remember(self, point, sample):
        if sample is not None:
            with self.lock:
                if len(self.history) >= 512:
                    self.history.pop(next(iter(self.history)))
                self.history[point] = sample


class Spillover:
    """Choose one provider before sending. Never replay an existing request."""
    def __init__(self, provider, owners, per_minute, clock=monotonic):
        self.provider = provider
        self.owners = owners
        self.spacing = 60 / per_minute
        self.clock = clock
        self.next_at = 0
        self.lock = Lock()

    def select(self, owner, pipeline):
        if owner not in self.owners or not pipeline.saturated():
            return None
        with self.lock:
            now = self.clock()
            if now < self.next_at:
                return None
            self.next_at = now + self.spacing
            return self.provider
