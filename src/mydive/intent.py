"""Semantic intent understanding, derived-goal planning, and post-action visual/OCR synthesis.

Architecture:
- Keeps fastpath atomic commands and MCP `tools` mode 100% zero-LLM.
- For Desktop interactive tasks and MCP `agent` (`mydive_execute`) tasks:
  1. `understand_intent()` parses the user's raw utterance into core goal, derived subgoals,
     and explicit completion/deliverable criteria (with a <1ms heuristic fallback on timeout).
  2. `synthesize_report()` runs after read/search/inspect tasks when the executor returned a
     shallow action-only summary ("已打开..." / "已搜索..."), combining the final frame and
     on-device OCR (Apple Vision / WinRT) to deliver concrete, grounded findings.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
from dataclasses import dataclass, field
from typing import Any

from .types import Frame, Message

_SEARCH_RE = re.compile(
    r"(搜索|搜一下|搜下|查一下|查下|查询|谷歌|google|bing|百度|知乎|小红书|search\s+for|look\s+up|find\s+out)",
    re.I,
)
_INSPECT_RE = re.compile(
    r"(查看|看看|看一下|看下|读一下|读下|阅读|总结|汇总|整理|归纳|分析|对比|比较|了解|核对|"
    r"最新消息|聊天记录|未读|邮件|日程|待办|通知|摘要|详情|进展|内容|是什么|有什么|有哪些|怎么样|"
    r"check|read|view|summarize|summary|compare|analyze|latest\s+messages?|chat\s+history|inbox|unread)",
    re.I,
)
_PURE_ACTION_PREFIX_RE = re.compile(
    r"^(打开|启动|关闭|退出|切换|最小化|最大化|放大|缩小|滚|滑动|点击|双击|复制|粘贴|截图|静音|音量|"
    r"open|launch|close|quit|switch|click|scroll|copy|paste|mute)\b",
    re.I,
)
_SHALLOW_SUMMARY_RE = re.compile(
    r"^(已打开|已在.{0,24}(搜索|打开|查看|进入)|已查看|已完成|已切换|已进入|已导航|已访问|done\b|opened\b|searched\b)",
    re.I,
)


@dataclass
class IntentPlan:
    raw_task: str
    kind: str  # inspect_report | search_report | action | clarify
    core_goal: str
    subgoals: list[str] = field(default_factory=list)
    deliverable: str = ""
    needs_content_report: bool = False
    clarify_question: str = ""
    follow_up_hint: str = ""
    source_llm: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "core_goal": self.core_goal,
            "subgoals": list(self.subgoals),
            "deliverable": self.deliverable,
            "needs_content_report": self.needs_content_report,
            "source_llm": self.source_llm,
        }


_CHAT_APP_RE = re.compile(r"(微信|wechat|飞书|lark|feishu|钉钉|dingtalk|slack|聊天|消息|群聊|对话)", re.I)
_WEB_BROWSER_RE = re.compile(
    r"(浏览器|chrome|edge|firefox|safari|google|谷歌|bing|必应|百度|baidu|网址|网页|网站|https?://|www\.)",
    re.I,
)


def _detect_named_browser(raw: str) -> str:
    low = (raw or "").lower()
    if "chrome" in low or "谷歌浏览器" in low:
        return "chrome"
    if "edge" in low:
        return "edge"
    if "firefox" in low or "火狐" in low:
        return "firefox"
    if "safari" in low:
        return "safari"
    return ""
_SPECIFIC_TARGET_RE = re.compile(
    r"(群聊|群里|和|与|给|找|进入|打开|点开)[\"“'「]?([\u4e00-\u9fa5A-Za-z0-9_·\-]{2,20})[\"”'」]?(群|的聊天|聊天|消息)?",
    re.I,
)
_QUOTED_NAME_RE = re.compile(r"[\"“「『]([^\"”」』]{2,24})[\"”」』]")
_DAILY_OVERVIEW_RE = re.compile(r"(今天|今日|最近|最新|未读|全部|所有).{0,8}(聊天|消息|记录|对话|邮件)", re.I)


_NO_ITERATE_RE = re.compile(
    r"(不要遍历|不遍历|无需遍历|只看当前|仅看当前|只查看当前|仅查看首页|只读最新一屏|只看最新一屏|只读当前|仅读当前)",
    re.I,
)
_GENERIC_CHAT_WORDS = (
    "今天", "今日", "最近", "最新", "未读", "全部", "所有", "聊天", "消息", "记录", "对话", "群聊", "的", "里", "中", "上",
)


def _extract_specific_chat_target(raw: str) -> str:
    """Return explicit single chat/group/contact target if mentioned, else empty string."""
    quoted = _QUOTED_NAME_RE.findall(raw)
    if quoted:
        return quoted[0].strip()
    # Pattern like `微信🐦三兄弟（3）` / `微信三兄弟` / `飞书产品研发群`
    m = re.search(
        r"(?:微信|wechat|飞书|lark|feishu|钉钉|dingtalk|slack)\s*([^\s,，。；;：:()（）]{2,20})(?:[（(]\d+[）)])?",
        raw,
        re.I,
    )
    if m:
        cand = m.group(1).strip("「」『』\"'“”")
        if cand and not any(cand.startswith(g) for g in _GENERIC_CHAT_WORDS):
            return cand
    m2 = re.search(r"(?:进入群聊|打开群聊|群[「“\"'])([^\s,，。；;」”\"']{2,20})", raw)
    if m2:
        return m2.group(1).strip()
    return ""


def heuristic_intent(task_text: str, matched_apps: list[str] | None = None, *, source: str = "desktop") -> IntentPlan:
    """Fast (<1ms) deterministic fallback classifier so execution never blocks on LLM errors."""
    raw = " ".join(str(task_text or "").split())
    now_hhmm = datetime.now().astimezone().strftime("%H:%M")
    apps_hint = f"（本机已安装应用：{', '.join(matched_apps)}）" if matched_apps else ""
    has_search = bool(_SEARCH_RE.search(raw))
    has_inspect = bool(_INSPECT_RE.search(raw))
    is_chat_task = bool(_CHAT_APP_RE.search(raw))
    specific_target = _extract_specific_chat_target(raw)
    has_specific_chat = bool(specific_target) or bool(re.search(r"(进入群聊|打开群聊|群[「“\"']|给.{1,16}(发|看))", raw))
    forbid_iterate = bool(_NO_ITERATE_RE.search(raw))

    if has_inspect and is_chat_task and has_specific_chat:
        target_label = f"「{specific_target}」" if specific_target else "目标会话"
        single_screen_only = bool(re.search(r"(只读最新一屏|只看最新一屏|只读当前|仅看当前)", raw))
        scroll_subgoal = (
            "若窗口内出现“跳转到最新消息/回到底部”提示先点至最新底部，仅读取最新一屏完整内容（不向上翻历史）"
            if single_screen_only
            else "若窗口内出现“跳转到最新消息”提示先点回底部，否则可先向下滚动探底（无法继续下滚即已在最新处）；确认处于最新底部后再向上逐屏滚动至昨天或更早日期分隔"
        )
        return IntentPlan(
            raw_task=raw,
            kind="inspect_report",
            core_goal=f"进入{target_label}并核对标题后完整读取今日聊天要点（截至 {now_hhmm}）：{raw}",
            subgoals=[
                f"打开目标应用{apps_hint}并定位{target_label}（已在顶栏打开则无需重新搜索）",
                f"核对当前会话顶部标题与{target_label}一致（绝不读取其他会话）",
                scroll_subgoal,
                "整理清晰要点回报用户（发送人、时间、核心内容）",
            ],
            deliverable=f"确认右侧聊天顶部标题为{target_label}后再输出结构化 Markdown 摘要（### 核心结论 + ### 关键明细，列出发送人、时间与要点，截至 {now_hhmm}）；严禁把其他会话内容误报给用户。",
            needs_content_report=True,
            follow_up_hint="" if source == "mcp" else "如需翻看更早记录或代为回复，请告诉我。",
            source_llm=False,
        )
    if has_search:
        named_br = _detect_named_browser(raw)
        is_web_search = bool(_WEB_BROWSER_RE.search(raw)) or not is_chat_task
        if is_web_search:
            br_prefix = f"{named_br} " if named_br else ""
            subgoals = [
                f"直接走浏览器 CDP/BiDi 直连通道打开检索页（如 browser \"{br_prefix}open https://www.google.com/search?q=关键词\"），不要先调用桌面 open 启动非 CDP 窗口再慢速点击",
                "使用 browser \"read\" 直接提取搜索结果页正文与关键条目（必要时可继续 browser \"open <链接>\" + browser \"read\" 补全详情）",
                "基于真实读取到的页面内容，按结构化 Markdown（### 核心结论、### 关键明细含时间/来源/要点、### 补充说明）向用户汇报",
            ]
        else:
            subgoals = [
                f"打开或切换到目标应用{apps_hint}并执行检索",
                "等待结果页完整加载，读取关键条目、数据、原因与结论",
                "向用户输出基于页面真实内容的结构化 Markdown 摘要",
            ]
        return IntentPlan(
            raw_task=raw,
            kind="search_report",
            core_goal=f"完成检索并输出结构化关键结果：{raw}",
            subgoals=subgoals,
            deliverable="停留在结果页，并基于实际看到的内容输出结构化 Markdown 摘要（包含 ### 核心结论、### 关键明细 分点/表格含时间与来源、### 补充说明；禁止仅回复「已搜索」或大段无排版纯文本）。",
            needs_content_report=True,
            follow_up_hint="" if source == "mcp" else "如需打开具体链接或继续深入检索，可随时告诉我。",
            source_llm=False,
        )
    if has_inspect and is_chat_task and _DAILY_OVERVIEW_RE.search(raw):
        if forbid_iterate:
            return IntentPlan(
                raw_task=raw,
                kind="inspect_report",
                core_goal=f"快速读取左侧今日会话列表与右侧当前会话今日消息（截至 {now_hhmm}，不遍历所有会话）：{raw}",
                subgoals=[
                    f"打开目标应用{apps_hint}并查看左侧今日（HH:MM / 刚刚）会话列表预览",
                    "读取右侧当前已打开会话的今日消息；若顶部仍为今天消息则向上滚动右侧 1 次补全今日记录（不重复点击其他会话）",
                    f"输出《今日聊天要点（截至 {now_hhmm}）》并立即结束",
                ],
                deliverable=f"严格遵守不遍历约束，输出左侧今日会话列表摘要与右侧当前会话今日消息要点（截至 {now_hhmm}）。",
                needs_content_report=True,
                follow_up_hint="" if source == "mcp" else "如需点开某条会话查看详情，请告诉我。",
                source_llm=False,
            )
        return IntentPlan(
            raw_task=raw,
            kind="inspect_report",
            core_goal=f"按时间从上到下全面巡检今日所有个人与群聊会话并整理详实《今日聊天要点（截至 {now_hhmm}）》：{raw}",
            subgoals=[
                f"打开目标应用{apps_hint}并读取左侧所有今天有更新（HH:MM / 刚刚，排除昨天及更早）的个人与群聊（优先跳过纯营销公众号/服务号）",
                "从上到下逐一点击查看今天有更新的个人与群聊（每批只点 1 个，绝不重复点已看过会话；若左侧底部仍是今日时间，向下滚一次左侧列表）",
                "进入每个活跃会话后核对右侧时间戳：若顶部仍是今天消息则向上滚动右侧 1–2 次补全今天更早内容，并用 note 记下具体谁说了什么、关键细节与待办（禁止笼统写「包含聊天内容」）",
                f"完成全部今日个人与群聊巡检后，按「联系人/群：具体内容、关键时间与待办」输出详实《今日聊天要点（截至 {now_hhmm}）》",
            ],
            deliverable=f"按从左侧上到下顺序输出覆盖全部今天候选个人/群聊的《今日聊天要点（截至 {now_hhmm}）》；公众号、服务号分类和昨天以前的历史会话不纳入，且每个候选条目都必须已在右侧打开并核对标题，写清是否有今日消息、具体发言人/内容/时间/待办。",
            needs_content_report=True,
            follow_up_hint="" if source == "mcp" else "如需深入查看某一条会话或代为回复，请告诉我。",
            source_llm=False,
        )
    if has_inspect:
        return IntentPlan(
            raw_task=raw,
            kind="inspect_report",
            core_goal=f"进入目标界面并提取核心信息向用户汇报：{raw}",
            subgoals=[
                f"打开或切换到目标应用{apps_hint}并定位到对应页面/列表",
                "读取屏幕中可见的最新/未读记录、关键文字或状态细节",
                "整理清晰摘要反馈给用户（禁止只打开窗口就结束）",
            ],
            deliverable="输出屏幕中实际看到的最新记录/内容要点；若未登录或无内容需如实说明。",
            needs_content_report=True,
            follow_up_hint="" if source == "mcp" else "如需点开具体会话、查看详情或代为回复，请告诉我。",
            source_llm=False,
        )
    return IntentPlan(
        raw_task=raw,
        kind="action",
        core_goal=raw,
        subgoals=[f"直接执行用户目标{apps_hint}并确认界面生效"],
        deliverable="确认操作已真实生效后结束。",
        needs_content_report=False,
        source_llm=False,
    )


def _extract_json_object(text: str) -> dict[str, Any] | None:
    s = (text or "").strip()
    if not s:
        return None
    # Strip markdown code fences if present
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.I)
        s = re.sub(r"\s*```$", "", s)
    start = s.find("{")
    end = s.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        obj = json.loads(s[start : end + 1])
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


async def _collect_stream(
    provider: Any,
    messages: list[Message],
    *,
    images: tuple[Frame, ...] = (),
    role: str = "intent",
    max_tokens: int | None = None,
) -> str:
    from .model_meta import resolve_max_tokens

    eff_max = resolve_max_tokens(provider, role=role, requested=max_tokens)
    prev_think_off = getattr(provider, "think_off", None)
    prev_effort = getattr(provider, "reasoning_effort", None)
    if prev_think_off is not None:
        provider.think_off = True
    if prev_effort is not None:
        provider.reasoning_effort = "none"
    parts: list[str] = []
    try:
        async for delta in provider.stream(messages, images=images, max_tokens=eff_max):
            if delta:
                parts.append(str(delta))
    finally:
        if prev_think_off is not None:
            provider.think_off = prev_think_off
        if prev_effort is not None:
            provider.reasoning_effort = prev_effort
    return "".join(parts).strip()


_TEXT_OPTIMIZE_SYSTEM = """你是 MyDive 的主规划模型输入优化器。
把用户键盘输入或语音识别得到的原始指令，修正为通顺、清晰、可执行的一条用户请求。

