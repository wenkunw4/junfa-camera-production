"""V4 裁局部：按左图（上次报警图）框的位置，左右两张图裁同一块区域，放大后左右拼接

用法：python build_crops.py --data <测试数据目录>
左图没识别到框的配对没法裁，跳过（报告里单列）。
"""
from __future__ import annotations

import argparse

import cv2
import numpy as np

from boxes import find_boxes, fit, imread, imwrite, remove_boxes
from build_dataset import SEED
from common import data_dir, load_json, save_json

MARGIN_MIN = 120       # 框周围至少留这么多像素的上下文


def region(boxes, W, H):
    x0 = min(b[0] for b in boxes); y0 = min(b[1] for b in boxes)
    x1 = max(b[0] + b[2] for b in boxes); y1 = max(b[1] + b[3] for b in boxes)
    m = max(MARGIN_MIN, x1 - x0, y1 - y0)
    return max(0, x0 - m), max(0, y0 - m - 40), min(W, x1 + m), min(H, y1 + m)   # 上方多留标签的高度


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data")
    a = ap.parse_args()
    d = data_dir(a.data)
    pairs = load_json(d / "pairs.json")
    for i, p in enumerate(pairs):
        if p.get("excluded"):
            continue
        left = imread((d / "img" / f"{p['left']['rid']}.jpg").read_bytes())
        _, boxes, _ = find_boxes(left)
        if not boxes:
            p["crop"] = None
            continue
        right_raw = imread((d / "img" / f"{p['right']['rid']}.jpg").read_bytes())
        right, _ = remove_boxes(right_raw, seed=SEED + i)        # 与拼图版同一个种子，干扰修补一致
        H, W = left.shape[:2]
        x0, y0, x1, y1 = region(boxes, W, H)
        rh, rw = right.shape[:2]
        sx, sy = rw / W, rh / H                                   # 同一摄像头，分辨率不同时按比例换算
        lc = left[y0:y1, x0:x1]
        rc = right[int(y0 * sy):int(y1 * sy), int(x0 * sx):int(x1 * sx)]
        imwrite(d / "pairs" / f"{p['id']}_crop.jpg",
                np.hstack([fit(lc, 960, 720), np.full((720, 12, 3), 255, np.uint8), fit(rc, 960, 720)]))
        p["crop"] = [x0 / W, y0 / H, x1 / W, y1 / H]
    save_json(d / "pairs.json", pairs)
    n = sum(1 for p in pairs if p.get("crop"))
    print(f"裁出 {n} 对；左图无框跳过 {sum(1 for p in pairs if 'crop' in p and not p['crop'])} 对")


if __name__ == "__main__":
    main()
