"""Run local authenticated UI against production MySQL, without production write tasks."""
import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT/'dashboard'))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file',required=True,help='Local ignored .env file; do not commit secrets')
    parser.add_argument('--port',type=int,default=13521)
    parser.add_argument("--live-point-test", action="store_true", help="Allow real point changes in production MySQL")
    parser.add_argument("--registered-local-callback", action="store_true", help="Use the registered localhost:8765/callback URL")
    args=parser.parse_args()
    if args.registered_local_callback and (not args.live_point_test or args.port != 8765):
        parser.error("registered callback requires --live-point-test --port 8765")
    if not Path(args.env_file).is_file():
        parser.error('环境文件不存在；请先准备生产数据库和数据密钥配置')
    from dotenv import load_dotenv
    load_dotenv(args.env_file,override=True)
    from app.config import load
    from app.api.management_local import create_app
    cfg=load()
    # Accept the original hub env without copying or rewriting its credentials.
    for suffix, attr in [('HOST','host'),('PORT','port'),('NAME','database'),('USER','user'),('PASS','password')]:
        if not os.environ.get('DASH_DB_'+suffix) and os.environ.get('AI_INSPECTION_DB_'+suffix):
            value=os.environ['AI_INSPECTION_DB_'+suffix]
            setattr(cfg.db,attr,int(value) if suffix=='PORT' else value)
    if args.live_point_test:
        cfg.api.feishu_redirect = "http://127.0.0.1:" + str(args.port) + "/api/auth/feishu/callback"
    if args.registered_local_callback:
        cfg.api.feishu_redirect = "http://localhost:8765/callback"
    application=create_app(cfg,os.environ.get('AI_INSPECTION_DATA_KEY',''), point_live_test=args.live_point_test)
    mode = 'Production point writes enabled' if args.live_point_test else 'Production point read-only preview'
    print(f'{mode}: http://127.0.0.1:{args.port}/manage/',flush=True)
    import uvicorn
    uvicorn.run(application,host='127.0.0.1',port=args.port,access_log=False)


if __name__=='__main__':
    main()
