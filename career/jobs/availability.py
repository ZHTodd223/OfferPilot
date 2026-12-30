"""岗位可用性的本地规则与批量网页验证调度。

本地只使用统一 Job 已携带的结构化状态和明确截止日期，不读取数据库、不解析
自由文本、不依赖本机日期。联网验证仅针对 Job Radar 且存在原始链接的未排除
岗位，由 link_probe 批量处理；只合并本批合法身份的结果。
"""
from __future__ import annotations

import importlib
import logging
from datetime import date

from career.jobs.models import Job, JobStatus

logger = logging.getLogger(__name__)

JOB_RADAR_SOURCE = "job_radar"
MAX_PROBE_JOBS = 6
PROBE_BUDGET_SECONDS = 2.0

_EXCLUDED_STATES = frozenset({"closed", "expired"})
_ALLOWED_STATES = frozenset({"closed", "expired", "suspect", "unknown"})
_ALLOWED_LINKS = frozenset({"missing", "unchecked", "reachable", "broken", "restricted", "error"})
_PROBE_REASONS = frozenset(
    {"page_closed", "http_404", "http_410", "restricted", "unverified", "probe_error", "skipped"}
)
_UNKNOWN_PROBE_COMBINATIONS = frozenset(
    {
        ("restricted", "restricted"),
        ("reachable", "unverified"),
        ("error", "probe_error"),
        ("unchecked", "skipped"),
    }
)


def _has_source_url(job: Job) -> bool:
    return isinstance(job.source_url, str) and bool(job.source_url.strip())


def _result(state: str, link: str, reason: str) -> dict[str, str]:
    return {"state": state, "link": link, "reason": reason}


def evaluate_local(job: Job, *, today: date) -> dict[str, str]:
    """只按来源结构化状态和明确截止日期给出本地结论，不修改 Job。"""
    link = "unchecked" if _has_source_url(job) else "missing"
    if job.status == JobStatus.CLOSED:
        return _result("closed", link, "source_closed")
    if job.status == JobStatus.EXPIRED or (job.deadline is not None and job.deadline < today):
        # 截止日当天仍保留，只有明确早于 today 才算过期。
        return _result("expired", link, "deadline_passed")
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


def _call_probe(batch: list[Job]) -> dict | None:
    """在外部验证边界导入并调用 B；异常只记录类别，不泄露链接或堆栈。"""
    try:
        link_probe = importlib.import_module("career.jobs.link_probe")
        probe_jobs = getattr(link_probe, "probe_jobs")
        probed = probe_jobs(batch, budget_s=PROBE_BUDGET_SECONDS)
    except Exception as error:  # noqa: BLE001 - 外部验证失败必须降级而不是中断调用方
        logger.warning("job_availability_probe_failed category=%s", type(error).__name__)
        return None
    if not isinstance(probed, dict):
        logger.warning("job_availability_probe_result category=invalid_batch_type")
        return None
    return probed


def assess_jobs(
    jobs: list[Job],
    *,
    today: date,
    online: bool = False,
) -> dict[str, dict[str, str]]:
    """先本地评估全部岗位，联网时一次批量验证最多 6 个合格的 Job Radar 岗位。"""
    results: dict[str, dict[str, str]] = {}
    seen: set[str] = set()
    for job in jobs:
        identity = job.identity
        if identity in seen:
            continue
        seen.add(identity)
        results[identity] = evaluate_local(job, today=today)

    if not online:
        return results

    batch: list[Job] = []
    batch_identities: list[str] = []
    for job in jobs:
        if len(batch) >= MAX_PROBE_JOBS:
            break
        identity = job.identity
        if identity not in results or identity in batch_identities:
            continue
        if results[identity]["state"] in _EXCLUDED_STATES:
            continue
        if job.source != JOB_RADAR_SOURCE or not _has_source_url(job):
            continue
        batch.append(job)
        batch_identities.append(identity)

    if not batch:
        return results

    probed = _call_probe(batch)
    if probed is None:
        for identity in batch_identities:
            results[identity] = _probe_degraded()
        return results

    batch_set = set(batch_identities)
    extra = set(probed) - batch_set
    if extra:
        logger.warning("job_availability_probe_result category=unexpected_identities count=%d", len(extra))

    for identity in batch_identities:
        if identity not in probed:
            logger.warning("job_availability_probe_result category=missing identity=%s", identity)
            results[identity] = _probe_degraded()
            continue
        accepted = _valid_probe_result(probed[identity])
        if accepted is None:
            logger.warning("job_availability_probe_result category=invalid identity=%s", identity)
            results[identity] = _probe_degraded()
            continue
        results[identity] = accepted
    return results