规则：
1. 保留原意、目标、应用名、人名、数量、时间、网址和引号内容，不添加用户没有说过的动作。
2. 修正明显的口语断句、错别字、同音字、ASR 拆词和不通顺表达；无法确定的词保持原样。
3. 不回答问题、不解释、不执行任务，只输出优化后的指令原文。
4. 原文已经清楚时原样返回。
5. 只输出一行文本，不要加引号、前缀、Markdown 或说明。"""


async def optimize_user_text(
    text: str,
    provider: Any | None,
    *,
    language: str = "zh",
    source: str = "desktop",
    timeout_s: float = 8.0,
) -> str:
    """Use the configured main planner to clean typed or transcribed input."""
    raw = str(text or "").strip()
    if not raw or len(raw) < 2 or provider is None:
        return raw
    messages = [
        Message(
            "user",
            f"{_TEXT_OPTIMIZE_SYSTEM}\n\n用户语言：{language or 'zh'}\n输入来源：{source}\n原始指令：\n{raw}",
        )
    ]
    try:
        async with asyncio.timeout(max(2.0, min(float(timeout_s), 10.0))):
            reply = await _collect_stream(provider, messages, images=(), role="intent", max_tokens=256)
    except Exception:
        return raw
    cleaned = str(reply or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:text|plaintext)?\s*", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    cleaned = re.sub(r"^(?:优化后|改写后|修正后|优化结果)\s*[:：]\s*", "", cleaned, flags=re.I).strip()
    if not cleaned or len(cleaned) > max(1200, len(raw) * 4):
        return raw
    return cleaned


_INTENT_SYSTEM = """你是 MyDive 桌面智能体的「语义理解与意图规划大脑」。
你的职责不是直接输出键鼠坐标，而是在手脚执行前，快速理解用户真实目的、衍生隐含需求，并给出清晰的执行与交付标准。

