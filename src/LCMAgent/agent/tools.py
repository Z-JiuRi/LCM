"""工具 schema、参数校验及公开结果。"""

from dataclasses import dataclass

from ..policies.llm import canonical
from .memory import search_memory


@dataclass(frozen=True)
class Tool:
    description: str
    properties: dict
    required: tuple = ()
    action: bool = False

    def spec(self, name):
        return dict(type="function", function=dict(
            name=name, description=self.description,
            parameters=dict(type="object", properties=self.properties,
                            required=list(self.required), additionalProperties=False),
        ))

    def valid(self, args):
        if not isinstance(args, dict):
            return False
        if not set(self.required) <= args.keys() or args.keys() - self.properties.keys():
            return False
        for key, value in args.items():
            rule = self.properties[key]
            if rule["type"] == "integer":
                if type(value) is not int or not rule["minimum"] <= value <= rule["maximum"]:
                    return False
            elif not isinstance(value, str) or not 0 < len(value) <= rule.get("maxLength", 80):
                return False
        return True


TEXT = {"type": "string", "maxLength": 80}
LIMIT = {"type": "integer", "minimum": 1, "maximum": 12}
TOOLSET = {
    "list_candidates": Tool("列出按验证先验排序的合规候选及本窗引用。", {
        "offset": {"type": "integer", "minimum": 0, "maximum": 5000}, "limit": LIMIT,
    }),
    "read_evidence": Tool("查询已结算的公开观测与账单。", {
        "after": {"type": "integer", "minimum": 0, "maximum": 1000000}, "limit": LIMIT,
    }),
    "search_memory": Tool("以当前版本、测量口径及预算检索冻结长期经验。", {"status": TEXT}),
    "load_skill": Tool("读取已注册规程。", {"name": TEXT}, ("name",)),
    "request_monitor": Tool("申请在役单波束导频监测并等待结算。", {}, action=True),
    "request_probe": Tool("提交本窗候选引用并为复核预留配额。", {"candidate": TEXT}, ("candidate",), True),
    "hold": Tool("结束本窗决策并继续在役服务。", {"reason": TEXT}, action=True),
}


def definitions(snapshot):
    return [tool.spec(name) for name, tool in TOOLSET.items()
            if not tool.action or name in snapshot["allowed"]]


def read(name, args, current, evidence, skills, memory, scope):
    if name == "list_candidates":
        offset, limit = args.get("offset", 0), args.get("limit", 4)
        candidates = current["candidates"]
        return dict(candidates=candidates[offset:offset + limit], total=len(candidates),
                    next_offset=offset + limit if offset + limit < len(candidates) else None)
    if name == "read_evidence":
        rows = [row for row in evidence if row["window"] > args.get("after", 0)]
        limit = args.get("limit", 4)
        return dict(evidence=rows[:limit], next_after=rows[limit - 1]["window"]
                    if len(rows) > limit else None)
    if name == "search_memory":
        budget = [current["cap_bits"], current["pair_cap_bits"]]
        versions = {item["version"] for item in current["candidates"]}
        return dict(entries=search_memory(memory, scope, budget, current["active"]["version"],
                                          versions, args.get("status")))
    skill = skills.get(args["name"])
    return (dict(name=args["name"], **skill) if skill else
            dict(status="rejected", reason="unknown_skill"))


def dispatch(calls, session, window, evidence, skills, memory, scope):
    results, receipt = [], None
    for call in calls:
        name, args = call["name"], call["arguments"]
        tool = TOOLSET.get(name)
        if tool is None:
            result = dict(status="rejected", reason="unknown_tool")
        elif tool.action and len(calls) != 1:
            result = dict(status="rejected", reason="submit_alone")
        elif not tool.valid(args):
            result = dict(status="rejected", reason="invalid_arguments")
        elif tool.action:
            result = session.apply(window, name, args)
            if result["status"] == "accepted":
                receipt = result
        else:
            result = read(name, args, window, evidence, skills, memory, scope)
        content = canonical(result)
        if len(content.encode("utf-8")) > 8192:
            content = canonical(dict(status="rejected", reason="result_too_large"))
        results.append(dict(role="tool", tool_call_id=call["id"], name=name, content=content))
    return results, receipt
