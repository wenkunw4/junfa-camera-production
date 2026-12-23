"""Local UI preview only. Synthetic assets; never reads config, MySQL or Feishu."""
import datetime as dt
import json
from collections import Counter
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1] / 'management_web'
GEO_FILE = Path(__file__).resolve().parents[1] / 'web' / 'data' / 'kunming.geojson'
LABELS = {'unknown':'待确认','healthy':'在线','offline':'离线','incomplete':'信息缺失','unlaunched':'未上线'}
DEMO_SITES = [
    ('伊顿庄园A15（演示）', '昆明主城项目', '五华区', 102.712, 25.068),
    ('逸景社区（演示）', '昆明主城项目', '盘龙区', 102.748, 25.095),
    ('滇池水岸（演示）', '滇池片区项目', '西山区', 102.668, 24.982),
    ('官渡雅苑（演示）', '官渡片区项目', '官渡区', 102.765, 25.002),
    ('呈贡锦城（演示）', '呈贡片区项目', '呈贡区', 102.835, 24.892),
    ('安宁悦府（演示）', '安宁片区项目', '安宁市', 102.482, 24.922),
    ('嵩明花语（演示）', '空港片区项目', '嵩明县', 103.035, 25.325),
    ('北部新城（演示）', '昆明主城项目', '盘龙区', 102.742, 25.142),
]


