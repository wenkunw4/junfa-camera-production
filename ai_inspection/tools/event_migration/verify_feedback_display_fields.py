import sys,json
from pathlib import Path
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor,as_completed
sys.path.insert(0,str(Path.cwd()/'ai_inspection/tools/event_migration'));import monitor_cutover_v292 as M
ROOT=M.HERE/'feedback_fields_apply_20261015';M.F.token()
def check(p):
 v=json.loads(p.read_text());base=v['base'];sources=M.rows(base,v['feedback'],['巡检记录编号','报警工单类型','现场反馈照片']);groups=defaultdict(list)
 for r in sources:
  k=M.F.txt(r['fields'].get('巡检记录编号'))
  if k:groups[k].append(r['fields'])
 if not groups:return {'base':base,'source_rows':len(sources),'matched':0,'orphan_numbers':[],'pictures_verified':0,'feedback_values_verified':0}
 rows=[r for r in M.rows(base,v['records'],['记录编号','反馈情况','处理反馈照片']) if M.F.txt(r['fields'].get('记录编号')) in groups];matched=set();pictures=0
 for r in rows:
  f=r['fields'];k=M.F.txt(f.get('记录编号'));expected=groups[k];matched.add(k)
  actual=f.get('反馈情况')or{};expected_types={M.F.txt(s.get('报警工单类型'))for s in expected}-{''};assert set(actual.get('value',[]))==expected_types,(base,k,'feedback mismatch')
  expected_photos={a['file_token']for s in expected for a in(s.get('现场反馈照片')or[])};actual=f.get('处理反馈照片')or{}
  assert {a['file_token']for a in actual.get('value',[])}==expected_photos,(base,k,'photo mismatch')
  if expected_photos:assert actual['type']==17,(base,k,'photo not attachment')
  pictures+=len(expected_photos)
 result={'base':base,'source_rows':len(sources),'matched':len(matched),'orphan_numbers':sorted(set(groups)-matched),'pictures_verified':pictures,'feedback_values_verified':len(rows)};M.save(p.parent/'display_verification.json',result);return result
results=[]
with ThreadPoolExecutor(max_workers=4)as ex:
 fut={ex.submit(check,p):p for p in ROOT.glob('*/verified.json')}
 for f in as_completed(fut):
  try:results.append(f.result())
  except Exception as e:results.append({'base':fut[f].parent.name,'error':str(e)})
summary={'tables':len(results),'source_rows':sum(x.get('source_rows',0)for x in results),'matched_records':sum(x.get('matched',0)for x in results),'pictures_verified':sum(x.get('pictures_verified',0)for x in results),'errors':[x for x in results if'error'in x],'unmatched':[x for x in results if x.get('orphan_numbers')],'details':results};M.save(ROOT/'display_verification_summary.json',summary);print(json.dumps({k:v for k,v in summary.items()if k!='details'},ensure_ascii=False))
