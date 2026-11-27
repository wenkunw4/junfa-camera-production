"""Read-only onboarding checks for the feedback retirement of 2026-11-15."""
from __future__ import annotations

FEEDBACK_TABLES = {"工单反馈表", "AI误判反馈表"}


def feedback_controls(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"btn_list", "buttons", "actions"} and isinstance(child, list):
                for button in child:
                    if "反馈" in str(button):
                        yield button
            yield from feedback_controls(child)
    elif isinstance(value, list):
        for child in value:
            yield from feedback_controls(child)


def feedback_retirement_issues(api, base, tables):
    """Never repair implicitly: report active feedback or copied stale buttons."""
    issues = []
    page = None
    while True:
        body = {"page_size": 100}
        if page:
            body["page_token"] = page
        data = api("POST", f"/base/v3/bases/{base}/workflows/list", json=body)
        for workflow in data.get("items", []):
            wid = workflow["workflow_id"]
            definition = api("GET", f"/base/v3/bases/{base}/workflows/{wid}")
            definition = definition.get("workflow", definition)
            if list(feedback_controls(definition.get("steps", []))):
                issues.append("工作流仍含反馈按钮：" + workflow["title"])
            if "反馈" in workflow["title"] and workflow["status"].lower() in {"enable", "enabled"}:
                issues.append("反馈工作流仍启用：" + workflow["title"])
        if not data.get("has_more"):
            break
        next_page = data.get("page_token")
        assert next_page and next_page != page, "Invalid workflow pagination"
        page = next_page
    for name in FEEDBACK_TABLES:
        if name not in tables:
            issues.append("缺少历史反馈表：" + name)
            continue
        page = None
        while True:
            params = {"page_size": 100}
            if page:
                params["page_token"] = page
            data = api("GET", f"/bitable/v1/apps/{base}/tables/{tables[name]}/views", params=params)
            for view in data.get("items", []):
                if view.get("view_type") != "form":
                    continue
                form = api("GET", f"/bitable/v1/apps/{base}/tables/{tables[name]}/forms/{view['view_id']}")
                if form.get("form", form).get("shared"):
                    issues.append("反馈表单仍分享：" + name)
            if not data.get("has_more"):
                break
            next_page = data.get("page_token")
            assert next_page and next_page != page, "Invalid view pagination"
            page = next_page
    return issues
