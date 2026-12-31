"""岗位可用性的本地规则、批量网页验证调度与统一配置入口。

本地只使用统一 Job 已携带的结构化状态和明确截止日期，不读取数据库、不解析
自由文本、不依赖本机日期。联网验证仅针对 Job Radar 且存在原始链接的未排除
岗位，由 link_probe 批量处理；只合并本批合法身份的结果。

Agent 与 Web 共用这里的检测模式、能力开关与精确域名白名单读取。网页探测结果
在 online 模式下可使用进程内 TTL 缓存；本地 CLOSED/EXPIRED 与截止日期判断每次
重新执行，不读取网页缓存。
"""
from __future__ import annotations

import importlib
import ipaddress
import logging
import os
import re
import threading
import time
from collections.abc import Mapping
from datetime import date
from pathlib import Path

from career.jobs.models import Job, JobStatus
from career.jobs.validation_cache import (
    DEFAULT_CAPACITY,
    DETECTION_METHOD_BROWSER,
    DETECTION_METHOD_PLATFORM,
    DETECTION_METHOD_STATIC_HTTP,
    FlightToken,
    ValidationCache,
    ValidationCacheKey,
    is_conclusive_probe_result,
    make_validation_cache_key,
    ttl_for_probe_result,
)

logger = logging.getLogger(__name__)

JOB_RADAR_SOURCE = "job_radar"
MAX_PROBE_JOBS = 6
PROBE_BUDGET_SECONDS = 2.0
BROWSER_PROBE_BUDGET_SECONDS = 8.0
_FOLLOWER_WAIT_SECONDS = PROBE_BUDGET_SECONDS + 1.0
_PROBE_METHODS = {
    DETECTION_METHOD_STATIC_HTTP: ("career.jobs.link_probe", "probe_jobs"),
    DETECTION_METHOD_PLATFORM: ("career.jobs.platform_probe", "probe_platform_jobs"),
    DETECTION_METHOD_BROWSER: ("career.jobs.browser_probe", "probe_browser_jobs"),
}

JOB_CHECK_ENV = "OFFERPILOT_JOB_CHECK"
JOB_CHECK_OFF = "off"
JOB_CHECK_LOCAL = "local"
JOB_CHECK_ONLINE = "online"
JOB_CHECK_DEFAULT = JOB_CHECK_LOCAL
JOB_CHECK_MODES = frozenset({JOB_CHECK_OFF, JOB_CHECK_LOCAL, JOB_CHECK_ONLINE})

JOB_BROWSER_ENABLED_ENV = "OFFERPILOT_JOB_BROWSER_ENABLED"
JOB_PLATFORM_ENABLED_ENV = "OFFERPILOT_JOB_PLATFORM_ENABLED"
JOB_ALLOWED_HOSTS_ENV = "OFFERPILOT_JOB_HOSTS"
JOB_ALLOWED_HOSTS_FILE_ENV = "OFFERPILOT_JOB_HOSTS_FILE"

_HARD_EXCLUDED_STATES = frozenset({"expired"})
_STRONG_BUSINESS_STATES = frozenset({"open", "closed"})
_CACHE_READ_METHODS = (
    DETECTION_METHOD_BROWSER,
    DETECTION_METHOD_PLATFORM,
    DETECTION_METHOD_STATIC_HTTP,
)
_ALLOWED_STATES = frozenset({"closed", "expired", "open", "suspect", "unknown"})
_ALLOWED_LINKS = frozenset({"missing", "unchecked", "reachable", "broken", "restricted", "error"})
_PROBE_REASONS = frozenset(
    {
        "page_closed", "source_open", "http_404", "http_410", "restricted",
        "unverified", "probe_error", "skipped",
    }
)
_UNKNOWN_PROBE_COMBINATIONS = frozenset(
    {
        ("restricted", "restricted"),
        ("reachable", "unverified"),
        ("error", "probe_error"),
        ("unchecked", "skipped"),
    }
)
_HOST_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_CONFIG_ROOT = Path(__file__).resolve().parents[2]


