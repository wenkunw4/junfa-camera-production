"""Read-only central pilot summary. Run with --hours 24."""
import argparse
import sqlite3
import time
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from capture_status import round_outcome

parser = argparse.ArgumentParser()
parser.add_argument("--hours",type=int,default=24)
parser.add_argument("--db",type=Path,default=Path("/var/lib/junfa-a15/rounds.db"))
args = parser.parse_args()
if not args.db.is_file():
    raise SystemExit("暂无巡检记录")
db = sqlite3.connect(args.db.resolve().as_uri()+"?mode=ro",uri=True)
rows = db.execute("SELECT point,outcome,capture_ms,analysis_ms,reason FROM rounds WHERE at>=?",
                  (int((time.time()-3600*args.hours)*1000),)).fetchall()
db.close()
rows = [(point, round_outcome(outcome, reason), cap, ai) for point,outcome,cap,ai,reason in rows]
if not rows:
    raise SystemExit("所选时段暂无巡检记录")
print("最近",args.hours,"小时，实际有记录点位",len({r[0] for r in rows}),"巡检轮次",len(rows))
for key in sorted({r[1] for r in rows}):
    print(key,sum(r[1]==key for r in rows))
done = [r for r in rows if r[1] in ("正常","违规","无法判断","无相关图像")]
print("获得模型结果比例 %.1f%%" % (100*len(done)/len(rows)))
if done:
    for name,values in (("取图",[r[2] for r in done]),("分析",[r[3] for r in done]),("取图与分析",[r[2]+r[3] for r in done])):
        print(name,"平均 %d ms，P95 %d ms"%(sum(values)/len(values),sorted(values)[(len(values)*95-1)//100]))
print("每点最多保留 1000 轮。耗时不含调度排队、审核和派单。判断准确率需抽样复核。")
