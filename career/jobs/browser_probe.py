"""可选的 Playwright 动态网页岗位状态检测。

静态 HTTP 探测只能看到服务端返回的 HTML，无法识别由 JavaScript 渲染的停招、
下线或页面不存在提示。本模块按需启动受控浏览器进程，复用同一浏览器实例，
在独立无登录态上下文中渲染目标页面，并复用 ``link_probe`` 的页面解析与停招
规则给出与 ``probe_jobs`` 相同的固定短码结果。

安全边界：
- Playwright 与浏览器均为可选能力：模块导入时不加载 Playwright，缺失依赖或
  本机没有可用的 Edge/Chromium 时直接返回 ``skipped``，不影响项目启动；
- 仅探测 ``job_radar`` 且链接通过 ``link_probe._check_target`` 的岗位；
- 主文档只允许访问 ``OFFERPILOT_JOB_HOSTS`` 中的精确公开主机名，子资源与数据
  请求仅允许 HTTPS 公网地址，阻止内网/本地/凭据/非默认端口地址与 file/data 等
  非 HTTPS 协议；阻止图片、字体、视频资源；阻止 WebSocket；
- 子资源目前只做公网 DNS 预检查，不能像静态层一样把浏览器实际连接固定到已校验
  IP；默认拒绝启动，必须显式设置 ``OFFERPILOT_JOB_BROWSER_UNPINNED_NETWORK_ACK=1``
  接受该残余风险；
- 每个岗位使用全新无状态上下文，不读取个人浏览器配置、Cookie 或账号信息；
- 只打开并读取页面，不点击申请、不提交表单、不绕过登录或验证码；
- 每批最多 6 条，同时最多 2 个页面，整批受 ``budget_s`` 约束，超时后关闭页面。
"""
from __future__ import annotations

import asyncio
import atexit
import logging
import math
import os
import re
import shutil
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from career.jobs import link_probe
from career.jobs.models import Job

logger = logging.getLogger(__name__)

MAX_BATCH = link_probe.MAX_BATCH
MAX_PAGES = 2
DEFAULT_BUDGET_S = 8.0
BROWSER_EXECUTABLE_ENV = "OFFERPILOT_BROWSER_EXECUTABLE"
# 当前浏览器子资源只做公网 DNS 预检查，无法像静态层一样把实际连接固定到已校验
# 的公网 IP。默认拒绝执行；只有用户明确接受这一网络出口残余风险后才允许启动。
BROWSER_UNPINNED_NETWORK_ACK_ENV = "OFFERPILOT_JOB_BROWSER_UNPINNED_NETWORK_ACK"

_BLOCKED_RESOURCE_TYPES = frozenset({"image", "font", "media"})
_CLEANUP_RESERVE_S = 0.35
_RETURN_GRACE_S = 0.25
BROWSER_IDLE_CLOSE_SECONDS = 120.0
# 单个页面最多等待渲染信号的时间，避免慢页面长期占用并发槽位导致整批超预算。
MAX_TARGET_SECONDS = 3.4
_LAUNCH_ARGS = (
    "--disable-gpu",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-sync",
    "--metrics-recording-only",
    "--mute-audio",
)
_VIEWPORT = {"width": 1280, "height": 900}

_NOT_FOUND_PHRASES = tuple(
    link_probe._norm_phrase(phrase)
    for phrase in (
        "很抱歉，我们无法找到您要查找的内容",
        "无法找到您要查找的内容",
        "找不到您要查找的内容",
        "页面不存在",
        "页面未找到",
        "您访问的页面不存在",
        "职位不存在",
        "岗位不存在",
        "该职位不存在",
        "该岗位不存在",
        "职位未找到",
        "岗位未找到",
        "职位信息不存在",
        "信息不存在",
        "page not found",
        "job not found",
        "position not found",
        "no longer available",
    )
)
_WAIT_SECTION_PHRASES = tuple(
    link_probe._norm_phrase(phrase)
    for phrase in (
        "岗位职责",
        "职位描述",
        "工作职责",
        "工作内容",
        "职位详情",
        "岗位详情",
        "任职要求",
        "岗位要求",
        "任职资格",
        "职位信息",
        "岗位信息",
        "招聘详情",
    )
)
_SIGNAL_PHRASES = tuple(
    sorted(
        {
            *link_probe._CLOSED_PHRASES,
            *link_probe._RESTRICTED_PHRASES,
            *_NOT_FOUND_PHRASES,
            *_WAIT_SECTION_PHRASES,
        }
    )
)
_STRONG_SIGNAL_PHRASES = tuple(
    sorted(
        {
            *link_probe._CLOSED_PHRASES,
            *link_probe._RESTRICTED_PHRASES,
            *_NOT_FOUND_PHRASES,
        }
    )
)
_JOB_REF_QUERY_KEYS = frozenset(
    {
        "jobid",
        "jobadid",
        "positionid",
        "postingid",
        "id",
        "requisitionid",
        "reqid",
    }
)
_ID_SEGMENT_RE = re.compile(
    r"^(?:\d{3,}|[0-9a-fA-F]{8,}(?:-[0-9a-fA-F-]{4,})?|"
    r"(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{6,})$"
)