def job_check_mode() -> str:
    """读取岗位有效性检测开关：off / local（默认）/ online，非法值回落 local。"""
    raw = os.environ.get(JOB_CHECK_ENV)
    if raw is None:
        return JOB_CHECK_DEFAULT
    mode = raw.strip().lower()
    return mode if mode in JOB_CHECK_MODES else JOB_CHECK_DEFAULT


def _env_flag_enabled(name: str) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def job_browser_enabled() -> bool:
    """预留浏览器复检能力开关，默认关闭。"""
    return _env_flag_enabled(JOB_BROWSER_ENABLED_ENV)


def job_platform_enabled() -> bool:
    """预留平台探测能力开关，默认关闭。"""
    return _env_flag_enabled(JOB_PLATFORM_ENABLED_ENV)


def valid_job_hostname(host: str) -> bool:
    """只接受普通 DNS 主机名，拒绝 IP 字面量、通配符、localhost 与模糊写法。"""
    if not host or len(host) > 253 or host.endswith("."):
        return False
    if ":" in host or "%" in host or "*" in host:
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


def _host_tokens(raw: str) -> list[str]:
    tokens: list[str] = []
    for line in raw.splitlines():
        clean = line.split("#", 1)[0]
        for item in clean.replace(",", " ").split():
            host = item.strip().lower()
            if host:
                tokens.append(host)
    return tokens


def _read_hosts_file(path_text: str) -> list[str]:
    try:
        path = Path(path_text).expanduser()
        if not path.is_absolute():
            path = _CONFIG_ROOT / path
        content = path.read_text(encoding="utf-8")
    except Exception as error:  # noqa: BLE001 - 配置文件不可读时回落到环境变量
        logger.warning(
            "job_allowed_hosts_file_unavailable category=%s", type(error).__name__
        )
        return []
    return _host_tokens(content)


def job_allowed_hosts() -> frozenset[str]:
    """读取精确域名白名单：环境变量 + 经过审核的本地配置文件；拒绝通配符与 IP。"""
    tokens = _host_tokens(os.environ.get(JOB_ALLOWED_HOSTS_ENV, ""))
    file_path = os.environ.get(JOB_ALLOWED_HOSTS_FILE_ENV, "").strip()
    if file_path:
        tokens.extend(_read_hosts_file(file_path))
    hosts: set[str] = set()
    rejected = 0
    for token in tokens:
        if valid_job_hostname(token):
            hosts.add(token)
        else:
            rejected += 1
    if rejected:
        logger.warning("job_allowed_hosts_rejected count=%d", rejected)
    return frozenset(hosts)


_VALIDATION_CACHE = ValidationCache(capacity=DEFAULT_CAPACITY)


def get_validation_cache() -> ValidationCache:
    return _VALIDATION_CACHE


def clear_validation_cache() -> None:
    _VALIDATION_CACHE.clear()


def _has_source_url(job: Job) -> bool:
    return isinstance(job.source_url, str) and bool(job.source_url.strip())


def _result(state: str, link: str, reason: str) -> dict[str, str]:
    return {"state": state, "link": link, "reason": reason}


def evaluate_local(job: Job, *, today: date) -> dict[str, str]:
    """只按来源结构化状态和明确截止日期给出本地结论，不修改 Job。"""
    link = "unchecked" if _has_source_url(job) else "missing"
    if job.status == JobStatus.EXPIRED or (job.deadline is not None and job.deadline < today):
        # 截止日当天仍保留，只有明确早于 today 才算过期。
        return _result("expired", link, "deadline_passed")
    if job.status == JobStatus.CLOSED:
        return _result("closed", link, "source_closed")
    if link == "missing":
        return _result("unknown", "missing", "no_url")
    return _result("unknown", "unchecked", "unverified")


