"""最终集成：统一调度、强弱缓存优先级、平台优先与显式浏览器验证（离线）。"""
from __future__ import annotations

import os
import sys
import asyncio
import tempfile
import time
import unittest
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from unittest.mock import patch

from career.business_services import FavoriteService
from career.agent_tools import job_tools
from career.db.memory_repository import MemoryFavoriteRepository
from career.jobs import availability, browser_probe, exploration_service, link_probe, platform_probe, validation_cache
from career.jobs.exploration_errors import JobExplorationInvalidRequestError, JobSnapshotStaleError
from career.jobs.exploration_models import JobReference, job_snapshot_hash
from career.jobs.exploration_service import JobExplorationService, TrustedJobRegistry
from career.jobs.models import Job, JobStatus, RecruitType
from career.jobs.validation_cache import (
    DETECTION_METHOD_BROWSER,
    DETECTION_METHOD_PLATFORM,
    DETECTION_METHOD_STATIC_HTTP,
    TTL_SOURCE_OPEN,
    ValidationCache,
    make_validation_cache_key,
    probe_result_strength,
    ttl_for_probe_result,
)

TODAY = date(2026, 12, 30)
HOST = "final.example.invalid"
CLOSED = {"state": "closed", "link": "reachable", "reason": "page_closed"}
OPEN = {"state": "open", "link": "reachable", "reason": "source_open"}
SUSPECT = {"state": "suspect", "link": "broken", "reason": "http_404"}
UNVERIFIED = {"state": "unknown", "link": "reachable", "reason": "unverified"}
SKIPPED = {"state": "unknown", "link": "unchecked", "reason": "skipped"}
PROBE_ERROR = {"state": "unknown", "link": "error", "reason": "probe_error"}

CONFIG_KEYS = (
    "OFFERPILOT_JOB_CHECK",
    "OFFERPILOT_JOB_BROWSER_ENABLED",
    "OFFERPILOT_JOB_BROWSER_UNPINNED_NETWORK_ACK",
    "OFFERPILOT_JOB_PLATFORM_ENABLED",
    "OFFERPILOT_JOB_HOSTS",
    "OFFERPILOT_JOB_HOSTS_FILE",
)


def make_job(source_job_id: str = "final-1", *, url: str | None = None, **overrides: object) -> Job:
    values: dict[str, object] = {
        "source": "job_radar",
        "source_job_id": source_job_id,
        "title": "合成最终集成岗位",
        "company": "合成公司",
        "cities": ["杭州"],
        "recruit_types": [RecruitType.INTERN],
        "description": "合成岗位正文",
        "requirements": "合成任职要求",
        "status": JobStatus.LISTED,
        "source_url": url if url is not None else f"https://{HOST}/jobs/{source_job_id}",
    }
    values.update(overrides)
    return Job(**values)


@contextmanager
def clean_env(values: dict[str, str]):
    saved = {key: os.environ.get(key) for key in CONFIG_KEYS}
    for key in CONFIG_KEYS:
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