_WAIT_FOR_CONTENT_JS = """
(signals) => {
  const reset = () => {
    try { window.__careerflowProbeSignalHits = 0; } catch (error) {}
    return false;
  };
  const body = document.body;
  if (!body) return reset();
  const raw = body.innerText || "";
  if (!raw.trim()) return reset();
  const text = raw
    .replace(/[\\s\\u3000\\xa0,，。.．;；:：!！?？、·]+/g, "")
    .toLowerCase();
  if (!text) return reset();
  let matched = false;
  for (const word of signals) {
    if (word && text.includes(word)) {
      matched = true;
      break;
    }
  }
  if (!matched) return reset();
  const hits = (Number(window.__careerflowProbeSignalHits) || 0) + 1;
  window.__careerflowProbeSignalHits = hits;
  return hits >= 2;
}
"""


# ---------------------------------------------------------------------------
# 结果与资格检查
# ---------------------------------------------------------------------------
def _result(state: str, link: str, reason: str) -> dict[str, str]:
    return link_probe._result(state, link, reason)


def _skipped() -> dict[str, str]:
    return link_probe._skipped()


def _probe_error() -> dict[str, str]:
    return link_probe._probe_error()


def _unverified() -> dict[str, str]:
    return link_probe._unverified()


def _restricted() -> dict[str, str]:
    return _result("unknown", "restricted", "restricted")


def _load_playwright() -> Callable[[], Any] | None:
    """延迟导入可选依赖；未安装或导入失败时返回 None。"""
    try:
        from playwright.async_api import async_playwright
    except Exception:
        return None
    return async_playwright


def playwright_available() -> bool:
    """只读检查可选 Playwright 依赖是否可导入；不在检查时启动浏览器。"""
    return _load_playwright() is not None


