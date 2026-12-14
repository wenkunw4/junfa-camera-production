"""Publish the verified 3.0.19 package beside the existing client ZIP."""
import hashlib
import os
from pathlib import Path
import sys
import urllib.parse
import urllib.request

from app import client_releases, clock, config, db, digital_scope, runtime
from app.central_frames import pilot, running
from app.crypto import Vault

VERSION = "3.0.19"
SHA = "c2d8db5bfdc1a3c8a02d22ff16226d80ede26c0974eea4cb048c718b3386c1a6"
LATEST = "client_release_latest_package"


def verify(url):
    parts=urllib.parse.urlsplit(url)
    if parts.scheme not in ("https","http") or not parts.hostname or parts.username or parts.password:
        raise SystemExit("升级包地址无效")
    digest=hashlib.sha256()
    size=0
    with urllib.request.urlopen(url,timeout=45) as response:
        while chunk:=response.read(1024*512):
            size+=len(chunk)
            if size>64*1024*1024:
                raise SystemExit("包过大，停止发布")
            digest.update(chunk)
    if digest.hexdigest()!=SHA:
        raise SystemExit("升级包 SHA256 不匹配，未发布")


def publish(conn,vault,url):
    allowed=digital_scope.plots(conn)
    machines=db.query(conn,"SELECT id AS client_id,plot,sub_plot,cur_version FROM ai_inspection_machine "
                           "WHERE is_enabled=1 AND revoked_at IS NULL ORDER BY id FOR UPDATE")
    package=dict(version=VERSION,sha256=SHA,url=url)
    now=clock.now()
    new=same=skip=0
    for m in machines:
        if (pilot(m) or (allowed is not None and m["plot"] not in allowed) or
            client_releases.version_tuple(m["cur_version"]) >= client_releases.version_tuple(VERSION)):
            skip+=1
            continue
        prior=client_releases.assignment(conn,dict(m,id=m["client_id"]))
        if prior and not prior["cancelled_at"] and client_releases.version_tuple(prior["target_version"])>client_releases.version_tuple(VERSION):
            raise SystemExit("已存在更高目标版本，取消本轮发布")
        if client_releases.assign_package(conn,m,package,now):
            new+=1
        else:
            same+=1
    runtime.kv_set(conn,LATEST,vault.seal(dict(package,updated_at=now.isoformat())))
    return new,same,skip


def main():
    if sys.argv[1:]!=["--publish-except-a15"] or not running():
        raise SystemExit("请确认统一调度在线并指定 --publish-except-a15")
    for line in Path("/opt/ai-inspection/env").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k,v=line.split("=",1)
            os.environ[k.strip()]=v
    cfg=config.load()
    vault=Vault(cfg.api.data_key)
    with db.session(cfg.db,autocommit=True) as conn:
        stored=runtime.kv_get(conn,LATEST)
        if not stored:
            raise SystemExit("请在后台配置升级包下载地址")
        latest=vault.open(stored)
    if client_releases.version_tuple(latest["version"])>client_releases.version_tuple(VERSION):
        raise SystemExit("已配置更新版本，未发布")
    url=urllib.parse.urljoin(latest["url"],"ai_inspection_3.0.19.zip")
    print("核对升级包",url,flush=True)
    verify(url)
    if not running():
        raise SystemExit("调度心跳已过期，未发布")
    with db.session(cfg.db) as conn:
        if runtime.kv_get(conn,LATEST)!=stored:
            raise SystemExit("发布配置发生改变，请重新检查")
        counts=publish(conn,vault,url)
    print("已发布 %d，已有相同任务 %d，跳过 %d（含 A15），升级成功数请在后台查看"%counts)


if __name__=="__main__":
    main()
