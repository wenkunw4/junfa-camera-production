"""去框 + 拼图：模拟线上比对时右图是「程序手里没画框的原图」

飞书「照片」里存的是 draw_bboxes（src/rtsp_capture.py）画过框的图，样式固定：
- 框：矩形画 3 遍（向外各扩 0/1/2 像素），颜色按 红 绿 蓝 黄 紫 青 循环
- 标签：左上角外侧一块同色实心底，底边与框上边重合，里面是白字
- 存成 JPEG q85

**以标签块为锚点**，而不是直接找彩色直线：
3 像素的细线经过 JPEG 色度抽样会被冲淡，只能按色相宽松匹配 —— 这样草地、红色广告牌也会命中
（第一版就是这么把整片草地抹掉的）。标签块是大面积纯色 + 白字，压缩后仍接近纯色，自然场景里
几乎不会出现。所以先用严格纯色 + 白字找到标签，再从标签左下角（= 框左上角）沿框线往右、往下追，
最后核对右边和下边确实围得上，才认定是框。
"""
from __future__ import annotations

import random

import cv2
import numpy as np

PURE = {"红": (255, 0, 0), "绿": (0, 255, 0), "蓝": (0, 0, 255),
        "黄": (255, 255, 0), "紫": (255, 0, 255), "青": (0, 255, 255)}   # RGB，draw_bboxes 的循环顺序
HUE = {"红": 0, "绿": 60, "蓝": 120, "黄": 30, "紫": 150, "青": 90}    # OpenCV HSV 的 H，取值 0~179
STRICT = 60          # 标签块：每个通道离纯色不超过这么多
LOOSE_HUE = 15       # 细线：色相容差
LOOSE_SV = 70        # 细线：饱和度、亮度下限
GAP = 3              # 沿线追时允许的断点
EDGE_COVER = 0.6     # 右边 / 下边至少这么多比例的像素命中，才算围得上


def _loose(hsv: np.ndarray, hc: int) -> np.ndarray:
    dh = np.abs(hsv[..., 0].astype(np.int16) - hc)
    dh = np.minimum(dh, 180 - dh)                        # 色相是环形的，红色跨 0/179
    return (dh <= LOOSE_HUE) & (hsv[..., 1] >= LOOSE_SV) & (hsv[..., 2] >= LOOSE_SV)


def _labels(rgb: np.ndarray, color: tuple[int, int, int]) -> list[tuple[int, int, int, int]]:
    """找标签块：接近纯色的实心矩形，里面有白字"""
    m = (np.abs(rgb - np.array(color, np.int16)) <= STRICT).all(axis=2).astype(np.uint8)
    if m.sum() < 150:
        return []
    solid = cv2.morphologyEx(cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8)),
                             cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    _, _, stats, _ = cv2.connectedComponentsWithStats(solid, connectivity=8)
    out = []
    for x, y, w, h, area in stats[1:]:
        clipped = y <= 1                                 # 框贴图片上沿时标签被挤扁，字也只剩一截
        if not ((3 if clipped else 10) <= h <= 48 and 14 <= w <= 480 and area >= 0.5 * w * h):
            continue
        if int((rgb[y:y + h, x:x + w] > 200).all(axis=2).sum()) < (2 if clipped else 8):
            continue                                     # 没有白字，不是程序画的标签
        out.append((int(x), int(y), int(w), int(h)))
    return out


def _run(line: np.ndarray, start: int) -> int:
    """沿一维命中数组从 start 往后追，允许 GAP 个像素的断点，返回最后命中的位置"""
    last, i = start, start
    while i < len(line) and i - last <= GAP:
        if line[i]:
            last = i
        i += 1
    return last


def _trace(loose: np.ndarray, lx: int, ly: int, lw: int, lh: int) -> tuple[int, int, int, int] | None:
    """从标签推出框，返回外沿 (x1, y1, x2, y2)；围不上返回 None"""
    H, W = loose.shape
    best = None
    # 标签底边 = 框上边；形态学处理后会差一两个像素，在附近找追得最远的起点
    for y1 in range(ly + lh - 3, ly + lh + 2):
        for x1 in range(lx - 2, lx + 3):
            if not (1 <= y1 < H and 1 <= x1 < W):
                continue
            x2 = _run(loose[y1 - 1], x1)                 # 沿上边往右
            y2 = _run(loose[:, x1 - 1], y1)              # 沿左边往下
            if best is None or (x2 - x1) + (y2 - y1) > best[0]:
                best = ((x2 - x1) + (y2 - y1), x1, y1, x2, y2)
    if best is None:
        return None
    _, x1, y1, x2, y2 = best
    if x2 - x1 < 8 or y2 - y1 < 8:
        return None
    # 追出来的范围可能过头（标签比框宽、线后面接着同色物体），
    # 取范围内最靠右的一条竖线、最靠下的一条横线作为右边和下边；
    # 框伸出图片边缘时那条边根本没画出来，贴边就直接认
    for cover in (EDGE_COVER, 0.4):
        if x2 >= W - 4:
            rx = W - 1
        else:
            right = [c for c in range(x1 + 6, x2 + 1)
                     if loose[y1 + 2:y2 - 2, max(0, c - 1):c + 2].any(axis=1).mean() >= cover]
            if not right:
                continue
            rx = right[-1]
        if y2 >= H - 4:
            return x1, y1, rx, H - 1
        bottom = [r for r in range(y1 + 6, y2 + 1)
                  if loose[max(0, r - 1):r + 2, x1 + 2:rx - 2].any(axis=0).mean() >= cover]
        if bottom:
            return x1, y1, rx, bottom[-1]
    return None