请严格只输出一个 JSON 对象（不要 markdown 代码块、不要多余解释），字段如下：
{
  "kind": "inspect_report | search_report | action | clarify",
  "core_goal": "一句话精准概括用户真正想达成的目的（包含隐含诉求）",
  "subgoals": ["子目标1", "子目标2", "子目标3"],
  "deliverable": "什么才算真正完成任务（读取/查看/搜索类任务必须要求提取并总结屏幕真实内容，不能只打开页面就结束）",
  "needs_content_report": true 或 false,
  "clarify_question": "仅当 kind=clarify 时填写简短追问，否则为空字符串",
  "follow_up_hint": "任务完成后可附带的一句自然延伸建议（MCP 代理调用时留空）"
}

判定原则：
1. 查看聊天记录、看邮件、查日程、搜索资料、对比分析、了解新闻/召回等任务：用户真正要的是**看到并理解里面的核心信息**，绝不只是「打开窗口/搜索一下」；必须设 kind 为 inspect_report 或 search_report，needs_content_report=true，并在 deliverable 写明要提取哪些具体要点。
2. **区分「今日全部聊天概览」与「指定单个群/联系人」**：
   - 若用户要求查看「今天/最近的聊天记录」且**未限定唯一群聊或联系人**（且未禁止遍历），必须在 subgoals 写明：按从上到下顺序逐一查看左侧所有**今天有更新（显示 HH:MM / 刚刚，排除昨天及更早）的个人与群聊**（跳过纯营销公众号/服务号），若左侧底部仍是今日时间则下滚一次，每个活跃会话若右侧顶部仍是今天消息则上滚 1–2 次补全今天更早内容，最后输出详实的《今日聊天要点》（写清具体谁说了什么、核心事项、时间与待办，绝不笼统概括）。
   - 若用户**明确指定了某个群聊或联系人**（如「进入群聊杨总炒股群」），必须在 subgoals 写明：搜索后**必须点击搜索结果或回车真正进入该会话，并核对右侧聊天窗口顶部标题与目标名称完全一致后**，再读取今日消息；绝不能只输入搜索词就读取右侧原聊天窗！
