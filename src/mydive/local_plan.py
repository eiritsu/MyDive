"""One bounded language for user shortcuts, streamed planners and realtime calls."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .commands import Command, parse_line, quote


class PlanError(ValueError):
    pass


@dataclass(frozen=True)
class Step:
    op: str
    text: str


OPS = ("wait", "click", "type", "verify")
MAX_STEPS = 8
PLAN_HINT = (
    "For a predictable sequence of visible named controls in one foreground window, prefer "
    'one line ONLY: local_plan [["click","Search"],["type","report"],["verify","Results"]]. '
    "Use 1-8 [verb, text] pairs. wait/verify require an exact visible label. click needs a unique label. "
    "type appends literal single-line text only immediately after clicking a named editable field. "
    "End with verify of the user-requested outcome. No sending, payments or destructive operations. "
    "Do not mix this with ordinary commands. Otherwise use the usual commands."
)


def validate(raw: object, *, require_check: bool = True) -> tuple[Step, ...]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_STEPS:
        raise PlanError("本地计划应包含 1 到 8 步。")
    steps: list[Step] = []
    for item in raw:
        if not isinstance(item, list) or len(item) != 2 or item[0] not in OPS:
            raise PlanError("本地计划只接受等待、点击、输入和核验。")
        op, text = item
        if not isinstance(text, str) or not text.strip() or not text.isprintable() or len(text) > 120:
            raise PlanError("请使用 1 到 120 个可见字符。")
        if op == "type":
            if not steps or steps[-1].op != "click":
                raise PlanError("输入前需明确点击一个命名输入框。")
            cmd = parse_line("type " + quote(text))
            if not isinstance(cmd, Command) or cmd.verb != "type" or cmd.args.get("text") != text:
                raise PlanError("输入文字未通过原样回读校验。")
        elif op == "click" and re.search(
            r"发送|付款|支付|转账|删除|确认购买|提交|下单|清空|授权|允许|密码|验证码|"
            r"\b(?:send|pay|delete|submit|checkout|purchase|transfer|password|allow|authorize)\b", text, re.I,
        ):
            raise PlanError("涉及发送、支付或敏感控件，请手动核对目标。")
        steps.append(Step(op, text))
    if require_check and steps[-1].op != "verify":
        raise PlanError("模型本地计划必须以界面核验结束。")
    return tuple(steps)


def decode(reply: str) -> tuple[Step, ...]:
    head, sep, body = reply.strip().partition(" ")
    if head != "local_plan" or not sep or len(body) > 8192:
        raise PlanError("本地计划格式有误。")
    try:
        return validate(json.loads(body))
    except (json.JSONDecodeError, RecursionError) as exc:
        raise PlanError("本地计划不是单个完整的 JSON 数组。") from exc


_VERBS = {
    "点击": "click", "单击": "click", "等待": "wait", "等待出现": "wait",
    "核验": "verify", "确认出现": "verify", "检查": "verify", "输入": "type",
    "click": "click", "wait for": "wait", "verify": "verify", "type": "type",
}
_TOKEN = re.compile(
    r'(等待出现|确认出现|点击|单击|等待|核验|检查|输入|click|wait for|verify|type) *(?:“([^“”]+)”|"([^"\n]+)"|「([^「」]+)」)',
    re.I,
)
_SEP = re.compile(r" *(?:[,，;；](?: *然后| *再| *then)?|然后|再|then) *", re.I)


def match_request(text: str) -> tuple[Step, ...] | None:
    """All or nothing. Delimiters inside a quoted label are data."""
    if len(text) > 2048 or not text.isprintable():
        return None
    request = text.strip().removesuffix("。").strip()
    request = re.sub(r"^(?:请帮我|帮我|请) *", "", request)
    pos = 0
    raw = []
    while True:
        token = _TOKEN.match(request, pos)
        if not token:
            return None
        raw.append([_VERBS[token[1].lower()], next(v for v in token.groups()[1:] if v is not None)])
        if token.end() == len(request):
            break
        sep = _SEP.match(request, token.end())
        if not sep:
            return None
        pos = sep.end()
    if len(raw) == 1 and raw[0][0] == "type":
        return None  # Existing instant input command.
    return validate(raw, require_check=False)
