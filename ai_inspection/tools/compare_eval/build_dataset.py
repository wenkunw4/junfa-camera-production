"""构造比对测试集：拉 40 个业务表的巡检记录 → 分 A/B/C/D 四组配对 → 下载图片 → 右图去框 → 拼图

用法：
    python build_dataset.py --data <测试数据目录> [--refresh]

产出（都在数据目录里，测完整个删掉）：
    records.json        全部记录（不含图片）
    pairs.json          配对清单与元数据
    img/<记录ID>.jpg     飞书原图（带框）
    pairs/<配对>.jpg     左右拼接图（V1/V2 用）
    pairs/<配对>_L.jpg / _R.jpg   分开的两张图（V3 用）
    review/<配对>.jpg    复核用上下排版图（上=上次报警图，下=本次原图带框）
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import random
from concurrent.futures import ThreadPoolExecutor

from boxes import imread, imwrite, remove_boxes, review_sheet, stitch, fit, find_boxes
from common import MAIN_APP, T_MODELS, T_RULES, data_dir, download_media, load_json, save_json, search, txt

SEED = 20260930
SIZES = {"A": 150, "B": 80, "C": 40, "D": 30}
PER_POINT_CAP = 5
A_MAX_GAP_MIN = 12

# 只用于挑 B 组（问题类型不同）和分层，不参与任何判定；判定一律靠复核
CATS = {
    "车": ["违停", "违规停车", "停放", "车辆", "电动车", "汽车", "占道停"],
    "垃圾": ["垃圾", "塑料", "纸箱", "包装", "满溢", "杂物", "果皮", "烟头", "废弃", "餐盒", "饮料瓶"],
    "水": ["积水", "淹水", "水渍", "漏水", "水面"],
    "火": ["明火", "火灾", "浓烟", "火光", "着火"],
    "吸烟": ["吸烟", "抽烟"],
    "人员": ["聚集", "离岗", "睡", "值班", "脱岗", "未在岗", "玩手机"],
    "经营": ["占道经营", "摆摊", "摊位"],
}


def cats(desc: str) -> set[str]:
    return {c for c, kws in CATS.items() if any(k in desc for k in kws)}


def pull_records(d) -> list[dict]:
    rules = {txt(r["fields"].get("规则编码")): txt(r["fields"].get("场景")) for r in search(MAIN_APP, T_RULES)}
    out = []
    for m in search(MAIN_APP, T_MODELS):
        f = m["fields"]
        app, table = txt(f.get("业务表token")), txt(f.get("业务表id"))
        if not app or not table:
            continue
        site = txt(f.get("标准地块"))
        sub = txt(f.get("子地块"))
        for r in search(app, table):
            rf = r["fields"]
            photos = rf.get("照片") or []
            if not photos:
                continue
            out.append({
                "rid": r["record_id"], "app": app,
                "site": site if not sub or sub == site else f"{site}/{sub}",
                "point": txt(rf.get("巡检点位")), "rule": txt(rf.get("巡检规则")),
                "rule_scene": rules.get(txt(rf.get("巡检规则")), ""),
                "ts": int(rf.get("创建时间") or 0),
                "desc": txt(rf.get("AI 识别结论")), "verdict": txt(rf.get("AI 判定结果")),
                "status": txt(rf.get("状态")), "scene_class": txt(rf.get("摄像头场景分类")),
                "location": txt(rf.get("位置")),
                "photo": photos[0].get("file_token"), "photo_n": len(photos),
            })
    save_json(d / "records.json", out)
    return out


def _round_robin(cands: list[tuple[dict, dict]], n: int, rng: random.Random) -> list[tuple[dict, dict]]:
    """按地块轮转抽样，每个点位最多 PER_POINT_CAP 对 —— 不让个别高频点位占满样本"""
    by_site: dict[str, list] = collections.defaultdict(list)
    for c in cands:
        by_site[c[0]["site"]].append(c)
    for v in by_site.values():
        rng.shuffle(v)
    sites = sorted(by_site)
    rng.shuffle(sites)
    per_point: collections.Counter = collections.Counter()
    picked: list[tuple[dict, dict]] = []
    while len(picked) < n and any(by_site.values()):
        for s in sites:
            while by_site[s]:
                c = by_site[s].pop()
                key = (c[0]["site"], c[0]["point"])
                if per_point[key] < PER_POINT_CAP:
                    per_point[key] += 1
                    picked.append(c)
                    break
            if len(picked) >= n:
                break
    return picked


def build_pairs(records: list[dict]) -> list[dict]:
    rng = random.Random(SEED)
    viol = [r for r in records if "违规" in r["verdict"] and r["ts"] and r["point"]]
    by_point: dict[tuple, list] = collections.defaultdict(list)
    for r in viol:
        by_point[(r["site"], r["point"])].append(r)
    a_c, b_c = [], []
    for rs in by_point.values():
        rs.sort(key=lambda r: r["ts"])
        for x, y in zip(rs, rs[1:]):
            if (y["ts"] - x["ts"]) / 60000 <= A_MAX_GAP_MIN:
                a_c.append((x, y))
        for i, x in enumerate(rs):
            cx = cats(x["desc"])
            if not cx:
                continue
            for y in rs[i + 1:]:
                cy = cats(y["desc"])
                day = lambda r: dt.datetime.fromtimestamp(r["ts"] / 1000).date()
                if cy and not (cx & cy) and day(x) != day(y):
                    b_c.append((x, y))
    c_c = []
    shuffled = viol[:]
    rng.shuffle(shuffled)
    for x, y in zip(shuffled, shuffled[1:] + shuffled[:1]):
        if x["site"] != y["site"]:
            c_c.append((x, y))
    d_c = [(r, r) for r in viol]
    pairs = []
    for g, cands in (("A", a_c), ("B", b_c), ("C", c_c), ("D", d_c)):
        for i, (left, right) in enumerate(_round_robin(cands, SIZES[g], rng), 1):
            pairs.append({"id": f"{g}{i:03d}", "group": g, "left": left, "right": right})
    print("候选数:", {"A": len(a_c), "B": len(b_c), "C": len(c_c), "D": len(d_c)},
          "→ 抽样:", dict(collections.Counter(p["group"] for p in pairs)))
    return pairs


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data")
    ap.add_argument("--refresh", action="store_true", help="重新从飞书拉记录")
    ap.add_argument("--before", help="只用这个时间之前创建的记录，复现旧测试集，如 '2026-09-30 15:40'")
    a = ap.parse_args()
    d = data_dir(a.data)
    for sub in ("img", "pairs", "review"):
        (d / sub).mkdir(exist_ok=True)
    records = load_json(d / "records.json") if not a.refresh else None
    if not records:
        records = pull_records(d)
    if a.before:
        cut = dt.datetime.strptime(a.before, "%Y-%m-%d %H:%M").timestamp() * 1000
        records = [r for r in records if r["ts"] < cut]
    print("带照片的记录:", len(records))
    pairs = build_pairs(records)

    need = {p[s]["photo"]: p[s]["rid"] for p in pairs for s in ("left", "right")}

    def fetch(tok_rid):
        tok, rid = tok_rid
        f = d / "img" / f"{rid}.jpg"
        if not f.exists():
            f.write_bytes(download_media(tok))
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(fetch, need.items()))
    print("已下载图片:", len(need))

    for i, p in enumerate(pairs):
        left = imread((d / "img" / f"{p['left']['rid']}.jpg").read_bytes())
        right_raw = imread((d / "img" / f"{p['right']['rid']}.jpg").read_bytes())
        right, info = remove_boxes(right_raw, seed=SEED + i)
        p["left_boxes"] = len(find_boxes(left)[1])
        p["right_boxes_removed"], p["right_decoys"] = info["boxes"], info["decoys"]
        p["right_labels_only"] = info["labels_only"]
        # 找到了程序画的标签却没追出框：框线可能残留在右图上，等于给模型提示，整对排除
        p["excluded"] = "右图框线可能没抹干净" if info["labels_only"] > 0 else ""
        imwrite(d / "pairs" / f"{p['id']}.jpg", stitch(left, right))
        imwrite(d / "pairs" / f"{p['id']}_L.jpg", fit(left))
        imwrite(d / "pairs" / f"{p['id']}_R.jpg", fit(right))
        if p["group"] in ("A", "B"):
            imwrite(d / "review" / f"{p['id']}.jpg", review_sheet(left, right_raw))
    save_json(d / "pairs.json", pairs)
    miss = sum(1 for p in pairs if p["right_boxes_removed"] == 0)
    excl = [p["id"] for p in pairs if p["excluded"]]
    print(f"配对 {len(pairs)} 组；右图没识别到框的 {miss} 组（原图本来就没框）；排除 {len(excl)} 组: {excl}")


if __name__ == "__main__":
    main()
