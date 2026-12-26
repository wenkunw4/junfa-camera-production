"""Shared prompt contract for production and offline evaluation."""
import json

#: 中台模式下追加在每条规则提示词后面：让模型在原有 JSON 里多给一个 category。
#: 不改飞书规则表里的提示词，也不影响 status / reason / bboxes 的判断。
CATEGORY_HINT = (
    "\n\n【补充要求】在你输出的 JSON 里再加一个字段 \"category\"，表示发现的问题属于哪一类，只能是下面三个之一："
    "\"保洁\"（垃圾、杂物、污渍、积水、垃圾桶满溢等环境卫生问题）、"
    "\"绿化\"（草坪、树木、花草的枯死、倒伏、缺损、杂草、乱踩踏等）、"
    "\"秩序\"（车辆违停、占道、人员行为、消防安全、门岗值守等其他问题）。"
    "category 只用来给上面要求检查的问题归类：不要因为这里列了别的问题就扩大检查范围、改变判定结论。"
    "若规则要求输出 box_2d，按当前输入图的左、上、右、下顺序填写，横纵轴分别归一化到 0 至 1000。"
    "每个框紧贴可见的异常目标，无法确定位置时返回空框列表，保留事件判断。"
    "没有发现问题时填 \"\"。其余字段和格式保持不变。"
)


def tag_name(code: str, rule: dict) -> str:
    return str(rule.get("tag") or rule["fields"].get("场景") or code)


def scene_prompt(codes: list[str], rules: dict) -> str:
    # 多条规则共用输出格式，去掉单规则的 JSON 模板和示例，保留各自的业务判定和豁免。
    criteria = []
    for code in codes:
        rule = rules[code]
        fields = rule["fields"]
        criteria.append({"code": code, "tag": tag_name(code, rule),
                         "criteria": fields.get("业务判定标准") or fields["Prompts"]})
    return (
        "检查同一张监控图。仅逐项判断以下巡检标签，不扩展到其他场景。"
        "每项标准与豁免独立适用，忽略标准中关于输出格式的要求。\n"
        + json.dumps(criteria, ensure_ascii=False, separators=(",", ":"))
        + '\n仅返回一个 JSON 对象 {"scenes":[{"code":"规则编码","status":"正常或违规或无法判断",'
          '"reason":"简短可见依据","category":"","bboxes":[]}]}。'
          "按输入顺序每个 code 原样返回一次，不得遗漏或新增。对所有违规分别报告。"
          "看不清填无法判断。每条违规 category 选保洁、绿化或秩序，"
          'bboxes 按 [{"label":"目标名称","box_2d":[左,上,右,下]}] 返回。'
          "每个框紧贴可见异常，按横纵轴分别归一化为 0 到 1000 的整数，"
          "无法定位则保留违规结论并返回空数组。"
    )
