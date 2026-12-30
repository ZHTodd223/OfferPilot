"""Job Radar 岗位链接受控探测。

只对 ``job_radar`` 岗位的 ``source_url`` 发起受控 HTTPS GET，用于识别明确的
停招文案和 404/410 链接异常。结果只回传固定短码，不把网页正文、带查询参数的
链接或异常堆栈交给调用方。

安全边界：
- 只允许 ``OFFERPILOT_JOB_HOSTS`` 中的精确主机名，HTTPS 默认端口，拒绝凭据、
  IP 字面量与内网/保留地址；
- 禁止重定向、环境代理、Cookie 与用户凭据；
- 默认网络出口在建立 TCP 连接前解析并校验全部目标地址，再连接已校验的 IP，
  TLS 仍按原主机名校验；无法确认公网地址时直接拒绝且不发送请求；
- 响应流式读取，解压后超过 512 KiB 不做停招判断。
"""
from __future__ import annotations

import codecs
import ipaddress
import logging
import math
import os
import queue
import re
import socket
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Iterable
from urllib.parse import parse_qs, urlsplit

import httpcore
import httpx

from career.jobs.models import Job

MAX_BATCH = 6
MAX_GLOBAL_CONCURRENCY = 3
MAX_PER_HOST = 1
# 进程内同时存活的探测线程上限：连续多批调用或超时线程尚未退出时不再无界累积。
_WORKER_SLOTS = threading.BoundedSemaphore(MAX_GLOBAL_CONCURRENCY)
MAX_HTML_BYTES = 512 * 1024
ALLOWED_HOSTS_ENV = "OFFERPILOT_JOB_HOSTS"
_HTML_CONTENT_TYPES = ("text/html", "application/xhtml+xml")
_USER_AGENT = "CareerFlow-JobProbe/0.1"
_PROBE_THREAD_FLAG = "_careerflow_job_probe_worker"


def _result(state: str, link: str, reason: str) -> dict[str, str]:
    return {"state": state, "link": link, "reason": reason}


def _skipped() -> dict[str, str]:
    return _result("unknown", "unchecked", "skipped")


def _probe_error() -> dict[str, str]:
    return _result("unknown", "error", "probe_error")


def _unverified() -> dict[str, str]:
    return _result("unknown", "reachable", "unverified")


# ---------------------------------------------------------------------------
# 日志过滤：探测线程内 httpx/httpcore 的日志可能带 URL 查询参数，一律丢弃。
# 本模块自身不记录 URL、查询参数、响应正文或异常文本。
# ---------------------------------------------------------------------------
class _ProbeLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not getattr(threading.current_thread(), _PROBE_THREAD_FLAG, False)


def _install_log_filter() -> None:
    names = {"httpx", "httpcore"}
    for name, logger in list(logging.Logger.manager.loggerDict.items()):
        if isinstance(logger, logging.Logger) and (
            name.startswith("httpx.") or name.startswith("httpcore.")
        ):
            names.add(name)
    for name in names:
        logger = logging.getLogger(name)
        if not any(isinstance(item, _ProbeLogFilter) for item in logger.filters):
            logger.addFilter(_ProbeLogFilter())


_install_log_filter()


# ---------------------------------------------------------------------------
# 资格检查
# ---------------------------------------------------------------------------
_HOST_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_URL_SPACE_OR_CONTROL_RE = re.compile(r"[\s\x00-\x1f\x7f]")


def _valid_hostname(host: str) -> bool:
    """只接受普通 DNS 主机名，拒绝 IP 字面量、localhost 与模糊写法。"""
    if not host or len(host) > 253 or host.endswith("."):
        return False
    if ":" in host or "%" in host:
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    if host == "localhost" or host.endswith(".localhost"):
        return False
    if host.replace(".", "").isdigit():
        return False
    labels = host.split(".")
    if any(not _HOST_LABEL_RE.fullmatch(label) for label in labels):
        return False
    return True


def _allowed_hosts() -> frozenset[str]:
    raw = os.environ.get(ALLOWED_HOSTS_ENV, "")
    hosts: set[str] = set()
    for item in raw.split(","):
        host = item.strip().lower()
        if host and _valid_hostname(host):
            hosts.add(host)
    return frozenset(hosts)


