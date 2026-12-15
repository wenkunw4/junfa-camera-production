"""Local UI preview only. Synthetic assets; never reads config, MySQL or Feishu."""
import datetime as dt
import json
from collections import Counter
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1] / 'management_web'
GEO_FILE = Path(__file__).resolve().parents[1] / 'web' / 'data' / 'kunming.geojson'
LABELS = {'healthy':'在线','offline':'离线','incomplete':'信息缺失','unlaunched':'未上线'}
DEMO_SITES = [
    ('云境花园（演示）', '昆明主城项目', '五华区', 102.712, 25.068),
    ('逸景社区（演示）', '昆明主城项目', '盘龙区', 102.748, 25.095),
    ('滇池水岸（演示）', '滇池片区项目', '西山区', 102.668, 24.982),
    ('官渡雅苑（演示）', '官渡片区项目', '官渡区', 102.765, 25.002),
    ('呈贡锦城（演示）', '呈贡片区项目', '呈贡区', 102.835, 24.892),
    ('安宁悦府（演示）', '安宁片区项目', '安宁市', 102.482, 24.922),
    ('嵩明花语（演示）', '空港片区项目', '嵩明县', 103.035, 25.325),
    ('北部新城（演示）', '昆明主城项目', '盘龙区', 102.742, 25.142),
]


def demo_map_meta():
    return {'coords': {plot: dict(lng=lng, lat=lat, district=dist, project=proj)
                       for plot, proj, dist, lng, lat in DEMO_SITES}}


def snapshot(query):
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec='seconds')
    rows=[]
    for i in range(160):
        site_idx = i % len(DEMO_SITES)
        plot, project, _, _, _ = DEMO_SITES[site_idx]
        if site_idx == 7:
            state, missing = 'unlaunched', []
        else:
            missing = ['brand', 'password'] if i % 13 == 0 else []
            state = 'incomplete' if missing else ('healthy' if i % 10 < 7 else 'offline')
        rows.append(dict(id=f'demo{i}',name=['北门入口','地下车库','垃圾分类点','园区主通道'][i%4]+f' · {i+1:02}',
            code=f'CAM-{i+1:04}',plot=plot,sub_plot=f'{site_idx+1} 号地块',project=project,
            scene=['秩序类','环境类'][i%2],brand='未登记' if missing else ['海康','大华','宇视'][i%3],
            ip=f'192.0.2.{(i%240)+1}',port='554',channel='101',status=state,status_label=LABELS[state],
            configured_status='有效',validity='有效' if state != 'offline' else '无效',last_ai_at=now if state=='healthy' else None,
            runtime_at=now if state not in ('unlaunched', 'incomplete') else None,
            runtime_error='stream_timeout' if state=='offline' and i%2==0 else ('stream_auth' if state=='offline' else ''),
            offline_reason='取流超时' if state=='offline' and i%2==0 else ('账号或密码校验失败' if state=='offline' else ''),
            analysis_status='分析成功' if state=='healthy' else '待上报',
            runtime_detail='分析成功' if state=='healthy' else ('取流超时' if state=='offline' and i%2==0 else ('账号或密码校验失败' if state=='offline' else '')),
            last_ok=now if state=='healthy' else None,
            last_fail=now if state=='offline' else None,synced_at=now,missing=missing,fields_unreadable=False,
            has_password=not missing,has_username=True,has_stream=True,rule_code='DEMO',record_type='截图',
            machines=[] if site_idx==7 else [dict(id=f'{plot}-01',version='3.0.19',heartbeat=now,online=site_idx!=5)]))
    options=dict(projects=sorted({p[1] for p in DEMO_SITES}),
                 plots=sorted({r['plot'] for r in rows}),sub_plots=sorted({r['sub_plot'] for r in rows}),
                 brands=sorted({r['brand'] for r in rows}),scenes=sorted({r['scene'] for r in rows}))
    for key in ['project','plot','sub_plot','brand','scene','status']:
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
    hosts={m['id']:dict(m,plot=r['plot'],sub_plot=r['sub_plot']) for r in rows for m in r['machines']}
    detail_counts=Counter(r['runtime_detail'] for r in rows)
    summary.update(
        total=len(rows),sites=len(sites),eligible=summary['healthy']+summary['offline'],
        runtime_reported=sum(bool(r['runtime_at']) for r in rows),missing_plot=0,
        machines=len(hosts),machines_online=sum(m['online'] for m in hosts.values()),
        machines_offline=sum(not m['online'] for m in hosts.values()),
        unlaunched_plots=sum(1 for s in sites if s['unlaunched']==s['total'] and s['total']>0),
        runtime_details={
            'healthy':{'分析成功':detail_counts['分析成功'],'分析失败':0,'等待分析结果':0,'等待截图结果':0,'截图失败，本轮未分析':0,'待上报':0},
            'offline':{'取流连接失败':0,'账号或密码校验失败':detail_counts['账号或密码校验失败'],'客户端离线':0,'取流超时':detail_counts['取流超时'],'取流路径不存在':0,'截图处理失败':0,'原因待上报':0},
        },
    )
    page=int(query.get('page',[1])[0]); size=int(query.get('size',[25])[0])
    return dict(demo=True,runtime_available=True,summary=summary,sites=sites,terminals=list(hosts.values()),
                unlaunched_plots=[s['plot'] for s in sites if s['unlaunched']==s['total'] and s['total']>0],
                options=options,total=len(rows),page=page,size=size,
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
        if url.path in ('/api/me', '/api/manage/me'):
            return self.send_json(dict(username='demo',display_name='本地预览',role='admin',can_manage=True,can_overview=False,can_change_password=False))
        if url.path=='/api/auth/options': return self.send_json(dict(feishu=False,point_feishu=False))
        if url.path=='/api/manage/cameras': return self.send_json(snapshot(parse_qs(url.query,keep_blank_values=True)))
        if url.path=='/api/manage/map-meta': return self.send_json(demo_map_meta())
        if url.path=='/api/manage/map-geo':
            raw=GEO_FILE.read_bytes()
            self.send_response(200); self.send_header('Content-Type','application/geo+json; charset=utf-8')
            self.send_header('Content-Length',str(len(raw))); self.end_headers(); self.wfile.write(raw); return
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