def _valid_probe_result(entry: object) -> dict[str, str] | None:
    """只接受冻结接口允许的 B 结果组合；其余按格式异常处理。"""
    if not isinstance(entry, dict):
        return None
    state = entry.get("state")
    link = entry.get("link")
    reason = entry.get("reason")
    if not all(isinstance(value, str) for value in (state, link, reason)):
        return None
    if state not in _ALLOWED_STATES or link not in _ALLOWED_LINKS or reason not in _PROBE_REASONS:
        return None
    if state == "closed":
        if link == "reachable" and reason == "page_closed":
            return _result(state, link, reason)
        return None
    if state == "open":
        if link == "reachable" and reason == "source_open":
            return _result(state, link, reason)
        return None
    if state == "suspect":
        if link == "broken" and reason in {"http_404", "http_410"}:
            return _result(state, link, reason)
        return None
    if state == "unknown":
        if (link, reason) in _UNKNOWN_PROBE_COMBINATIONS:
            return _result(state, link, reason)
        return None
    # B 不产生 expired 结论；收到时按格式异常降级。
    return None


def _probe_degraded() -> dict[str, str]:
    return _result("unknown", "error", "probe_error")


def _call_probe_method(method: str, batch: list[Job], *, deadline: float) -> dict | None:
    """按探测方式导入并调用对应探针；异常只记录类别，不泄露链接或堆栈。"""
    spec = _PROBE_METHODS.get(method)
    if spec is None:
        return None
    module_name, function_name = spec
    budget_s = max(deadline - time.monotonic(), 0.0)
    try:
        module = importlib.import_module(module_name)
        probe = getattr(module, function_name)
        probed = probe(batch, budget_s=budget_s)
    except Exception as error:  # noqa: BLE001 - 外部验证失败必须降级而不是中断调用方
        logger.warning("job_availability_probe_failed category=%s", type(error).__name__)
        return None
    if not isinstance(probed, dict):
        logger.warning("job_availability_probe_result category=invalid_batch_type")
        return None
    return probed


def _run_probe_groups(exec_jobs: dict[str, list[Job]], *, deadline: float) -> dict[str, dict | None]:
    """平台与静态组共享同一截止时间并发执行；任一组失败只影响本组岗位。"""
    if not exec_jobs:
        return {}
    items = list(exec_jobs.items())
    if len(items) == 1:
        method, jobs = items[0]
        return {method: _call_probe_method(method, jobs, deadline=deadline)}
    # 固定长度列表按索引写入，线程超时后即使晚到也不会改变调用方看到的字典结构。
    slots: list[dict | None] = [None] * len(items)
    threads: list[threading.Thread] = []
    for index, (method, jobs) in enumerate(items[:-1]):
        def runner(
            slot: int = index,
            group_method: str = method,
            group_jobs: list[Job] = jobs,
        ) -> None:
            slots[slot] = _call_probe_method(
                group_method, group_jobs, deadline=deadline
            )
        thread = threading.Thread(
            target=runner, name=f"job-availability-{method}", daemon=True
        )
        thread.start()
        threads.append(thread)
    last_method, last_jobs = items[-1]
    slots[-1] = _call_probe_method(last_method, last_jobs, deadline=deadline)
    for thread in threads:
        thread.join(timeout=max(deadline - time.monotonic(), 0.0) + 0.25)
    return {
        items[index][0]: (slots[index] if not thread.is_alive() else None)
        for index, thread in enumerate(threads)
    } | {last_method: slots[-1]}


def _finish_cache_token(token: FlightToken, result: dict[str, str]) -> dict[str, str] | None:
    try:
        return token.finish(result, ttl_for_probe_result(result))
    except Exception as error:  # noqa: BLE001 - 缓存故障不能中断岗位状态返回
        logger.warning("job_availability_cache_failed category=%s", type(error).__name__)
        return None


