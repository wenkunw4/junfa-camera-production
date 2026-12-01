"""Create only the independent management user table and migrate an existing hashed account.

Explicit maintenance command, never called by application startup. Existing users are not overwritten.
"""
import argparse
import json
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'dashboard'))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file',required=True)
    parser.add_argument('--auth-file',required=True)
    args=parser.parse_args()
    from dotenv import dotenv_values
    from app.config import Config
    from app import db
    values=dotenv_values(args.env_file)
    cfg=Config()
    for suffix,attr in [('HOST','host'),('PORT','port'),('NAME','database'),('USER','user'),('PASS','password')]:
        value=values.get('DASH_DB_'+suffix) or values.get('AI_INSPECTION_DB_'+suffix)
        if value: setattr(cfg.db,attr,int(value) if suffix=='PORT' else value)
    account=json.loads(Path(args.auth_file).read_text(encoding='utf-8'))
    if not account.get('username') or not account.get('password_hash','').startswith('pbkdf2_sha256$'):
        parser.error('账号文件缺少用户名或受支持的密码哈希')
    ddl=(ROOT/'dashboard/management_migrations/001_users.sql').read_text(encoding='utf-8')
    conn=db.connect(cfg.db,autocommit=False)
    try:
        with conn.cursor() as cursor:
            cursor.execute(ddl)
        existing=db.one(conn,'SELECT id, password_hash FROM camera_management_user WHERE username=%s',
                        (account['username'],))
        if existing:
            if existing['password_hash'] != account['password_hash']:
                raise RuntimeError('同名账号已存在且密码不同，已停止，未覆盖')
            print('独立管理员已存在，未覆盖')
        else:
            db.execute(conn,'INSERT INTO camera_management_user (username,password_hash,display_name,role,is_active) '
                       'VALUES (%s,%s,%s,%s,%s)',
                       (account['username'],account['password_hash'],'后台管理员','admin',1))
            conn.commit()
            print('独立管理员已迁入 camera_management_user，密码保持不变')
        print('用户表验证通过；原看板及摄像头业务表未修改')
    finally:
        conn.rollback()
        conn.close()


if __name__=='__main__':
    main()
