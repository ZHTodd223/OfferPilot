"""招聘平台公开接口岗位状态探测。

复用 ``link_probe`` 的精确主机白名单、HTTPS 默认端口、无凭据/无环境代理、
公网地址固定连接、禁止重定向、响应大小限制与批量/预算约束，为北森、大易云
Hotjob 提供独立平台适配器入口。

仅当平台公开接口明确返回目标岗位已关闭/停用时才返回
``closed/reachable/page_closed``；平台不支持的链接、无法识别的结构或仅能
确认岗位仍开放时返回 ``unknown``，绝不根据 HTTP 200 推断在招。
"""
from __future__ import annotations

import math
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit

import httpx

from career.jobs import link_probe as lp
from career.jobs.models import Job

MAX_BATCH = lp.MAX_BATCH
MAX_GLOBAL_CONCURRENCY = lp.MAX_GLOBAL_CONCURRENCY
MAX_PER_HOST = lp.MAX_PER_HOST
MAX_RESPONSE_BYTES = lp.MAX_HTML_BYTES
_ACCEPT_HEADERS = {
    "json": "application/json, text/plain;q=0.9, */*;q=0.1",
    "html": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
}
_OUTCOME_RESULTS = {
    "restricted": ("unknown", "restricted", "restricted"),
    "http_404": ("suspect", "broken", "http_404"),
    "http_410": ("suspect", "broken", "http_410"),
    "redirect": ("unknown", "unchecked", "skipped"),
    "disallowed": ("unknown", "unchecked", "skipped"),
    "too_large": ("unknown", "reachable", "unverified"),
    "error": ("unknown", "error", "probe_error"),
}


@dataclass(frozen=True)
class PlatformRequest:
    """平台适配器构造的公开 GET 请求；主机必须已通过 link_probe 白名单检查。"""

    url: str
    params: tuple[tuple[str, str], ...] = ()
    headers: tuple[tuple[str, str], ...] = ()
    accept: str = "json"

    def dedupe_key(self) -> tuple[str, tuple[tuple[str, str], ...], str]:
        return self.url, self.params, self.accept

    def full_url(self) -> str:
        if not self.params:
            return self.url
        return f"{self.url}?{urlencode(self.params)}"


@dataclass(frozen=True)
class PlatformFetchOutcome:
    kind: str
    text: str = ""
    content_type: str = ""


class _BodyTooLarge(Exception):
    pass


@dataclass
class _Entry:
    job: Job
    identity: str
    host: str
    adapter: object
    request: PlatformRequest


@dataclass
class _Task:
    request: PlatformRequest
    host: str
    entries: list[_Entry] = field(default_factory=list)


class _PlatformLogFilterGuard:
    """平台探测线程内 httpx/httpcore 日志可能携带查询参数，沿用 link_probe 过滤。"""

    def __enter__(self) -> None:
        self._thread = threading.current_thread()
        self._had_flag = hasattr(self._thread, lp._PROBE_THREAD_FLAG)
        setattr(self._thread, lp._PROBE_THREAD_FLAG, True)

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self._had_flag:
            try:
                delattr(self._thread, lp._PROBE_THREAD_FLAG)
            except AttributeError:
                pass


def _build_transport() -> httpx.BaseTransport:
    """测试入口：委托 link_probe 的安全固定 IP 传输层。"""
    return lp._build_transport()


