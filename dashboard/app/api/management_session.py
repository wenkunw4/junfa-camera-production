"""The camera workspace accepts only the department-scoped Feishu session."""
from fastapi import Depends, Response

from . import auth


def install_management_session(app, *, local=False):
    def me(user=Depends(auth.load_user)):
        return dict(username=user.username, display_name=user.display_name, role=user.role,
                    can_manage=user.is_admin, can_overview=user.role == "overview")

    def logout(response: Response):
        response.delete_cookie(auth.MANAGEMENT_COOKIE,path='/')
        response.delete_cookie(auth.POINT_COOKIE,path='/')
        response.delete_cookie(auth.POINT_COOKIE,path=auth.POINT_API)
        return {'ok':True}

    for name, endpoint, method in (("me",me,"GET"), ("logout",logout,"POST")):
        app.add_api_route("/api/manage/"+name, endpoint, methods=[method])
        if local:
            app.add_api_route("/api/"+name, endpoint, methods=[method])
