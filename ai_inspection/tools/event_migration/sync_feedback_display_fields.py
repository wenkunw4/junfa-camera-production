import sys,json,copy,argparse
from pathlib import Path
from datetime import datetime
sys.path.insert(0,str(Path.cwd()/'ai_inspection/tools/event_migration'))
import monitor_cutover_v292 as M
OUT=M.HERE/'feedback_fields_apply_20261015'
TEMPLATE='Bxdgbi0RTau5mBsb09qcaufcncE'

def formula(records,feedback,rf,ff,source,unique=False):
 return (f'bitable::$table[{feedback}].FILTER(CurrentValue.$column[{ff["巡检记录编号"]["field_id"]}]='
 f'bitable::$table[{records}].$field[{rf["记录编号"]["field_id"]}]).$column[{ff[source]["field_id"]}].LISTCOMBINE()'+('.UNIQUE()'if unique else''))
def snapshots(base):
 return {'native':[(x['workflow_id'],x['status'])for x in M.native(base)],'legacy':[(x['workflow_id'],x['status'])for x in M.legacy(base)]}
def apply(base,kind):
 folder=OUT/base
 tables={x['name']:x['table_id']for x in M.api('GET',f'/bitable/v1/apps/{base}/tables',params={'page_size':100})['items']}
 records,feedback=tables['巡检记录'],tables['工单反馈表'];rf=M.fields(base,records);ff=M.fields(base,feedback)
 assert ff['现场反馈照片']['type']==17 and ff['报警工单类型']['type']==3
 assert rf['处理反馈照片']['type'] in [19,20]
 prior=snapshots(base)
 if not(folder/'before.json').exists():M.save(folder/'before.json',{'base':base,'kind':kind,'tables':tables,'records_fields':rf,'feedback_fields':ff,'workflow_states':prior})
 defs={n:formula(records,feedback,rf,ff,s,u)for n,s,u in [('反馈情况','报警工单类型',True),('处理反馈照片','现场反馈照片',False)]}
 # Reconcile by name; do not create duplicate fields or replace a conflicting user field.
 if '反馈情况'in rf:
  assert rf['反馈情况']['type']==20 and rf['反馈情况']['property'].get('formula_expression')==defs['反馈情况'],'Conflicting feedback field'
 else:
  res=M.api('POST',f'/bitable/v1/apps/{base}/tables/{records}/fields',{'field_name':'反馈情况','type':20,'property':{'formula_expression':defs['反馈情况']}})
  M.save(folder/'created_反馈情况.json',res)
 photo=rf['处理反馈照片'];old=photo.get('property')or{}
 if old.get('formula_expression',old.get('formula'))!=defs['处理反馈照片']:
  body={'field_name':photo['field_name'],'type':20,'property':{'formula_expression':defs['处理反馈照片']}}
  res=M.api('PUT',f'/bitable/v1/apps/{base}/tables/{records}/fields/{photo["field_id"]}',body)
  M.save(folder/'updated_处理反馈照片_formula.json',res)
 latest=M.fields(base,records)
 assert latest['处理反馈照片']['field_id']==photo['field_id']
 assert latest['反馈情况']['type']==20
 assert latest['反馈情况']['property']['formula_expression']==defs['反馈情况']
 assert latest['处理反馈照片']['property'].get('formula',latest['处理反馈照片']['property'].get('formula_expression'))==defs['处理反馈照片']
 after=snapshots(base);assert {k:sorted(v)for k,v in prior.items()}=={k:sorted(v)for k,v in after.items()}
 M.save(folder/'verified.json',{'at':datetime.now().isoformat(),'base':base,'kind':kind,'records':records,'feedback':feedback,'fields':{n:latest[n]for n in defs},'workflow_states':after})
 print('COMPLETE '+kind+' '+base,flush=True)

if __name__=='__main__':
 a=argparse.ArgumentParser();a.add_argument('--base');a.add_argument('--all',action='store_true');args=a.parse_args()
 if args.base:apply(args.base,'template'if args.base==TEMPLATE else'business')
 if args.all:
  for b in [TEMPLATE]+[x['base']for x in M.TARGETS]:
   apply(b,'template'if b==TEMPLATE else'business')