def _read_cached(
    cache: ValidationCache, job: Job, method: str
) -> tuple[str, dict[str, str] | None, tuple[float, int]]:
    order_getter = getattr(cache, "get_with_order", None)
    getter = getattr(cache, "get_with_time", None)
    fallback = getattr(cache, "get", None)
    if not any(callable(item) for item in (order_getter, getter, fallback)):
        return "missing", None, (0.0, 0)
    try:
        key = make_validation_cache_key(job, detection_method=method)
        if callable(order_getter):
            record = order_getter(key)
            cached = record[0] if record is not None else None
            stored_at = (
                (record[1], record[2]) if record is not None else (0.0, 0)
            )
        elif callable(getter):
            record = getter(key)
            cached = record[0] if record is not None else None
            stored_at = (
                (record[1], 0) if record is not None else (0.0, 0)
            )
        else:
            cached = fallback(key)
            stored_at = (0.0, 0)
    except Exception as error:  # noqa: BLE001 - 缓存异常降级为真实探测
        logger.warning("job_availability_cache_failed category=%s", type(error).__name__)
        return "error", None, (0.0, 0)
    if cached is None:
        return "missing", None, (0.0, 0)
    accepted = _valid_probe_result(cached)
    if accepted is None:
        try:
            cache.discard(key)
        except Exception:  # noqa: BLE001 - 丢弃损坏缓存失败不影响探测
            pass
        return "missing", None, (0.0, 0)
    return "ok", accepted, stored_at


def _best_cached(
    cache: ValidationCache,
    job: Job,
    methods: list[str],
    *,
    allowed_states: frozenset[str] | None = None,
    conclusive: bool = True,
) -> tuple[str, dict[str, str] | None]:
    """跨检测方法按 flight 启动时间与递增版本选最新结果。"""
    best: dict[str, str] | None = None
    best_order = (-1.0, -1)
    for method in methods:
        status, accepted, stored_at = _read_cached(cache, job, method)
        if status == "error":
            return "error", None
        if status != "ok" or accepted is None:
            continue
        if allowed_states is not None and accepted["state"] not in allowed_states:
            continue
        if conclusive and not is_conclusive_probe_result(accepted):
            continue
        if best is None or stored_at >= best_order:
            best = accepted
            best_order = stored_at
    return "ok", best


def _best_conclusive_cached(
    cache: ValidationCache, job: Job, methods: list[str]
) -> tuple[str, dict[str, str] | None]:
    """先选最新 OPEN/CLOSED 强结论，再回落到最新 SUSPECT 链接结论。"""
    status, strong = _best_business_cached(cache, job, methods)
    if status != "ok" or strong is not None:
        return status, strong
    return _best_cached(
        cache,
        job,
        methods,
        allowed_states=frozenset({"suspect"}),
        conclusive=True,
    )


def _best_business_cached(
    cache: ValidationCache, job: Job, methods: list[str]
) -> tuple[str, dict[str, str] | None]:
    return _best_cached(
        cache,
        job,
        methods,
        allowed_states=_STRONG_BUSINESS_STATES,
        conclusive=True,
    )


def effective_availability(job: Job, *, today: date) -> dict[str, str]:
    """读取本地事实与在线有效缓存，供不联网的详情、交接和材料入口统一使用。

    本地明确过期始终优先；本地 CLOSED 只允许被有效缓存中的明确 OPEN 恢复，
    绝不被 SUSPECT/UNKNOWN 解除。off/local 模式不读取在线缓存。
    """
    local = evaluate_local(job, today=today)
    if local["state"] == "expired" or job_check_mode() != JOB_CHECK_ONLINE:
        return local
    try:
        cache = get_validation_cache()
    except Exception as error:  # noqa: BLE001 - 缓存不可用时保持本地结论
        logger.warning("job_availability_cache_failed category=%s", type(error).__name__)
        return local
    methods = [
        DETECTION_METHOD_BROWSER,
        DETECTION_METHOD_PLATFORM,
        DETECTION_METHOD_STATIC_HTTP,
    ]
    status, strong = _best_cached(
        cache,
        job,
        methods,
        allowed_states=_STRONG_BUSINESS_STATES,
        conclusive=True,
    )
    if status == "error":
        return local
    if strong is not None:
        if local["state"] == "closed":
            return strong if strong["state"] == "open" else local
        return strong
    if local["state"] != "closed":
        status, suspect = _best_cached(
            cache,
            job,
            methods,
            allowed_states=frozenset({"suspect"}),
            conclusive=True,
        )
        if status == "ok" and suspect is not None:
            return suspect
    return local


