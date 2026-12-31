"""岗位验证缓存与统一配置测试。

全部使用合成 Job、测试替身与本地临时配置文件；不访问网络、数据库或真实模型。
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from unittest.mock import patch

from career.agent_tools import job_tools
from career.jobs import (
    availability,
    browser_probe,
    exploration_service,
    link_probe,
    platform_probe,
    validation_cache,
)
from career.jobs.models import Job, JobStatus, RecruitType
from career.jobs.validation_cache import (
    CACHE_RULE_VERSION,
    DETECTION_METHOD_BROWSER,
    DETECTION_METHOD_PLATFORM,
    DETECTION_METHOD_STATIC_HTTP,
    TTL_HTTP_GONE,
    TTL_NETWORK_ERROR,
    TTL_PAGE_CLOSED,
    TTL_SOURCE_OPEN,
    TTL_UNDECIDABLE,
    ValidationCache,
    job_content_fingerprint,
    make_validation_cache_key,
    ttl_for_probe_result,
)

TODAY = date(2026, 12, 30)
HOST = "radar.example.invalid"
CONFIG_ENV_KEYS = (
    "OFFERPILOT_JOB_CHECK",
    "OFFERPILOT_JOB_BROWSER_ENABLED",
    "OFFERPILOT_JOB_PLATFORM_ENABLED",
    "OFFERPILOT_JOB_HOSTS",
    "OFFERPILOT_JOB_HOSTS_FILE",
)
PAGE_CLOSED = {"state": "closed", "link": "reachable", "reason": "page_closed"}
OPEN = {"state": "open", "link": "reachable", "reason": "source_open"}
UNVERIFIED = {"state": "unknown", "link": "reachable", "reason": "unverified"}
SKIPPED = {"state": "unknown", "link": "unchecked", "reason": "skipped"}
PROBE_ERROR = {"state": "unknown", "link": "error", "reason": "probe_error"}
SUSPECT = {"state": "suspect", "link": "broken", "reason": "http_404"}


def make_job(
    source: str = "job_radar", source_job_id: str = "cache-1", **overrides: object
) -> Job:
    values: dict[str, object] = {
        "source": source,
        "source_job_id": source_job_id,
        "title": "合成缓存岗位",
        "company": "合成缓存公司",
        "cities": ["杭州"],
        "recruit_types": [RecruitType.INTERN],
        "description": "合成岗位职责正文",
        "requirements": "合成任职要求",
        "status": JobStatus.LISTED,
        "source_url": f"https://{HOST}/{source.replace('_', '-')}/{source_job_id}",
    }
    values.update(overrides)
    return Job(**values)


@contextmanager
def clean_env(values: dict[str, str]):
    """隔离配置环境变量，避免外部配置污染测试。"""
    saved = {key: os.environ.get(key) for key in CONFIG_ENV_KEYS}
    for key in CONFIG_ENV_KEYS:
        os.environ.pop(key, None)
    try:
        os.environ.update(values)
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@contextmanager
def probe_stub(handler):
    module = types.ModuleType("career.jobs.link_probe")
    module.probe_jobs = handler
    with patch.dict(sys.modules, {"career.jobs.link_probe": module}):
        yield


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.now

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.now += seconds


def make_key(job: Job | None = None, **kwargs):
    return make_validation_cache_key(job or make_job(), **kwargs)


class ValidationCacheUnitTests(unittest.TestCase):
    def test_cache_key_covers_all_required_components(self) -> None:
        base_job = make_job(source="offerdao", source_job_id="88#0", source_url=f"https://{HOST}/post/88")
        base = make_validation_cache_key(base_job)
        self.assertIsInstance(base, validation_cache.ValidationCacheKey)
        self.assertEqual(base.rule_version, CACHE_RULE_VERSION)
        self.assertEqual(
            make_validation_cache_key(base_job.model_copy(deep=True)), base
        )
        # 不同来源即使岗位 ID、链接与正文相同也必须隔离。
        self.assertNotEqual(
            make_validation_cache_key(base_job.model_copy(update={"source": "job_radar"})),
            base,
        )
        # OfferDao 同帖不同子岗位必须隔离。
        self.assertNotEqual(
            make_validation_cache_key(base_job.model_copy(update={"source_job_id": "88#1"})),
            base,
        )
        # URL、岗位内容、检测方式、规则版本变化都必须重新验证。
        self.assertNotEqual(
            make_validation_cache_key(base_job.model_copy(update={"source_url": f"https://{HOST}/post/99"})),
            base,
        )
        self.assertNotEqual(
            make_validation_cache_key(base_job.model_copy(update={"description": "新的岗位正文"})),
            base,
        )
        self.assertNotEqual(
            make_validation_cache_key(
                base_job, detection_method=DETECTION_METHOD_BROWSER
            ),
            base,
        )
        self.assertNotEqual(
            make_validation_cache_key(base_job, rule_version="future-rule"),
            base,
        )

    def test_cache_key_does_not_store_raw_job_content(self) -> None:
        job = make_job(description="隐私正文-MARKER-<div>HTML</div>")
        key = make_validation_cache_key(job)
        rendered = repr(key)
        self.assertNotIn("隐私正文", rendered)
        self.assertNotIn("MARKER", rendered)
        self.assertNotIn("<div>", rendered)
        self.assertEqual(len(job_content_fingerprint(job)), 64)

    def test_cache_hit_and_ttl_expiration(self) -> None:
        clock = FakeClock()
        cache = ValidationCache(capacity=10, clock=clock)
        key = make_key()
        cache.set(key, PAGE_CLOSED, 10)
        hit = cache.get(key)
        self.assertEqual(hit, PAGE_CLOSED)
        hit["state"] = "expired"
        self.assertEqual(cache.get(key), PAGE_CLOSED)
        clock.advance(9.5)
        self.assertEqual(cache.get(key), PAGE_CLOSED)
        clock.advance(0.5)
        self.assertIsNone(cache.get(key))
        self.assertEqual(len(cache), 0)

    def test_capacity_limit_evicts_least_recently_used(self) -> None:
        clock = FakeClock()
        cache = ValidationCache(capacity=2, clock=clock)
        key_a = make_key(make_job(source_job_id="A"))
        key_b = make_key(make_job(source_job_id="B"))
        key_c = make_key(make_job(source_job_id="C"))
        cache.set(key_a, PAGE_CLOSED, 60)
        cache.set(key_b, PAGE_CLOSED, 60)
        self.assertEqual(cache.get(key_a), PAGE_CLOSED)
        cache.set(key_c, PAGE_CLOSED, 60)
        self.assertIsNone(cache.get(key_b))
        self.assertEqual(cache.get(key_a), PAGE_CLOSED)
        self.assertEqual(cache.get(key_c), PAGE_CLOSED)
        self.assertEqual(len(cache), 2)

    def test_ttl_policy_matches_business_requirements(self) -> None:
        self.assertEqual(validation_cache.DEFAULT_CAPACITY, 2000)
        self.assertEqual(ttl_for_probe_result(PAGE_CLOSED), 6 * 3600)
        self.assertEqual(TTL_PAGE_CLOSED, 6 * 3600)
        for reason in ("http_404", "http_410"):
            self.assertEqual(
                ttl_for_probe_result({"state": "suspect", "link": "broken", "reason": reason}),
                TTL_HTTP_GONE,
            )
        self.assertEqual(TTL_HTTP_GONE, 30 * 60)
        self.assertEqual(
            ttl_for_probe_result({"state": "unknown", "link": "error", "reason": "probe_error"}),
            TTL_NETWORK_ERROR,
        )
        self.assertEqual(TTL_NETWORK_ERROR, 5 * 60)
        for entry in (UNVERIFIED, {"state": "unknown", "link": "restricted", "reason": "restricted"}):
            self.assertEqual(ttl_for_probe_result(entry), TTL_UNDECIDABLE)
        self.assertEqual(TTL_UNDECIDABLE, 15 * 60)
        self.assertEqual(ttl_for_probe_result(SKIPPED), 0)
        self.assertEqual(ttl_for_probe_result({"state": "closed", "link": "reachable", "reason": "source_closed"}), 0)

    def test_disabled_cache_never_reads_or_writes(self) -> None:
        cache = ValidationCache(capacity=2, enabled=False)
        key = make_key()
        cache.set(key, PAGE_CLOSED, 60)
        self.assertIsNone(cache.get(key))
        cached, token = cache.acquire(key)
        self.assertIsNone(cached)
        self.assertIsNone(token)

    def test_singleflight_token_wakes_followers(self) -> None:
        cache = ValidationCache(capacity=2)
        key = make_key()
        cached, leader = cache.acquire(key)
        self.assertIsNone(cached)
        self.assertIsNotNone(leader)
        assert leader is not None
        self.assertTrue(leader.leader)
        cached, follower = cache.acquire(key)
        self.assertIsNone(cached)
        self.assertIsNotNone(follower)
        assert follower is not None
        self.assertFalse(follower.leader)
        leader.finish(PAGE_CLOSED, 60)
        self.assertEqual(follower.wait(timeout=1.0), PAGE_CLOSED)
        self.assertEqual(cache.get(key), PAGE_CLOSED)

    def test_new_strong_opposite_state_replaces_old_strong_state(self) -> None:
        for old, new in ((PAGE_CLOSED, OPEN), (OPEN, PAGE_CLOSED)):
            with self.subTest(old=old, new=new):
                cache = ValidationCache(capacity=2)
                key = make_key()
                cache.set(key, old, 60)
                _, leader = cache.acquire(key, ignore_cached=True)
                assert leader is not None
                self.assertEqual(leader.finish(new, 60), new)
                self.assertEqual(cache.get(key), new)

    def test_force_refresh_supersedes_old_flight_and_late_result_cannot_store(self) -> None:
        cache = ValidationCache(capacity=2)
        key = make_key()
        _, old_leader = cache.acquire(key)
        _, new_leader = cache.acquire(
            key, ignore_cached=True, supersede=True
        )
        assert old_leader is not None and new_leader is not None
        new_leader.finish(OPEN, 60)
        old_leader.finish(PAGE_CLOSED, 60)
        self.assertEqual(cache.get(key), OPEN)

    def test_abort_wakes_follower_and_allows_new_leader(self) -> None:
        cache = ValidationCache(capacity=2)
        key = make_key()
        _, leader = cache.acquire(key)
        _, follower = cache.acquire(key)
        assert leader is not None and follower is not None
        leader.abort()
        self.assertIsNone(follower.wait(timeout=1.0))
        _, next_leader = cache.acquire(key)
        assert next_leader is not None
        self.assertTrue(next_leader.leader)

    def test_open_strong_state_is_not_cleared_by_network_error(self) -> None:
        cache = ValidationCache(capacity=2)
        key = make_key()
        cache.set(key, OPEN, 60)
        _, leader = cache.acquire(key, ignore_cached=True)
        assert leader is not None
        self.assertEqual(leader.finish(PROBE_ERROR, 60), OPEN)
        self.assertEqual(cache.get(key), OPEN)

    def test_expired_strong_state_then_unknown_returns_unknown(self) -> None:
        clock = FakeClock()
        cache = ValidationCache(capacity=2, clock=clock)
        key = make_key()
        cache.set(key, PAGE_CLOSED, 1)
        clock.advance(2)
        _, leader = cache.acquire(key, ignore_cached=True)
        assert leader is not None
        self.assertEqual(leader.finish(PROBE_ERROR, 60), PROBE_ERROR)
        self.assertEqual(cache.get(key), PROBE_ERROR)

    def test_weak_evidence_never_overwrites_same_key_strong_state(self) -> None:
        weak_results = (
            UNVERIFIED,
            PROBE_ERROR,
            {"state": "unknown", "link": "restricted", "reason": "restricted"},
            SUSPECT,
            SKIPPED,
        )
        for strong in (OPEN, PAGE_CLOSED):
            for weak in weak_results:
                with self.subTest(strong=strong, weak=weak):
                    cache = ValidationCache(capacity=2)
                    key = make_key()
                    cache.set(key, strong, 60)
                    self.assertFalse(cache.set(key, weak, 60))
                    self.assertEqual(cache.get(key), strong)

    def test_superseded_flight_returns_latest_strong_state_to_callers(self) -> None:
        for old_result, new_result in (
            (PAGE_CLOSED, OPEN),
            (OPEN, PAGE_CLOSED),
        ):
            with self.subTest(old_result=old_result, new_result=new_result):
                cache = ValidationCache(capacity=2)
                key = make_key()
                _, old_leader = cache.acquire(key)
                _, follower = cache.acquire(key)
                _, new_leader = cache.acquire(
                    key, ignore_cached=True, supersede=True
                )
                assert old_leader is not None
                assert follower is not None
                assert new_leader is not None
                new_leader.finish(new_result, 60)
                self.assertEqual(
                    old_leader.finish(old_result, 60), new_result
                )
                self.assertEqual(follower.wait(timeout=1.0), new_result)
                self.assertEqual(cache.get(key), new_result)


class AvailabilityCacheIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        availability.clear_validation_cache()

    def tearDown(self) -> None:
        availability.clear_validation_cache()

    def test_online_cache_hit_and_off_local_modes_bypass_cache(self) -> None:
        job = make_job(source_job_id="mode-1")
        calls: list[str] = []

        def probe(batch, *, budget_s):
            calls.append("probe")
            return {item.identity: dict(PAGE_CLOSED) for item in batch}

        with probe_stub(probe):
            with clean_env({"OFFERPILOT_JOB_CHECK": "online"}):
                first = availability.assess_jobs([job], today=TODAY, online=True)
                second = availability.assess_jobs([job], today=TODAY, online=True)
            self.assertEqual(first[job.identity], PAGE_CLOSED)
            self.assertEqual(second[job.identity], PAGE_CLOSED)
            self.assertEqual(len(calls), 1)

            # local 模式不读取网页缓存；即使显式传入 online=True 也不得复用缓存。
            with clean_env({"OFFERPILOT_JOB_CHECK": "local"}):
                local_only = availability.assess_jobs([job], today=TODAY, online=False)
                self.assertEqual(
                    local_only[job.identity],
                    {"state": "unknown", "link": "unchecked", "reason": "unverified"},
                )
                self.assertEqual(len(calls), 1)
                local_result = availability.assess_jobs([job], today=TODAY, online=True)
            self.assertEqual(local_result[job.identity], PAGE_CLOSED)
            self.assertEqual(len(calls), 2)

            # off 模式同样不得借助缓存冒充最新结果。
            with clean_env({"OFFERPILOT_JOB_CHECK": "off"}):
                off_result = availability.assess_jobs([job], today=TODAY, online=True)
            self.assertEqual(off_result[job.identity], PAGE_CLOSED)
            self.assertEqual(len(calls), 3)

    def test_cache_expiry_triggers_revalidation(self) -> None:
        clock = FakeClock()
        cache = ValidationCache(capacity=10, clock=clock)
        job = make_job(source_job_id="expiry-1")
        calls = 0

        def probe(batch, *, budget_s):
            nonlocal calls
            calls += 1
            entry = PAGE_CLOSED if calls == 1 else UNVERIFIED
            return {item.identity: dict(entry) for item in batch}

        with patch.object(availability, "_VALIDATION_CACHE", cache):
            with probe_stub(probe):
                with clean_env({"OFFERPILOT_JOB_CHECK": "online"}):
                    first = availability.assess_jobs([job], today=TODAY, online=True)
                    clock.advance(TTL_PAGE_CLOSED - 1)
                    hit = availability.assess_jobs([job], today=TODAY, online=True)
                    clock.advance(1)
                    expired = availability.assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(first[job.identity], PAGE_CLOSED)
        self.assertEqual(hit[job.identity], PAGE_CLOSED)
        self.assertEqual(expired[job.identity], UNVERIFIED)
        self.assertEqual(calls, 2)

    def test_same_job_concurrent_validation_is_deduplicated(self) -> None:
        job = make_job(source_job_id="concurrent-1")
        calls = 0
        lock = threading.Lock()
        started = threading.Event()
        release = threading.Event()

        def probe(batch, *, budget_s):
            nonlocal calls
            with lock:
                calls += 1
            started.set()
            release.wait(timeout=2.0)
            return {item.identity: dict(PAGE_CLOSED) for item in batch}

        barrier = threading.Barrier(2)
        results: list[dict[str, dict[str, str]]] = []
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                barrier.wait(timeout=2.0)
                results.append(availability.assess_jobs([job], today=TODAY, online=True))
            except BaseException as error:  # noqa: BLE001 - 线程测试收集异常
                errors.append(error)

        with probe_stub(probe):
            with clean_env({"OFFERPILOT_JOB_CHECK": "online"}):
                first = threading.Thread(target=worker)
                second = threading.Thread(target=worker)
                first.start()
                second.start()
                self.assertTrue(started.wait(timeout=2.0))
                time.sleep(0.1)
                release.set()
                first.join(timeout=3.0)
                second.join(timeout=3.0)
        self.assertEqual(errors, [])
        self.assertEqual(calls, 1)
        self.assertEqual(len(results), 2)
        for result in results:
            self.assertEqual(result[job.identity], PAGE_CLOSED)

    def test_different_sources_and_offerdao_subjobs_use_separate_entries(self) -> None:
        radar = make_job(
            source="job_radar",
            source_job_id="88#0",
            source_url=f"https://{HOST}/shared/88",
        )
        offerdao = make_job(
            source="offerdao",
            source_job_id="88#0",
            source_url=f"https://{HOST}/shared/88",
        )
        subjob = make_job(
            source="offerdao",
            source_job_id="88#1",
            source_url=f"https://{HOST}/shared/88",
        )
        cache = ValidationCache(capacity=10)
        cache.set(make_validation_cache_key(radar), PAGE_CLOSED, 60)
        self.assertIsNone(cache.get(make_validation_cache_key(offerdao)))
        self.assertIsNone(cache.get(make_validation_cache_key(subjob)))
        cache.set(make_validation_cache_key(offerdao), PAGE_CLOSED, 60)
        self.assertIsNone(cache.get(make_validation_cache_key(subjob)))
        self.assertEqual(
            cache.get(make_validation_cache_key(radar)), PAGE_CLOSED
        )
        self.assertEqual(
            cache.get(make_validation_cache_key(offerdao)), PAGE_CLOSED
        )

    def test_url_change_triggers_revalidation(self) -> None:
        job = make_job(source_job_id="url-change")
        changed = job.model_copy(
            update={"source_url": f"https://{HOST}/radar/job-radar/other"}
        )
        calls = 0

        def probe(batch, *, budget_s):
            nonlocal calls
            calls += 1
            entry = PAGE_CLOSED if calls == 1 else UNVERIFIED
            return {item.identity: dict(entry) for item in batch}

        with probe_stub(probe):
            with clean_env({"OFFERPILOT_JOB_CHECK": "online"}):
                first = availability.assess_jobs([job], today=TODAY, online=True)
                second = availability.assess_jobs([changed], today=TODAY, online=True)
                third = availability.assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(first[job.identity], PAGE_CLOSED)
        self.assertEqual(second[changed.identity], UNVERIFIED)
        self.assertEqual(third[job.identity], PAGE_CLOSED)
        self.assertEqual(calls, 2)

    def test_content_change_triggers_revalidation(self) -> None:
        job = make_job(source_job_id="content-change", title="原标题")
        changed = job.model_copy(update={"title": "新标题", "requirements": "全新要求"})
        calls = 0

        def probe(batch, *, budget_s):
            nonlocal calls
            calls += 1
            entry = PAGE_CLOSED if calls == 1 else UNVERIFIED
            return {item.identity: dict(entry) for item in batch}

        with probe_stub(probe):
            with clean_env({"OFFERPILOT_JOB_CHECK": "online"}):
                first = availability.assess_jobs([job], today=TODAY, online=True)
                second = availability.assess_jobs([changed], today=TODAY, online=True)
                third = availability.assess_jobs([changed], today=TODAY, online=True)
        self.assertEqual(first[job.identity], PAGE_CLOSED)
        self.assertEqual(second[changed.identity], UNVERIFIED)
        self.assertEqual(third[changed.identity], UNVERIFIED)
        self.assertEqual(calls, 2)

    def test_deadline_cross_day_and_local_closed_always_recomputed(self) -> None:
        job = make_job(source_job_id="deadline-1", deadline=TODAY)
        calls: list[str] = []

        def probe(batch, *, budget_s):
            calls.append("probe")
            return {item.identity: dict(UNVERIFIED) for item in batch}

        with probe_stub(probe):
            with clean_env({"OFFERPILOT_JOB_CHECK": "online"}):
                first = availability.assess_jobs([job], today=TODAY, online=True)
                next_day = availability.assess_jobs(
                    [job], today=date(2026, 12, 31), online=True
                )
                closed_job = job.model_copy(update={"status": JobStatus.CLOSED})
                closed_result = availability.assess_jobs(
                    [closed_job], today=date(2026, 12, 31), online=True
                )
        self.assertEqual(first[job.identity], UNVERIFIED)
        self.assertEqual(
            next_day[job.identity],
            {"state": "expired", "link": "unchecked", "reason": "deadline_passed"},
        )
        self.assertEqual(
            closed_result[closed_job.identity],
            {"state": "expired", "link": "unchecked", "reason": "deadline_passed"},
        )
        self.assertEqual(calls, ["probe"])

    def test_weak_detection_result_does_not_block_stronger_method(self) -> None:
        job = make_job(source_job_id="weak-strong")
        calls = 0

        def probe(batch, *, budget_s):
            nonlocal calls
            calls += 1
            entry = UNVERIFIED if calls == 1 else PAGE_CLOSED
            return {item.identity: dict(entry) for item in batch}

        with probe_stub(probe):
            with clean_env({"OFFERPILOT_JOB_CHECK": "online"}):
                weak = availability.assess_jobs(
                    [job],
                    today=TODAY,
                    online=True,
                    detection_method=DETECTION_METHOD_STATIC_HTTP,
                )
                strong = availability.assess_jobs(
                    [job],
                    today=TODAY,
                    online=True,
                    detection_method=DETECTION_METHOD_BROWSER,
                )
                weak_again = availability.assess_jobs(
                    [job],
                    today=TODAY,
                    online=True,
                    detection_method=DETECTION_METHOD_STATIC_HTTP,
                )
        self.assertEqual(weak[job.identity], UNVERIFIED)
        self.assertEqual(strong[job.identity], PAGE_CLOSED)
        self.assertEqual(weak_again[job.identity], PAGE_CLOSED)
        self.assertEqual(calls, 2)

    def test_skipped_result_is_not_cached(self) -> None:
        job = make_job(source_job_id="skipped-1")
        calls = 0

        def probe(batch, *, budget_s):
            nonlocal calls
            calls += 1
            return {item.identity: dict(SKIPPED) for item in batch}

        with probe_stub(probe):
            with clean_env({"OFFERPILOT_JOB_CHECK": "online"}):
                first = availability.assess_jobs([job], today=TODAY, online=True)
                second = availability.assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(first[job.identity], SKIPPED)
        self.assertEqual(second[job.identity], SKIPPED)
        self.assertEqual(calls, 2)

    def test_cache_value_contains_only_fixed_short_codes(self) -> None:
        job = make_job(source_job_id="short-codes", description="原始正文不应进入缓存")

        def probe(batch, *, budget_s):
            return {item.identity: dict(PAGE_CLOSED) for item in batch}

        with probe_stub(probe):
            with clean_env({"OFFERPILOT_JOB_CHECK": "online"}):
                availability.assess_jobs([job], today=TODAY, online=True)
        key = make_validation_cache_key(job)
        cached = availability.get_validation_cache().get(key)
        self.assertEqual(cached, PAGE_CLOSED)
        self.assertEqual(set(cached or {}), {"state", "link", "reason"})

    def test_cache_exception_degrades_without_breaking_validation(self) -> None:
        job = make_job(source_job_id="cache-error")
        calls: list[str] = []

        def probe(batch, *, budget_s):
            calls.append("probe")
            return {item.identity: dict(PAGE_CLOSED) for item in batch}

        class BrokenCache:
            def acquire(self, key):
                raise RuntimeError("cache-secret-token")

            def discard(self, key):
                pass

        with probe_stub(probe):
            with clean_env({"OFFERPILOT_JOB_CHECK": "online"}):
                with patch.object(
                    availability, "get_validation_cache", return_value=BrokenCache()
                ):
                    with self.assertLogs("career.jobs.availability", level="WARNING") as logs:
                        result = availability.assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(result[job.identity], PAGE_CLOSED)
        self.assertEqual(calls, ["probe"])
        text = "\n".join(logs.output)
        self.assertIn("job_availability_cache_failed category=RuntimeError", text)
        self.assertNotIn("cache-secret-token", text)

    def test_cache_store_failure_keeps_probe_result(self) -> None:
        job = make_job(source_job_id="store-error")
        cache = ValidationCache(capacity=10)

        def probe(batch, *, budget_s):
            return {item.identity: dict(PAGE_CLOSED) for item in batch}

        with patch.object(availability, "_VALIDATION_CACHE", cache):
            with patch.object(cache, "set", side_effect=RuntimeError("store failed")):
                with probe_stub(probe):
                    with clean_env({"OFFERPILOT_JOB_CHECK": "online"}):
                        with self.assertLogs("career.jobs.validation_cache", level="WARNING") as logs:
                            result = availability.assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(result[job.identity], PAGE_CLOSED)
        self.assertIn("validation_cache_store_failed category=RuntimeError", "\n".join(logs.output))

    def test_force_refresh_and_cross_method_open_replaces_older_closed(self) -> None:
        job = make_job(source_job_id="cross-method-reopen")
        cache = availability.get_validation_cache()
        cache.set(
            make_validation_cache_key(
                job, detection_method=DETECTION_METHOD_STATIC_HTTP
            ),
            PAGE_CLOSED,
            60,
        )
        cache.set(
            make_validation_cache_key(
                job, detection_method=DETECTION_METHOD_BROWSER
            ),
            PAGE_CLOSED,
            60,
        )
        with clean_env(
            {
                "OFFERPILOT_JOB_CHECK": "online",
                "OFFERPILOT_JOB_BROWSER_ENABLED": "1",
                "OFFERPILOT_JOB_HOSTS": HOST,
            }
        ):
            with patch.object(
                browser_probe,
                "probe_browser_jobs",
                return_value={job.identity: dict(OPEN)},
            ):
                result = availability.assess_jobs(
                    [job],
                    today=TODAY,
                    online=True,
                    detection_method=DETECTION_METHOD_BROWSER,
                    force_refresh=True,
                )
        self.assertEqual(result[job.identity], OPEN)
        self.assertEqual(
            cache.get(
                make_validation_cache_key(
                    job, detection_method=DETECTION_METHOD_BROWSER
                )
            ),
            OPEN,
        )

    def test_schedule_exception_releases_flight_and_next_request_succeeds(self) -> None:
        job = make_job(source_job_id="schedule-error")
        with clean_env(
            {
                "OFFERPILOT_JOB_CHECK": "online",
                "OFFERPILOT_JOB_HOSTS": HOST,
            }
        ):
            with patch.object(
                availability,
                "_run_probe_groups",
                side_effect=[
                    RuntimeError("thread start failed"),
                    {
                        DETECTION_METHOD_STATIC_HTTP: {
                            job.identity: dict(OPEN)
                        }
                    },
                ],
            ) as groups:
                first = availability.assess_jobs(
                    [job], today=TODAY, online=True
                )
                second = availability.assess_jobs(
                    [job], today=TODAY, online=True
                )
        self.assertEqual(first[job.identity], PROBE_ERROR)
        self.assertEqual(second[job.identity], OPEN)
        self.assertEqual(groups.call_count, 2)


class CacheBatchBudgetTests(unittest.TestCase):
    """缓存读取先于联网名额限制，且缓存命中不占探测名额。"""

    def setUp(self) -> None:
        availability.clear_validation_cache()
        self.env = clean_env(
            {"OFFERPILOT_JOB_CHECK": "online", "OFFERPILOT_JOB_HOSTS": HOST}
        )
        self.env.__enter__()

    def tearDown(self) -> None:
        self.env.__exit__(None, None, None)
        availability.clear_validation_cache()

    def test_seventh_cached_closed_and_open_jobs_are_used(self) -> None:
        for cached in (PAGE_CLOSED, OPEN):
            with self.subTest(cached=cached):
                availability.clear_validation_cache()
                jobs = [
                    make_job(source_job_id=f"seventh-{cached['state']}-{i}")
                    for i in range(7)
                ]
                availability.get_validation_cache().set(
                    make_validation_cache_key(
                        jobs[6], detection_method=DETECTION_METHOD_STATIC_HTTP
                    ),
                    cached,
                    60,
                )
                probed: list[list[str]] = []

                def probe(batch, *, budget_s):
                    probed.append([item.identity for item in batch])
                    return {
                        item.identity: dict(UNVERIFIED) for item in batch
                    }

                with patch.object(link_probe, "probe_jobs", side_effect=probe):
                    result = availability.assess_jobs(
                        jobs, today=TODAY, online=True
                    )
                self.assertEqual(result[jobs[6].identity], cached)
                self.assertEqual(len(probed), 1)
                self.assertEqual(len(probed[0]), 6)
                self.assertNotIn(jobs[6].identity, probed[0])

    def test_six_cached_hits_leave_budget_for_later_jobs(self) -> None:
        jobs = [make_job(source_job_id=f"budget-{i}") for i in range(8)]
        cache = availability.get_validation_cache()
        for job in jobs[:6]:
            cache.set(
                make_validation_cache_key(
                    job, detection_method=DETECTION_METHOD_STATIC_HTTP
                ),
                PAGE_CLOSED,
                60,
            )
        probed: list[list[str]] = []

        def probe(batch, *, budget_s):
            probed.append([item.identity for item in batch])
            return {item.identity: dict(OPEN) for item in batch}

        with patch.object(link_probe, "probe_jobs", side_effect=probe):
            result = availability.assess_jobs(jobs, today=TODAY, online=True)
        self.assertEqual(len(probed), 1)
        self.assertEqual(
            probed[0], [jobs[6].identity, jobs[7].identity]
        )
        self.assertEqual(result[jobs[6].identity], OPEN)
        self.assertEqual(result[jobs[7].identity], OPEN)

    def test_100_candidates_use_caches_beyond_first_six(self) -> None:
        jobs = [make_job(source_job_id=f"hundred-{i}") for i in range(100)]
        cache = availability.get_validation_cache()
        cached_closed = [jobs[i] for i in (6, 17, 50, 99)]
        cached_open = [jobs[i] for i in (20, 60, 98)]
        for job in cached_closed:
            cache.set(
                make_validation_cache_key(
                    job, detection_method=DETECTION_METHOD_STATIC_HTTP
                ),
                PAGE_CLOSED,
                60,
            )
        for job in cached_open:
            cache.set(
                make_validation_cache_key(
                    job, detection_method=DETECTION_METHOD_STATIC_HTTP
                ),
                OPEN,
                60,
            )
        probed: list[str] = []

        def probe(batch, *, budget_s):
            probed.extend(item.identity for item in batch)
            return {item.identity: dict(UNVERIFIED) for item in batch}

        with patch.object(link_probe, "probe_jobs", side_effect=probe):
            result = availability.assess_jobs(jobs, today=TODAY, online=True)
        self.assertEqual(len(probed), 6)
        for job in cached_closed:
            self.assertEqual(result[job.identity], PAGE_CLOSED)
        for job in cached_open:
            self.assertEqual(result[job.identity], OPEN)

    def test_order_permutation_keeps_explicit_cache_conclusions(self) -> None:
        first = make_job(source_job_id="order-a")
        second = make_job(source_job_id="order-b")
        cache = availability.get_validation_cache()
        cache.set(
            make_validation_cache_key(
                first, detection_method=DETECTION_METHOD_STATIC_HTTP
            ),
            PAGE_CLOSED,
            60,
        )
        cache.set(
            make_validation_cache_key(
                second, detection_method=DETECTION_METHOD_STATIC_HTTP
            ),
            OPEN,
            60,
        )
        with patch.object(
            link_probe, "probe_jobs", side_effect=AssertionError("cache hit must not probe")
        ):
            forward = availability.assess_jobs(
                [first, second], today=TODAY, online=True
            )
            reverse = availability.assess_jobs(
                [second, first], today=TODAY, online=True
            )
        self.assertEqual(forward[first.identity], PAGE_CLOSED)
        self.assertEqual(forward[second.identity], OPEN)
        self.assertEqual(reverse[first.identity], PAGE_CLOSED)
        self.assertEqual(reverse[second.identity], OPEN)

    def test_followers_share_one_absolute_deadline_with_leader(self) -> None:
        jobs = [make_job(source_job_id=f"deadline-{i}") for i in range(3)]
        cache = availability.get_validation_cache()
        leaders = []
        for job in jobs[:2]:
            _, leader = cache.acquire(
                make_validation_cache_key(
                    job, detection_method=DETECTION_METHOD_STATIC_HTTP
                )
            )
            assert leader is not None
            leaders.append(leader)

        def slow_group(exec_jobs, *, deadline):
            time.sleep(0.05)
            return {
                DETECTION_METHOD_STATIC_HTTP: {
                    jobs[2].identity: dict(UNVERIFIED)
                }
            }

        started = time.monotonic()
        with patch.object(availability, "PROBE_BUDGET_SECONDS", 0.2):
            with patch.object(
                availability, "_run_probe_groups", side_effect=slow_group
            ):
                result = availability.assess_jobs(
                    jobs, today=TODAY, online=True
                )
        elapsed = time.monotonic() - started
        for leader in leaders:
            leader.abort()
        self.assertLess(elapsed, 0.7)
        self.assertEqual(result[jobs[2].identity], UNVERIFIED)


class CrossMethodLatestEvidenceTests(unittest.TestCase):
    """本地 CLOSED/LISTED 都按时间选择最新 OPEN/CLOSED 强证据。"""

    def setUp(self) -> None:
        availability.clear_validation_cache()
        self.env = clean_env(
            {"OFFERPILOT_JOB_CHECK": "online", "OFFERPILOT_JOB_HOSTS": HOST}
        )
        self.env.__enter__()

    def tearDown(self) -> None:
        self.env.__exit__(None, None, None)
        availability.clear_validation_cache()

    def _both(self, status: JobStatus, older_method: str, older: dict, newer_method: str, newer: dict):
        clock = FakeClock()
        cache = ValidationCache(capacity=20, clock=clock)
        job = make_job(
            source_job_id=f"cross-{status.value}-{older_method}-{newer_method}",
            status=status,
        )
        cache.set(
            make_validation_cache_key(job, detection_method=older_method),
            older,
            60,
        )
        clock.advance(1)
        cache.set(
            make_validation_cache_key(job, detection_method=newer_method),
            newer,
            60,
        )
        with patch.object(availability, "get_validation_cache", return_value=cache):
            effective = availability.effective_availability(job, today=TODAY)
            with patch.object(
                availability,
                "_run_probe_groups",
                return_value={
                    DETECTION_METHOD_STATIC_HTTP: {
                        job.identity: dict(UNVERIFIED)
                    }
                },
            ):
                assessed = availability.assess_jobs(
                    [job], today=TODAY, online=True
                )
        return effective, assessed[job.identity]

    def test_latest_strong_evidence_wins_both_directions(self) -> None:
        cases = (
            (
                DETECTION_METHOD_PLATFORM,
                OPEN,
                DETECTION_METHOD_BROWSER,
                PAGE_CLOSED,
                PAGE_CLOSED,
            ),
            (
                DETECTION_METHOD_BROWSER,
                PAGE_CLOSED,
                DETECTION_METHOD_PLATFORM,
                OPEN,
                OPEN,
            ),
            (
                DETECTION_METHOD_STATIC_HTTP,
                PAGE_CLOSED,
                DETECTION_METHOD_PLATFORM,
                OPEN,
                OPEN,
            ),
            (
                DETECTION_METHOD_PLATFORM,
                OPEN,
                DETECTION_METHOD_STATIC_HTTP,
                PAGE_CLOSED,
                PAGE_CLOSED,
            ),
        )
        for status in (JobStatus.CLOSED, JobStatus.LISTED):
            for older_method, older, newer_method, newer, expected in cases:
                with self.subTest(
                    status=status,
                    older_method=older_method,
                    newer_method=newer_method,
                ):
                    effective, assessed = self._both(
                        status,
                        older_method,
                        older,
                        newer_method,
                        newer,
                    )
                    expected_for_status = (
                        expected
                        if status != JobStatus.CLOSED
                        or expected["state"] == "open"
                        else {
                            "state": "closed",
                            "link": "unchecked",
                            "reason": "source_closed",
                        }
                    )
                    self.assertEqual(effective, expected_for_status)
                    self.assertEqual(assessed, expected_for_status)

    def test_older_flight_finishing_late_cannot_outrank_newer_method(self) -> None:
        clock = FakeClock()
        cache = ValidationCache(capacity=20, clock=clock)
        job = make_job(source_job_id="late-cross-method")
        platform_key = make_validation_cache_key(
            job, detection_method=DETECTION_METHOD_PLATFORM
        )
        browser_key = make_validation_cache_key(
            job, detection_method=DETECTION_METHOD_BROWSER
        )
        _, older = cache.acquire(platform_key)
        assert older is not None
        clock.advance(1)
        _, newer = cache.acquire(
            browser_key, ignore_cached=True, supersede=True
        )
        assert newer is not None
        newer.finish(OPEN, 60)
        older.finish(PAGE_CLOSED, 60)
        with patch.object(availability, "get_validation_cache", return_value=cache):
            effective = availability.effective_availability(job, today=TODAY)
        self.assertEqual(effective, OPEN)

    def test_real_hotjob_supported_platform_cross_method_latest(self) -> None:
        hotjob_url = (
            "https://wecruit.hotjob.cn/SU6426c1e1bef57c1e26962897/"
            "pb/posDetail.html?postId=6aa35481ded00b8cb69ba952"
        )
        with patch.dict(
            os.environ,
            {
                "OFFERPILOT_JOB_CHECK": "online",
                "OFFERPILOT_JOB_PLATFORM_ENABLED": "1",
                "OFFERPILOT_JOB_BROWSER_ENABLED": "1",
                "OFFERPILOT_JOB_HOSTS": "wecruit.hotjob.cn",
            },
            clear=False,
        ):
            for status in (JobStatus.LISTED, JobStatus.CLOSED):
                for older_method, older, newer_method, newer in (
                    (
                        DETECTION_METHOD_PLATFORM,
                        OPEN,
                        DETECTION_METHOD_BROWSER,
                        PAGE_CLOSED,
                    ),
                    (
                        DETECTION_METHOD_BROWSER,
                        PAGE_CLOSED,
                        DETECTION_METHOD_PLATFORM,
                        OPEN,
                    ),
                ):
                    with self.subTest(status=status, newer_method=newer_method):
                        clock = FakeClock()
                        cache = ValidationCache(capacity=20, clock=clock)
                        job = make_job(
                            source_job_id=(
                                f"hotjob-{status.value}-{newer_method}"
                            ),
                            status=status,
                            source_url=hotjob_url,
                        )
                        self.assertEqual(
                            [
                                item.identity
                                for item in platform_probe.supported_jobs([job])
                            ],
                            [job.identity],
                        )
                        cache.set(
                            make_validation_cache_key(
                                job, detection_method=older_method
                            ),
                            older,
                            60,
                        )
                        clock.advance(1)
                        cache.set(
                            make_validation_cache_key(
                                job, detection_method=newer_method
                            ),
                            newer,
                            60,
                        )
                        with patch.object(
                            availability,
                            "get_validation_cache",
                            return_value=cache,
                        ):
                            effective = availability.effective_availability(
                                job, today=TODAY
                            )
                            with patch.object(
                                availability,
                                "_run_probe_groups",
                                return_value={
                                    DETECTION_METHOD_PLATFORM: {
                                        job.identity: dict(UNVERIFIED)
                                    }
                                },
                            ):
                                assessed = availability.assess_jobs(
                                    [job], today=TODAY, online=True
                                )[job.identity]
                        expected = (
                            newer
                            if status != JobStatus.CLOSED
                            or newer["state"] == "open"
                            else {
                                "state": "closed",
                                "link": "unchecked",
                                "reason": "source_closed",
                            }
                        )
                        self.assertEqual(effective, expected)
                        self.assertEqual(assessed, expected)

    def test_new_open_expiry_does_not_restore_old_closed(self) -> None:
        for status, expected_after, expected_assessed in (
            (
                JobStatus.LISTED,
                {
                    "state": "unknown",
                    "link": "unchecked",
                    "reason": "unverified",
                },
                {
                    "state": "unknown",
                    "link": "reachable",
                    "reason": "unverified",
                },
            ),
            (
                JobStatus.CLOSED,
                {
                    "state": "closed",
                    "link": "unchecked",
                    "reason": "source_closed",
                },
                {
                    "state": "closed",
                    "link": "unchecked",
                    "reason": "source_closed",
                },
            ),
        ):
            with self.subTest(status=status):
                clock = FakeClock()
                cache = ValidationCache(capacity=20, clock=clock)
                job = make_job(
                    source_job_id=f"expiry-{status.value}", status=status
                )
                static_key = make_validation_cache_key(
                    job, detection_method=DETECTION_METHOD_STATIC_HTTP
                )
                platform_key = make_validation_cache_key(
                    job, detection_method=DETECTION_METHOD_PLATFORM
                )
                clock.advance(100)
                cache.set(static_key, PAGE_CLOSED, TTL_PAGE_CLOSED)
                clock.advance(1)
                cache.set(platform_key, OPEN, TTL_SOURCE_OPEN)
                self.assertIsNone(cache.get(static_key))
                with patch.object(
                    availability, "get_validation_cache", return_value=cache
                ):
                    before = availability.effective_availability(
                        job, today=TODAY
                    )
                    clock.advance(TTL_SOURCE_OPEN + 1)
                    after = availability.effective_availability(
                        job, today=TODAY
                    )
                    with patch.object(
                        availability,
                        "_run_probe_groups",
                        return_value={
                            DETECTION_METHOD_STATIC_HTTP: {
                                job.identity: dict(UNVERIFIED)
                            }
                        },
                    ):
                        assessed = availability.assess_jobs(
                            [job], today=TODAY, online=True
                        )[job.identity]
                self.assertEqual(before, OPEN)
                self.assertEqual(after, expected_after)
                self.assertEqual(assessed, expected_assessed)


class WeakEvidencePreservationTests(unittest.TestCase):
    """弱结果不得淘汰跨方法未过期强业务证据。"""

    def setUp(self) -> None:
        availability.clear_validation_cache()
        self.env = clean_env(
            {
                "OFFERPILOT_JOB_CHECK": "online",
                "OFFERPILOT_JOB_PLATFORM_ENABLED": "1",
                "OFFERPILOT_JOB_BROWSER_ENABLED": "1",
                "OFFERPILOT_JOB_HOSTS": HOST,
            }
        )
        self.env.__enter__()

    def tearDown(self) -> None:
        self.env.__exit__(None, None, None)
        availability.clear_validation_cache()

    def test_weak_cross_method_results_keep_unexpired_strong_cache(self) -> None:
        weak_results = (
            UNVERIFIED,
            PROBE_ERROR,
            {"state": "unknown", "link": "restricted", "reason": "restricted"},
            SKIPPED,
            SUSPECT,
        )
        for strong in (OPEN, PAGE_CLOSED):
            for weak in weak_results:
                for status in (JobStatus.LISTED, JobStatus.CLOSED):
                    for strong_method, weak_method in (
                        (DETECTION_METHOD_PLATFORM, DETECTION_METHOD_BROWSER),
                        (DETECTION_METHOD_BROWSER, DETECTION_METHOD_PLATFORM),
                    ):
                        with self.subTest(
                            strong=strong,
                            weak=weak,
                            status=status,
                            strong_method=strong_method,
                        ):
                            clock = FakeClock()
                            cache = ValidationCache(capacity=20, clock=clock)
                            job = make_job(
                                source_job_id=(
                                    f"weak-{strong['state']}-{weak['reason']}-"
                                    f"{status.value}-{strong_method}"
                                ),
                                status=status,
                            )
                            strong_key = make_validation_cache_key(
                                job, detection_method=strong_method
                            )
                            weak_key = make_validation_cache_key(
                                job, detection_method=weak_method
                            )
                            cache.set(strong_key, strong, 60)
                            clock.advance(1)
                            cache.set(weak_key, weak, 60)
                            with patch.object(
                                availability,
                                "get_validation_cache",
                                return_value=cache,
                            ):
                                effective = availability.effective_availability(
                                    job, today=TODAY
                                )
                                with patch.object(
                                    availability,
                                    "_run_probe_groups",
                                    return_value={
                                        DETECTION_METHOD_PLATFORM: {
                                            job.identity: dict(UNVERIFIED)
                                        },
                                        DETECTION_METHOD_BROWSER: {
                                            job.identity: dict(UNVERIFIED)
                                        },
                                    },
                                ):
                                    assessed = availability.assess_jobs(
                                        [job], today=TODAY, online=True
                                    )[job.identity]
                            expected = (
                                strong
                                if status != JobStatus.CLOSED
                                or strong["state"] == "open"
                                else {
                                    "state": "closed",
                                    "link": "unchecked",
                                    "reason": "source_closed",
                                }
                            )
                            self.assertEqual(effective, expected)
                            self.assertEqual(assessed, expected)
                            self.assertEqual(cache.get(strong_key), strong)
                            self.assertEqual(cache.get(weak_key), weak)

    def test_weak_probe_result_through_assess_jobs_keeps_strong_other_method(self) -> None:
        weak_results = (
            UNVERIFIED,
            PROBE_ERROR,
            {"state": "unknown", "link": "restricted", "reason": "restricted"},
            SUSPECT,
            SKIPPED,
        )
        for strong in (OPEN, PAGE_CLOSED):
            for weak in weak_results:
                for strong_method in (
                    DETECTION_METHOD_PLATFORM,
                    DETECTION_METHOD_BROWSER,
                ):
                    with self.subTest(
                        strong=strong,
                        weak=weak,
                        strong_method=strong_method,
                    ):
                        availability.clear_validation_cache()
                        cache = availability.get_validation_cache()
                        job = make_job(
                            source_job_id=(
                                f"probe-{strong['state']}-{weak['reason']}-"
                                f"{strong_method}"
                            )
                        )
                        strong_key = make_validation_cache_key(
                            job, detection_method=strong_method
                        )
                        browser_key = make_validation_cache_key(
                            job, detection_method=DETECTION_METHOD_BROWSER
                        )
                        cache.set(strong_key, strong, 60)
                        execution: dict[str, dict[str, str]] = {}
                        with patch.object(
                            browser_probe,
                            "probe_browser_jobs",
                            return_value={job.identity: dict(weak)},
                        ):
                            assessed = availability.assess_jobs(
                                [job],
                                today=TODAY,
                                online=True,
                                detection_method=DETECTION_METHOD_BROWSER,
                                force_refresh=True,
                                execution_results=execution,
                            )[job.identity]
                        self.assertEqual(execution[job.identity], weak)
                        self.assertEqual(assessed, strong)
                        self.assertEqual(cache.get(strong_key), strong)
                        if strong_method == DETECTION_METHOD_BROWSER:
                            self.assertEqual(browser_key, strong_key)
                        elif ttl_for_probe_result(weak) > 0:
                            self.assertEqual(cache.get(browser_key), weak)
                        else:
                            self.assertIsNone(cache.get(browser_key))


class ConcurrentLateEvidenceTests(unittest.TestCase):
    """旧请求晚返回时，调用方结果与缓存都必须采用最新有效强证据。"""

    HOTJOB_URL = (
        "https://wecruit.hotjob.cn/SU6426c1e1bef57c1e26962897/"
        "pb/posDetail.html?postId=6aa35481ded00b8cb69ba952"
    )

    def setUp(self) -> None:
        availability.clear_validation_cache()
        self.env = clean_env(
            {
                "OFFERPILOT_JOB_CHECK": "online",
                "OFFERPILOT_JOB_PLATFORM_ENABLED": "1",
                "OFFERPILOT_JOB_BROWSER_ENABLED": "1",
                "OFFERPILOT_JOB_HOSTS": "wecruit.hotjob.cn",
            }
        )
        self.env.__enter__()

    def tearDown(self) -> None:
        self.env.__exit__(None, None, None)
        availability.clear_validation_cache()

    def _run_race(
        self,
        *,
        old_method: str,
        old_result: dict[str, str],
        new_method: str,
        new_result: dict[str, str],
    ) -> None:
        job = make_job(
            source_job_id=f"race-{old_method}-{new_method}",
            source_url=self.HOTJOB_URL,
        )
        self.assertEqual(
            [
                item.identity
                for item in platform_probe.supported_jobs([job])
            ],
            [job.identity],
        )
        started = threading.Event()
        release = threading.Event()
        results: dict[str, dict[str, str]] = {}
        executions: dict[str, dict[str, dict[str, str]]] = {}
        errors: list[Exception] = []

        def platform_probe_jobs(jobs, *, budget_s):
            if old_method == DETECTION_METHOD_PLATFORM:
                started.set()
                if not release.wait(5):
                    raise RuntimeError("platform release timeout")
            value = (
                old_result
                if old_method == DETECTION_METHOD_PLATFORM
                else new_result
            )
            return {job.identity: dict(value)}

        def browser_probe_jobs(jobs, *, budget_s):
            if old_method == DETECTION_METHOD_BROWSER:
                started.set()
                if not release.wait(5):
                    raise RuntimeError("browser release timeout")
            value = (
                old_result
                if old_method == DETECTION_METHOD_BROWSER
                else new_result
            )
            return {job.identity: dict(value)}

        def worker(name: str, method: str) -> None:
            execution: dict[str, dict[str, str]] = {}
            try:
                detection = (
                    DETECTION_METHOD_BROWSER
                    if method == DETECTION_METHOD_BROWSER
                    else DETECTION_METHOD_STATIC_HTTP
                )
                result = availability.assess_jobs(
                    [job],
                    today=TODAY,
                    online=True,
                    detection_method=detection,
                    execution_results=execution,
                )[job.identity]
                results[name] = result
                executions[name] = execution
            except Exception as error:  # noqa: BLE001
                errors.append(error)

        old_thread = threading.Thread(
            target=worker, args=("old", old_method)
        )
        follower_thread = threading.Thread(
            target=worker, args=("follower", old_method)
        )
        new_thread = threading.Thread(
            target=worker, args=("new", new_method)
        )
        try:
            with patch.object(
                availability, "PROBE_BUDGET_SECONDS", 5.0
            ), patch.object(
                platform_probe,
                "probe_platform_jobs",
                side_effect=platform_probe_jobs,
            ), patch.object(
                browser_probe,
                "probe_browser_jobs",
                side_effect=browser_probe_jobs,
            ):
                old_thread.start()
                self.assertTrue(started.wait(5))
                follower_thread.start()
                time.sleep(0.15)
                self.assertTrue(follower_thread.is_alive())
                new_thread.start()
                new_thread.join(5)
                self.assertFalse(new_thread.is_alive())
                release.set()
                old_thread.join(5)
                follower_thread.join(5)
                self.assertFalse(old_thread.is_alive())
                self.assertFalse(follower_thread.is_alive())
        finally:
            release.set()
            old_thread.join(5)
            follower_thread.join(5)
            new_thread.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(results["old"], new_result)
        self.assertEqual(results["new"], new_result)
        self.assertEqual(results["follower"], new_result)
        self.assertEqual(executions["old"][job.identity], old_result)
        self.assertEqual(executions["new"][job.identity], new_result)
        self.assertIn(job.identity, executions["follower"])
        cache = availability.get_validation_cache()
        self.assertEqual(
            cache.get(
                make_validation_cache_key(
                    job, detection_method=new_method
                )
            ),
            new_result,
        )
        self.assertIsNone(
            cache.get(
                make_validation_cache_key(
                    job, detection_method=old_method
                )
            )
        )
        self.assertEqual(
            availability.effective_availability(job, today=TODAY),
            new_result,
        )

    def test_old_platform_open_late_after_browser_closed(self) -> None:
        self._run_race(
            old_method=DETECTION_METHOD_PLATFORM,
            old_result=OPEN,
            new_method=DETECTION_METHOD_BROWSER,
            new_result=PAGE_CLOSED,
        )

    def test_old_browser_closed_late_after_platform_open(self) -> None:
        self._run_race(
            old_method=DETECTION_METHOD_BROWSER,
            old_result=PAGE_CLOSED,
            new_method=DETECTION_METHOD_PLATFORM,
            new_result=OPEN,
        )


class UnifiedConfigTests(unittest.TestCase):
    def test_agent_and_web_share_the_same_mode_reader(self) -> None:
        self.assertIs(job_tools.job_check_mode, availability.job_check_mode)
        self.assertIs(exploration_service.job_check_mode, availability.job_check_mode)
        cases = (
            (None, "local"),
            ("off", "off"),
            ("local", "local"),
            ("online", "online"),
            (" ONLINE ", "online"),
            ("invalid-value", "local"),
            ("", "local"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                values = {} if raw is None else {"OFFERPILOT_JOB_CHECK": raw}
                with clean_env(values):
                    self.assertEqual(availability.job_check_mode(), expected)
                    self.assertEqual(job_tools.job_check_mode(), expected)
                    self.assertEqual(exploration_service.job_check_mode(), expected)

    def test_browser_and_platform_switches_default_off(self) -> None:
        with clean_env({}):
            self.assertFalse(availability.job_browser_enabled())
            self.assertFalse(availability.job_platform_enabled())
        for raw, expected in (
            ("true", True),
            ("TRUE", True),
            ("1", True),
            ("yes", True),
            ("on", True),
            ("false", False),
            ("0", False),
            ("", False),
            ("unexpected", False),
        ):
            with self.subTest(raw=raw):
                with clean_env(
                    {
                        "OFFERPILOT_JOB_BROWSER_ENABLED": raw,
                        "OFFERPILOT_JOB_PLATFORM_ENABLED": raw,
                    }
                ):
                    self.assertEqual(availability.job_browser_enabled(), expected)
                    self.assertEqual(availability.job_platform_enabled(), expected)

    def test_host_allowlist_reads_exact_domains_from_env_and_local_file(self) -> None:
        with tempfile.TemporaryDirectory(dir=str(Path.cwd())) as temp_dir:
            hosts_file = Path(temp_dir) / "job_hosts.txt"
            hosts_file.write_text(
                "\n".join(
                    [
                        "# 审核通过的精确域名",
                        "radar.example.invalid",
                        "campus.example.invalid, extra.example.invalid # 行内注释",
                        "*.wild.example.invalid",
                        "https://url.example.invalid",
                        "127.0.0.1",
                        "localhost",
                    ]
                ),
                encoding="utf-8",
            )
            with clean_env(
                {
                    "OFFERPILOT_JOB_CHECK": "online",
                    "OFFERPILOT_JOB_HOSTS": "env.example.invalid,*.bad.example.invalid",
                    "OFFERPILOT_JOB_HOSTS_FILE": str(hosts_file),
                }
            ):
                with self.assertLogs("career.jobs.availability", level="WARNING") as logs:
                    hosts = availability.job_allowed_hosts()
                    probe_hosts = link_probe._allowed_hosts()
                self.assertEqual(
                    hosts,
                    frozenset(
                        {
                            "radar.example.invalid",
                            "campus.example.invalid",
                            "extra.example.invalid",
                            "env.example.invalid",
                        }
                    ),
                )
                self.assertEqual(probe_hosts, hosts)
                self.assertTrue(any("job_allowed_hosts_rejected" in line for line in logs.output))

    def test_missing_hosts_file_degrades_to_env_allowlist(self) -> None:
        missing = Path.cwd() / "not-exists-job-hosts-file.txt"
        with clean_env(
            {
                "OFFERPILOT_JOB_HOSTS": "env.example.invalid",
                "OFFERPILOT_JOB_HOSTS_FILE": str(missing),
            }
        ):
            with self.assertLogs("career.jobs.availability", level="WARNING") as logs:
                hosts = availability.job_allowed_hosts()
            self.assertEqual(hosts, frozenset({"env.example.invalid"}))
            self.assertTrue(
                any("job_allowed_hosts_file_unavailable" in line for line in logs.output)
            )


if __name__ == "__main__":
    unittest.main()
