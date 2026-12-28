"""Optional, bounded, per-site image comparison. Never manufacture an AI result."""
from io import BytesIO
from time import monotonic
from threading import Lock

from PIL import Image, ImageChops, ImageStat

# Positive allowlist: unknown, legacy composite, fire and flood always use full input.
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


class FramePolicy:
    def __init__(self, mode="off", edge=0, clock=monotonic):
        self.mode = mode
        self.edge = edge
        self.clock = clock
        self.history = {}
        self.lock = Lock()

    def prepare(self, point, data, codes):
        with self.lock:
            old = self.history.pop(point, None)
        if not routine(codes) or (not self.edge and self.mode == "off"):
            return data, None, False
        try:
            with Image.open(BytesIO(data)) as image:
                if image.width * image.height > 16000000:
                    return data, None, False
                sample = None
                match = False
                if self.mode in ("shadow", "skip"):
                    thumb = image.convert("L").resize((320, 192), Image.Resampling.BOX)
                    now = self.clock()
                    sample = (now, tuple(codes), image.size, thumb)
                    match = bool(old and now-old[0] < 1200 and old[1:3] == sample[1:3]
                                 and ImageStat.Stat(thumb).stddev[0] >= 12 and similar(old[3], thumb))
                if self.edge and max(image.size) > self.edge:
                    image.thumbnail((self.edge, self.edge), Image.Resampling.LANCZOS)
                    buf = BytesIO()
                    image.convert("RGB").save(buf, "JPEG", quality=88)
                    data = buf.getvalue()
                return data, sample, match
        except (OSError, ValueError, Image.DecompressionBombError):
            return data, None, False

    def normal(self, point, sample):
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
