"""Local UI preview only. Synthetic assets; never reads config, MySQL or Feishu."""
import datetime as dt
import json
from collections import Counter
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1] / 'management_web'
LABELS = {'healthy':'在线','offline':'离线','fault':'报错','unknown':'待确认'}


def snapshot(query):
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec='seconds')
    rows=[]
    for i in range(72):
        state = 'healthy' if i % 12 < 8 else ('offline' if i % 12 == 8 else 'fault' if i % 12 < 11 else 'unknown')
        site=i % 6
        missing=['brand','password'] if i % 9 == 0 else []
        rows.append(dict(id=f'demo{i}',name=['北门入口','地下车库','垃圾分类点','园区主通道'][i%4]+f' · {i+1:02}',
            code=f'CAM-{i+1:04}',plot=['云境花园（演示）','逸景社区（演示）'][site//3],sub_plot=f'{site%3+1} 号地块',
            scene=['秩序巡检','环境巡检'][i%2],brand='未登记' if missing else ['海康威视','大华','宇视'][i%3],
            ip=f'192.0.2.{i+1}',port='554',channel='101',status=state,status_label=LABELS[state],
            configured_status='有效',validity='有效',last_ai_at=now if state=='healthy' else None,
            runtime_at=now if state!='unknown' else None,runtime_error='ai_error' if state=='fault' else 'stream_unreachable' if state=='offline' else '',last_ok=None,
            last_fail=now if state=='fault' else None,synced_at=now,missing=missing,fields_unreadable=False,
            has_password=not missing,has_username=True,has_stream=True,rule_code='DEMO',record_type='截图',
            machines=[dict(id=f'demo-client-{site}',version='3.0.5',heartbeat=now,online=site!=5)]))
    options=dict(plots=sorted({r['plot'] for r in rows}),sub_plots=sorted({r['sub_plot'] for r in rows}),
                 brands=sorted({r['brand'] for r in rows}),scenes=sorted({r['scene'] for r in rows}))
    for key in ['plot','sub_plot','brand','scene','status']:
        if key in query and (query[key][0] or key=='sub_plot'): rows=[r for r in rows if r[key]==query[key][0]]
    needle=query.get('q',[''])[0].casefold()
    rows=[r for r in rows if needle in ' '.join(str(r[k]) for k in ['name','code','ip','plot','sub_plot','brand']).casefold()]
    if query.get('incomplete',['false'])[0]=='true': rows=[r for r in rows if r['missing']]
    summary={k:sum(r['status']==k for r in rows) for k in LABELS}
    sites=[]
    for plot in sorted({r['plot'] for r in rows}):
        group=[r for r in rows if r['plot']==plot]
        hosts={m['id']:m for r in group for m in r['machines']}
        sites.append(dict(plot=plot,sub_plot='',sub_plots=sorted({r['sub_plot'] for r in group}),
                          total=len(group),missing=sum(bool(r['missing']) for r in group),
                          machines=list(hosts.values()),**{k:sum(r['status']==k for r in group) for k in LABELS}))
    hosts={m['id']:m for r in rows for m in r['machines']}
    summary.update(total=len(rows),sites=len(sites),incomplete=sum(bool(r['missing']) for r in rows),
                   runtime_reported=sum(bool(r['runtime_at']) for r in rows),missing_plot=0,
                   machines=len(hosts),machines_online=sum(m['online'] for m in hosts.values()))
    page=int(query.get('page',[1])[0]); size=int(query.get('size',[25])[0])
    return dict(demo=True,runtime_available=True,summary=summary,sites=sites,options=options,total=len(rows),page=page,size=size,
                rows=rows[(page-1)*size:page*size],sync=dict(last_ok=now,last_full=now,errors=0),generated_at=now,
                brands=[dict(name=k,count=v) for k,v in Counter(r['brand'] for r in rows).most_common()])


class Handler(SimpleHTTPRequestHandler):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,directory=str(ROOT),**kwargs)

    def send_json(self,data):
        raw=json.dumps(data,ensure_ascii=False).encode('utf-8')
        self.send_response(200); self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(raw)))
        self.end_headers(); self.wfile.write(raw)

    def do_GET(self):
        url=urlsplit(self.path)
        if url.path=='/api/me': return self.send_json(dict(username='demo',display_name='本地预览',role='admin'))
        if url.path=='/api/auth/options': return self.send_json(dict(feishu=False))
        if url.path=='/api/manage/cameras': return self.send_json(snapshot(parse_qs(url.query,keep_blank_values=True)))
        if url.path.startswith('/manage/'):
            self.path=url.path[len('/manage'):]
            return super().do_GET()
        self.send_error(404)

    def do_POST(self):
        if self.path.startswith('/api/manage/cameras/demo') and self.path.endswith('/credentials'):
            return self.send_json(dict(username='DEMO-USER',password='DEMO-ONLY-NOT-A-SECRET'))
        self.send_error(404)


if __name__=='__main__':
    print('Synthetic local preview: http://127.0.0.1:13521/manage/',flush=True)
    ThreadingHTTPServer(('127.0.0.1',13521),Handler).serve_forever()
