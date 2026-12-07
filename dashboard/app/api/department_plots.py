"""Admin maintenance of Feishu department to standard plot grants."""
from threading import Lock
from time import monotonic

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from pymysql.err import IntegrityError

from .. import db
from .management import require_management_admin

router = APIRouter(prefix="/api/manage/department-plots", dependencies=[Depends(require_management_admin)])
PLOTS = ("SELECT plot FROM ai_inspection_site WHERE TRIM(plot)<>'' UNION "
         "SELECT plot FROM ai_inspection_point WHERE is_deleted=0 AND TRIM(plot)<>''")


class Mapping(BaseModel):
    department_id: str = Field(min_length=1, max_length=64)
    plot: str = Field(min_length=1, max_length=64)


class Change(BaseModel):
    previous: Mapping | None = None
    target: Mapping | None = None


def directory(request):
    params = dict(fetch_child="true", page_size=50, department_id_type="open_department_id")
    departments = {}
    seen = set()
    try:
        while True:
            page = request.app.state.feishu.call("GET", "/contact/v3/departments/0/children", params=params)
            for item in page["items"]:
                if not item.get("status", {}).get("is_deleted"):
                    departments[item["open_department_id"]] = item["name"]
            if not page.get("has_more"):
                return departments
            token = page.get("page_token")
            if not token or token in seen:
                raise ValueError("invalid department pagination")
            seen.add(token)
            params["page_token"] = token
    except Exception:
        raise HTTPException(503, "飞书通讯录读取失败，请稍后重试") from None


_directory_lock = Lock()


def display_directory(request):
    with _directory_lock:
        snapshot = getattr(request.app.state, "department_directory", None)
        if snapshot and snapshot[0] > monotonic():
            return snapshot[1]
        departments = directory(request)
        request.app.state.department_directory = (monotonic() + 60, departments)
        return departments


@router.get("")
def list_mappings(request: Request):
    departments = display_directory(request)
    from ai_inspection_server.app import digital_scope
    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        rows = db.query(conn, "SELECT department_id,plot FROM camera_management_department ORDER BY plot,department_id")
        selected = digital_scope.plots(conn)
        plots = [row["plot"] for row in digital_scope.filter_plots(db.query(conn, PLOTS + " ORDER BY plot"), selected)]
        rows = digital_scope.filter_plots(rows, selected)
        from ai_inspection_server.app.plot_projects import mapping
        projects = mapping(conn)
    return dict(rows=rows, plots=plots, departments=departments,
                plot_projects={plot: projects[plot] for plot in plots if plot in projects})


@router.post("")
def change_mapping(change: Change, request: Request):
    if getattr(request.app.state, "point_preview", False):
        raise HTTPException(403, "预览服务未开启写入")
    old, new = change.previous, change.target
    if old == new:
        raise HTTPException(422, "请选择需要变更的映射")
    if new and new.department_id not in directory(request):
        raise HTTPException(422, "该飞书部门已不可选，请刷新")
    with db.session(request.app.state.cfg.db) as conn:
        from ai_inspection_server.app import digital_scope
        selected = digital_scope.plots(conn)
        if new and selected is not None and new.plot not in selected:
            raise HTTPException(422, "该地块不在数字摄像头项目范围")
        if new and not db.one(conn, "SELECT plot FROM (" + PLOTS + ") p WHERE BINARY plot=%s", (new.plot,)):
            raise HTTPException(422, "标准地块不存在，请刷新")
        if old and not db.execute(conn, "DELETE FROM camera_management_department WHERE department_id=%s AND plot=%s",
                                  (old.department_id, old.plot)):
            raise HTTPException(409, "原映射已变更，请刷新")
        if new:
            try:
                db.execute(conn, "INSERT INTO camera_management_department (department_id,plot) VALUES (%s,%s)",
                           (new.department_id, new.plot))
            except IntegrityError as exc:
                if exc.args[0] == 1062:
                    raise HTTPException(409, "该部门与地块已有关联") from None
                raise
    return {"ok": True}

class FunctionalGrant(BaseModel):
    department_id: str = Field(min_length=1, max_length=64)
    grant: bool
    role: str = Field(default="overview", pattern=r"^(overview|point_maintainer)$")


def role_rows(conn):
    return db.query(conn, "SELECT department_id,department_name,role FROM camera_management_department_role "
                          "ORDER BY role,department_name")


@router.get("/roles")
def list_roles(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    departments = display_directory(request)
    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        rows = role_rows(conn)
    return dict(rows=rows, departments=departments)


@router.post("/roles")
def update_functional_role(change: FunctionalGrant, request: Request):
    if getattr(request.app.state, "point_preview", False):
        raise HTTPException(403, "预览服务未开启写入")
    key = change.department_id
    name = directory(request).get(key) if change.grant else None
    if change.grant and not name:
        raise HTTPException(422, "请选择有效的飞书部门")
    with db.session(request.app.state.cfg.db) as conn:
        if change.grant:
            try:
                db.execute(conn, "INSERT INTO camera_management_department_role "
                                 "(department_id,department_name,role) VALUES (%s,%s,%s)", (key,name,change.role))
            except IntegrityError as exc:
                if exc.args[0] != 1062:
                    raise
                raise HTTPException(409, "该部门已有角色") from None
        elif not db.execute(conn, "DELETE FROM camera_management_department_role "
                                  "WHERE department_id=%s AND role=%s", (key,change.role)):
            raise HTTPException(409, "该部门没有可移除的对应权限")
        rows = role_rows(conn)
    return {"ok": True, "rows": rows}