# Synthetic dense group and five sparse districts exercise the screen-space layout.
DEMO_SITES.append(('俊泽峰', '示例项目','官渡区',102.788,24.995))
for j in range(22):
    DEMO_SITES.append((f'云庭{j+1:02}苑', '示例项目','官渡区',102.76+(j%6)*.009,24.98+(j//6)*.009))
for j in range(36):
    _, proj, dist, x, y = DEMO_SITES[[0,1,2,4,5,6,7][j%7]]
    DEMO_SITES.append((f'晴川{j+1:02}苑',proj,dist,x+.005*(j%5),y+.003*(j//5)))
for name,dist,x,y in [('云岭','五华区',102.65,25.13),('溪岸','富民县',102.50,25.22),('松湖','盘龙区',102.78,25.18),('星湖','西山区',102.61,24.92),('山海','官渡区',102.81,24.98)]:
    DEMO_SITES.append((name,'示例项目',dist,x,y))

def demo_map_meta():
    return {'coords': {plot: dict(lng=lng, lat=lat, district=dist, project=proj)
                       for plot, proj, dist, lng, lat in DEMO_SITES}}


def snapshot(query):
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec='seconds')
    rows=[]
    for i in range(188*len(DEMO_SITES)):
        site_idx = i % len(DEMO_SITES)
        plot, project, _, _, _ = DEMO_SITES[site_idx]
        j=i//len(DEMO_SITES)
        if site_idx==8:
            state='healthy' if j<28 else 'offline' if j<108 else 'incomplete' if j<186 else 'unknown'
        elif j>=86+int(site_idx<40):
            continue
        elif site_idx==7:
            state='unlaunched'
        elif site_idx==5:
            state='offline'
        else:
            failures=site_idx%7 if site_idx%9 else 12+site_idx%14
            state='offline' if j<failures else 'unknown' if j==8 else 'incomplete' if j==9 else 'healthy'
        missing=['brand'] if state=='incomplete' else []
        name=(f'{j%8+1}栋{j//8+1}单元'+['1楼大堂','电梯厅','地下车库'][(j//8)%3] if j<24 or j>=34 else
              ['北门入口','地下车库','南门岗','游乐场1','园区主通道','花园','儿童活动区','地库出口','外围06','垃圾分类点'][j-24])
        rows.append(dict(id=f'demo{i}',name=name,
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
    for r in rows:
        r['runtime_detail']={'offline':'摄像头 IP 或端口不通','unknown':'取帧失败，连接待确认','incomplete':'资料不全','unlaunched':'客户端未上线','healthy':'分析成功'}[r['status']]
        r['runtime_error']={'offline':'stream_unreachable','unknown':'capture_error'}.get(r['status'],'')
        r['offline_reason']=r['runtime_detail'] if r['status']=='offline' else ''
    options=dict(projects=sorted({p[1] for p in DEMO_SITES}),
                 plots=sorted({r['plot'] for r in rows}),sub_plots=sorted({r['sub_plot'] for r in rows}),
                 brands=sorted({r['brand'] for r in rows}),scenes=sorted({r['scene'] for r in rows}))
    for key in ['project','plot','sub_plot','brand','scene','status']:
        if key in query and (query[key][0] or key=='sub_plot'): rows=[r for r in rows if r[key]==query[key][0] or (key=='status' and (r['runtime_detail']==query[key][0] or (query[key][0]=='offline_total' and r['status'] in ('incomplete','unlaunched','offline'))))]
    needle=query.get('q',[''])[0].casefold()
    rows=[r for r in rows if needle in ' '.join(str(r[k]) for k in ['name','code','ip','plot','sub_plot','brand']).casefold()]
    if query.get('incomplete',['false'])[0]=='true': rows=[r for r in rows if r['missing']]
    summary={k:sum(r['status']==k for r in rows) for k in LABELS}
    sites=[]
    for plot in sorted({r['plot'] for r in rows}):
        group=[r for r in rows if r['plot']==plot]
        hosts={m['id']:m for r in group for m in r['machines']}
        sites.append(dict(plot=plot,project=group[0]['project'],sub_plot='',sub_plots=sorted({r['sub_plot'] for r in group}),
                          total=len(group),missing=sum(bool(r['missing']) for r in group),
                          machines=list(hosts.values()),**{k:sum(r['status']==k for r in group) for k in LABELS}))
    for idx, item in enumerate(sites):
        item['pending_events']={'俊泽峰':7,'伊顿庄园A15（演示）':5,'呈贡锦城（演示）':3,'溪岸':2,'山海':4,'星湖':3,'云岭':2}.get(item['plot'],0)
        item['peak_alarms']=(idx%6+1) if item['pending_events'] else 0
    hosts={m['id']:dict(m,plot=r['plot'],sub_plot=r['sub_plot']) for r in rows for m in r['machines']}
    for item in [summary,*sites]:
        item['offline_total']=item['offline']+item['incomplete']+item['unlaunched']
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
    summary['runtime_details']={key:dict(Counter(r['runtime_detail'] for r in rows if (r['status'] if r['status'] in ('unknown','healthy') else 'offline')==key)) for key in ('healthy','unknown','offline')}
    summary['inspection_day'] = dict(detected=128,awaiting=17,processing=9,closed=102,
        types={'消防通道占用':28,'人员聚集':19,'高空抛物识别':14,'电动车上楼':11},
        alerts=[dict(plot=p['plot'], point=['北门通道','2栋大堂','东门'][k%3], name=['消防通道占用','高空抛物识别','电动车上楼'][k%3],alarms=p['peak_alarms'],at=now) for j in range(7) for k,p in enumerate([item for item in sites if item['pending_events']>j])])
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
        if url.path.endswith('/rounds'): return self.send_json(dict(rows=[]))
        if url.path=='/api/manage/cameras': return self.send_json(snapshot(parse_qs(url.query,keep_blank_values=True)))
        if url.path=='/api/manage/map-meta': return self.send_json(demo_map_meta())
        if url.path=='/api/manage/map-geo':
            raw=GEO_FILE.read_bytes()
            self.send_response(200); self.send_header('Content-Type','application/geo+json; charset=utf-8')
            self.send_header('Content-Length',str(len(raw))); self.end_headers(); self.wfile.write(raw); return
        if url.path=='/manage/estate-demo':
            script = '''<script>
            window.addEventListener('load',()=>{
              const id=setInterval(()=>{
                const button=document.querySelector('[data-ov3d-plot*="A15"]');
                if(button){clearInterval(id);button.click();document.getElementById('overview-3d-panel').scrollIntoView({block:'center'})}
              },150);
              setTimeout(()=>clearInterval(id),10000)
            });</script>'''
            raw=(ROOT/'index.html').read_text(encoding='utf8').replace('</body>',script+'</body>').encode()
            self.send_response(200)
            self.send_header('Content-Type','text/html; charset=utf-8')
            self.send_header('Content-Length',str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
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
