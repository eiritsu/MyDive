"""URL rules for open. No DNS, network calls or application lookup."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import unquote, urlencode, urlsplit

from .tlds import TLDS

SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
# Never infer a web address from an absolute path or an application suffix.
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", re.I | re.ASCII)
REFUSED = "open_scheme_refused: use an HTTP or HTTPS link or a mailto draft"
INVALID = "open_invalid_url: check the address and encode spaces as %20"


# Match a whole user-requested navigation, never a prefix of a longer task.
_BROWSER_NAMES = {
    "firefox": "Firefox", "火狐": "Firefox", "火狐浏览器": "Firefox",
    "chrome": "Google Chrome", "google chrome": "Google Chrome", "谷歌浏览器": "Google Chrome",
    "edge": "Microsoft Edge", "微软浏览器": "Microsoft Edge", "safari": "Safari",
}
_VISIT = re.compile(
    r"(?:请(?:帮我)?|帮我)? *(?:使用|用|打开|启动) *([A-Za-z]+(?: [A-Za-z]+)?|火狐(?:浏览器)?|谷歌浏览器|微软浏览器)"
    r" *[，,]? *(?:然后|再|并)? *(?:打开|访问|进入) *([^ ]+)"
)


def browser_visit(request: str, platform: str) -> tuple[str, str] | None:
    """Only a named browser + one recognized website or explicit public domain."""
    if platform not in ("darwin", "win32") or len(request) > 320 or not request.isprintable():
        return None
    match = _VISIT.fullmatch(request.strip().removesuffix("。"))
    if not match:
        return None
    browser = _BROWSER_NAMES.get(match[1].lower())
    if not browser or (browser == "Safari" and platform != "darwin"):
        return None
    site = match[2].lower()
    if site in ("百度", "百度首页", "百度一下", "百度官网"):
        site = "www.baidu.com"
    elif site in ("谷歌", "谷歌网站", "google", "谷歌首页"):
        site = "www.google.com"
    elif site in ("必应", "必应首页", "bing"):
        site = "www.bing.com"
    # No arbitrary paths, credentials, query strings or app-specific schemes.
    domain = site.removeprefix("https://").removesuffix("/")
    if not _DOMAIN.fullmatch(domain) or instant_link(domain) != "https://" + domain:
        return None
    return browser, "https://" + domain + "/"


_ENGINES = {
    "google": ("www.google.com", "/search", "q"),
    "bing": ("www.bing.com", "/search", "q"),
    "baidu": ("www.baidu.com", "/s", "wd"),
}
_ALIASES = {"谷歌": "google", "百度": "baidu", "必应": "bing"}
_TAB = r"(?:新建|新开|另开|打开)(?:一[个张])?新?标签(?:页)?"
_BROWSER = "|".join(re.escape(name) for name in sorted(_BROWSER_NAMES, key=len, reverse=True))
_SEP = r" *[，,、]? *(?:然后|接着|再|并)? *"
_SEARCH = re.compile(
    rf"(?:请(?:帮我)?|帮我)? *(?:使用|用|打开|启动|在)? *(?:(?P<browser>{_BROWSER}) *(?:里|中|上)? *)?"
    rf"{_SEP}(?:{_TAB}{_SEP})?(?:输入|打开|使用|访问|进入|换成|改用|换用|在|用)? *"
    r"(?P<engine>(?:(?:https://)?(?:www\.)?(?:google|bing|baidu)(?:\.com/?)?)|谷歌|必应|百度)?"
    rf" *(?:首页|官网|网站|网址)?{_SEP}(?:搜索|查询|查找|搜一下|搜(?!索|一下)) *(?P<query>.+)", re.I,
)
_TAIL = re.compile(r"[，,、；;。]|然后|接着|并|再(?:打开|查|搜|点)|整理|总结|汇总|分析|列出|截图|保存|核对|比较|对比|筛选|点击|打开|下载|复制|翻译|告诉我|发给|提取")


@dataclass(frozen=True)
class Search:
    browser: str
    engine: str
    query: str
    terminal: bool = True

    @property
    def url(self):
        host, path, key = _ENGINES[self.engine]
        return f"https://{host}{path}?" + urlencode({key: self.query})


def resolve_search(request: str, platform: str, previous: Search | None = None) -> Search | None:
    """Only the current request can initiate navigation. History fills named slots only."""
    if platform not in ("darwin", "win32") or len(request) > 512 or not request.isprintable():
        return None
    text = request.strip().removesuffix("。").strip()
    if re.search(r"不要|别打开|取消|密码|验证码|口令|密钥|令牌|银行卡|身份证|剪贴板|隐私|无痕|当前标签|原标签", text):
        return None
    m = _SEARCH.fullmatch(text)
    if not m:
        return None
    browser = _BROWSER_NAMES.get((m["browser"] or "").lower()) or (previous and previous.browser)
    raw = (m["engine"] or "").lower().removeprefix("https://").removeprefix("www.").removesuffix("/")
    engine = _ALIASES.get(raw, raw.removesuffix(".com")) or (previous and previous.engine)
    if browser not in _BROWSER_NAMES.values() or engine not in _ENGINES or (browser == "Safari" and platform != "darwin"):
        return None
    parts = _TAIL.split(m["query"], maxsplit=1)
    query = parts[0].strip()
    if query in ("同一个关键词", "同样的关键词", "上一个关键词", "刚才的关键词", "同一个词"):
        if not previous:
            return None
        query = previous.query
    if not re.fullmatch(r"[\w][\w +.-]{0,79}", query) or re.search(r"[a-zA-Z0-9]{32,}", query):
        return None
    return Search(browser, engine, query, len(parts) == 1)


def requested_new_tab(request: str) -> bool:
    return bool(re.fullmatch(rf"(?:请|帮我)? *{_TAB}[。！]?", request.strip()))


def browser_search_start(request: str, platform: str) -> tuple[str, str] | None:
    plan = resolve_search(request, platform)
    if plan:
        return plan.browser, f"https://{_ENGINES[plan.engine][0]}/"
    return None


def result_term(text: str, engine: str) -> str | None:
    """Read only a unique query parameter on a known result host and path."""
    from urllib.parse import parse_qs

    host, path, key = _ENGINES[engine]
    address = text.removeprefix("https://")
    if not address.startswith((host + path + "?", host.removeprefix("www.") + path + "?")):
        return None
    params = parse_qs(urlsplit("https://" + address).query, keep_blank_values=True)
    terms = params.get(key, [])
    if engine == "baidu":
        terms += params.get("word", [])
    return terms[0] if len(terms) == 1 and terms[0] else None


def baidu_result_query(text: str) -> str | None:
    return result_term(text, "baidu")


def search_only_query(request: str) -> str | None:
    """Only enable early completion for a single, literal search goal."""
    plan = resolve_search(request, "darwin")
    return plan.query if plan and plan.terminal else None


def instant_link(name: str) -> str | None:
    """Recognize explicit schemes even when invalid, so the planner never retries them.

    A bare name becomes an https link only when it parses as a host whose
    top-level domain is real (IANA root zone): "budget.csv" or "Notes" stay
    names for the client to resolve as an app or folder.
    """
    host = re.split(r"[/#?]", name, maxsplit=1)[0]
    domain, _, port = host.partition(":")
    # Preserve bundle identifiers and common local names such as Notes.app.
    local = domain.lower().startswith(("com.", "org.", "net.", "io.")) and domain.count(".") >= 2
    local |= domain.lower().endswith((".app", ".exe", ".txt", ".md", ".pdf", ".docx", ".xlsx"))
    real = domain.rpartition(".")[2].lower() in TLDS
    if not local and real and _DOMAIN.fullmatch(domain) and (not port or port.isdecimal()):
        return "https://" + name
    if SCHEME.match(name):
        return name
    return None


def link_error(name: str) -> str | None:
    """Plain app and folder names are resolved by the client as before."""
    name = name.strip()
    if not SCHEME.match(name):
        return None
    if name.partition(":")[0].lower() not in {"http", "https", "mailto"}:
        return REFUSED
    if re.search(r'[\s\\"<>]|%(?![0-9a-fA-F]{2})', name) or not unquote(name).isprintable():
        return INVALID
    try:
        url = urlsplit(name)
        if url.scheme == "mailto":
            # Only ordinary draft fields. Never allow arbitrary mail-client options.
            if name[7:].startswith("//") or "#" in name or not re.fullmatch(r"[^@/:,;?&%]+@[\w.-]+", url.path):
                return INVALID
            if url.query and any(
                field.partition("=")[0].lower() not in {"subject", "body"} or "=" not in field
                for field in url.query.split("&")
            ):
                return INVALID
        elif not url.hostname or "@" in url.netloc or "%" in url.netloc or url.port == 0 or url.netloc.endswith(":"):
            return INVALID
    except ValueError:
        return INVALID
    return None