def job_for_effective_status(
    job: Job, entry: Mapping[str, object] | None
) -> Job:
    """生成仅用于本业务的派生副本，不写回来源快照或统一 Job 存储。

    只有明确 OPEN 证据才把原始 CLOSED/EXPIRED 复制为 LISTED，避免匹配服务
    仍按旧快照状态直接判硬性不符；Job 原始对象保持不变。
    """
    if (
        isinstance(entry, Mapping)
        and entry.get("state") == "open"
        and job.status in {JobStatus.CLOSED, JobStatus.EXPIRED}
    ):
        return job.model_copy(update={"status": JobStatus.LISTED})
    return job


def _resolve_cached_or_claimed(
    candidates: list[Job],
    *,
    results: dict[str, dict[str, str]],
    exec_methods: dict[str, str],
    cache_methods: dict[str, str],
    local_states: dict[str, str],
    cache_read_methods: list[str],
    cache: ValidationCache | None,
    force_refresh: bool,
    max_leaders: int = MAX_PROBE_JOBS,
) -> tuple[
    list[Job],
    dict[str, tuple[ValidationCacheKey, FlightToken]],
    list[tuple[Job, FlightToken]],
    dict[str, str],
]:
    """先处理全部候选的缓存，再用 max_leaders 限制真正启动联网探测的 leader。"""
    probe_jobs: list[Job] = []
    leader_tokens: dict[str, tuple[ValidationCacheKey, FlightToken]] = {}
    followers: list[tuple[Job, FlightToken]] = []
    leader_methods: dict[str, str] = {}
    cache_broken = False
    for job in candidates:
        identity = job.identity
        exec_method = exec_methods[identity]
        local_state = local_states.get(identity)
        if cache is None or cache_broken:
            if len(probe_jobs) < max_leaders:
                probe_jobs.append(job)
                leader_methods[identity] = exec_method
            continue
        if not force_refresh:
            if local_state == "closed":
                status, strong = _best_business_cached(
                    cache, job, cache_read_methods
                )
            else:
                status, strong = _best_conclusive_cached(
                    cache, job, cache_read_methods
                )
            if status == "ok" and strong is not None:
                results[identity] = strong
                if local_state != "closed" or strong["state"] == "open":
                    continue
                # 本地关闭岗位即使已有 CLOSED 强缓存，也继续申请复检；
                # 但先保留该缓存作为探测失败/预算不足时的回退状态。
            if status == "error":
                cache_broken = True
                if len(probe_jobs) < max_leaders:
                    probe_jobs.append(job)
                    leader_methods[identity] = exec_method
                continue
        try:
            key = make_validation_cache_key(job, detection_method=cache_methods[identity])
            if force_refresh:
                cached, token = cache.acquire(
                    key, ignore_cached=True, supersede=True
                )
            elif local_state == "closed":
                # 本地关闭岗位需要重新核实；绕过 CLOSED/UNKNOWN 旧缓存，
                # 但仍加入同一个正在进行的复检 flight。
                cached, token = cache.acquire(key, ignore_cached=True)
            else:
                cached, token = cache.acquire(key)
        except Exception as error:  # noqa: BLE001 - 缓存异常直接回落真实探测
            logger.warning("job_availability_cache_failed category=%s", type(error).__name__)
            cache_broken = True
            if len(probe_jobs) < max_leaders:
                probe_jobs.append(job)
                leader_methods[identity] = exec_method
            continue
        if cached is not None:
            accepted_cached = _valid_probe_result(cached)
            if accepted_cached is not None:
                results[identity] = accepted_cached
                continue
            try:
                cache.discard(key)
            except Exception:  # noqa: BLE001 - 丢弃损坏缓存失败不影响探测
                pass
            try:
                cached, token = cache.acquire(key, ignore_cached=True)
            except Exception as error:  # noqa: BLE001 - 缓存异常直接回落真实探测
                logger.warning("job_availability_cache_failed category=%s", type(error).__name__)
                cache_broken = True
                if len(probe_jobs) < max_leaders:
                    probe_jobs.append(job)
                    leader_methods[identity] = exec_method
                continue
        if token is not None:
            if token.leader:
                if len(probe_jobs) >= max_leaders:
                    token.abort()
                    continue
                probe_jobs.append(job)
                leader_tokens[identity] = (key, token)
                leader_methods[identity] = exec_method
            else:
                followers.append((job, token))
            continue
        if len(probe_jobs) < max_leaders:
            probe_jobs.append(job)
            leader_methods[identity] = exec_method
    return probe_jobs, leader_tokens, followers, leader_methods