def find_boxes(bgr: np.ndarray) -> tuple[np.ndarray, list[tuple[int, int, int, int]], int]:
    """返回 (要修补的像素掩码, 识别到的框 [x, y, w, h], 标签数)；标签找到但框围不上时只抹标签"""
    H, W = bgr.shape[:2]
    rgb = bgr[..., ::-1].astype(np.int16)
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    remove = np.zeros((H, W), np.uint8)
    boxes: list[tuple[int, int, int, int]] = []
    n_labels = 0
    for name, color in PURE.items():
        labels = _labels(rgb, color)
        n_labels += len(labels)
        if not labels:
            continue
        loose = _loose(hsv, HUE[name])
        for lx, ly, lw, lh in labels:
            remove[max(0, ly - 3):min(H, ly + lh + 4), max(0, lx - 3):min(W, lx + lw + 4)] = 1
            box = _trace(loose, lx, ly, lw, lh)
            if box:
                x1, y1, x2, y2 = box
                cv2.rectangle(remove, (x1 - 1, y1 - 1), (x2 - 1, y2 - 1), 1, thickness=9)
                boxes.append((x1, y1, x2 - x1, y2 - y1))
            else:
                # 右边 / 下边核对不上：起点是程序画的标签，追到的上边和左边一定是框线，至少把它们抹掉
                x1, y1 = lx, ly + lh - 1
                if 1 <= y1 < H and 1 <= x1 < W:
                    cv2.line(remove, (x1, y1 - 1), (_run(loose[y1 - 1], x1), y1 - 1), 1, thickness=9)
                    cv2.line(remove, (x1 - 1, y1), (x1 - 1, _run(loose[:, x1 - 1], y1)), 1, thickness=9)
    return remove, boxes, n_labels


def _decoy_mask(H: int, W: int, avoid: list[tuple[int, int, int, int]], rng: random.Random,
                n: int) -> tuple[np.ndarray, int]:
    """在不和真框重叠的位置画 n 个「框 + 标签」形状的修补区，让修补痕迹不再暗示问题位置"""
    mask = np.zeros((H, W), np.uint8)
    placed = 0
    for _ in range(60):
        if placed >= n:
            break
        bw, bh = int(W * rng.uniform(0.08, 0.3)), int(H * rng.uniform(0.08, 0.3))
        bx, by = rng.randint(0, max(1, W - bw - 1)), rng.randint(40, max(41, H - bh - 1))
        if any(bx < ax + aw + 20 and ax < bx + bw + 20 and by < ay + ah + 20 and ay < by + bh + 20
               for ax, ay, aw, ah in avoid):
            continue
        cv2.rectangle(mask, (bx, by), (bx + bw, by + bh), 1, thickness=9)
        lw = rng.randint(40, 90)
        cv2.rectangle(mask, (bx - 3, max(0, by - 32)), (bx + lw, by + 3), 1, thickness=-1)
        avoid = avoid + [(bx, by - 32, bw, bh + 32)]
        placed += 1
    return mask, placed


def remove_boxes(bgr: np.ndarray, seed: int) -> tuple[np.ndarray, dict]:
    """抹掉程序画的框和标签，再加 1～2 块同样形状的干扰修补"""
    H, W = bgr.shape[:2]
    mask, boxes, n_labels = find_boxes(bgr)
    rng = random.Random(seed)
    decoys, placed = _decoy_mask(H, W, boxes, rng, rng.randint(1, 2))
    full = mask | decoys
    clean = cv2.inpaint(bgr, full, 5, cv2.INPAINT_TELEA) if full.any() else bgr.copy()
    return clean, {"boxes": len(boxes), "decoys": placed, "labels_only": n_labels - len(boxes)}


def fit(bgr: np.ndarray, W: int = 1280, H: int = 720) -> np.ndarray:
    """等比缩放进 W×H，空白处灰色填充（检测点位裁出来的图宽高比不一定是 16:9）"""
    h, w = bgr.shape[:2]
    s = min(W / w, H / h)
    nw, nh = max(1, int(w * s)), max(1, int(h * s))
    r = cv2.resize(bgr, (nw, nh), interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_LINEAR)
    canvas = np.full((H, W, 3), 114, np.uint8)
    y, x = (H - nh) // 2, (W - nw) // 2
    canvas[y:y + nh, x:x + nw] = r
    return canvas


def stitch(left: np.ndarray, right: np.ndarray, gap: int = 12) -> np.ndarray:
    """左右拼接，中间白色分隔条 —— 与线上比对时的拼法一致"""
    return np.hstack([fit(left), np.full((720, gap, 3), 255, np.uint8), fit(right)])


def review_sheet(left: np.ndarray, right: np.ndarray) -> np.ndarray:
    """复核用：上下排，上=上次报警图，下=本次原图（带框），看得比左右拼接更大"""
    return np.vstack([fit(left), np.full((12, 1280, 3), 255, np.uint8), fit(right)])


def imread(data: bytes) -> np.ndarray:
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("图片解码失败")
    return img


def imwrite(path, bgr: np.ndarray, quality: int = 90) -> None:
    ok, buf = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise ValueError("图片编码失败")
    with open(path, "wb") as f:
        f.write(buf.tobytes())