def _fetch_once(
    request: PlatformRequest,
    timeout_s: float,
    *,
    deadline: float | None = None,
) -> PlatformFetchOutcome:
    if deadline is None:
        deadline = time.monotonic() + max(timeout_s, 0.001)
    try:
        with _PlatformLogFilterGuard():
            if time.monotonic() >= deadline:
                return PlatformFetchOutcome("error")
            transport = _build_transport()
            remaining = max(deadline - time.monotonic(), 0.001)
            timeout = httpx.Timeout(timeout=min(max(timeout_s, 0.001), remaining))
            limits = httpx.Limits(max_connections=1, max_keepalive_connections=0)
            headers = {
                "Accept": _ACCEPT_HEADERS.get(request.accept, _ACCEPT_HEADERS["json"]),
                "User-Agent": lp._USER_AGENT,
            }
            for key, value in request.headers:
                headers[key] = value
            with httpx.Client(
                transport=transport,
                trust_env=False,
                follow_redirects=False,
                timeout=timeout,
                limits=limits,
            ) as client:
                with client.stream(
                    "GET",
                    request.url,
                    params=list(request.params) or None,
                    headers=headers,
                ) as response:
                    status = response.status_code
                    if status in (401, 403, 429):
                        return PlatformFetchOutcome("restricted")
                    if 300 <= status < 400:
                        return PlatformFetchOutcome("redirect")
                    if status == 404:
                        return PlatformFetchOutcome("http_404")
                    if status == 410:
                        return PlatformFetchOutcome("http_410")
                    if not 200 <= status < 300:
                        return PlatformFetchOutcome("error")
                    content_type = response.headers.get("content-type", "")
                    chunks: list[bytes] = []
                    total = 0
                    try:
                        for chunk in response.iter_bytes():
                            if time.monotonic() >= deadline:
                                return PlatformFetchOutcome("error")
                            total += len(chunk)
                            if total > MAX_RESPONSE_BYTES:
                                raise _BodyTooLarge()
                            chunks.append(chunk)
                    except _BodyTooLarge:
                        return PlatformFetchOutcome("too_large")
                    charset = response.charset_encoding
            text = lp._decode_html(b"".join(chunks), charset)
            return PlatformFetchOutcome("ok", text, content_type)
    except lp._DisallowedTarget:
        return PlatformFetchOutcome("disallowed")
    except (httpx.HTTPError, OSError, ValueError):
        return PlatformFetchOutcome("error")


def _select_adapter(job: Job, url: str):
    from career.jobs.platforms import beisen, hotjob

    if hotjob.matches(job, url):
        return hotjob
    if beisen.matches(job, url):
        return beisen
    return None


def _map_failure(kind: str) -> dict[str, str]:
    values = _OUTCOME_RESULTS.get(kind)
    if values is None:
        values = ("unknown", "error", "probe_error")
    return lp._result(*values)


def _eligible_entry(job: Job, allowed_hosts: frozenset[str]) -> _Entry | None:
    """返回可安全探测的平台岗位条目；不支持、未在白名单或链接不合格时为 None。"""
    target = lp._check_target(job, allowed_hosts)
    if target is None:
        return None
    adapter = _select_adapter(job, target.url)
    if adapter is None:
        return None
    try:
        request = adapter.build_request(job, target.url)
    except Exception:
        request = None
    if request is None or not isinstance(request, PlatformRequest):
        return None
    # 平台请求只能使用白名单主机与固定 HTTPS 默认端口。
    try:
        request_parts = urlsplit(request.url)
        request_host = (request_parts.hostname or "").lower()
    except ValueError:
        return None
    if (
        request_parts.scheme != "https"
        or request_parts.port not in (None, 443)
        or request_parts.username is not None
        or request_parts.password is not None
        or request_host != target.host
        or not lp._valid_hostname(request_host)
    ):
        return None
    return _Entry(
        job=job,
        identity=job.identity,
        host=target.host,
        adapter=adapter,
        request=request,
    )


def supported_jobs(jobs: list[Job]) -> list[Job]:
    """只做本地资格判断，不发起网络请求；供统一调度区分平台与通用 HTTP 岗位。"""
    allowed_hosts = lp._allowed_hosts()
    selected: list[Job] = []
    seen: set[str] = set()
    for job in jobs:
        identity = job.identity
        if identity in seen:
            continue
        seen.add(identity)
        if _eligible_entry(job, allowed_hosts) is not None:
            selected.append(job)
    return selected