def _merge_probe_results(
    probe_jobs: list[Job],
    probed: dict | None,
    *,
    results: dict[str, dict[str, str]],
    leader_tokens: dict[str, tuple[ValidationCacheKey, FlightToken]],
    cache_results: bool = True,
    execution_results: dict[str, dict[str, str]] | None = None,
) -> None:
    if probed is None:
        probed = {}

    batch_set = {job.identity for job in probe_jobs}
    extra = set(probed) - batch_set
    if extra:
        logger.warning("job_availability_probe_result category=unexpected_identities count=%d", len(extra))
    for job in probe_jobs:
        identity = job.identity
        if identity not in probed:
            logger.warning("job_availability_probe_result category=missing identity=%s", identity)
            result = _probe_degraded()
        else:
            accepted = _valid_probe_result(probed[identity])
            if accepted is None:
                logger.warning("job_availability_probe_result category=invalid identity=%s", identity)
                result = _probe_degraded()
            else:
                result = accepted
        if execution_results is not None:
            execution_results[identity] = dict(result)
        token_spec = leader_tokens.get(identity)
        if token_spec is not None:
            if cache_results:
                effective = _finish_cache_token(token_spec[1], result)
                if effective is not None:
                    result = effective
            else:
                # 调度阶段失败时结果不是站点事实，只释放 flight，不把
                # probe_error 写入缓存；后续请求仍能重新成为 leader。
                token_spec[1].abort()
        results[identity] = result


def _wait_for_followers(
    followers: list[tuple[Job, FlightToken]],
    *,
    deadline: float,
    results: dict[str, dict[str, str]],
    cache: ValidationCache | None,
    cache_read_methods: list[str],
    execution_results: dict[str, dict[str, str]] | None = None,
) -> None:
    for job, token in followers:
        identity = job.identity
        try:
            remaining = max(deadline - time.monotonic(), 0.0)
            shared = token.wait(remaining)
        except Exception as error:  # noqa: BLE001 - 并发等待异常降级为未核实
            logger.warning("job_availability_cache_failed category=%s", type(error).__name__)
            shared = None
        accepted = _valid_probe_result(shared) if shared is not None else None
        if accepted is None:
            accepted = _probe_degraded()
        if execution_results is not None:
            execution_results[identity] = dict(accepted)
        if cache is not None and accepted.get("state") not in _STRONG_BUSINESS_STATES:
            status, strong = _best_cached(
                cache,
                job,
                cache_read_methods,
                allowed_states=_STRONG_BUSINESS_STATES,
            )
            if status == "ok" and strong is not None:
                accepted = strong
        results[identity] = accepted