3. 纯操作任务（如打开某应用、调亮度、新建文档、点击某按钮）：设 kind="action"，needs_content_report=false。
4. 严禁衍生任何用户未明确要求的高危/破坏性操作（不要自动发送消息、删除文件、付款、提交表单）。
5. 仅当请求极度缺失关键信息且根本无法开始执行时（例如只说「帮我发条消息」却既没说发给谁也没说发什么），才设 kind="clarify"；只要目标明确（如「在飞书中查看最近的聊天记录」「搜索尊驾召回」），绝不要设 clarify！
6. 如果调用来源是 mcp（外部 Agent 宿主代理调用）：尽量直接执行而不是 clarify，且 follow_up_hint 必须留空字符串。"""


async def understand_intent(
    task_text: str,
    provider: Any | None,
    *,
    history: list[str] | None = None,
    matched_apps: list[str] | None = None,
    source: str = "desktop",
    language: str = "zh",
    timeout_s: float = 10.0,
) -> IntentPlan:
    """Semantically parse the user's request and derive goal + acceptance criteria."""
    base = heuristic_intent(task_text, matched_apps, source=source)
    raw = base.raw_task
    if not raw:
        return base
    # Skip blocking LLM round-trip whenever the <1ms heuristic already classified
    # inspection/search tasks or short direct actions, eliminating cold-start stalls.
    if (
        provider is None
        or base.kind in ("inspect_report", "search_report")
        or (matched_apps and len(raw) >= 4)
        or ("http://" in raw.lower() or "https://" in raw.lower())
        or (len(raw) <= 24 and not base.needs_content_report)
        or (_PURE_ACTION_PREFIX_RE.search(raw) and len(raw) <= 36)
    ):
        return base
    effective_timeout = min(float(timeout_s), 2.5)

    now_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M (%a, %z)")
    ctx_lines = [
        f"当前本机时间: {now_str}",
        f"调用来源: {source} ({'外部 Agent 宿主代理，需返回客观结构化结果、不要闲聊' if source == 'mcp' else '桌面端用户直接交互'})",
        f"用户语言: {language or 'zh'}",
        f"用户原始输入: {raw}",
    ]
    if matched_apps:
        ctx_lines.append(f"本机已匹配安装的应用: {', '.join(matched_apps)}")
    if history:
        ctx_lines.append("最近会话上下文:\n" + "\n".join(f"- {h}" for h in history[-3:]))

    # Put the JSON schema instructions inside the user prompt as well (not only system),
    # because some third-party OpenAI-compatible proxies silently drop `role: "system"`.
    messages = [
        Message("user", _INTENT_SYSTEM + "\n\n---\n" + "\n".join(ctx_lines)),
    ]
    try:
        async with asyncio.timeout(max(1.5, effective_timeout)):
            reply = await _collect_stream(provider, messages, images=(), role="intent")
        obj = _extract_json_object(reply)
        if not obj:
            return base
        kind = str(obj.get("kind") or base.kind).strip().lower()
        if kind not in ("inspect_report", "search_report", "action", "clarify"):
            kind = base.kind
        # Never stall MCP host calls or clear info/search tasks with clarify
        if kind == "clarify" and (source == "mcp" or base.needs_content_report or not str(obj.get("clarify_question") or "").strip()):
            kind = base.kind
        core_goal = str(obj.get("core_goal") or base.core_goal).strip()[:240]
        raw_subs = obj.get("subgoals")
        subgoals = (
            [str(s).strip()[:160] for s in raw_subs if str(s).strip()][:4]
            if isinstance(raw_subs, list)
            else base.subgoals
        )
        deliverable = str(obj.get("deliverable") or base.deliverable).strip()[:240]
        needs_report = bool(obj.get("needs_content_report", False)) or kind in ("inspect_report", "search_report") or base.needs_content_report
        clarify_q = str(obj.get("clarify_question") or "").strip()[:240] if kind == "clarify" else ""
        follow_up = "" if source == "mcp" else str(obj.get("follow_up_hint") or base.follow_up_hint).strip()[:140]
        return IntentPlan(
            raw_task=raw,
            kind=kind,
            core_goal=core_goal or base.core_goal,
            subgoals=subgoals or base.subgoals,
            deliverable=deliverable or base.deliverable,
            needs_content_report=needs_report,
            clarify_question=clarify_q,
            follow_up_hint=follow_up,
            source_llm=True,
        )
    except Exception:
        return base