@dataclass(frozen=True)
class _Target:
    job: Job
    identity: str
    url: str
    host: str


def _check_target(job: Job, allowed_hosts: frozenset[str]) -> _Target | None:
    if job.source != "job_radar":
        return None
    raw_url = job.source_url
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    url = raw_url.strip()
    if _URL_SPACE_OR_CONTROL_RE.search(url) or "\\" in url:
        return None
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() != "https":
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if port not in (None, 443):
        return None
    host = parsed.hostname
    if not host:
        return None
    host = host.lower()
    if host not in allowed_hosts or not _valid_hostname(host):
        return None
    return _Target(job=job, identity=job.identity, url=url, host=host)


# ---------------------------------------------------------------------------
# 受控请求层（可替换测试入口：`_build_transport`）
# ---------------------------------------------------------------------------
class _DisallowedTarget(Exception):
    """解析出的实际连接目标不是可连接的公网地址。"""


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_public_ip(ip.ipv4_mapped)
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_reserved
        and not ip.is_multicast
        and not ip.is_unspecified
    )


def _resolve_public_ips(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    resolved: list[str] = []
    for info in infos:
        address = str(info[4][0]).split("%", 1)[0]
        ip = ipaddress.ip_address(address)
        if not _is_public_ip(ip):
            raise _DisallowedTarget("resolved address is not public")
        if str(ip) not in resolved:
            resolved.append(str(ip))
    if not resolved:
        raise _DisallowedTarget("no resolved address")
    return resolved


class _PinnedBackend(httpcore.SyncBackend):
    """连接前校验全部解析结果，并只连接已校验的 IP。"""

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> httpcore.NetworkStream:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            target = _resolve_public_ips(host, port)[0]
        else:
            if not _is_public_ip(ip):
                raise _DisallowedTarget("literal address is not public")
            target = str(ip)
        return super().connect_tcp(
            target,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )


class _PinnedHTTPTransport(httpx.HTTPTransport):
    """关闭环境代理并改用可校验实际连接目标的网络后端。"""

    def __init__(self) -> None:
        super().__init__(
            verify=True,
            trust_env=False,
            http1=True,
            http2=False,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
            retries=0,
        )
        self._pool._network_backend = _PinnedBackend()


def _build_transport() -> httpx.BaseTransport:
    """测试入口：可用 mock 替换为 ``httpx.MockTransport``。"""
    return _PinnedHTTPTransport()


@dataclass(frozen=True)
class _FetchOutcome:
    # restricted / http_404 / http_410 / redirect / disallowed /
    # too_large / non_html / error / page
    kind: str
    text: str = ""


class _BodyTooLarge(Exception):
    pass


def _decode_html(body: bytes, charset: str | None) -> str:
    encoding = (charset or "utf-8").strip() or "utf-8"
    try:
        codecs.lookup(encoding)
    except LookupError:
        encoding = "utf-8"
    return body.decode(encoding, errors="replace")


def _fetch_once(
    url: str, timeout_s: float, *, deadline: float | None = None
) -> _FetchOutcome:
    """只发一次 GET；不重试、不跟随重定向、不读取整页到无界内存。"""
    if deadline is None:
        deadline = time.monotonic() + max(timeout_s, 0.001)
    thread = threading.current_thread()
    had_flag = hasattr(thread, _PROBE_THREAD_FLAG)
    setattr(thread, _PROBE_THREAD_FLAG, True)
    try:
        if time.monotonic() >= deadline:
            return _FetchOutcome("error")
        transport = _build_transport()
        remaining = max(deadline - time.monotonic(), 0.001)
        timeout = httpx.Timeout(timeout=min(max(timeout_s, 0.001), remaining))
        limits = httpx.Limits(max_connections=1, max_keepalive_connections=0)
        headers = {
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
            "User-Agent": _USER_AGENT,
        }
        with httpx.Client(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=timeout,
            limits=limits,
        ) as client:
            with client.stream("GET", url, headers=headers) as response:
                status = response.status_code
                if status in (401, 403, 429):
                    return _FetchOutcome("restricted")
                if 300 <= status < 400:
                    return _FetchOutcome("redirect")
                if status == 404:
                    return _FetchOutcome("http_404")
                if status == 410:
                    return _FetchOutcome("http_410")
                if not 200 <= status < 300:
                    return _FetchOutcome("error")
                content_type = response.headers.get("content-type", "")
                media_type = content_type.split(";", 1)[0].strip().lower()
                if media_type and media_type not in _HTML_CONTENT_TYPES:
                    return _FetchOutcome("non_html")
                chunks: list[bytes] = []
                total = 0
                try:
                    for chunk in response.iter_bytes():
                        # 慢速分块响应也受整体预算约束，超时后尽快释放线程与连接。
                        if time.monotonic() >= deadline:
                            return _FetchOutcome("error")
                        total += len(chunk)
                        if total > MAX_HTML_BYTES:
                            raise _BodyTooLarge()
                        chunks.append(chunk)
                except _BodyTooLarge:
                    return _FetchOutcome("too_large")
                charset = response.charset_encoding
        return _FetchOutcome("page", _decode_html(b"".join(chunks), charset))
    except _DisallowedTarget:
        return _FetchOutcome("disallowed")
    except (httpx.HTTPError, OSError, ValueError):
        return _FetchOutcome("error")
    finally:
        if not had_flag:
            try:
                delattr(thread, _PROBE_THREAD_FLAG)
            except AttributeError:
                pass


# ---------------------------------------------------------------------------
# HTML 解析与目标区域识别
# ---------------------------------------------------------------------------
_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}
_IGNORED_TAGS = {
    "script", "style", "template", "noscript", "nav", "footer", "aside",
    "svg", "canvas", "iframe", "object",
}
_IGNORED_ROLES = {
    "navigation", "banner", "contentinfo", "complementary", "search",
}
_HIDDEN_CLASS_TOKENS = {"hidden", "d-none", "is-hidden", "hide", "template"}
_HIDDEN_CLASS_RE = re.compile(
    r"(?:^|[-_])(?:hidden|hide|d-none|template)(?:$|[-_])"
)
_CHROME_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:(?:site|global|top)[-_]?(?:header|footer|nav|navigation)|"
    r"navbar|navigation|breadcrumb)(?:$|[^a-z0-9])"
)
_CHROME_CLASS_TOKENS = {
    "site-header", "site-footer", "page-footer", "footer", "nav", "navbar",
    "navigation", "breadcrumb",
}
_CHROME_ID_TOKENS = {"header", "footer", "nav", "menu", "navigation"}
_PAGE_SCOPE_TAGS = {"article", "main", "section", "body", "#document", "html"}
_SECTION_HEADINGS = {
    "岗位职责", "职位描述", "工作职责", "工作内容", "职位详情", "岗位详情",
    "任职要求", "岗位要求", "任职资格", "招聘对象", "薪资福利", "福利待遇",
    "公司介绍", "关于我们", "工作地点", "投递方式", "其他职位", "相关推荐",
    "推荐职位", "了解更多", "申请职位", "职位信息", "岗位信息", "招聘详情",
    "职位介绍", "岗位职责与要求", "我们希望这样的你", "加分项",
}
_CLOSED_PHRASES = tuple(
    re.sub(r"[\s\u3000\xa0,，。.．;；:：!！?？、·]+", "", phrase.casefold())
    for phrase in (
        "当前职位已停止招聘",
        "该职位已停止招聘",
        "该岗位已停止招聘",
        "职位已停止招聘",
        "岗位已停止招聘",
        "已停止招聘",
        "停止招聘",
        "不再招聘",
        "该职位已下线",
        "该岗位已下线",
        "职位已下线",
        "岗位已下线",
        "已下线",
        "该职位已关闭",
        "该岗位已关闭",
        "职位已关闭",
        "岗位已关闭",
        "该职位已下架",
        "该岗位已下架",
        "职位已下架",
        "岗位已下架",
        "该职位已失效",
        "该岗位已失效",
        "职位已失效",
        "岗位已失效",
        "招聘已结束",
        "网申已结束",
        "投递已结束",
        "该岗位已结束",
        "该职位已结束",
        "招聘结束",
        "停止接收简历",
        "不再接受简历",
        "该职位已过有效期",
        "该职位已过期",
        "岗位已过期",
    )
)
_RESTRICTED_PHRASES = tuple(
    re.sub(r"[\s\u3000\xa0,，。.．;；:：!！?？、·]+", "", phrase.casefold())
    for phrase in (
        "请登录后查看",
        "登录后查看完整",
        "请先登录",
        "请登录后继续",
        "登录后继续查看",
        "验证码",
        "请输入验证码",
        "请完成验证",
        "人机验证",
        "安全验证",
        "滑块验证",
        "访问过于频繁",
        "请求过于频繁",
        "访问受限",
        "疑似异常访问",
        "too many requests",
        "verify you are human",
        "captcha",
        "access denied",
    )
)
_RECOMMEND_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:recommend(?:ed|ation)?|related|similar|suggest(?:ed)?|"
    r"you[-_]?may[-_]?like|other[-_]?jobs|more[-_]?jobs|hot[-_]?jobs)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