def _prefer_strong_cached(
    candidates: list[Job],
    *,
    results: dict[str, dict[str, str]],
    cache: ValidationCache | None,
    cache_read_methods: list[str],
) -> None:
    if cache is None:
        return
    for job in candidates:
        identity = job.identity
        current = results.get(identity)
        if current is None:
            continue
        if current.get("state") in _STRONG_BUSINESS_STATES:
            continue
        status, strong = _best_cached(
            cache,
            job,
            cache_read_methods,
            allowed_states=_STRONG_BUSINESS_STATES,
        )
        if status == "ok" and strong is not None:
            results[identity] = strong


def _platform_supported_identities(batch: list[Job]) -> set[str]:
    if not job_platform_enabled():
        return set()
    try:
        module = importlib.import_module("career.jobs.platform_probe")
        support = getattr(module, "supported_jobs")
        selected = support(batch)
    except Exception as error:  # noqa: BLE001 - 平台能力异常时回落到通用 HTTP
        logger.warning("job_availability_platform_unavailable category=%s", type(error).__name__)
        return set()
    if not isinstance(selected, (list, tuple, set)):
        return set()
    return {item.identity for item in selected if isinstance(item, Job)}


def assess_jobs(
    jobs: list[Job],
    *,
    today: date,
    online: bool = False,
    detection_method: str = DETECTION_METHOD_STATIC_HTTP,
    force_refresh: bool = False,
    execution_results: dict[str, dict[str, str]] | None = None,
) -> dict[str, dict[str, str]]:
    """按本地→缓存→平台→通用 HTTP 顺序验证，浏览器仅在显式请求且已启用时执行。

    全部输入岗位先做本地判断与缓存读取；最多 6 个岗位限制真正执行联网探测的
    leader。平台与静态探测共享 2 秒截止时间，平台不支持的岗位由通用 HTTP 探测。
    显式浏览器使用独立 8 秒预算，不进入默认同步匹配流程。execution_results 仅
    收集本次实际执行结果，不表示缓存回退后的有效业务状态。
    """
    local_results: dict[str, dict[str, str]] = {}
    seen: set[str] = set()
    for job in jobs:
        identity = job.identity
        if identity in seen:
            continue
        seen.add(identity)
        local_results[identity] = evaluate_local(job, today=today)
    results = dict(local_results)

    if not online:
        return results

    assessment_started = time.monotonic()
    cache_candidates: list[Job] = []
    candidate_identities: list[str] = []
    link_probe_module = None
    allowed_hosts = None
    try:
        from career.jobs import link_probe as _link_probe

        link_probe_module = _link_probe
        allowed_hosts = _link_probe._allowed_hosts()
    except Exception as error:  # noqa: BLE001 - 白名单读取失败时禁止关闭岗位复检
        logger.warning(
            "job_availability_host_config_unavailable category=%s",
            type(error).__name__,
        )
    for job in jobs:
        identity = job.identity
        if identity not in results or identity in candidate_identities:
            continue
        local_state = local_results[identity]["state"]
        if local_state in _HARD_EXCLUDED_STATES:
            continue
        if job.source != JOB_RADAR_SOURCE or not _has_source_url(job):
            continue
        if local_state == "closed":
            if link_probe_module is None or allowed_hosts is None:
                continue
            try:
                if link_probe_module._check_target(job, allowed_hosts) is None:
                    continue
            except Exception:  # noqa: BLE001 - 无法确认安全目标时保持本地关闭
                continue
        cache_candidates.append(job)
        candidate_identities.append(identity)

    if not cache_candidates:
        return results

    cache: ValidationCache | None = None
    if job_check_mode() == JOB_CHECK_ONLINE:
        try:
            cache = get_validation_cache()
        except Exception as error:  # noqa: BLE001 - 缓存不可用时正常降级
            logger.warning("job_availability_cache_failed category=%s", type(error).__name__)
            cache = None

    explicit_browser = (
        detection_method == DETECTION_METHOD_BROWSER and job_browser_enabled()
    )
    cache_read_methods = list(_CACHE_READ_METHODS)
    exec_methods: dict[str, str] = {}
    cache_methods: dict[str, str] = {}
    if explicit_browser:
        for job in cache_candidates:
            exec_methods[job.identity] = DETECTION_METHOD_BROWSER
            cache_methods[job.identity] = DETECTION_METHOD_BROWSER
        budget_seconds = BROWSER_PROBE_BUDGET_SECONDS
    else:
        platform_ids = _platform_supported_identities(cache_candidates)
        for job in cache_candidates:
            if job.identity in platform_ids:
                exec_methods[job.identity] = DETECTION_METHOD_PLATFORM
                cache_methods[job.identity] = DETECTION_METHOD_PLATFORM
            else:
                exec_methods[job.identity] = DETECTION_METHOD_STATIC_HTTP
                cache_methods[job.identity] = DETECTION_METHOD_STATIC_HTTP
            if detection_method == DETECTION_METHOD_BROWSER and not job_browser_enabled():
                # 旧调用方显式指定 browser 但能力未开启：沿用其缓存命名空间，实际回退静态。
                cache_methods[job.identity] = detection_method
        budget_seconds = PROBE_BUDGET_SECONDS

    overall_deadline = assessment_started + float(budget_seconds)
    probe_jobs, leader_tokens, followers, leader_methods = _resolve_cached_or_claimed(
        cache_candidates,
        results=results,
        exec_methods=exec_methods,
        cache_methods=cache_methods,
        local_states={
            identity: local_results[identity]["state"]
            for identity in candidate_identities
        },
        cache_read_methods=cache_read_methods,
        cache=cache,
        force_refresh=force_refresh,
        max_leaders=MAX_PROBE_JOBS,
    )

    if probe_jobs:
        exec_jobs: dict[str, list[Job]] = {}
        for method in (DETECTION_METHOD_PLATFORM, DETECTION_METHOD_STATIC_HTTP, DETECTION_METHOD_BROWSER):
            group = [job for job in probe_jobs if leader_methods.get(job.identity) == method]
            if group:
                exec_jobs[method] = group
        combined: dict[str, dict[str, str]] = {}
        schedule_failed = False
        try:
            group_results = _run_probe_groups(
                exec_jobs, deadline=overall_deadline
            )
            for method_result in group_results.values():
                if isinstance(method_result, dict):
                    combined.update(method_result)
        except Exception as error:  # noqa: BLE001 - 调度异常也必须结束所有 leader
            schedule_failed = True
            logger.warning(
                "job_availability_schedule_failed category=%s",
                type(error).__name__,
            )
        try:
            _merge_probe_results(
                probe_jobs,
                combined,
                results=results,
                leader_tokens=leader_tokens,
                cache_results=not schedule_failed,
                execution_results=execution_results,
            )
        finally:
            # 正常完成后 abort 是幂等的；调度/解析中途异常时它负责释放仍在等待的 flight。
            for _key, token in leader_tokens.values():
                try:
                    token.abort()
                except Exception:  # noqa: BLE001 - 清理不能中断业务返回
                    pass

    _wait_for_followers(
        followers,
        deadline=overall_deadline,
        results=results,
        cache=cache,
        cache_read_methods=cache_read_methods,
        execution_results=execution_results,
    )
    _prefer_strong_cached(
        cache_candidates,
        results=results,
        cache=cache,
        cache_read_methods=cache_read_methods,
    )
    for identity, local_entry in local_results.items():
        if local_entry["state"] != "closed":
            continue
        current = results.get(identity)
        if current is None or current.get("state") != "open":
            results[identity] = local_entry
    return results
