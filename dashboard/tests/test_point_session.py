import time
from types import SimpleNamespace

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api import auth


def test_point_session_cannot_be_used_for_admin_or_dashboard(monkeypatch):
    class Session:
        def __enter__(self):
            return object()
        def __exit__(self, *_):
            return False

    monkeypatch.setattr(auth.db, "session", lambda *a, **k: Session())
    monkeypatch.setattr(auth.db, "one", lambda *a, **k: {
        "id":1, "username":"staff", "open_id":"ou-test", "role":"admin",
    })
    checks = []

    def departments(request, open_id, *, roles_only):
        checks.append((request.url.path, roles_only))
        return ["od-test"]

    monkeypatch.setattr(auth, "camera_departments", departments)
    monkeypatch.setattr(auth, "camera_role", lambda conn, ids: "viewer")
    app = FastAPI()
    app.state.cfg = SimpleNamespace(api=SimpleNamespace(secret_key="test-key"), db=None)

    @app.get(auth.POINT_API)
    def points(user=Depends(auth.load_user)):
        return {"role":user.role, "open_id":user.open_id}

    @app.get("/api/me")
    def me(user=Depends(auth.load_user)):
        return {"role":user.role}

    @app.get("/api/manage/test")
    def manage(user=Depends(auth.require_admin)):
        return {"role":user.role}

    token = auth._sign({"uid":1, "aud":"camera-points", "exp":int(time.time())+60}, "test-key")
    client = TestClient(app)
    client.cookies.set(auth.POINT_COOKIE, token)
    assert client.get(auth.POINT_API).json() == {"role":"viewer", "open_id":"ou-test"}
    assert client.get("/api/me").json() == {"role":"viewer"}
    assert client.get("/api/manage/test").status_code == 403
    assert checks == [(auth.POINT_API, False), ("/api/me", True), ("/api/manage/test", True)]
    client.cookies.clear()
    assert client.get("/api/manage/test", headers={"Authorization":"Bearer "+token}).status_code == 401