def unpinned_network_acknowledged() -> bool:
    raw = os.environ.get(BROWSER_UNPINNED_NETWORK_ACK_ENV)
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _find_browser_executable() -> str | None:
    """优先复用本机已安装的 Edge 或 Chromium，不读取个人浏览器配置。"""
    candidates: list[str] = []
    configured = os.environ.get(BROWSER_EXECUTABLE_ENV, "").strip()
    if configured:
        candidates.append(configured)
    for name in ("msedge", "microsoft-edge", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    candidates.extend(
        (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            "/usr/bin/microsoft-edge",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/snap/bin/chromium",
        )
    )
    for candidate in candidates:
        try:
            if Path(candidate).is_file():
                return candidate
        except OSError:
            continue
    return None


# ---------------------------------------------------------------------------
# 路由与地址约束
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class _RouteDecision:
    allowed: bool
    category: str = ""


def _parse_request_url(url: object) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    if link_probe._URL_SPACE_OR_CONTROL_RE.search(url) or "\\" in url:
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
    if not link_probe._valid_hostname(host):
        return None
    return host


async def _is_public_host(host: str, cache: dict[str, bool], deadline: float | None) -> bool:
    cached = cache.get(host)
    if cached is not None:
        return cached
    if deadline is not None and time.monotonic() >= deadline:
        return False
    timeout = 1.5
    if deadline is not None:
        timeout = min(timeout, max(deadline - time.monotonic(), 0.01))
    try:
        await asyncio.wait_for(
            asyncio.to_thread(link_probe._resolve_public_ips, host, 443),
            timeout=timeout,
        )
        allowed = True
    except (link_probe._DisallowedTarget, socket.gaierror, OSError, ValueError, asyncio.TimeoutError):
        allowed = False
    except Exception:
        allowed = False
    cache[host] = allowed
    return allowed


async def _decide_request(
    url: object,
    resource_type: str,
    allowed_hosts: frozenset[str],
    dns_cache: dict[str, bool],
    deadline: float | None = None,
) -> _RouteDecision:
    """对浏览器发出的每个请求做同步策略判断；无法确认公网地址时一律拒绝。"""
    if resource_type in _BLOCKED_RESOURCE_TYPES:
        return _RouteDecision(False, "resource")
    host = _parse_request_url(url)
    if host is None:
        return _RouteDecision(False, "url")
    if resource_type == "document" and host not in allowed_hosts:
        return _RouteDecision(False, "navigation")
    if not await _is_public_host(host, dns_cache, deadline):
        return _RouteDecision(False, "address")
    return _RouteDecision(True)


def _url_host_allowed(url: object, allowed_hosts: frozenset[str]) -> bool:
    host = _parse_request_url(url)
    return host is not None and host in allowed_hosts


# ---------------------------------------------------------------------------
# 渲染后页面识别
# ---------------------------------------------------------------------------
def _job_identity_tokens(url: str) -> set[str]:
    try:
        parts = urlsplit(url)
    except ValueError:
        return set()
    tokens: set[str] = set()
    for key, values in parse_qs(parts.query).items():
        normalized_key = re.sub(r"[^a-z0-9]", "", key.lower())
        if normalized_key not in _JOB_REF_QUERY_KEYS:
            continue
        for value in values:
            if link_probe._ID_TOKEN_RE.fullmatch(value):
                tokens.add(value)
    for segment in parts.path.split("/"):
        if segment and _ID_SEGMENT_RE.fullmatch(segment):
            tokens.add(segment)
    return tokens


def _url_has_job_reference(url: str) -> bool:
    if _job_identity_tokens(url):
        return True
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        return False
    return any(
        marker in path
        for marker in ("/detail", "/position", "/posting", "/job/", "posdetail")
    )


def _has_phrase(text: str, phrases: tuple[str, ...]) -> bool:
    return any(phrase in text for phrase in phrases)


def _target_title_visible(doc: Any, job: Job) -> bool:
    target = link_probe._norm_title(job.title)
    if not target:
        return False
    for heading in link_probe._title_headings(doc):
        if link_probe._norm_title(link_probe._visible_text(heading)) == target:
            return True
    return False


def _has_conflicting_heading(doc: Any, job: Job, container: Any = None) -> bool:
    target = link_probe._norm_title(job.title)
    company = link_probe._norm_title(job.company)
    section_headings = {
        link_probe._norm_title(item) for item in link_probe._SECTION_HEADINGS
    }
    scope = container if container is not None else doc
    for node in link_probe._iter_visible_elements(scope):
        if node.tag not in {"h1", "h2"}:
            continue
        text = link_probe._norm_title(link_probe._visible_text(node))
        if not text:
            continue
        if target and (text == target or target in text):
            continue
        if company and (text == company or company in text):
            continue
        if text in section_headings:
            continue
        normalized = link_probe._norm_phrase(text)
        if _has_phrase(normalized, link_probe._CLOSED_PHRASES):
            continue
        if _has_phrase(normalized, _NOT_FOUND_PHRASES):
            continue
        if _has_phrase(normalized, link_probe._RESTRICTED_PHRASES):
            continue
        return True
    return False


def _deepest_phrase_nodes(doc: Any, phrases: tuple[str, ...]) -> list[Any]:
    nodes: list[Any] = []
    for node in link_probe._iter_visible_elements(doc):
        if node.tag in {"html", "body", "#document"}:
            continue
        if not _has_phrase(
            link_probe._norm_phrase(link_probe._visible_text(node)), phrases
        ):
            continue
        child_matches = False
        for child in node.children:
            if not hasattr(child, "tag"):
                continue
            child_text = link_probe._norm_phrase(link_probe._visible_text(child))
            if _has_phrase(child_text, phrases):
                child_matches = True
                break
        if not child_matches:
            nodes.append(node)
    return nodes


def _enclosing_region(doc: Any, node: Any) -> Any:
    current = node.parent
    while current is not None:
        if current.tag in {"main", "article"}:
            return current
        if current.attrs.get("role", "").strip().lower() == "main":
            return current
        current = current.parent
    return link_probe._find_body(doc)


def _phrase_conflicts_with_other_title(
    doc: Any, job: Job, nodes: list[Any]
) -> bool:
    if not nodes:
        return False
    for node in nodes:
        region = _enclosing_region(doc, node)
        if not _has_conflicting_heading(doc, job, region):
            return False
    return True


def _status_result(status: int | None) -> dict[str, str] | None:
    if status in (401, 403, 429):
        return _restricted()
    if status == 404:
        return _result("suspect", "broken", "http_404")
    if status == 410:
        return _result("suspect", "broken", "http_410")
    if status is not None and not 200 <= status < 300:
        return _probe_error()
    return None


def _analyze_rendered_page(
    job: Job,
    original_url: str,
    final_url: str,
    *,
    status: int | None,
    html: str,
    visible_text: str,
) -> dict[str, str]:
    """分析浏览器渲染后的页面；复用静态解析与停招规则，证据不足保持 unknown。"""
    status_result = _status_result(status)
    if status_result is not None:
        return status_result

    doc = link_probe._parse_html(html)
    body = link_probe._find_body(doc)
    owned_norm = link_probe._norm_phrase(link_probe._visible_text(body))
    visible_norm = link_probe._norm_phrase(visible_text or "")

    has_password = any(
        node.tag == "input"
        and node.attrs.get("type", "").strip().lower() == "password"
        for node in link_probe._iter_visible_elements(doc)
    )
    if has_password or (
        _has_phrase(owned_norm, link_probe._RESTRICTED_PHRASES)
        and _has_phrase(visible_norm, link_probe._RESTRICTED_PHRASES)
    ):
        return _restricted()

    region = link_probe._locate_target_region(doc, job, original_url)
    if region is not None:
        region_norm = link_probe._norm_phrase(link_probe._visible_text(region))
        if _has_phrase(region_norm, link_probe._CLOSED_PHRASES) and _has_phrase(
            visible_norm, link_probe._CLOSED_PHRASES
        ):
            return _result("closed", "reachable", "page_closed")

    target_visible = _target_title_visible(doc, job)
    not_found_nodes = _deepest_phrase_nodes(doc, _NOT_FOUND_PHRASES)
    closed_nodes = _deepest_phrase_nodes(doc, link_probe._CLOSED_PHRASES)

    if (
        _has_phrase(owned_norm, _NOT_FOUND_PHRASES)
        and _has_phrase(visible_norm, _NOT_FOUND_PHRASES)
        and not target_visible
        and _url_has_job_reference(original_url)
    ):
        return _result("suspect", "broken", "http_404")

    if (
        closed_nodes
        and _has_phrase(owned_norm, link_probe._CLOSED_PHRASES)
        and _has_phrase(visible_norm, link_probe._CLOSED_PHRASES)
    ):
        if not (_url_has_job_reference(original_url) or target_visible):
            return _unverified()
        original_tokens = _job_identity_tokens(original_url)
        final_tokens = _job_identity_tokens(final_url)
        if (
            original_tokens
            and final_tokens
            and original_tokens.isdisjoint(final_tokens)
        ):
            return _unverified()
        if (
            not target_visible
            and _phrase_conflicts_with_other_title(doc, job, closed_nodes)
        ):
            return _unverified()
        return _result("closed", "reachable", "page_closed")

    return _unverified()


# ---------------------------------------------------------------------------
# 浏览器进程管理与渲染
# ---------------------------------------------------------------------------
class _BrowserUnavailable(Exception):
    """缺少可选依赖或可用浏览器，属于不满足执行条件。"""


async def _launch_browser(playwright: Any, deadline: float) -> Any:
    executable = _find_browser_executable()
    if executable:
        attempts: list[dict[str, str]] = [{"executable_path": executable}]
    else:
        attempts = [{"channel": "msedge"}]
    attempts.append({})
    for attempt in attempts:
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            break
        timeout_ms = max(int(remaining * 1000), 1)
        try:
            return await playwright.chromium.launch(
                headless=True,
                args=list(_LAUNCH_ARGS),
                timeout=timeout_ms,
                **attempt,
            )
        except Exception:
            continue
    raise _BrowserUnavailable("browser launch failed")


class _BrowserManager:
    """持有独立事件循环线程和常驻浏览器实例，跨批次复用。"""

    def __init__(self) -> None:
        self._loop_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._page_semaphore: asyncio.Semaphore | None = None
        self._launch_lock: asyncio.Lock | None = None
        self._pw_manager: Any = None
        self._playwright: Any = None
        self._browser: Any = None
        self._ever_launched = False
        self._idle_lock = threading.Lock()
        self._activity = 0
        self._idle_timer: threading.Timer | None = None

    def note_use(self) -> int:
        """标记一次显式请求开始并取消旧的空闲关闭计时。"""
        with self._idle_lock:
            self._activity += 1
            timer = self._idle_timer
            self._idle_timer = None
            if timer is not None:
                timer.cancel()
            return self._activity

    def cancel_idle_timer(self) -> None:
        with self._idle_lock:
            timer = self._idle_timer
            self._idle_timer = None
            if timer is not None:
                timer.cancel()

    def schedule_idle_close(self, activity: int, delay_s: float) -> None:
        """本次验证结束后延迟释放浏览器；若期间有新的验证则保持复用。"""
        with self._idle_lock:
            if activity != self._activity or self._browser is None:
                return
            timer = threading.Timer(delay_s, self._idle_close, args=(activity,))
            timer.daemon = True
            self._idle_timer = timer
            timer.start()

    def _idle_close(self, activity: int) -> None:
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._close_if_idle(activity), loop)
        except Exception:
            pass

    async def _close_if_idle(self, activity: int) -> None:
        if self._launch_lock is None:
            return
        async with self._launch_lock:
            with self._idle_lock:
                if activity != self._activity:
                    return
                self._idle_timer = None
            await self._close_browser_only()
            await self._stop_playwright()

    def _run_loop(self, ready: threading.Event) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._page_semaphore = asyncio.Semaphore(MAX_PAGES)
        self._launch_lock = asyncio.Lock()
        ready.set()
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            loop.close()

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._loop_lock:
            if (
                self._loop is not None
                and self._thread is not None
                and self._thread.is_alive()
            ):
                return self._loop
            ready = threading.Event()
            self._loop = None
            thread = threading.Thread(
                target=self._run_loop,
                args=(ready,),
                name="job-browser-probe",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            if not ready.wait(timeout=5.0) or self._loop is None:
                raise _BrowserUnavailable("browser loop unavailable")
            return self._loop

    def submit(self, coroutine: Any) -> Any:
        loop = self._ensure_loop()
        return asyncio.run_coroutine_threadsafe(coroutine, loop)

    async def _stop_playwright(self) -> None:
        playwright = self._playwright
        self._playwright = None
        self._pw_manager = None
        if playwright is not None:
            try:
                await asyncio.wait_for(playwright.stop(), timeout=2.0)
            except Exception:
                pass

    async def _close_browser_only(self) -> None:
        browser = self._browser
        self._browser = None
        if browser is not None:
            try:
                await asyncio.wait_for(browser.close(), timeout=2.0)
            except Exception:
                pass

    async def ensure_browser(
        self,
        loader: Callable[[], Any],
        deadline: float,
    ) -> tuple[Any, str, float]:
        if self._browser is not None and self._launch_lock is not None:
            try:
                if self._browser.is_connected():
                    return self._browser, "warm", 0.0
            except Exception:
                pass
        async with self._launch_lock:  # type: ignore[union-attr]
            if self._browser is not None:
                try:
                    if self._browser.is_connected():
                        return self._browser, "warm", 0.0
                except Exception:
                    pass
                await self._close_browser_only()
            started = time.monotonic()
            if deadline - started <= 0.05:
                raise _BrowserUnavailable("budget exhausted before browser start")
            try:
                if self._playwright is None:
                    self._pw_manager = loader()
                    self._playwright = await asyncio.wait_for(
                        self._pw_manager.start(),
                        timeout=max(deadline - time.monotonic(), 0.01),
                    )
            except Exception:
                self._playwright = None
                self._pw_manager = None
                raise _BrowserUnavailable("playwright start failed") from None
            try:
                browser = await _launch_browser(self._playwright, deadline)
            except _BrowserUnavailable:
                await self._stop_playwright()
                raise
            except Exception:
                await self._stop_playwright()
                raise _BrowserUnavailable("browser launch failed") from None
            kind = "warm" if self._ever_launched else "cold"
            self._ever_launched = True
            self._browser = browser
            return browser, kind, (time.monotonic() - started) * 1000.0

    async def shutdown(self) -> None:
        if self._launch_lock is not None:
            async with self._launch_lock:
                await self._close_browser_only()
                await self._stop_playwright()
        else:
            await self._close_browser_only()
            await self._stop_playwright()

    def stop_loop(self, timeout: float = 1.5) -> None:
        with self._loop_lock:
            loop = self._loop
            thread = self._thread
            self._loop = None
            self._thread = None
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)