class UnifiedSchedulerTests(unittest.TestCase):
    def setUp(self) -> None:
        availability.clear_validation_cache()

    def tearDown(self) -> None:
        availability.clear_validation_cache()

    def test_platform_preferred_static_fallback_and_shared_deadline(self) -> None:
        platform_job = make_job("platform", url="https://5i5j.zhiye.com/social/detail?jobAdId=00000000-0000-0000-0000-000000000001")
        static_job = make_job("static")
        platform_calls: list[tuple[list[str], float, float]] = []
        static_calls: list[tuple[list[str], float, float]] = []

        def probe_platform(batch, *, budget_s):
            platform_calls.append(([job.identity for job in batch], budget_s, time.monotonic()))
            time.sleep(0.25)
            return {job.identity: dict(CLOSED) for job in batch}

        def probe_static(batch, *, budget_s):
            static_calls.append(([job.identity for job in batch], budget_s, time.monotonic()))
            return {job.identity: dict(UNVERIFIED) for job in batch}

        with clean_env({"OFFERPILOT_JOB_CHECK": "online", "OFFERPILOT_JOB_PLATFORM_ENABLED": "1"}):
            with patch.object(platform_probe, "supported_jobs", return_value=[platform_job]):
                with patch.object(platform_probe, "probe_platform_jobs", side_effect=probe_platform):
                    with patch.object(link_probe, "probe_jobs", side_effect=probe_static):
                        results = availability.assess_jobs([platform_job, static_job], today=TODAY, online=True)
        self.assertEqual(results[platform_job.identity], CLOSED)
        self.assertEqual(results[static_job.identity], UNVERIFIED)
        self.assertEqual([call[0] for call in platform_calls], [[platform_job.identity]])
        self.assertEqual([call[0] for call in static_calls], [[static_job.identity]])
        # 两组并发启动并分别只拿到不超过同一 2 秒预算的剩余时间，而非串联两个 2 秒。
        self.assertLess(platform_calls[0][1], 2.01)
        self.assertLess(static_calls[0][1], 2.01)
        self.assertLess(abs(static_calls[0][2] - platform_calls[0][2]), 0.20)

    def test_platform_disabled_never_consults_platform_routes(self) -> None:
        job = make_job("disabled")
        with clean_env({"OFFERPILOT_JOB_CHECK": "online"}):
            with patch.object(platform_probe, "supported_jobs", side_effect=AssertionError("平台未开启不得路由")):
                with patch.object(link_probe, "probe_jobs", return_value={job.identity: dict(UNVERIFIED)}) as stub:
                    result = availability.assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(result[job.identity], UNVERIFIED)
        stub.assert_called_once()

    def test_platform_batch_shares_six_job_limit(self) -> None:
        jobs = [
            make_job(f"mix-{index}", url=f"https://5i5j.zhiye.com/social/detail?jobAdId=00000000-0000-0000-0000-{index:012d}")
            for index in range(4)
        ] + [make_job(f"http-{index}") for index in range(4)]
        platform_batches: list[list[str]] = []
        static_batches: list[list[str]] = []

        def probe_platform(batch, *, budget_s):
            platform_batches.append([job.identity for job in batch])
            return {job.identity: dict(CLOSED) for job in batch}

        def probe_static(batch, *, budget_s):
            static_batches.append([job.identity for job in batch])
            return {job.identity: dict(UNVERIFIED) for job in batch}

        with clean_env({"OFFERPILOT_JOB_CHECK": "online", "OFFERPILOT_JOB_PLATFORM_ENABLED": "1"}):
            with patch.object(platform_probe, "supported_jobs", return_value=jobs[:4]):
                with patch.object(platform_probe, "probe_platform_jobs", side_effect=probe_platform):
                    with patch.object(link_probe, "probe_jobs", side_effect=probe_static):
                        results = availability.assess_jobs(jobs, today=TODAY, online=True)
        self.assertEqual(sum(len(batch) for batch in platform_batches), 4)
        self.assertEqual(sum(len(batch) for batch in static_batches), 2)
        self.assertEqual(len(results), len(jobs))
        for job in jobs[6:]:
            self.assertEqual(results[job.identity], {"state": "unknown", "link": "unchecked", "reason": "unverified"})

    def test_default_online_flow_never_calls_browser_even_when_enabled(self) -> None:
        job = make_job("no-default-browser")
        with clean_env({
            "OFFERPILOT_JOB_CHECK": "online",
            "OFFERPILOT_JOB_BROWSER_ENABLED": "1",
            "OFFERPILOT_JOB_HOSTS": HOST,
        }):
            with patch.object(browser_probe, "probe_browser_jobs", side_effect=AssertionError("默认流程不得启动浏览器")):
                with patch.object(link_probe, "probe_jobs", return_value={job.identity: dict(UNVERIFIED)}):
                    result = availability.assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(result[job.identity], UNVERIFIED)

    def test_browser_cache_isolation_and_force_refresh(self) -> None:
        job = make_job("browser-refresh")
        calls = 0

        def probe_browser(batch, *, budget_s):
            nonlocal calls
            calls += 1
            return {job.identity: dict(CLOSED)}

        with clean_env({
            "OFFERPILOT_JOB_CHECK": "online",
            "OFFERPILOT_JOB_BROWSER_ENABLED": "1",
        }):
            with patch.object(browser_probe, "probe_browser_jobs", side_effect=probe_browser):
                with patch.object(link_probe, "probe_jobs", side_effect=AssertionError("显式浏览器不得回退静态")):
                    first = availability.assess_jobs([job], today=TODAY, online=True, detection_method=DETECTION_METHOD_BROWSER)
                    second = availability.assess_jobs([job], today=TODAY, online=True, detection_method=DETECTION_METHOD_BROWSER)
                    third = availability.assess_jobs([job], today=TODAY, online=True, detection_method=DETECTION_METHOD_BROWSER, force_refresh=True)
        self.assertEqual(first[job.identity], CLOSED)
        self.assertEqual(second[job.identity], CLOSED)
        self.assertEqual(third[job.identity], CLOSED)
        self.assertEqual(calls, 2)
        cache = availability.get_validation_cache()
        self.assertIsNone(cache.get(make_validation_cache_key(job, detection_method=DETECTION_METHOD_STATIC_HTTP)))
        self.assertEqual(cache.get(make_validation_cache_key(job, detection_method=DETECTION_METHOD_BROWSER)), CLOSED)

    def test_strong_cached_evidence_beats_weak_cache_without_probe(self) -> None:
        job = make_job("strong-cache")
        cache = availability.get_validation_cache()
        cache.set(make_validation_cache_key(job, detection_method=DETECTION_METHOD_STATIC_HTTP), UNVERIFIED, 60)
        cache.set(make_validation_cache_key(job, detection_method=DETECTION_METHOD_BROWSER), CLOSED, 60)
        with clean_env({
            "OFFERPILOT_JOB_CHECK": "online",
            "OFFERPILOT_JOB_BROWSER_ENABLED": "1",
            "OFFERPILOT_JOB_PLATFORM_ENABLED": "1",
        }):
            with patch.object(browser_probe, "probe_browser_jobs", side_effect=AssertionError("强缓存命中不得联网")):
                with patch.object(link_probe, "probe_jobs", side_effect=AssertionError("强缓存命中不得联网")):
                    with patch.object(platform_probe, "probe_platform_jobs", side_effect=AssertionError("强缓存命中不得联网")):
                        with patch.object(platform_probe, "supported_jobs", return_value=[]):
                            result = availability.assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(result[job.identity], CLOSED)

    def test_platform_open_state_is_cached_and_reused(self) -> None:
        job = make_job("platform-open")
        cache = availability.get_validation_cache()
        cache.set(make_validation_cache_key(job, detection_method=DETECTION_METHOD_PLATFORM), OPEN, 60)
        with clean_env({"OFFERPILOT_JOB_CHECK": "online", "OFFERPILOT_JOB_PLATFORM_ENABLED": "1"}):
            with patch.object(platform_probe, "supported_jobs", return_value=[job]):
                with patch.object(platform_probe, "probe_platform_jobs", side_effect=AssertionError("开放缓存命中不得联网")):
                    with patch.object(link_probe, "probe_jobs", side_effect=AssertionError("开放缓存命中不得联网")):
                        result = availability.assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(result[job.identity], OPEN)

    def test_weak_result_cannot_overwrite_valid_strong_cache_entry(self) -> None:
        cache = ValidationCache(capacity=10)
        job = make_job("no-downgrade")
        key = make_validation_cache_key(job, detection_method=DETECTION_METHOD_BROWSER)
        cached, leader = cache.acquire(key)
        assert leader is not None
        self.assertIsNone(cached)
        self.assertEqual(leader.finish(CLOSED, 60), CLOSED)
        _, leader = cache.acquire(key, ignore_cached=True)
        assert leader is not None
        effective = leader.finish(UNVERIFIED, 60)
        self.assertEqual(effective, CLOSED)
        self.assertEqual(cache.get(key), CLOSED)
        self.assertGreater(probe_result_strength(CLOSED), probe_result_strength(UNVERIFIED))
        self.assertGreater(probe_result_strength(OPEN), probe_result_strength(SUSPECT))
        self.assertEqual(ttl_for_probe_result(OPEN), TTL_SOURCE_OPEN)

    def test_agent_and_web_accept_same_open_and_strong_states(self) -> None:
        identity = "job_radar:consistency"
        for state, reason in (("closed", "page_closed"), ("open", "source_open"),
                              ("suspect", "http_404"), ("unknown", "unverified")):
            raw = {"state": state, "link": "reachable" if state != "suspect" else "broken", "reason": reason}
            web_entry = exploration_service._availability_entry(raw)
            agent_entry = job_tools._job_check_entry({identity: raw}, identity)
            self.assertIsNotNone(web_entry)
            self.assertIsNotNone(agent_entry)
            self.assertEqual(web_entry["state"], agent_entry["state"])
            self.assertEqual(web_entry["reason"], agent_entry["reason"])
            self.assertEqual(agent_entry["link"], raw["link"])


class BrowserVerificationServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        availability.clear_validation_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.registry = TrustedJobRegistry(Path(self.tmp.name) / "trusted.json")
        self.service = JobExplorationService(
            favorite_service=FavoriteService(MemoryFavoriteRepository()),
            registry=self.registry,
            today_provider=lambda: TODAY,
        )
        self.job = make_job("browser-service")
        self.item = self.registry.record_jobs(
            [self.job], origin="search", source_label="Job Radar", snapshot_kind="historical_snapshot"
        )[0]
        self.ref = JobReference(job_identity=self.job.identity, snapshot_hash=self.item.snapshot_hash)

    def tearDown(self) -> None:
        availability.clear_validation_cache()

    def test_switch_guards_return_clear_business_errors(self) -> None:
        with clean_env({"OFFERPILOT_JOB_CHECK": "local"}):
            with self.assertRaises(JobExplorationInvalidRequestError) as local_error:
                self.service.verify_job_browser(self.ref)
        self.assertIn("online", str(local_error.exception))
        with clean_env({"OFFERPILOT_JOB_CHECK": "online"}):
            with self.assertRaises(JobExplorationInvalidRequestError) as disabled:
                self.service.verify_job_browser(self.ref)
        self.assertIn("OFFERPILOT_JOB_BROWSER_ENABLED", str(disabled.exception))

    def test_trusted_identity_only_and_browser_result_updates_response(self) -> None:
        calls: list[dict] = []

        def fake_assess(jobs, **kwargs):
            calls.append({"jobs": [job.identity for job in jobs], **kwargs})
            execution = kwargs.get("execution_results")
            if execution is not None:
                execution[self.job.identity] = dict(CLOSED)
            return {self.job.identity: dict(CLOSED)}

        with clean_env({"OFFERPILOT_JOB_CHECK": "online", "OFFERPILOT_JOB_BROWSER_ENABLED": "1"}):
            with patch.object(availability, "assess_jobs", side_effect=fake_assess):
                response = self.service.verify_job_browser(self.ref)
                with self.assertRaises(JobSnapshotStaleError):
                    self.service.verify_job_browser(JobReference(
                        job_identity=self.job.identity, snapshot_hash="0" * 64,
                    ))
        self.assertTrue(response.updated)
        self.assertEqual(response.item.availability_state, "closed")
        self.assertEqual(response.item.availability_reason, "page_closed")
        self.assertEqual(calls[0]["jobs"], [self.job.identity])
        self.assertEqual(calls[0]["detection_method"], DETECTION_METHOD_BROWSER)
        self.assertTrue(calls[0]["force_refresh"])
        self.assertEqual(self.registry.get(self.job.identity).job.source_url, self.job.source_url)

    def test_missing_playwright_and_probe_failure_preserve_history(self) -> None:
        with clean_env({"OFFERPILOT_JOB_CHECK": "online", "OFFERPILOT_JOB_BROWSER_ENABLED": "1"}):
            with patch.object(availability, "assess_jobs", return_value={self.job.identity: dict(SKIPPED)}):
                with patch("career.jobs.exploration_service._browser_probe_available", return_value=False):
                    skipped = self.service.verify_job_browser(self.ref)
            with patch.object(availability, "assess_jobs", return_value={self.job.identity: dict(PROBE_ERROR)}):
                failed = self.service.verify_job_browser(self.ref)
        self.assertFalse(skipped.updated)
        self.assertIn("Playwright", skipped.message)
        self.assertFalse(failed.updated)
        self.assertIn("保留", failed.message)

    def test_skipped_browser_execution_keeps_cached_closed_without_success(self) -> None:
        job = make_job("browser-skipped-history")
        item = self.registry.record_jobs(
            [job], origin="search", source_label="Job Radar", snapshot_kind="historical_snapshot"
        )[0]
        ref = JobReference(job_identity=job.identity, snapshot_hash=item.snapshot_hash)
        cache = availability.get_validation_cache()
        cache.set(
            make_validation_cache_key(
                job, detection_method=DETECTION_METHOD_STATIC_HTTP
            ),
            CLOSED,
            60,
        )
        with clean_env({
            "OFFERPILOT_JOB_CHECK": "online",
            "OFFERPILOT_JOB_BROWSER_ENABLED": "1",
        }):
            with patch.object(
                browser_probe,
                "_load_playwright",
                return_value=lambda: (_ for _ in ()).throw(
                    AssertionError("browser must not launch without ack")
                ),
            ):
                response = self.service.verify_job_browser(ref)
        self.assertFalse(response.updated)
        self.assertEqual(response.item.availability_state, "closed")
        self.assertIn("沿用", response.message)
        self.assertEqual(
            cache.get(
                make_validation_cache_key(
                    job, detection_method=DETECTION_METHOD_STATIC_HTTP
                )
            ),
            CLOSED,
        )

    def test_local_closed_recheck_skip_keeps_historical_open_without_success(self) -> None:
        closed_job = make_job("local-closed-historical-open", status=JobStatus.CLOSED)
        item = self.registry.record_jobs(
            [closed_job], origin="search", source_label="Job Radar", snapshot_kind="historical_snapshot"
        )[0]
        ref = JobReference(job_identity=closed_job.identity, snapshot_hash=item.snapshot_hash)
        cache = availability.get_validation_cache()
        cache.set(
            make_validation_cache_key(
                closed_job, detection_method=DETECTION_METHOD_STATIC_HTTP
            ),
            OPEN,
            60,
        )
        with clean_env({
            "OFFERPILOT_JOB_CHECK": "online",
            "OFFERPILOT_JOB_PLATFORM_ENABLED": "1",
            "OFFERPILOT_JOB_HOSTS": HOST,
        }):
            with patch.object(
                availability,
                "_run_probe_groups",
                return_value={
                    DETECTION_METHOD_STATIC_HTTP: {
                        closed_job.identity: dict(SKIPPED)
                    }
                },
            ):
                response = self.service.verify_job_browser(ref)
        self.assertFalse(response.updated)
        self.assertEqual(response.item.availability_state, "open")
        self.assertIn("沿用", response.message)

    def test_local_closed_job_uses_platform_recheck_and_can_restore(self) -> None:
        closed_job = make_job("already-closed", status=JobStatus.CLOSED)
        item = self.registry.record_jobs(
            [closed_job], origin="search", source_label="Job Radar", snapshot_kind="historical_snapshot"
        )[0]
        ref = JobReference(job_identity=closed_job.identity, snapshot_hash=item.snapshot_hash)
        with clean_env({"OFFERPILOT_JOB_CHECK": "online", "OFFERPILOT_JOB_BROWSER_ENABLED": "1"}):
            with patch.object(availability, "assess_jobs", side_effect=AssertionError("本地关闭不应再探测")):
                response = self.service.verify_job_browser(ref)
        self.assertFalse(response.updated)
        self.assertEqual(response.item.availability_state, "closed")
        self.assertIn("OFFERPILOT_JOB_PLATFORM_ENABLED", response.message)

        with clean_env({
            "OFFERPILOT_JOB_CHECK": "online",
            "OFFERPILOT_JOB_BROWSER_ENABLED": "1",
            "OFFERPILOT_JOB_PLATFORM_ENABLED": "1",
        }):
            def fake_open(jobs, **kwargs):
                execution = kwargs.get("execution_results")
                if execution is not None:
                    execution[closed_job.identity] = dict(OPEN)
                return {closed_job.identity: dict(OPEN)}

            with patch.object(
                availability, "assess_jobs", side_effect=fake_open
            ) as assess:
                restored = self.service.verify_job_browser(ref)
        self.assertTrue(restored.updated)
        self.assertEqual(restored.item.availability_state, "open")
        self.assertEqual(restored.item.availability_reason, "source_open")
        self.assertEqual(assess.call_args.kwargs["detection_method"], DETECTION_METHOD_STATIC_HTTP)
        self.assertTrue(assess.call_args.kwargs["force_refresh"])

    def test_manual_source_without_radar_url_is_rejected(self) -> None:
        manual_job = make_job("manual-browser", source="manual", source_url=None)
        item = self.registry.record_jobs(
            [manual_job], origin="manual_import", source_label="手动导入", snapshot_kind="manual_import"
        )[0]
        ref = JobReference(job_identity=manual_job.identity, snapshot_hash=job_snapshot_hash(manual_job))
        with clean_env({"OFFERPILOT_JOB_CHECK": "online", "OFFERPILOT_JOB_BROWSER_ENABLED": "1"}):
            with self.assertRaises(JobExplorationInvalidRequestError):
                self.service.verify_job_browser(ref)
        self.assertEqual(self.registry.get(manual_job.identity).snapshot_hash, ref.snapshot_hash)
        self.assertIsNotNone(item)


class BrowserResourceCleanupTests(unittest.TestCase):
    def test_idle_close_skips_newer_activity_and_releases_browser(self) -> None:
        class FakeBrowser:
            def __init__(self) -> None:
                self.closed = False

            async def close(self) -> None:
                self.closed = True

        class FakePlaywright:
            def __init__(self) -> None:
                self.stopped = False

            async def stop(self) -> None:
                self.stopped = True

        manager = browser_probe._BrowserManager()
        browser = FakeBrowser()
        playwright = FakePlaywright()
        old_activity = manager.note_use()
        new_activity = manager.note_use()

        async def scenario() -> None:
            manager._launch_lock = asyncio.Lock()
            manager._browser = browser
            manager._playwright = playwright
            await manager._close_if_idle(old_activity)
            self.assertFalse(browser.closed)
            self.assertFalse(playwright.stopped)
            await manager._close_if_idle(new_activity)
            self.assertTrue(browser.closed)
            self.assertTrue(playwright.stopped)
            self.assertIsNone(manager._browser)
            self.assertIsNone(manager._playwright)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