def format_intent_notes(plan: IntentPlan, *, source: str = "desktop") -> list[str]:
    """Build compact prompt notes injected into Planner and Realtime context."""
    notes = [f"Semantic intent (user's real goal): {plan.core_goal}"]
    if plan.subgoals:
        steps = "; ".join(f"{i + 1}) {s}" for i, s in enumerate(plan.subgoals))
        notes.append(f"Derived subgoals: {steps}")
    if plan.deliverable:
        notes.append(f"Deliverable / acceptance criteria: {plan.deliverable}")
    if plan.kind == "search_report" and (_WEB_BROWSER_RE.search(plan.raw_task) or not _CHAT_APP_RE.search(plan.raw_task)):
        named_br = _detect_named_browser(plan.raw_task)
        br_prefix = f"{named_br} " if named_br else ""
        notes.append(
            f'FAST WEB LANE (CDP/BiDi): Start directly with `browser "{br_prefix}open https://..."` '
            f'followed by `browser "read"` (you may emit both lines in turn 1, e.g. Google search URL '
            f'https://www.google.com/search?q=...). Do NOT call desktop `open "Google Chrome"` / `open "Microsoft Edge"` '
            f'first — that opens a non-CDP window and slows execution by 5-10x!'
        )
    if plan.needs_content_report:
        notes.append(
            "IMPORTANT: Do NOT finish with a bare '已打开/已查看/已搜索' summary. "
            "Read the actual visible screen/browser content and format your final report in clean structured Markdown "
            "(using \\n for newlines inside done/answer, and 「」 instead of inner unescaped double quotes): "
            "### 核心结论 (1-2 sentence overview) -> ### 关键明细 (bullet list `- **主题**：要点（时间/来源）` or Markdown table) -> optional ### 补充说明."
        )
    if source == "mcp":
        notes.append("Caller is an external MCP agent host: return concise, factual, structured Markdown findings with no small talk.")
    return notes