def _apply_outcome(task: _Task, outcome: PlatformFetchOutcome, results: dict[str, dict[str, str]]) -> None:
    if outcome.kind != "ok":
        mapped = _map_failure(outcome.kind)
        for entry in task.entries:
            results[entry.identity] = dict(mapped)
        return
    for entry in task.entries:
        try:
            result = entry.adapter.interpret_ok(entry.job, entry.request, outcome)
            if not isinstance(result, dict) or set(result) != {"state", "link", "reason"}:
                result = lp._probe_error()
        except Exception:
            result = lp._probe_error()
        results[entry.identity] = result


def _worker(task_id: int, task: _Task, deadline: float, done: queue.Queue) -> None:
    try:
        timeout_s = max(deadline - time.monotonic(), 0.001)
        try:
            outcome = _fetch_once(task.request, timeout_s, deadline=deadline)
        except Exception:
            outcome = PlatformFetchOutcome("error")
        done.put((task_id, outcome))
    finally:
        lp._WORKER_SLOTS.release()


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
            if not lp._WORKER_SLOTS.acquire(blocking=False):
                break
            pending.remove(task)
            task_id = next_id
            next_id += 1
            running[task_id] = task
            active_hosts.add(task.host)
            thread = threading.Thread(
                target=_worker,
                args=(task_id, task, deadline, done),
                name=f"platform-probe-{task_id}",
                daemon=True,
            )
            try:
                thread.start()
            except Exception:
                running.pop(task_id, None)
                active_hosts.discard(task.host)
                lp._WORKER_SLOTS.release()
                for entry in task.entries:
                    results[entry.identity] = lp._probe_error()
                continue
            started = True
        if not running:
            if not pending:
                break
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

    for task in pending:
        for entry in task.entries:
            results[entry.identity] = lp._skipped()
    for task in running.values():
        for entry in task.entries:
            results[entry.identity] = lp._probe_error()


def probe_platform_jobs(
    jobs: list[Job],
    *,
    budget_s: float = 2.0,
) -> dict[str, dict[str, str]]:
    """按招聘平台适配器探测一批 Job Radar 岗位，返回与 ``probe_jobs`` 相同结构。

    只处理已支持的平台与链接形态；不支持、主机未在白名单或无法安全访问的
    岗位返回 ``unknown/unchecked/skipped``。每批最多 6 个岗位，全局并发 3、
    同域并发 1，共享总预算与公网连接保护。
    """
    results: dict[str, dict[str, str]] = {}
    if not jobs:
        return results

    allowed_hosts = lp._allowed_hosts()
    eligible: list[_Entry] = []
    seen_identities: set[str] = set()
    for job in jobs:
        identity = job.identity
        if identity in seen_identities:
            continue
        seen_identities.add(identity)
        entry = _eligible_entry(job, allowed_hosts)
        if entry is None:
            results[identity] = lp._skipped()
        else:
            eligible.append(entry)

    if not eligible:
        return results

    if not isinstance(budget_s, (int, float)) or isinstance(budget_s, bool):
        budget_s = 0.0
    if not math.isfinite(budget_s) or budget_s <= 0:
        for entry in eligible:
            results[entry.identity] = lp._skipped()
        return results

    accepted = eligible[:MAX_BATCH]
    for entry in eligible[MAX_BATCH:]:
        results[entry.identity] = lp._skipped()

    tasks_by_key: dict[tuple, _Task] = {}
    for entry in accepted:
        key = entry.request.dedupe_key()
        task = tasks_by_key.get(key)
        if task is None:
            task = _Task(request=entry.request, host=entry.host)
            tasks_by_key[key] = task
        task.entries.append(entry)

    deadline = time.monotonic() + float(budget_s)
    _run_batch(
        list(tasks_by_key.values()),
        deadline=deadline,
        results=results,
    )

    for entry in accepted:
        if entry.identity not in results:
            results[entry.identity] = lp._probe_error()
    return results
