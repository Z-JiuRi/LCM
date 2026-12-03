"""每个模型子步重新组装上下文，保留当前完整工具组。"""

import json

from ..policies.llm import canonical
from .tools import definitions


PROMPT = (
    "管理 CSI 压缩反馈。先读当前窗口、证据和预算。可用工具读规程或记忆。"
    "无足够证据时可申请在役监测，配对验证需合规候选与复核预留。"
    "申请无线动作或保持必须独立调用。本任务不访问私有评分。"
)


def history_group(reply, results):
    return [
        dict(role="assistant", content=None, tool_calls=[
            dict(id=call["id"], type="function",
                 function=dict(name=call["name"], arguments=canonical(call["arguments"])))
            for call in reply["calls"]
        ]),
        *results,
    ]


def build(snapshot, history, steps, skills, skill, options, elapsed):
    public = {k: v for k, v in snapshot.items() if k != "candidates"}
    public["candidate_count"] = len(snapshot["candidates"])
    current_region = [item for item in history if item["region"] == snapshot["region"]]
    public_message = dict(
        snapshot=public, recent=current_region[-2:],
        skills={name: entry["description"] for name, entry in skills.items()},
        active_skill=skill,
    )
    groups = [m for step in steps if step["tools"] is not None
              for m in history_group(step["reply"], step["tools"])]
    schemas = definitions(snapshot)
    base = [{"role": "system", "content": PROMPT}]
    reserve = options["output_tokens"] + options["safety_tokens"]

    def request():
        return dict(messages=[*base, dict(role="user", content=canonical(public_message)), *groups],
                    tools=schemas, output_tokens=options["output_tokens"],
                    remaining_ms=options["window_ms"] - elapsed)

    def fits(req):
        # 使用保守的 UTF-8 字节计数，额外留出消息协议开销。
        return len(canonical(req).encode("utf-8")) + 16 * len(req["messages"]) + reserve <= options["context_tokens"]

    if not fits(request()):
        return None
    old = [item for item in history if item not in current_region[-2:]]
    folded = []
    for item in reversed(old):
        fields = ("window", "region", "active_version", "peer_version", "decision",
                  "final_status", "low", "high", "service_quality", "monitor_pilot_symbols")
        public_message["older"] = [dict((key, item.get(key)) for key in fields), *folded]
        if not fits(request()):
            public_message["older"] = folded
            break
        folded = public_message["older"]
    return request()


def active_skill(journal, index):
    for (encoded,) in journal.db.execute(
        "SELECT tools FROM steps WHERE window<=? AND tools IS NOT NULL ORDER BY window DESC, step DESC",
        (index,),
    ):
        for message in reversed(json.loads(encoded)):
            if message.get("name") == "load_skill":
                result = json.loads(message["content"])
                if "digest" in result:
                    return result
    return None