def needs_post_synthesis(
    plan: IntentPlan,
    raw_summary: str,
    *,
    ledger_screens: int = 0,
    route_kind: str = "",
    scan_scroll_used: bool = False,
) -> bool:
    """True when the task requires grounded content reporting from crisp multi-screen OCR/keyframes.

    Skips redundant post-synthesis when `scan_scroll` already handed the stitched verbatim
    OCR ledger directly to the model AND the model returned a detailed grounded summary,
    cutting total latency by 8-28s on multi-screen read tasks.
    """
    if not plan.needs_content_report:
        return False
    s = (raw_summary or "").strip()
    if not s:
        return True
    has_detail = len(s) >= 140 and ("\n" in s or "：" in s or ":" in s or "1." in s or "-" in s)
    if scan_scroll_used and has_detail and not _SHALLOW_SUMMARY_RE.match(s):
        return False
    if route_kind == "realtime" and ledger_screens >= 2:
        return True
    if has_detail:
        return False
    if len(s) < 95 or _SHALLOW_SUMMARY_RE.match(s):
        return True
    return False


_SYNTHESIS_SYSTEM_DESKTOP = """你是 MyDive 桌面助手的「结果提炼与语义交付大脑」。
手脚刚刚替用户执行完桌面操作，下面会给你：用户原始请求、语义理解目标、操作期间自动录制并按时间/滚动顺序拼接的【多屏精准本机 OCR 账本】（`[L]`/`[C]`/`[R]` 表示在当前窗口内的左/中/右位置）以及代表性高清截屏。
请严格基于多屏账本与截屏里的**真实可见证据**，向用户交付完整、准确、**结构化 Markdown 排版**的结果：
1. **以多屏精准 OCR 账本的原文、时间戳和昵称为最高事实准绳**：执行器的初步回报可能来自低清视觉记忆（可能漏掉滚出屏幕的消息、记串时间或看错汉字），请以多屏 OCR 账本和高清截屏为准完整补全并纠正，**严禁编造**账本与截屏中不存在的内容。
2. **核对标题严防张冠李戴**：核对当前查看的窗口/会话标题是否与目标一致；不匹配则明确指出。
3. **强制结构化 Markdown 输出**（严禁输出无分行的纯文本大段落）：
   - `### 核心结论`：1–2 句直给核心发现/状态。
   - `### 关键明细`：使用清晰的无序列表（`- **时间 / 发送人或来源**：关键内容`）或 Markdown 表格（如新闻/对比/清单类）按顺序完整列出核心条目，保留可见时间、出处、编号与关键数据；聊天记录中右侧气泡 `[R]` 若无昵称请注明“自己/右侧气泡”，切勿把左侧会话列表 `[L]` 混入右侧正文；**不要原文照抄密码、密钥或验证码**。
   - `### 补充说明`（可选）：如有缺失、需验证项或 1 句自然跟进建议，放在末尾。
4. 语言简洁自然（中文为主，除非用户使用其他语言）。"""

