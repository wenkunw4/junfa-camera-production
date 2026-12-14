"""Client-targeted releases over the existing config polling and heartbeat protocol."""
from pymysql.err import ProgrammingError

from . import clock, db

TABLE = "ai_inspection_client_release"
PREFIX = "upd_"


def version_tuple(version):
    # Use the same comparison as the deployed client's updater.
    try:
        return tuple(int(part) for part in str(version or "").strip().lstrip("vV").split("."))
    except ValueError:
        return ()


def assignment(conn, machine):
    try:
        return db.one(conn, "SELECT * FROM ai_inspection_client_release WHERE machine_pk=%s AND plot=%s AND sub_plot=%s",
                      (machine["id"], machine["plot"], machine["sub_plot"]))
    except ProgrammingError as exc:
        if exc.args[0] != 1146:
            raise
        return None


def for_machine(conn, ctx, machine, version, package):
    release = assignment(conn, machine)
    if release is None:
        return version, package, None
    fields = {"是否升级": "否"} if release["cancelled_at"] else {
        "是否升级": "是", "目标版本": release["target_version"], "安装包URL": release["package_url"],
        "SHA256": release["sha256"],
    }
    target = {"record_id": release["dispatch_id"], "fields": fields}
    version = "r-" + ctx.vault.digest({"base": version, "release": target})[:30]
    return version, dict(package, release=target, version=version), release


def note_delivery(conn, release):
    if release and not release["sent_at"] and not release["cancelled_at"]:
        db.execute(conn, "UPDATE ai_inspection_client_release SET sent_at=%s "
                         "WHERE dispatch_id=%s AND sent_at IS NULL AND cancelled_at IS NULL",
                   (clock.now(), release["dispatch_id"]))


def note_result(conn, machine, payload):
    dispatch_id = str(payload.get("record_id") or "")
    if not dispatch_id.startswith(PREFIX):
        return False
    release = assignment(conn, machine)
    if release and release["dispatch_id"] == dispatch_id:
        db.update(conn, TABLE, {
            "reported_at": clock.now(), "result": str(payload["result"])[:500],
            "error_log": str(payload.get("err_log") or "")[:500],
        }, "dispatch_id=%s", (dispatch_id,))
    # A superseded or mismatched managed result must never be treated as a legacy Feishu receipt.
    return True


def assign_package(conn, machine, package, now):
    """Caller holds the machine row lock and has checked scope and version."""
    from uuid import uuid4
    client_id = machine["client_id"]
    version, url, sha = package["version"], package["url"], package["sha256"]
    previous = db.one(conn, "SELECT * FROM ai_inspection_client_release WHERE machine_pk=%s", (client_id,))
    if previous and not previous["cancelled_at"] and (
        previous["plot"], previous["sub_plot"], previous["target_version"], previous["package_url"], previous["sha256"]
    ) == (machine["plot"], machine["sub_plot"], version, url, sha):
        return False
    values = dict(dispatch_id=PREFIX+uuid4().hex, plot=machine["plot"], sub_plot=machine["sub_plot"],
                  target_version=version, package_url=url, sha256=sha, published_at=now, sent_at=None,
                  reported_at=None, cancelled_at=None, result="", error_log="")
    if previous:
        db.update(conn, TABLE, values, "machine_pk=%s", (client_id,))
    else:
        db.insert(conn, TABLE, dict(values, machine_pk=client_id))
    return True