_MANAGER_LOCK = threading.Lock()
_MANAGER: _BrowserManager | None = None


def _get_manager() -> _BrowserManager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = _BrowserManager()
        return _MANAGER


def _shutdown_browser_probe() -> None:
    global _MANAGER
    with _MANAGER_LOCK:
        manager = _MANAGER
        _MANAGER = None
    if manager is None:
        return
    manager.cancel_idle_timer()
    try:
        loop = manager._loop
        if loop is not None and loop.is_running():
            future = asyncio.run_coroutine_threadsafe(manager.shutdown(), loop)
            try:
                future.result(timeout=3.0)
            except Exception:
                pass
    except Exception:
        pass
    manager.stop_loop()


def shutdown_browser_probe() -> None:
    """供 FastAPI 生命周期与测试显式释放浏览器线程、实例和空闲计时器。"""
    _shutdown_browser_probe()


atexit.register(_shutdown_browser_probe)


@dataclass
class _RenderState:
    blocked_main: bool = False
    blocked_navigation: int = 0
    blocked_count: int = 0


async def _read_rendered(
    page: Any, deadline: float
) -> tuple[str, str, str] | None:
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0.01:
            return None
        try:
            html = await asyncio.wait_for(
                page.content(), timeout=min(remaining, 0.5)
            )
            visible_text = await asyncio.wait_for(
                page.inner_text("body"),
                timeout=min(max(deadline - time.monotonic(), 0.01), 0.5),
            )
            return html, visible_text, page.url
        except asyncio.CancelledError:
            raise
        except Exception:
            if time.monotonic() >= deadline - 0.03:
                return None
            await asyncio.sleep(0.05)