_SYNTHESIS_SYSTEM_MCP = """You are MyDive's result synthesis layer returning structured, high-accuracy desktop findings to an external MCP agent host.
You receive: the user's request, the executor's preliminary summary, the **automatically stitched Multi-Screen On-Device OCR Ledger** (captured across every visited/scrolled screen in chronological order, where `[L]`/`[C]`/`[R]` indicates horizontal band inside the active window), and representative high-res keyframes.
1. **Treat the stitched Multi-Screen OCR Ledger and keyframes as the authoritative ground truth**: the executor's preliminary summary may come from low-resolution realtime vision (which can drop earlier scrolled screens, misread timestamps, or typo CJK names). Reconcile, correct, and include ALL concrete observable items across all captured screens without omission.
2. Verify active window/chat header title: if the requested target does not match the active header, explicitly report the mismatch.
3. Preserve exact visible timestamps, sender labels (note right-aligned `[R]` self messages clearly rather than confusing `[L]` sidebar items with main content), key text, and image/card annotations. NEVER hallucinate unseen content, and NEVER output passwords, tokens, or secrets.
4. **Always format in clean structured Markdown** (never an unformatted single paragraph): use `### 核心结论` (or `### Summary`), `### 关键明细` (bullet list or Markdown table with timestamps/sources/facts), and optional `### 补充说明` for caveats/mismatches. Do NOT include conversational greetings or follow-up questions."""