_RECOMMEND_CN = ("推荐", "相关岗位", "相关职位", "猜你喜欢", "相似岗位", "更多职位", "热门职位")
_REGION_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:job|position|posting)[-_]?(?:detail|details|main|content|"
    r"posting|page|overview)(?:$|[^a-z0-9])|(?:job|position)detail|"
    r"职位详情|岗位详情|职位信息|岗位信息",
    re.IGNORECASE,
)
_TITLE_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:job|position|posting)[-_]?(?:title|name)(?:$|[^a-z0-9])|"
    r"job_title|position_title|职位名称|岗位名称",
    re.IGNORECASE,
)
_EXTERNAL_ID_ATTRS = (
    "data-job-id", "data-position-id", "data-posting-id", "data-external-job-id",
)
_EXTERNAL_ID_META = {
    "job-id", "jobid", "job:id", "position-id", "positionid", "position:id",
    "posting-id", "postingid", "posting:id", "external-job-id",
}
_ID_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_URL_ID_KEYS = {"jobid", "positionid", "postingid", "id", "requisitionid", "reqid"}
_URL_ID_RE = re.compile(r"[A-Za-z0-9_-]{3,64}")


class _Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(
        self,
        tag: str,
        attrs: dict[str, str] | None = None,
        parent: "_Node | None" = None,
    ) -> None:
        self.tag = tag
        self.attrs = attrs or {}
        self.children: list[_Node | str] = []
        self.parent = parent


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#document")
        self.stack: list[_Node] = [self.root]

    def _auto_close(self, tag: str) -> None:
        if self.stack[-1].tag == "p" and tag in {
            "address", "article", "aside", "blockquote", "div", "dl", "fieldset",
            "footer", "form", "h1", "h2", "h3", "h4", "header", "hr", "main",
            "nav", "ol", "p", "pre", "section", "table", "ul",
        }:
            self.stack.pop()
        if tag == "li" and self.stack[-1].tag == "li":
            self.stack.pop()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        self._auto_close(tag)
        node = _Node(tag, {k.lower(): (v or "") for k, v in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in _VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        node = _Node(tag, {k.lower(): (v or "") for k, v in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data: str) -> None:
        if not data:
            return
        parent = self.stack[-1]
        if parent.children and isinstance(parent.children[-1], str):
            parent.children[-1] += data
        else:
            parent.children.append(data)


def _parse_html(text: str) -> _Node:
    builder = _TreeBuilder()
    builder.feed(text)
    builder.close()
    return builder.root


def _attr_marker_string(node: _Node) -> str:
    attrs = node.attrs
    parts = [
        attrs.get("id", ""),
        attrs.get("class", ""),
        attrs.get("data-role", ""),
        attrs.get("data-section", ""),
        attrs.get("data-testid", ""),
        attrs.get("aria-label", ""),
    ]
    return " ".join(part for part in parts if part)


def _is_recommend_like(node: _Node) -> bool:
    marker = _attr_marker_string(node)
    if not marker:
        return False
    if _RECOMMEND_RE.search(marker):
        return True
    return any(word in marker for word in _RECOMMEND_CN)


def _is_page_level_header(node: _Node) -> bool:
    parent = node.parent
    while parent is not None and parent.tag not in _PAGE_SCOPE_TAGS:
        parent = parent.parent
    return parent is None or parent.tag in {"body", "#document", "html"}


def _is_ignored_node(node: _Node) -> bool:
    tag = node.tag
    attrs = node.attrs
    if tag in _IGNORED_TAGS or tag == "head":
        return True
    if tag == "header" and _is_page_level_header(node):
        return True
    if attrs.get("role", "").strip().lower() in _IGNORED_ROLES:
        return True
    if "hidden" in attrs or "data-template" in attrs:
        return True
    if attrs.get("aria-hidden", "").strip().lower() == "true":
        return True
    if tag == "input" and attrs.get("type", "").strip().lower() == "hidden":
        return True
    style = re.sub(r"\s+", "", attrs.get("style", "")).lower()
    if "display:none" in style or "visibility:hidden" in style:
        return True
    class_text = attrs.get("class", "").lower()
    classes = set(class_text.split())
    if classes & _HIDDEN_CLASS_TOKENS or (
        class_text and _HIDDEN_CLASS_RE.search(class_text)
    ):
        return True
    if classes & _CHROME_CLASS_TOKENS or attrs.get("id", "").strip().lower() in _CHROME_ID_TOKENS:
        return True
    if _CHROME_RE.search(_attr_marker_string(node)):
        return True
    return _is_recommend_like(node)


def _iter_visible_elements(root: _Node) -> Iterable[_Node]:
    stack = [root]
    while stack:
        node = stack.pop()
        if node.tag != "#document" and _is_ignored_node(node):
            continue
        if node.tag != "#document":
            yield node
        children = [child for child in node.children if isinstance(child, _Node)]
        stack.extend(reversed(children))


def _iter_all_elements(root: _Node) -> Iterable[_Node]:
    stack = [root]
    while stack:
        node = stack.pop()
        if node.tag != "#document":
            yield node
        children = [child for child in node.children if isinstance(child, _Node)]
        stack.extend(reversed(children))


def _visible_text(node: _Node) -> str:
    parts: list[str] = []
    stack: list[_Node | str] = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            parts.append(current)
            continue
        if current.tag != "#document" and _is_ignored_node(current):
            continue
        if current.tag in {"br", "hr"}:
            parts.append(" ")
            continue
        for child in reversed(current.children):
            stack.append(child)
    return "".join(parts)


def _raw_text(node: _Node) -> str:
    parts: list[str] = []
    stack: list[_Node | str] = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            parts.append(current)
        else:
            for child in reversed(current.children):
                stack.append(child)
    return "".join(parts)


def _find_document_title(root: _Node) -> str:
    for node in _iter_all_elements(root):
        if node.tag == "title":
            return _raw_text(node)
    return ""


def _find_body(root: _Node) -> _Node:
    for node in _iter_all_elements(root):
        if node.tag == "body":
            return node
    return root


def _norm_title(text: str) -> str:
    cleaned = text.replace("\u3000", " ").replace("\xa0", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip().casefold()
    cleaned = re.sub(r"^(?:职位名称|岗位名称|职位|岗位)\s*[:：]\s*", "", cleaned)
    return cleaned


def _norm_phrase(text: str) -> str:
    return re.sub(
        r"[\s\u3000\xa0,，。.．;；:：!！?？、·]+", "", text.casefold()
    )


def _heading_rank(node: _Node) -> int | None:
    if node.tag in {"h1", "h2", "h3", "h4"}:
        return int(node.tag[1])
    if _has_title_marker(node):
        return 2
    return None


def _has_title_marker(node: _Node) -> bool:
    if "data-job-title" in node.attrs or "data-position-title" in node.attrs:
        return True
    return bool(_TITLE_RE.search(_attr_marker_string(node)))


def _title_headings(doc: _Node) -> list[_Node]:
    nodes = [
        node
        for node in _iter_visible_elements(doc)
        if node.tag in {"h1", "h2", "h3", "h4"} or _has_title_marker(node)
    ]
    node_ids = {id(node) for node in nodes}
    result: list[_Node] = []
    for node in nodes:
        parent = node.parent
        nested = False
        while parent is not None:
            if id(parent) in node_ids:
                nested = True
                break
            parent = parent.parent
        if not nested and _norm_title(_visible_text(node)):
            result.append(node)
    return result


def _document_title_matches(doc_title: str, target: str) -> bool:
    normalized = _norm_title(doc_title)
    if not normalized or not target:
        return False
    if normalized == target:
        return True
    segments = [
        segment.strip()
        for segment in re.split(r"[|｜\-–—_·•/]+", normalized)
        if segment.strip()
    ]
    return target in segments


def _is_strong_region(node: _Node) -> bool:
    if node.tag in {"main", "article"}:
        return True
    if node.attrs.get("role", "").strip().lower() == "main":
        return True
    return bool(_REGION_RE.search(_attr_marker_string(node)))


def _is_other_job_title(
    node: _Node,
    target: str,
    company: str,
    anchor_rank: int,
) -> bool:
    text = _norm_title(_visible_text(node))
    if not text or text == target or (company and text == company):
        return False
    if text in _SECTION_HEADINGS:
        return False
    rank = _heading_rank(node)
    if rank is None:
        return False
    if node.tag not in {"h1", "h2", "h3", "h4"} and _has_title_marker(node):
        return True
    return rank <= anchor_rank


def _contains_other_job_title(
    container: _Node,
    target: str,
    company: str,
    anchor_rank: int,
) -> bool:
    for node in _iter_visible_elements(container):
        if node is container:
            continue
        if _is_other_job_title(node, target, company, anchor_rank):
            return True
    return False


def _region_for_anchor(anchor: _Node, target: str, company: str) -> _Node:
    anchor_rank = _heading_rank(anchor) or 2
    chosen = anchor
    node = anchor
    while node.parent is not None:
        parent = node.parent
        if parent.tag in {"#document", "html"}:
            break
        if _contains_other_job_title(parent, target, company, anchor_rank):
            break
        chosen = parent
        if _is_strong_region(parent):
            break
        node = parent
        if parent.tag == "body":
            break
    return chosen


def _is_ancestor(ancestor: _Node, node: _Node) -> bool:
    current: _Node | None = node
    while current is not None:
        if current is ancestor:
            return True
        current = current.parent
    return False


def _dedupe_outer_regions(regions: list[_Node]) -> list[_Node]:
    unique: list[_Node] = []
    for region in regions:
        if any(region is item for item in unique):
            continue
        # 嵌套区域属于同一目标，保留外层以覆盖标题与状态文案。
        if any(_is_ancestor(item, region) for item in unique):
            continue
        unique = [item for item in unique if not _is_ancestor(region, item)]
        unique.append(region)
    return unique


def _unique_primary_scope(doc: _Node) -> _Node | None:
    strong = [node for node in _iter_visible_elements(doc) if _is_strong_region(node)]
    top_level: list[_Node] = []
    for node in strong:
        if any(_is_ancestor(other, node) for other in strong if other is not node):
            continue
        if not any(node is item for item in top_level):
            top_level.append(node)
    if len(top_level) > 1:
        return None
    if len(top_level) == 1:
        return top_level[0]
    return _find_body(doc)


def _url_identity_tokens(url: str) -> set[str]:
    try:
        parts = urlsplit(url)
    except ValueError:
        return set()
    tokens: set[str] = set()
    for key, values in parse_qs(parts.query).items():
        normalized_key = re.sub(r"[^a-z0-9]", "", key.lower())
        if normalized_key not in _URL_ID_KEYS:
            continue
        for value in values:
            if _ID_TOKEN_RE.fullmatch(value):
                tokens.add(value)
    segments = [segment for segment in parts.path.split("/") if segment]
    if segments:
        last = segments[-1]
        if _URL_ID_RE.fullmatch(last):
            tokens.add(last)
    return tokens


def _page_external_ids(doc: _Node) -> set[str]:
    ids: set[str] = set()
    stack = [doc]
    while stack:
        node = stack.pop()
        if node.tag in {"script", "style", "template", "noscript"}:
            continue
        if node.tag != "#document" and node.tag != "head" and _is_ignored_node(node):
            continue
        if node.tag == "meta":
            key = (
                node.attrs.get("name")
                or node.attrs.get("property")
                or node.attrs.get("id")
                or ""
            ).strip().lower()
            if key in _EXTERNAL_ID_META:
                value = node.attrs.get("content", "").strip()
                if _ID_TOKEN_RE.fullmatch(value):
                    ids.add(value)
        for attr in _EXTERNAL_ID_ATTRS:
            value = node.attrs.get(attr, "").strip()
            if _ID_TOKEN_RE.fullmatch(value):
                ids.add(value)
        children = [child for child in node.children if isinstance(child, _Node)]
        stack.extend(reversed(children))
    return ids


def _looks_restricted(doc: _Node) -> bool:
    for node in _iter_visible_elements(doc):
        if node.tag == "input" and node.attrs.get("type", "").strip().lower() == "password":
            return True
    body = _find_body(doc)
    text = _norm_phrase(_visible_text(body)) + _norm_phrase(_find_document_title(doc))
    return any(phrase in text for phrase in _RESTRICTED_PHRASES)


def _locate_target_region(doc: _Node, job: Job, url: str) -> _Node | None:
    target = _norm_title(job.title)
    company = _norm_title(job.company)
    headings = _title_headings(doc)
    doc_match = _document_title_matches(_find_document_title(doc), target)
    url_ids = _url_identity_tokens(url)
    page_ids = _page_external_ids(doc)
    id_match = bool(url_ids and page_ids and (url_ids & page_ids))
    id_conflict = bool(url_ids and page_ids and not (url_ids & page_ids))

    matched = [
        node for node in headings if _norm_title(_visible_text(node)) == target
    ]
    if matched:
        if id_conflict:
            return None
        regions = [_region_for_anchor(anchor, target, company) for anchor in matched]
        regions = _dedupe_outer_regions(regions)
        return regions[0] if len(regions) == 1 else None

    if doc_match or id_match:
        if id_conflict:
            return None
        for node in headings:
            rank = _heading_rank(node) or 4
            text = _norm_title(_visible_text(node))
            if not text or text == target or (company and text == company):
                continue
            if text in _SECTION_HEADINGS:
                continue
            if node.tag == "h1" or (rank <= 2 and _has_title_marker(node)):
                return None
        return _unique_primary_scope(doc)
    return None


def _analyze_page(job: Job, url: str, html: str) -> dict[str, str]:
    doc = _parse_html(html)
    if _looks_restricted(doc):
        return _result("unknown", "restricted", "restricted")
    region = _locate_target_region(doc, job, url)
    if region is None:
        return _unverified()
    text = _norm_phrase(_visible_text(region))
    if any(phrase in text for phrase in _CLOSED_PHRASES):
        return _result("closed", "reachable", "page_closed")
    return _unverified()


# ---------------------------------------------------------------------------
# 结果组装与调度
# ---------------------------------------------------------------------------
_OUTCOME_RESULTS = {
    "restricted": ("unknown", "restricted", "restricted"),
    "http_404": ("suspect", "broken", "http_404"),
    "http_410": ("suspect", "broken", "http_410"),
    "redirect": ("unknown", "unchecked", "skipped"),
    "disallowed": ("unknown", "unchecked", "skipped"),
    "too_large": ("unknown", "reachable", "unverified"),
    "non_html": ("unknown", "reachable", "unverified"),
    "error": ("unknown", "error", "probe_error"),
}


def _apply_outcome(
    task: "_Task",
    outcome: _FetchOutcome,
    results: dict[str, dict[str, str]],
) -> None:
    if outcome.kind == "page":
        for target in task.targets:
            results[target.identity] = _analyze_page(target.job, target.url, outcome.text)
        return
    values = _OUTCOME_RESULTS.get(outcome.kind)
    if values is None:
        values = ("unknown", "error", "probe_error")
    for target in task.targets:
        results[target.identity] = _result(*values)


@dataclass
class _Task:
    url: str
    host: str
    targets: list[_Target] = field(default_factory=list)


def _worker(task_id: int, task: _Task, deadline: float, done: queue.Queue) -> None:
    try:
        timeout_s = max(deadline - time.monotonic(), 0.001)
        try:
            outcome = _fetch_once(task.url, timeout_s, deadline=deadline)
        except Exception:
            outcome = _FetchOutcome("error")
        done.put((task_id, outcome))
    finally:
        _WORKER_SLOTS.release()


def _run_batch(
    tasks: list[_Task],
    *,
    deadline: float,
    results: dict[str, dict[str, str]],
) -> None:
    pending = deque(tasks)
    running: dict[int, _Task] = {}
    active_hosts: set[str] = set()
    done: queue.Queue = queue.Queue()
    next_id = 0

    while pending or running:
        if time.monotonic() >= deadline:
            break
        started = False
        for task in list(pending):
            if len(running) >= MAX_GLOBAL_CONCURRENCY:
                break
            if task.host in active_hosts:
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if not _WORKER_SLOTS.acquire(blocking=False):
                break
            pending.remove(task)
            task_id = next_id
            next_id += 1
            running[task_id] = task
            active_hosts.add(task.host)
            thread = threading.Thread(
                target=_worker,
                args=(task_id, task, deadline, done),
                name=f"job-probe-{task_id}",
                daemon=True,
            )
            try:
                thread.start()
            except Exception:
                running.pop(task_id, None)
                active_hosts.discard(task.host)
                _WORKER_SLOTS.release()
                for target in task.targets:
                    results[target.identity] = _probe_error()
                continue
            started = True
        if not running:
            if not pending:
                break
            # 本批没有在跑的线程，但全局探测槽位可能被其他批次占用：等到预算耗尽或槽位释放。
            wait = min(0.005, max(0.0, deadline - time.monotonic()))
            if wait <= 0:
                break
            time.sleep(wait)
            continue
        timeout = max(0.0, deadline - time.monotonic())
        try:
            task_id, outcome = done.get(timeout=timeout)
        except queue.Empty:
            break
        while True:
            task = running.pop(task_id, None)
            if task is not None:
                active_hosts.discard(task.host)
                _apply_outcome(task, outcome, results)
            try:
                task_id, outcome = done.get_nowait()
            except queue.Empty:
                break
        if not started and time.monotonic() >= deadline:
            break

    # 预算耗尽时仍在执行的请求按超时处理；尚未开始的请求视作未执行。
    for task in pending:
        for target in task.targets:
            results[target.identity] = _skipped()
    for task in running.values():
        for target in task.targets:
            results[target.identity] = _probe_error()


def probe_jobs(
    jobs: list[Job],
    *,
    budget_s: float = 2.0,
) -> dict[str, dict[str, str]]:
    """探测一批 Job Radar 岗位链接，每个输入身份返回一条固定短码结果。

    每批最多处理 6 个可探测岗位；全局并发最多 3，同域最多 1。同批完全相同
    URL 只读取一次网络，再按每个岗位独立判断页面归属。超过预算返回未完成项，
    不等待慢线程退出。
    """
    results: dict[str, dict[str, str]] = {}
    if not jobs:
        return results

    allowed_hosts = _allowed_hosts()
    eligible: list[_Target] = []
    seen_identities: set[str] = set()
    for job in jobs:
        identity = job.identity
        if identity in seen_identities:
            continue
        seen_identities.add(identity)
        target = _check_target(job, allowed_hosts)
        if target is None:
            results[identity] = _skipped()
        else:
            eligible.append(target)

    if not eligible:
        return results

    if not isinstance(budget_s, (int, float)) or isinstance(budget_s, bool):
        budget_s = 0.0
    if not math.isfinite(budget_s) or budget_s <= 0:
        for target in eligible:
            results[target.identity] = _skipped()
        return results

    accepted = eligible[:MAX_BATCH]
    for target in eligible[MAX_BATCH:]:
        results[target.identity] = _skipped()

    tasks_by_url: dict[str, _Task] = {}
    for target in accepted:
        task = tasks_by_url.get(target.url)
        if task is None:
            task = _Task(url=target.url, host=target.host)
            tasks_by_url[target.url] = task
        task.targets.append(target)

    deadline = time.monotonic() + float(budget_s)
    _run_batch(
        list(tasks_by_url.values()),
        deadline=deadline,
        results=results,
    )

    for target in accepted:
        if target.identity not in results:
            results[target.identity] = _probe_error()
    return results
