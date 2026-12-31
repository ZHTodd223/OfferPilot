"""岗位网页验证结果的轻量级进程内 TTL 缓存。

只保存固定短码结果（state/link/reason），不保存原始 HTML、岗位正文、用户简历
或个人信息。缓存键同时包含来源、来源岗位 ID、目标链接、岗位相关内容指纹、
检测方式与规则版本，避免不同来源、子岗位或检测方式串用结果。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Callable, Mapping

from career.jobs.models import Job

logger = logging.getLogger(__name__)

DEFAULT_CAPACITY = 2000
CACHE_RULE_VERSION = "job-validation-v2"
DETECTION_METHOD_STATIC_HTTP = "static_http"
DETECTION_METHOD_BROWSER = "browser"
DETECTION_METHOD_PLATFORM = "platform"

TTL_PAGE_CLOSED = 6 * 60 * 60
TTL_HTTP_GONE = 30 * 60
TTL_NETWORK_ERROR = 5 * 60
TTL_UNDECIDABLE = 15 * 60
TTL_SOURCE_OPEN = 10 * 60

_EVIDENCE_STRENGTH = {
    "closed": 4,
    "open": 3,
    "suspect": 2,
    "unknown": 1,
}


def probe_result_strength(result: Mapping[str, str] | None) -> int:
    """返回结果证据强度；未知结构按 0 处理，供缓存读写保留强证据。"""
    if not isinstance(result, Mapping):
        return 0
    return _EVIDENCE_STRENGTH.get(str(result.get("state") or ""), 0)


def is_conclusive_probe_result(result: Mapping[str, str] | None) -> bool:
    """明确结论（关闭/来源开放/链接异常）可跨探测方法复用，弱提示不可阻断其他方法。"""
    if not isinstance(result, Mapping):
        return False
    return result.get("state") in {"closed", "open", "suspect"}


@dataclass(frozen=True)
class ValidationCacheKey:
    """缓存键：身份、链接、内容、检测方式与规则版本缺一不可。"""

    source: str
    source_job_id: str
    target_url: str
    content_fingerprint: str
    detection_method: str
    rule_version: str


def _enum_value(value: object) -> object:
    return getattr(value, "value", value)


def job_content_fingerprint(job: Job) -> str:
    """计算岗位相关内容的稳定摘要；不保存正文原文。"""
    payload = {
        "title": job.title,
        "company": job.company,
        "cities": list(job.cities),
        "recruit_types": [_enum_value(item) for item in job.recruit_types],
        "recruit_labels": list(job.recruit_labels),
        "description": job.description,
        "requirements": job.requirements,
        "degree_min": job.degree_min,
        "grad_year": job.grad_year,
        "deadline": job.deadline.isoformat() if job.deadline is not None else None,
        "validity_note": job.validity_note,
    }
    serialized = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def make_validation_cache_key(
    job: Job,
    *,
    detection_method: str = DETECTION_METHOD_STATIC_HTTP,
    rule_version: str = CACHE_RULE_VERSION,
) -> ValidationCacheKey:
    target_url = job.source_url.strip() if isinstance(job.source_url, str) else ""
    method = str(detection_method or "").strip() or DETECTION_METHOD_STATIC_HTTP
    version = str(rule_version or "").strip() or CACHE_RULE_VERSION
    return ValidationCacheKey(
        source=job.source,
        source_job_id=job.source_job_id,
        target_url=target_url,
        content_fingerprint=job_content_fingerprint(job),
        detection_method=method,
        rule_version=version,
    )


def ttl_for_probe_result(result: Mapping[str, str]) -> int:
    """按探测结果确定缓存秒数；skipped 与未知组合不缓存。"""
    if not isinstance(result, Mapping):
        return 0
    state = result.get("state")
    reason = result.get("reason")
    if reason == "skipped":
        return 0
    if state == "closed" and reason == "page_closed":
        return TTL_PAGE_CLOSED
    if state == "open" and reason == "source_open":
        return TTL_SOURCE_OPEN
    if state == "suspect" and reason in {"http_404", "http_410"}:
        return TTL_HTTP_GONE
    if state == "unknown" and reason == "probe_error":
        return TTL_NETWORK_ERROR
    if state == "unknown" and reason in {"unverified", "restricted"}:
        return TTL_UNDECIDABLE
    return 0


@dataclass
class _Entry:
    value: dict[str, str]
    expires_at: float


@dataclass
class _Flight:
    result: dict[str, str] | None = None
    event: threading.Event = field(default_factory=threading.Event)


class FlightToken:
    """同一缓存键的并发验证凭证：leader 执行验证，follower 等待结果。"""

    def __init__(
        self,
        cache: "ValidationCache",
        key: ValidationCacheKey,
        flight: _Flight,
        *,
        leader: bool,
    ) -> None:
        self._cache = cache
        self._key = key
        self._flight = flight
        self.leader = leader

    def wait(self, timeout: float | None = None) -> dict[str, str] | None:
        if not self._flight.event.wait(timeout):
            return None
        if self._flight.result is None:
            return None
        return dict(self._flight.result)

    def finish(
        self, value: Mapping[str, str] | None, ttl_seconds: float
    ) -> dict[str, str] | None:
        if not self.leader:
            return None
        return self._cache._finish(self._key, self._flight, value, ttl_seconds)


class ValidationCache:
    """线程安全的进程内 LRU + TTL 缓存，并为相同键提供并发去重。"""

    def __init__(
        self,
        *,
        capacity: int = DEFAULT_CAPACITY,
        clock: Callable[[], float] = time.monotonic,
        enabled: bool = True,
    ) -> None:
        if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity <= 0:
            raise ValueError("capacity must be a positive integer")
        self._capacity = capacity
        self._clock = clock
        self.enabled = bool(enabled)
        self._lock = threading.RLock()
        self._entries: OrderedDict[ValidationCacheKey, _Entry] = OrderedDict()
        self._inflight: dict[ValidationCacheKey, _Flight] = {}

    def _purge_expired_locked(self, now: float) -> None:
        expired = [key for key, entry in self._entries.items() if entry.expires_at <= now]
        for key in expired:
            del self._entries[key]

    def _get_locked(self, key: ValidationCacheKey) -> dict[str, str] | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry.expires_at <= self._clock():
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return dict(entry.value)

    def get(self, key: ValidationCacheKey) -> dict[str, str] | None:
        if not self.enabled:
            return None
        with self._lock:
            return self._get_locked(key)

    def set(
        self,
        key: ValidationCacheKey,
        value: Mapping[str, str],
        ttl_seconds: float,
    ) -> None:
        if not self.enabled:
            return
        if not isinstance(value, Mapping):
            return
        if (
            not isinstance(ttl_seconds, (int, float))
            or isinstance(ttl_seconds, bool)
            or not math.isfinite(float(ttl_seconds))
            or ttl_seconds <= 0
        ):
            return
        stored = dict(value)
        with self._lock:
            now = self._clock()
            if len(self._entries) >= self._capacity:
                self._purge_expired_locked(now)
            if key in self._entries:
                del self._entries[key]
            self._entries[key] = _Entry(stored, now + float(ttl_seconds))
            while len(self._entries) > self._capacity:
                self._entries.popitem(last=False)

    def discard(self, key: ValidationCacheKey) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def acquire(
        self, key: ValidationCacheKey, *, ignore_cached: bool = False
    ) -> tuple[dict[str, str] | None, FlightToken | None]:
        """返回 (缓存命中, 并发凭证)；ignore_cached 用于用户主动重新验证。"""
        if not self.enabled:
            return None, None
        with self._lock:
            if not ignore_cached:
                cached = self._get_locked(key)
                if cached is not None:
                    return cached, None
            existing = self._inflight.get(key)
            if existing is not None:
                return None, FlightToken(self, key, existing, leader=False)
            flight = _Flight()
            self._inflight[key] = flight
            return None, FlightToken(self, key, flight, leader=True)

    def _finish(
        self,
        key: ValidationCacheKey,
        flight: _Flight,
        value: Mapping[str, str] | None,
        ttl_seconds: float,
    ) -> dict[str, str] | None:
        with self._lock:
            if self._inflight.get(key) is not flight:
                return None
            result = dict(value) if isinstance(value, Mapping) else None
            existing = self._get_locked(key)
            if (
                result is not None
                and existing is not None
                and probe_result_strength(existing) > probe_result_strength(result)
            ):
                # 仍在有效期内的强证据优先，弱结果只唤醒等待者，不覆盖缓存。
                result = existing
                store = False
            else:
                store = result is not None
            flight.result = result
            self._inflight.pop(key, None)
            try:
                if result is not None and store:
                    self.set(key, result, ttl_seconds)
            except Exception as error:  # noqa: BLE001 - 缓存写入失败不能影响验证结果
                logger.warning(
                    "validation_cache_store_failed category=%s", type(error).__name__
                )
            finally:
                flight.event.set()
            return dict(result) if result is not None else None

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            self._purge_expired_locked(self._clock())
            return len(self._entries)