async def _render_target(
    browser: Any,
    target: link_probe._Target,
    allowed_hosts: frozenset[str],
    dns_cache: dict[str, bool],
    deadline: float,
    stats: dict[str, Any],
    call_started: float,
) -> dict[str, str]:
    context: Any = None
    page: Any = None
    state = _RenderState()
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            return _skipped()
        context = await browser.new_context(
            service_workers="block",
            accept_downloads=False,
            ignore_https_errors=False,
            java_script_enabled=True,
            viewport=dict(_VIEWPORT),
        )
        stats["pages_opened"] += 1
        if stats["first_page_ms"] is None:
            stats["first_page_ms"] = (time.monotonic() - call_started) * 1000.0
        page_holder: dict[str, Any] = {"page": None}

        async def route_handler(route: Any) -> None:
            request = route.request
            try:
                resource_type = str(request.resource_type or "")
                url = request.url
                is_main = False
                if resource_type == "document" and page_holder["page"] is not None:
                    try:
                        frame = request.frame
                        is_main = frame.parent_frame is None and frame == page_holder["page"].main_frame
                    except Exception:
                        is_main = False
                decision = await _decide_request(
                    url,
                    resource_type,
                    allowed_hosts,
                    dns_cache,
                    deadline,
                )
                if not decision.allowed:
                    state.blocked_count += 1
                    if decision.category == "navigation":
                        state.blocked_navigation += 1
                        if is_main:
                            state.blocked_main = True
                    await route.abort()
                    return
                await route.continue_()
            except Exception:
                try:
                    await route.abort()
                except Exception:
                    pass

        async def block_websocket(ws: Any) -> None:
            state.blocked_count += 1
            try:
                await ws.close()
            except Exception:
                pass

        if not hasattr(context, "route") or not hasattr(context, "route_web_socket"):
            # 无法同时约束 HTTP(S) 请求与 WebSocket 时默认关闭浏览器验证。
            return _skipped()
        try:
            await context.route("**/*", route_handler)
            await context.route_web_socket("**/*", block_websocket)
        except Exception:
            return _skipped()
        page = await context.new_page()
        page_holder["page"] = page

        goto_timeout_ms = max(int((deadline - time.monotonic()) * 1000), 1)
        try:
            # 只等到导航提交即可拿到最终状态码，404/403 等无需等待整页资源。
            response = await page.goto(
                target.url,
                wait_until="commit",
                timeout=goto_timeout_ms,
            )
        except Exception:
            if state.blocked_main or state.blocked_navigation:
                return _skipped()
            return _probe_error()

        if state.blocked_main or not _url_host_allowed(page.url, allowed_hosts):
            return _skipped()
        status = getattr(response, "status", None)
        status_result = _status_result(status)
        if status_result is not None:
            return status_result

        signals = list(_SIGNAL_PHRASES)
        normalized_title = link_probe._norm_phrase(target.job.title)
        if len(normalized_title) >= 2:
            signals.append(normalized_title)
        wait_end = deadline - 0.2
        unverified_retries = 0
        while True:
            if getattr(page, "is_closed", None) and page.is_closed():
                return _probe_error()
            now = time.monotonic()
            if now >= wait_end:
                break
            wait_ms = max(int((wait_end - now) * 1000), 1)
            try:
                await page.wait_for_function(
                    _WAIT_FOR_CONTENT_JS,
                    arg=signals,
                    timeout=wait_ms,
                    polling=100,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                # JS 跳转/重载会销毁执行上下文；在剩余预算内等待新文档继续识别。
                if time.monotonic() >= wait_end:
                    break
                await asyncio.sleep(0.05)
                continue
            rendered = await _read_rendered(page, deadline)
            if rendered is None:
                return _probe_error()
            html, visible_text, final_url = rendered
            visible_norm = link_probe._norm_phrase(visible_text or "")
            if not any(phrase in visible_norm for phrase in signals):
                # 命中可能来自加载中或 SPA 重渲染的瞬态文案，继续等待稳定页面。
                if time.monotonic() >= wait_end:
                    break
                continue
            if state.blocked_main or not _url_host_allowed(final_url, allowed_hosts):
                return _skipped()
            result = _analyze_rendered_page(
                target.job,
                target.url,
                final_url,
                status=status,
                html=html,
                visible_text=visible_text or "",
            )
            if (
                result.get("reason") == "unverified"
                and any(phrase in visible_norm for phrase in _STRONG_SIGNAL_PHRASES)
                and unverified_retries < 3
                and time.monotonic() < wait_end - 0.05
            ):
                # 页面跳转/重渲染可能造成 HTML 与可见文案快照短暂不一致，重读确认。
                unverified_retries += 1
                await asyncio.sleep(0.05)
                continue
            if not any(phrase in visible_norm for phrase in _STRONG_SIGNAL_PHRASES):
                # 正常详情先出现时，再等一个短窗口捕获稍后弹出的通用停招/下线提示。
                remaining = wait_end - time.monotonic()
                if remaining > 0.05:
                    grace_ms = max(int(min(0.3, remaining) * 1000), 1)
                    strong_appeared = False
                    try:
                        await page.wait_for_function(
                            _WAIT_FOR_CONTENT_JS,
                            arg=list(_STRONG_SIGNAL_PHRASES),
                            timeout=grace_ms,
                            polling=100,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
                    else:
                        rendered2 = await _read_rendered(page, deadline)
                        if rendered2 is not None:
                            visible_norm2 = link_probe._norm_phrase(
                                rendered2[1] or ""
                            )
                            strong_appeared = any(
                                phrase in visible_norm2
                                for phrase in _STRONG_SIGNAL_PHRASES
                            )
                    if strong_appeared:
                        continue
            return result
        rendered = await _read_rendered(page, deadline)
        if rendered is None:
            return _probe_error()
        html, visible_text, final_url = rendered
        if state.blocked_main or not _url_host_allowed(final_url, allowed_hosts):
            return _skipped()
        return _analyze_rendered_page(
            target.job,
            target.url,
            final_url,
            status=status,
            html=html,
            visible_text=visible_text or "",
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        return _probe_error()
    finally:
        if context is not None:
            try:
                await asyncio.wait_for(context.close(), timeout=0.5)
                stats["pages_closed"] += 1
            except Exception:
                pass


async def _probe_target(
    browser: Any,
    target: link_probe._Target,
    allowed_hosts: frozenset[str],
    dns_cache: dict[str, bool],
    deadline: float,
    semaphore: asyncio.Semaphore,
    stats: dict[str, Any],
    progress: dict[str, bool],
    call_started: float,
) -> dict[str, str]:
    acquired = False
    started: float | None = None
    result: dict[str, str] | None = None
    try:
        wait_for_slot = deadline - time.monotonic()
        if wait_for_slot <= 0.02:
            return _skipped()
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=wait_for_slot)
            acquired = True
        except (asyncio.TimeoutError, TimeoutError):
            return _skipped()
        if time.monotonic() >= deadline - 0.03:
            return _skipped()
        progress[target.identity] = True
        started = time.monotonic()
        target_deadline = min(deadline, started + MAX_TARGET_SECONDS)
        result = await _render_target(
            browser,
            target,
            allowed_hosts,
            dns_cache,
            target_deadline,
            stats,
            call_started,
        )
        return result
    except asyncio.CancelledError:
        raise
    except Exception:
        result = _probe_error()
        return result
    finally:
        if acquired:
            semaphore.release()
        if started is not None and result is not None:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            logger.info(
                "job_browser_probe_item elapsed_ms=%d state=%s link=%s reason=%s",
                elapsed_ms,
                result.get("state", "unknown"),
                result.get("link", "error"),
                result.get("reason", "probe_error"),
            )


async def _probe_call(
    manager: _BrowserManager,
    loader: Callable[[], Any],
    targets: list[link_probe._Target],
    allowed_hosts: frozenset[str],
    deadline: float,
    reserve_s: float,
) -> tuple[dict[str, dict[str, str]], dict[str, Any]]:
    call_started = time.monotonic()
    stats: dict[str, Any] = {
        "startup_kind": "unavailable",
        "startup_ms": 0.0,
        "first_page_ms": None,
        "pages_opened": 0,
        "pages_closed": 0,
    }
    results: dict[str, dict[str, str]] = {}
    try:
        browser, kind, startup_ms = await manager.ensure_browser(loader, deadline)
    except _BrowserUnavailable:
        logger.warning("job_browser_probe_unavailable category=playwright_or_browser")
        for target in targets:
            results[target.identity] = _skipped()
        return results, stats
    except Exception:
        logger.warning("job_browser_probe_failed category=startup")
        for target in targets:
            results[target.identity] = _probe_error()
        return results, stats

    stats["startup_kind"] = kind
    stats["startup_ms"] = round(startup_ms, 2)
    semaphore = manager._page_semaphore or asyncio.Semaphore(MAX_PAGES)
    dns_cache: dict[str, bool] = {}
    progress: dict[str, bool] = {target.identity: False for target in targets}
    tasks = {
        target.identity: asyncio.create_task(
            _probe_target(
                browser,
                target,
                allowed_hosts,
                dns_cache,
                deadline,
                semaphore,
                stats,
                progress,
                call_started,
            )
        )
        for target in targets
    }
    remaining = max(deadline - time.monotonic(), 0.0)
    done, pending = await asyncio.wait(
        tasks.values(),
        timeout=remaining,
    )
    if pending:
        for task in pending:
            task.cancel()
        await asyncio.wait(pending, timeout=reserve_s + 0.15)
    for target in targets:
        task = tasks[target.identity]
        if task in done and not task.cancelled():
            try:
                results[target.identity] = task.result()
            except Exception:
                results[target.identity] = _probe_error()
        elif task.done() and not task.cancelled():
            try:
                results[target.identity] = task.result()
            except Exception:
                results[target.identity] = _probe_error()
        elif progress.get(target.identity):
            results[target.identity] = _probe_error()
        else:
            results[target.identity] = _skipped()
    return results, stats


def probe_browser_jobs(
    jobs: list[Job],
    *,
    budget_s: float = DEFAULT_BUDGET_S,
) -> dict[str, dict[str, str]]:
    """渲染一批 Job Radar 岗位详情页并返回固定短码结果。

    每批最多处理 6 条合格岗位；浏览器实例跨批次复用，同时最多 2 个页面。
    缺少 Playwright、无可用浏览器、链接不合格或预算不足的岗位返回
    ``unknown/unchecked/skipped``；超时或浏览器异常返回
    ``unknown/error/probe_error``；无法确认返回 ``unknown/reachable/unverified``。
    """
    results: dict[str, dict[str, str]] = {}
    if not jobs:
        return results

    allowed_hosts = link_probe._allowed_hosts()
    eligible: list[link_probe._Target] = []
    seen_identities: set[str] = set()
    for job in jobs:
        identity = job.identity
        if identity in seen_identities:
            continue
        seen_identities.add(identity)
        target = link_probe._check_target(job, allowed_hosts)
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
    budget_s = float(budget_s)

    accepted = eligible[:MAX_BATCH]
    for target in eligible[MAX_BATCH:]:
        results[target.identity] = _skipped()

    loader = _load_playwright()
    if loader is None:
        logger.warning("job_browser_probe_unavailable category=playwright_missing")
        for target in accepted:
            results[target.identity] = _skipped()
        return results
    if not unpinned_network_acknowledged():
        logger.warning(
            "job_browser_probe_refused category=unpinned_network_ack_required"
        )
        for target in accepted:
            results[target.identity] = _skipped()
        return results

    started = time.monotonic()
    deadline = started + budget_s
    reserve_s = min(_CLEANUP_RESERVE_S, max(budget_s * 0.2, 0.05))
    work_deadline = deadline - reserve_s
    manager = _get_manager()
    activity = manager.note_use()
    raw_results: dict[str, dict[str, str]] | None = None
    raw_stats: dict[str, Any] = {}
    future: Any = None
    try:
        future = manager.submit(
            _probe_call(
                manager,
                loader,
                accepted,
                allowed_hosts,
                work_deadline if budget_s > 0.3 else deadline,
                reserve_s,
            )
        )
        wait_timeout = max(deadline - time.monotonic(), 0.0) + _RETURN_GRACE_S
        raw = future.result(timeout=wait_timeout)
        if isinstance(raw, tuple) and len(raw) == 2:
            raw_results, raw_stats = raw
    except Exception:
        try:
            if future is not None:
                future.cancel()
        except Exception:
            pass
        logger.warning("job_browser_probe_failed category=batch_timeout_or_loop")
        raw_results = None

    if isinstance(raw_results, dict):
        for target in accepted:
            entry = raw_results.get(target.identity)
            if isinstance(entry, dict):
                results[target.identity] = entry
            else:
                results[target.identity] = _probe_error()
    else:
        for target in accepted:
            results.setdefault(target.identity, _probe_error())

    elapsed_ms = int((time.monotonic() - started) * 1000)
    closed_count = sum(
        1 for target in accepted if results.get(target.identity, {}).get("state") == "closed"
    )
    logger.info(
        "job_browser_probe_batch elapsed_ms=%d budget_ms=%d startup_kind=%s "
        "startup_ms=%s first_page_ms=%s pages_opened=%s pages_closed=%s "
        "accepted=%d closed=%d",
        elapsed_ms,
        int(budget_s * 1000),
        raw_stats.get("startup_kind", "unavailable"),
        raw_stats.get("startup_ms", 0.0),
        raw_stats.get("first_page_ms"),
        raw_stats.get("pages_opened", 0),
        raw_stats.get("pages_closed", 0),
        len(accepted),
        closed_count,
    )
    manager.schedule_idle_close(activity, BROWSER_IDLE_CLOSE_SECONDS)
    return results