def _run_local_ocr_lines(frame: Frame) -> list[str]:
    try:
        from .local_vision import ocr_region_norm1000

        lines, _, _ = ocr_region_norm1000(frame, frontmost_only=True, limit=90)
        if len(lines) < 6:
            lines, _, _ = ocr_region_norm1000(frame, frontmost_only=False, limit=90)
        return lines[:90]
    except Exception:
        return []


async def synthesize_report(
    plan: IntentPlan,
    raw_summary: str,
    frame: Frame | None,
    provider: Any | None,
    *,
    source: str = "desktop",
    language: str = "zh",
    timeout_s: float = 28.0,
    ledger_text: str = "",
    ledger_frames: list[Frame] | None = None,
    ledger_screens: int = 0,
    route_kind: str = "",
    diag: dict[str, Any] | None = None,
) -> str:
    """Generate a grounded, content-rich summary from multi-screen ViewportLedger + keyframes.

    When `ledger_text` already holds rich on-device OCR (>=240 chars), runs text-first
    without attaching heavy high-res images so third-party /responses proxies finish in ~3-8s
    instead of timing out on multimodal prefill.
    """
    if provider is None:
        return raw_summary
    if not ledger_text and (frame is None or not frame.jpeg):
        return raw_summary
    if not needs_post_synthesis(plan, raw_summary, ledger_screens=ledger_screens, route_kind=route_kind):
        return raw_summary

    from .model_meta import supports_images

    ocr_lines: list[str] = []
    if not ledger_text and frame is not None and frame.jpeg:
        ocr_lines = await asyncio.to_thread(_run_local_ocr_lines, frame)
    supports_img = supports_images(provider)
    if not supports_img and not ledger_text and not ocr_lines:
        return raw_summary

    sys_prompt = _SYNTHESIS_SYSTEM_MCP if source == "mcp" else _SYNTHESIS_SYSTEM_DESKTOP
    user_parts = [
        f"用户原始请求：{plan.raw_task}",
        f"语义目标：{plan.core_goal}",
        f"交付标准：{plan.deliverable}",
        f"执行器初步回报（仅供参考，须以多屏 OCR 账本为准核正补全）：\n{raw_summary or '（无）'}",
        f"语言偏好：{language or 'zh'}",
    ]
    if ledger_text:
        user_parts.append(
            f"自动录制的多屏精准本机 OCR 账本（共 {max(1, ledger_screens)} 屏，已过滤静态栏并按滚动方向去重拼接；[L]/[C]/[R] 为窗口内左/中/右位置）：\n{ledger_text}"
        )
    elif ocr_lines:
        user_parts.append("当前画面本机 OCR 文字（带 @x,y 坐标）：\n" + "\n".join(ocr_lines[:80]))
    if source != "mcp" and plan.follow_up_hint:
        user_parts.append(f"参考延伸方向（可选）：{plan.follow_up_hint}")

    messages = [
        Message("system", sys_prompt),
        Message("user", "\n\n".join(user_parts)),
    ]
    # Text-first when rich on-device OCR ledger is already captured: avoids 20-30s
    # high-detail image prefill timeouts while keeping 100% verbatim OCR fidelity.
    use_text_first = len(ledger_text.strip()) >= 240
    images_list: list[Frame] = []
    if supports_img and not use_text_first:
        seen_seq: set[int] = set()
        for kf in (ledger_frames or []):
            if kf is not None and kf.jpeg and kf.seq not in seen_seq:
                images_list.append(kf)
                seen_seq.add(kf.seq)
        if frame is not None and frame.jpeg and frame.seq not in seen_seq:
            images_list.append(frame)
        images_list = images_list[-2:]
    if diag is not None:
        diag["mode"] = "text" if not images_list else f"vision({len(images_list)})"
    try:
        async with asyncio.timeout(max(8.0, float(timeout_s))):
            synthesized = await _collect_stream(provider, messages, images=tuple(images_list), role="synthesis")
        synthesized = (synthesized or "").strip()
        if len(synthesized) >= 20:
            if diag is not None:
                diag["ok"] = True
            return synthesized
        if diag is not None:
            diag["ok"] = False
            diag["err"] = f"short_reply({len(synthesized)})"
    except Exception as exc:
        if diag is not None:
            diag["ok"] = False
            diag["err"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    return raw_summary
