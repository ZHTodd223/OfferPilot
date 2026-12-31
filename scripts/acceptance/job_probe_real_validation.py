"""Job Radar 真实岗位链接探测验证工具。

本脚本不实现替代检测器，只通过运行时观测包装调用现有的
``career.jobs.availability.assess_jobs`` 与 ``career.jobs.link_probe.probe_jobs``，
用于真实公开招聘网页的小规模验证、分域名统计、断点记录和限流停止。

安全约束：
- 仅使用现有精确域名允许名单（OFFERPILOT_JOB_HOSTS），不绕过任何链路或地址检查；
- 不保存完整网页、不输出查询参数，不携带登录态、Cookie 或用户凭据；
- 同一域名在批间按 ``--interval`` 间隔串行访问；遇到 401/403/429、登录墙或
  验证码即停止该域名剩余检测；
- 默认批大小 6 与生产 ``assess_jobs`` 的 2 秒总预算保持一致。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import socket
import ssl
import sys
import threading
import time
from collections import Counter, OrderedDict, defaultdict, deque
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from career.jobs import link_probe  # noqa: E402
from career.jobs.availability import (  # noqa: E402
    MAX_PROBE_JOBS,
    PROBE_BUDGET_SECONDS,
    assess_jobs,
)
from career.jobs.models import Job, JobStatus  # noqa: E402


# ---------------------------------------------------------------------------
# 样本解析
# ---------------------------------------------------------------------------
def _stable_sample_id(source: str, source_job_id: str) -> str:
    raw = f"{source}:{source_job_id}".encode("utf-8")
    return "S" + hashlib.sha256(raw).hexdigest()[:10]


def _read_samples(path: Path) -> list[dict[str, Any]]:
    suffix = path.suffix.lower()
    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data = data.get("samples", [])
        if not isinstance(data, list):
            raise ValueError("JSON 样本必须是数组或 {\"samples\": [...]}")
        return [item for item in data if isinstance(item, dict)]
    if suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            return [dict(row) for row in csv.DictReader(handle)]
    raise ValueError("样本文件仅支持 .json 或 .csv")


def _split_hosts(text: str) -> list[str]:
    hosts: list[str] = []
    for part in text.replace("\n", ",").replace(";", ",").split(","):
        host = part.strip().lower()
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _load_allowlist(args: argparse.Namespace) -> list[str]:
    hosts: list[str] = []
    if args.hosts:
        hosts.extend(_split_hosts(args.hosts))
    if args.hosts_file:
        hosts.extend(
            _split_hosts(Path(args.hosts_file).read_text(encoding="utf-8"))
        )
    if not hosts:
        hosts.extend(_split_hosts(os.environ.get(link_probe.ALLOWED_HOSTS_ENV, "")))
    unique: list[str] = []
    for host in hosts:
        if host not in unique and link_probe._valid_hostname(host):
            unique.append(host)
    return unique


def _parse_job(item: dict[str, Any]) -> tuple[Job, str, str, str]:
    source = str(item.get("source") or "job_radar").strip()
    source_job_id = str(item.get("source_job_id") or "").strip()
    title = str(item.get("title") or "").strip()
    company = str(item.get("company") or "").strip() or "（未知单位）"
    source_url = str(item.get("source_url") or item.get("url") or "").strip() or None
    sample_id = str(item.get("sample_id") or "").strip()
    if not sample_id:
        sample_id = _stable_sample_id(source, source_job_id)
    mode = str(item.get("mode") or "assess").strip().lower()
    if mode not in {"assess", "probe"}:
        raise ValueError(f"样本 {sample_id} mode 只能是 assess 或 probe")
    if not source_job_id or not title:
        raise ValueError(f"样本 {sample_id} 缺少 source_job_id 或 title")
    kwargs: dict[str, Any] = {
        "source": source,
        "source_job_id": source_job_id,
        "title": title,
        "company": company,
        "source_url": source_url,
    }
    status_value = str(item.get("status") or "").strip().lower()
    if status_value:
        try:
            kwargs["status"] = JobStatus(status_value)
        except ValueError:
            pass
    deadline_value = str(item.get("deadline") or "").strip()
    if deadline_value:
        kwargs["deadline"] = date.fromisoformat(deadline_value)
    job = Job(**kwargs)
    host = ""
    if source_url:
        try:
            host = (urlsplit(source_url).hostname or "").lower()
        except ValueError:
            host = ""
    return job, sample_id, host, mode


def _build_samples(
    raw_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    samples: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_items:
        job, sample_id, host, mode = _parse_job(item)
        if sample_id in seen:
            raise ValueError(f"重复的 sample_id: {sample_id}")
        seen.add(sample_id)
        samples.append(
            {
                "sample_id": sample_id,
                "job": job,
                "host": host,
                "mode": mode,
                "title": job.title,
                "company": job.company,
            }
        )
    return samples


# ---------------------------------------------------------------------------
# 运行时观测：包装真实 transport / _fetch_once / _analyze_page，只记录诊断
# ---------------------------------------------------------------------------
def _classify_transport_exception(exc: BaseException) -> str:
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and len(chain) < 8:
        chain.append(current)
        current = getattr(current, "__cause__", None) or getattr(
            current, "__context__", None
        )
    if any(
        isinstance(node, (httpx.TimeoutException, TimeoutError, socket.timeout))
        for node in chain
    ):
        return "timeout"
    if any(isinstance(node, ssl.SSLError) for node in chain):
        return "tls_error"
    for node in chain:
        name = type(node).__name__.lower()
        if "timeout" in name:
            return "timeout"
        if "ssl" in name or "certificate" in name:
            return "tls_error"
    if any(
        isinstance(
            node,
            (
                httpx.ConnectError,
                ConnectionError,
                socket.gaierror,
                socket.timeout,
                OSError,
            ),
        )
        for node in chain
    ):
        return "connect_error"
    if any(isinstance(node, link_probe._DisallowedTarget) for node in chain):
        return "disallowed"
    return "other_error"


class _BatchRecorder:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: list[dict[str, Any]] = []
        self._analyses: dict[str, dict[str, Any]] = {}

    def add_request(self, record: dict[str, Any]) -> None:
        with self._lock:
            self._requests.append(record)

    def set_analysis(self, identity: str, diagnostics: dict[str, Any]) -> None:
        with self._lock:
            self._analyses[identity] = diagnostics

    def snapshot(self, batch_elapsed_s: float) -> dict[str, Any]:
        with self._lock:
            requests = []
            for record in self._requests:
                copied = dict(record)
                if copied.get("elapsed_s") is None:
                    copied["elapsed_s"] = round(batch_elapsed_s, 4)
                    if copied.get("failure") is None and copied.get("outcome_kind") is None:
                        copied["failure"] = "timeout"
                        copied["in_flight_at_budget"] = True
                requests.append(copied)
            return {
                "requests": requests,
                "analyses": {key: dict(value) for key, value in self._analyses.items()},
            }


class _ObservedTransport(httpx.BaseTransport):
    """委托真实 _PinnedHTTPTransport，只记录状态码与异常类别。"""

    def __init__(self, inner: httpx.BaseTransport, recorder: _BatchRecorder, tls: threading.local) -> None:
        self._inner = inner
        self._recorder = recorder
        self._tls = tls

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        record = getattr(self._tls, "fetch_record", None)
        if record is not None:
            record["host"] = (request.url.host or "").lower()
            record["transport_called"] = True
        try:
            response = self._inner.handle_request(request)
        except BaseException as exc:  # noqa: BLE001 - 仅记录类别，不改变异常传播
            if record is not None:
                category = _classify_transport_exception(exc)
                if record.get("failure") is None:
                    record["failure"] = category
            raise
        if record is not None:
            record["status"] = response.status_code
            content_type = response.headers.get("content-type", "")
            record["content_type"] = (
                content_type.split(";", 1)[0].strip().lower()[:80] if content_type else ""
            )
        return response

    def close(self) -> None:
        self._inner.close()


def _inspect_page(html: str, job: Job, url: str) -> dict[str, Any]:
    """复用当前检测器的解析辅助函数计算诊断特征，不存储网页内容。"""
    doc = link_probe._parse_html(html)
    restricted = link_probe._looks_restricted(doc)
    region = link_probe._locate_target_region(doc, job, url)
    body = link_probe._find_body(doc)
    body_text_norm = link_probe._norm_phrase(link_probe._visible_text(body))
    target_title_norm = link_probe._norm_phrase(job.title)
    scripts = sum(
        1 for node in link_probe._iter_all_elements(doc) if node.tag == "script"
    )
    raw_lower = html.lower()
    has_spa_root = any(
        marker in raw_lower
        for marker in (
            'id="app"',
            "id='app'",
            'id="root"',
            "id='root'",
            "__next_data__",
            "__nuxt__",
            "window.__initial_state__",
            "window.__inital_state__",
        )
    )
    visible_len = len(body_text_norm)
    target_in_visible = bool(target_title_norm) and target_title_norm in body_text_norm
    raw_norm = link_probe._norm_phrase(html)
    target_in_raw = bool(target_title_norm) and target_title_norm in raw_norm
    likely_dynamic_shell = (
        not restricted
        and region is None
        and visible_len < 400
        and (scripts > 0 or has_spa_root)
    )
    return {
        "restricted_content": bool(restricted),
        "region_found": region is not None,
        "visible_text_len": visible_len,
        "script_count": scripts,
        "has_spa_root": bool(has_spa_root),
        "target_title_in_visible_text": target_in_visible,
        "target_title_in_raw_html": target_in_raw,
        "likely_dynamic_shell": bool(likely_dynamic_shell),
    }


def _run_instrumented_batch(
    batch: list[dict[str, Any]],
    *,
    mode: str,
    today: date,
    allowlist: list[str],
) -> tuple[dict[str, dict[str, str]], dict[str, Any]]:
    recorder = _BatchRecorder()
    tls = threading.local()
    original_fetch = link_probe._fetch_once
    original_build = link_probe._build_transport
    original_analyze = link_probe._analyze_page

    def wrapped_fetch(url: str, timeout_s: float, *, deadline: float | None = None):
        host = ""
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            host = ""
        record: dict[str, Any] = {
            "host": host,
            "started_at": time.monotonic(),
            "status": None,
            "content_type": None,
            "failure": None,
            "outcome_kind": None,
            "elapsed_s": None,
            "transport_called": False,
        }
        tls.fetch_record = record
        recorder.add_request(record)
        started = time.monotonic()
        try:
            outcome = original_fetch(url, timeout_s, deadline=deadline)
            record["outcome_kind"] = outcome.kind
            if outcome.kind == "disallowed":
                record["failure"] = "disallowed"
            elif outcome.kind == "error" and record.get("failure") is None:
                if record.get("status") is None:
                    elapsed = time.monotonic() - started
                    record["failure"] = (
                        "timeout" if elapsed >= min(timeout_s, 2.0) * 0.8 else "connect_error"
                    )
                elif record.get("status") is not None:
                    elapsed = time.monotonic() - started
                    record["failure"] = (
                        "timeout" if elapsed >= min(timeout_s, 2.0) * 0.8 else "read_error"
                    )
            return outcome
        finally:
            record["elapsed_s"] = round(time.monotonic() - started, 4)
            tls.fetch_record = None

    def wrapped_build() -> httpx.BaseTransport:
        inner = original_build()
        return _ObservedTransport(inner, recorder, tls)

    def wrapped_analyze(job: Job, url: str, html: str) -> dict[str, str]:
        result = original_analyze(job, url, html)
        try:
            diagnostics = _inspect_page(html, job, url)
        except Exception:  # noqa: BLE001 - 诊断失败不影响真实检测结果
            diagnostics = {"diagnostic_error": True}
        diagnostics["detector_result"] = dict(result)
        recorder.set_analysis(job.identity, diagnostics)
        return result

    jobs = [sample["job"] for sample in batch]
    started = time.monotonic()
    patchers = [
        _patch_attr(link_probe, "_fetch_once", wrapped_fetch),
        _patch_attr(link_probe, "_build_transport", wrapped_build),
        _patch_attr(link_probe, "_analyze_page", wrapped_analyze),
    ]
    try:
        for patcher in patchers:
            patcher.start()
        if mode == "probe":
            results = link_probe.probe_jobs(jobs, budget_s=PROBE_BUDGET_SECONDS)
        else:
            results = assess_jobs(jobs, today=today, online=True)
    finally:
        for patcher in reversed(patchers):
            patcher.stop()
        batch_elapsed = time.monotonic() - started
    if not isinstance(results, dict):
        results = {}
    snapshot = recorder.snapshot(batch_elapsed)
    snapshot["batch_elapsed_s"] = round(batch_elapsed, 4)
    snapshot["allowlist"] = list(allowlist)
    snapshot["mode"] = mode
    return results, snapshot


class _patch_attr:
    """轻量上下文补丁，避免在热路径反复创建 MagicMock。"""

    def __init__(self, target: Any, name: str, value: Any) -> None:
        self._target = target
        self._name = name
        self._value = value
        self._original: Any = None

    def start(self) -> None:
        self._original = getattr(self._target, self._name)
        setattr(self._target, self._name, self._value)

    def stop(self) -> None:
        setattr(self._target, self._name, self._original)


# ---------------------------------------------------------------------------
# 样本结果组装、限流停止与统计
# ---------------------------------------------------------------------------
def _failure_category(entry: dict[str, Any]) -> str:
    failure = entry.get("failure")
    if failure in {"timeout", "tls_error", "connect_error", "read_error", "disallowed", "other_error"}:
        return failure
    status = entry.get("http_status")
    if status is not None:
        if 200 <= status < 300:
            return "ok"
        if 300 <= status < 400:
            return "redirect"
        if status in (401, 403, 429):
            return "restricted_status"
    if entry.get("outcome_kind") == "error":
        return "other_error"
    return "ok" if status is not None else "no_request"


def _stop_reason(result: dict[str, str], entry: dict[str, Any]) -> str | None:
    status = entry.get("http_status")
    diagnostics = entry.get("diagnostics") or {}
    if status == 429:
        return "http_429"
    if status in (401, 403):
        return f"http_{status}"
    if result.get("reason") == "restricted":
        if diagnostics.get("restricted_content"):
            return "login_or_captcha"
        return "restricted"
    if diagnostics.get("restricted_content"):
        return "login_or_captcha"
    return None


def _append_checkpoint(path: Path, entry: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _load_checkpoint(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict) and item.get("sample_id"):
            entries.append(item)
    return entries


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return round(ordered[index], 4)


def compute_stats(entries: list[dict[str, Any]]) -> dict[str, Any]:
    by_domain: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entry in entries:
        by_domain[str(entry.get("domain") or "")].append(entry)

    def summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
        status_counts: Counter[str] = Counter()
        failure_counts: Counter[str] = Counter()
        request_elapsed: list[float] = []
        batch_elapsed: dict[str, float] = {}
        sample_count = len(items)
        request_count = 0
        closed_count = 0
        dynamic_shell_count = 0
        login_captcha_count = 0
        target_not_identified_count = 0
        safety_restricted_count = 0
        budget_skipped_count = 0
        domain_stopped_count = 0
        local_excluded_count = 0
        probe_attempted = 0
        completed = 0
        probe_error_count = 0
        unverified_count = 0
        status_404 = 0
        status_410 = 0
        status_403 = 0
        status_429 = 0
        status_200 = 0
        normal_access = 0
        redirect_count = 0
        timeout_count = 0
        tls_anomaly_count = 0
        oversized_count = 0
        outcome_counts: Counter[str] = Counter()
        for entry in items:
            result = entry.get("result") or {}
            reason = result.get("reason")
            diag = entry.get("diagnostics") or {}
            if entry.get("outcome_kind"):
                outcome = str(entry.get("outcome_kind"))
            elif not entry.get("request_started"):
                outcome = "no_request"
            elif entry.get("failure") == "timeout":
                outcome = "in_flight_timeout"
            else:
                outcome = "other_no_outcome"
            outcome_counts[outcome] += 1
            if entry.get("outcome_kind") == "too_large":
                oversized_count += 1
            if entry.get("domain_stopped"):
                domain_stopped_count += 1
            if entry.get("local_excluded") or reason in {
                "source_closed",
                "deadline_passed",
                "no_url",
            }:
                local_excluded_count += 1
            if entry.get("request_started"):
                request_count += 1
            status = entry.get("http_status")
            if status is not None:
                status_counts[str(status)] += 1
                if status == 200:
                    status_200 += 1
                if status == 404:
                    status_404 += 1
                if status == 410:
                    status_410 += 1
                if status == 403:
                    status_403 += 1
                if status == 429:
                    status_429 += 1
                if 200 <= status < 300:
                    normal_access += 1
                elif 300 <= status < 400:
                    redirect_count += 1
            failure = _failure_category(entry)
            failure_counts[failure] += 1
            if failure == "timeout":
                timeout_count += 1
            if failure == "tls_error":
                tls_anomaly_count += 1
            elapsed = entry.get("request_elapsed_s")
            if isinstance(elapsed, (int, float)):
                request_elapsed.append(float(elapsed))
            batch_id = entry.get("batch_id")
            batch_value = entry.get("batch_elapsed_s")
            if batch_id and isinstance(batch_value, (int, float)):
                batch_elapsed[str(batch_id)] = float(batch_value)
            if reason == "page_closed" and result.get("state") == "closed":
                closed_count += 1
            if diag.get("likely_dynamic_shell"):
                dynamic_shell_count += 1
            if diag.get("restricted_content") or (
                reason == "restricted" and (status is None or 200 <= status < 300)
            ):
                login_captcha_count += 1
            if reason == "unverified":
                unverified_count += 1
                if (
                    diag
                    and not diag.get("region_found")
                    and not diag.get("likely_dynamic_shell")
                    and not diag.get("restricted_content")
                ):
                    target_not_identified_count += 1
            if reason == "skipped" and not entry.get("request_started"):
                if entry.get("domain_stopped"):
                    pass
                elif entry.get("security_eligible") is False:
                    safety_restricted_count += 1
                else:
                    budget_skipped_count += 1
            if entry.get("security_eligible") and not entry.get("local_excluded"):
                if entry.get("domain_stopped") or reason in {
                    "source_closed",
                    "deadline_passed",
                    "no_url",
                }:
                    continue
                probe_attempted += 1
                if reason == "probe_error":
                    probe_error_count += 1
                elif reason == "skipped":
                    pass
                else:
                    completed += 1
        completion_rate = round(completed / probe_attempted, 4) if probe_attempted else 0.0
        skipped_ratio = round(budget_skipped_count / probe_attempted, 4) if probe_attempted else 0.0
        probe_error_ratio = round(probe_error_count / probe_attempted, 4) if probe_attempted else 0.0
        request_total = round(sum(request_elapsed), 4)
        return {
            "samples": sample_count,
            "actual_requests": request_count,
            "status_distribution": dict(sorted(status_counts.items())),
            "http_200": status_200,
            "http_404": status_404,
            "http_410": status_410,
            "http_403": status_403,
            "http_429": status_429,
            "normal_access": normal_access,
            "redirect": redirect_count,
            "timeout": timeout_count,
            "tls_anomaly": tls_anomaly_count,
            "failure_categories": dict(sorted(failure_counts.items())),
            "outcome_kinds": dict(sorted(outcome_counts.items())),
            "oversized_page": oversized_count,
            "closed_detected": closed_count,
            "dynamic_js_shell": dynamic_shell_count,
            "login_or_captcha": login_captcha_count,
            "target_not_identified": target_not_identified_count,
            "unverified": unverified_count,
            "safety_or_allowlist_restricted": safety_restricted_count,
            "budget_skipped": budget_skipped_count,
            "domain_stopped": domain_stopped_count,
            "local_rules_excluded": local_excluded_count,
            "probe_attempted": probe_attempted,
            "completed": completed,
            "probe_error": probe_error_count,
            "completion_rate": completion_rate,
            "skipped_ratio": skipped_ratio,
            "probe_error_ratio": probe_error_ratio,
            "request_total_s": request_total,
            "request_avg_s": round(request_total / len(request_elapsed), 4) if request_elapsed else None,
            "request_p95_s": _p95(request_elapsed),
            "batch_total_s": round(sum(batch_elapsed.values()), 4),
            "batch_avg_s": round(sum(batch_elapsed.values()) / len(batch_elapsed), 4)
            if batch_elapsed
            else None,
            "batch_p95_s": _p95(list(batch_elapsed.values())),
        }

    domains = {domain: summarize(items) for domain, items in sorted(by_domain.items())}
    overall = summarize(entries)
    return {"overall": overall, "domains": domains}


def _print_summary(stats: dict[str, Any]) -> None:
    overall = stats["overall"]
    print(
        "OVERALL samples={samples} requests={actual_requests} completed={completed} "
        "completion_rate={completion_rate} skipped_ratio={skipped_ratio} "
        "probe_error_ratio={probe_error_ratio} closed={closed_detected} "
        "unverified={unverified} safety_restricted={safety_or_allowlist_restricted} "
        "domain_stopped={domain_stopped} avg_s={request_avg_s} p95_s={request_p95_s}".format(
            **overall
        )
    )
    print(
        "DOMAIN\tsamples\treq\t200\t404\t410\t403\t429\ttimeout\ttls\tclosed\tjs_shell\t"
        "login_captcha\tnot_identified\tunverified\tsafety\tbudget_skipped\tcompletion"
    )
    for domain, item in stats["domains"].items():
        print(
            "\t".join(
                str(value)
                for value in (
                    domain,
                    item["samples"],
                    item["actual_requests"],
                    item["http_200"],
                    item["http_404"],
                    item["http_410"],
                    item["http_403"],
                    item["http_429"],
                    item["timeout"],
                    item["tls_anomaly"],
                    item["closed_detected"],
                    item["dynamic_js_shell"],
                    item["login_or_captcha"],
                    item["target_not_identified"],
                    item["unverified"],
                    item["safety_or_allowlist_restricted"],
                    item["budget_skipped"],
                    item["completion_rate"],
                )
            )
        )


# ---------------------------------------------------------------------------
# 调度与入口
# ---------------------------------------------------------------------------
def _drain_stopped_queue(
    host_queue: deque[dict[str, Any]],
    *,
    sample_host: str,
    stop_reason: str,
    checkpoint: Path,
    entries: list[dict[str, Any]],
    today: date,
) -> None:
    while host_queue:
        sample = host_queue.popleft()
        job = sample["job"]
        result = {
            "state": "unknown",
            "link": "unchecked",
            "reason": "skipped",
        }
        entry = {
            "sample_id": sample["sample_id"],
            "domain": sample_host,
            "host": sample_host,
            "mode": sample["mode"],
            "result": result,
            "http_status": None,
            "content_type": None,
            "failure": "domain_stopped",
            "outcome_kind": "domain_stopped",
            "request_started": False,
            "request_elapsed_s": None,
            "batch_elapsed_s": None,
            "batch_id": None,
            "budget_s": PROBE_BUDGET_SECONDS,
            "diagnostics": {},
            "domain_stopped": True,
            "domain_stop_reason": stop_reason,
            "security_eligible": bool(
                link_probe._check_target(job, frozenset(_ACTIVE_ALLOWLIST))
            ),
            "local_excluded": False,
            "timestamp": _now_iso(),
        }
        _append_checkpoint(checkpoint, entry)
        entries.append(entry)


_ACTIVE_ALLOWLIST: list[str] = []


def run(args: argparse.Namespace) -> int:
    if args.stats_only:
        entries = _load_checkpoint(Path(args.checkpoint))
        stats = compute_stats(entries)
        if args.stats_out:
            stats_path = Path(args.stats_out)
            stats_path.parent.mkdir(parents=True, exist_ok=True)
            stats_path.write_text(
                json.dumps(stats, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        _print_summary(stats)
        return 0
    raw_samples = _read_samples(Path(args.samples))
    samples = _build_samples(raw_samples)
    if args.max_samples and args.max_samples > 0:
        samples = samples[: args.max_samples]
    allowlist = _load_allowlist(args)
    if args.require_allowlist and not allowlist:
        print("拒绝运行：允许名单为空", file=sys.stderr)
        return 2
    global _ACTIVE_ALLOWLIST
    _ACTIVE_ALLOWLIST = list(allowlist)
    os.environ[link_probe.ALLOWED_HOSTS_ENV] = ",".join(allowlist)
    checkpoint = Path(args.checkpoint)
    done_entries = _load_checkpoint(checkpoint)
    done_ids = {str(item.get("sample_id")) for item in done_entries}
    entries = list(done_entries)
    if args.max_samples and args.max_samples > 0:
        sample_ids = {sample["sample_id"] for sample in samples}
        entries = [entry for entry in entries if entry.get("sample_id") in sample_ids]
        done_ids &= sample_ids
    pending_samples = [sample for sample in samples if sample["sample_id"] not in done_ids]
    today = date.fromisoformat(args.today) if args.today else date.today()
    batch_size = max(1, min(int(args.batch_size), MAX_PROBE_JOBS))
    interval = max(0.0, float(args.interval))

    queues: "OrderedDict[tuple[str, str], deque[dict[str, Any]]]" = OrderedDict()
    for sample in pending_samples:
        key = (sample["mode"], sample["host"])
        queues.setdefault(key, deque()).append(sample)

    stopped: dict[tuple[str, str], str] = {}
    cooldown: dict[tuple[str, str], float] = defaultdict(float)
    batch_seq = 0
    run_tag = datetime.now().strftime("%Y%m%d%H%M%S") + f"-{os.getpid()}"
    while queues:
        # 清理空队列与已停止域名剩余样本
        for key in list(queues.keys()):
            host_queue = queues.get(key)
            if host_queue is None:
                continue
            if not host_queue:
                queues.pop(key, None)
                continue
            if key in stopped:
                mode, host = key
                _drain_stopped_queue(
                    host_queue,
                    sample_host=host,
                    stop_reason=stopped[key],
                    checkpoint=checkpoint,
                    entries=entries,
                    today=today,
                )
                queues.pop(key, None)
        if not queues:
            break
        now = time.monotonic()
        eligible_keys = [
            key
            for key, host_queue in queues.items()
            if host_queue and cooldown.get(key, 0.0) <= now
        ]
        if not eligible_keys:
            wait_until = min(
                cooldown.get(key, 0.0)
                for key, host_queue in queues.items()
                if host_queue
            )
            sleep_for = max(0.0, min(wait_until - now, 5.0))
            if sleep_for <= 0.01:
                sleep_for = 0.05
            time.sleep(sleep_for)
            continue
        # 一次批次中每个域名最多取一条，且同一模式内组织，保持同域串行与间隔。
        selected_keys: list[tuple[str, str]] = []
        selected_mode = None
        for key in eligible_keys:
            if len(selected_keys) >= batch_size:
                break
            if selected_mode is None:
                selected_mode = key[0]
            if key[0] != selected_mode:
                continue
            selected_keys.append(key)
        if not selected_keys:
            time.sleep(0.05)
            continue
        batch = []
        for key in selected_keys:
            batch.append(queues[key].popleft())
        batch_seq += 1
        batch_id = f"B{args.stage}-{run_tag}-{batch_seq}"
        results, snapshot = _run_instrumented_batch(
            batch,
            mode=selected_mode or "assess",
            today=today,
            allowlist=allowlist,
        )
        requests_by_host: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in snapshot["requests"]:
            requests_by_host[str(record.get("host") or "").lower()].append(record)
        for sample in batch:
            identity = sample["job"].identity
            result = results.get(
                identity,
                {"state": "unknown", "link": "error", "reason": "probe_error"},
            )
            host_records = requests_by_host.get(sample["host"], [])
            record = host_records[0] if host_records else None
            if record is None:
                request_started = False
                http_status = None
                content_type = None
                transport_called = False
                failure = (
                    "local_excluded"
                    if result.get("reason") in {"source_closed", "deadline_passed", "no_url"}
                    else (
                        "skipped"
                        if result.get("reason") == "skipped"
                        else ("timeout" if result.get("reason") == "probe_error" else "no_request")
                    )
                )
                outcome_kind = None
                elapsed = None
            else:
                transport_called = bool(record.get("transport_called"))
                request_started = outcome_kind_is_request(record)
                http_status = record.get("status")
                content_type = record.get("content_type")
                failure = record.get("failure") or _failure_category(
                    {"http_status": http_status, "outcome_kind": record.get("outcome_kind")}
                )
                outcome_kind = record.get("outcome_kind")
                elapsed = record.get("elapsed_s")
            diagnostics = snapshot["analyses"].get(identity) or {}
            security_eligible = bool(
                link_probe._check_target(sample["job"], frozenset(allowlist))
            )
            local_excluded = result.get("reason") in {
                "source_closed",
                "deadline_passed",
                "no_url",
            }
            entry = {
                "sample_id": sample["sample_id"],
                "domain": sample["host"],
                "host": sample["host"],
                "mode": selected_mode,
                "result": result,
                "http_status": http_status,
                "content_type": content_type,
                "failure": failure,
                "outcome_kind": outcome_kind,
                "request_started": request_started,
                "transport_called": transport_called,
                "request_elapsed_s": elapsed,
                "batch_elapsed_s": snapshot["batch_elapsed_s"],
                "batch_id": batch_id,
                "budget_s": PROBE_BUDGET_SECONDS,
                "diagnostics": diagnostics,
                "domain_stopped": False,
                "security_eligible": security_eligible,
                "local_excluded": local_excluded,
                "timestamp": _now_iso(),
            }
            # 判定是否停止该域名
            stop_reason = _stop_reason(result, entry)
            _append_checkpoint(checkpoint, entry)
            entries.append(entry)
            key = (selected_mode or "assess", sample["host"])
            if request_started:
                cooldown[key] = time.monotonic() + interval
            if stop_reason and key not in stopped:
                stopped[key] = stop_reason
        # 被停止域名的剩余队列在下一轮开始时落盘为 domain_stopped

    stats = compute_stats(entries)
    if args.stats_out:
        stats_path = Path(args.stats_out)
        stats_path.parent.mkdir(parents=True, exist_ok=True)
        stats_path.write_text(
            json.dumps(stats, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    _print_summary(stats)
    return 0


def outcome_kind_is_request(record: dict[str, Any]) -> bool:
    if not record.get("transport_called"):
        return False
    if record.get("outcome_kind") == "disallowed":
        return False
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Job Radar 真实网页探测验证工具")
    parser.add_argument("--samples", required=True, help="JSON/CSV 样本路径")
    parser.add_argument("--hosts", default="", help="英文逗号分隔的精确允许主机名")
    parser.add_argument("--hosts-file", default="", help="允许主机名文件（换行/逗号分隔）")
    parser.add_argument("--require-allowlist", action="store_true", default=True)
    parser.add_argument("--checkpoint", required=True, help="JSONL 断点文件")
    parser.add_argument("--stats-out", default="", help="汇总 JSON 输出路径")
    parser.add_argument("--today", default="", help="assess_jobs 使用的参照日 YYYY-MM-DD")
    parser.add_argument("--batch-size", type=int, default=MAX_PROBE_JOBS)
    parser.add_argument("--interval", type=float, default=2.0, help="同域名批间最小间隔秒数")
    parser.add_argument("--max-samples", type=int, default=0)
    parser.add_argument("--stage", default="pilot", help="批次前缀，便于区分阶段")
    parser.add_argument(
        "--stats-only",
        action="store_true",
        help="仅从断点文件重算统计，不发请求",
    )
    return parser


if __name__ == "__main__":
    raise SystemExit(run(build_parser().parse_args()))
