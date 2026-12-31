"""岗位探索 Web 接入岗位有效性检测的离线测试（固定日期，不访问真实网络）。"""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx

from career.business_services import FavoriteService
from career.db.memory_repository import MemoryFavoriteRepository
from career.jobs import availability, link_probe
from career.jobs.exploration_models import (
    JobExplorationMatchRequest,
    JobExplorationSearchRequest,
    JobReference,
    TrustedJobHandoffRequest,
    job_snapshot_hash,
)
from career.jobs.exploration_errors import JobExplorationInvalidRequestError
from career.jobs.exploration_service import JobExplorationService, TrustedJobRegistry
from career.jobs.models import (
    Job,
    JobSearchResult,
    JobSearchStatus,
    JobStatus,
    RecruitType,
)
from career.jobs.service import JobService
from career.jobs.validation_cache import (
    DETECTION_METHOD_PLATFORM,
    DETECTION_METHOD_STATIC_HTTP,
    make_validation_cache_key,
)
from career.matching.service import MatchingService
from career.schemas import ConfirmedResume, EvidenceFact, JobPreferences, ResumeProfile, Skill

TODAY = date(2026, 12, 30)
CONFIRMED_AT = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
HOST = "radar.example.invalid"


def make_resume() -> ConfirmedResume:
    return ConfirmedResume(
        profile=ResumeProfile(
            name=EvidenceFact(value="林知夏", evidence="林知夏"),
            school=EvidenceFact(value="青禾理工大学", evidence="青禾理工大学"),
            skills=[Skill(name="Python", evidence="Python")],
        ),
        preferences=JobPreferences(target_cities=["杭州"], target_roles=["后端开发"]),
        confirmed_at=CONFIRMED_AT,
    )


def make_job(
    *, source: str = "job_radar", source_job_id: str = "J1", **overrides: object
) -> Job:
    data: dict[str, object] = {
        "source": source,
        "source_job_id": source_job_id,
        "title": "后端开发实习生",
        "company": "青禾合成科技有限公司",
        "cities": ["杭州"],
        "recruit_types": [RecruitType.INTERN],
        "description": "参与合成业务系统的后端开发。",
        "requirements": "熟悉 Python。",
        "status": JobStatus.LISTED,
        "detail_url": "https://jobs.example.invalid/j/1",
        "source_url": f"https://{HOST}/{source_job_id}",
    }
    data.update(overrides)
    return Job(**data)


def build_day_jobs() -> list[Job]:
    """共同样例 J1~J7（合成示例域名，不访问真实网站）。"""
    return [
        make_job(source_job_id="J1", status=JobStatus.CLOSED),
        make_job(source_job_id="J2", deadline=date(2026, 12, 29)),
        make_job(source_job_id="J3"),
        make_job(source_job_id="J4"),
        make_job(
            source="offerdao",
            source_job_id="88#0",
            source_url=None,
            detail_url="https://offerdao.example.invalid/j/88",
        ),
        make_job(
            source="offerdao",
            source_job_id="88#1",
            source_url=None,
            detail_url="https://offerdao.example.invalid/j/88",
            deadline=TODAY,
        ),
        make_job(source_job_id="J7"),
    ]


class FakeProvider:
    def __init__(self, source: str, jobs: list[Job]):
        self.source = source
        self.jobs = jobs
        self.queries = []

    def search(self, query):
        self.queries.append(query)
        if not self.jobs:
            return JobSearchResult(source=self.source, status=JobSearchStatus.EMPTY)
        return JobSearchResult(
            source=self.source, status=JobSearchStatus.OK, jobs=list(self.jobs)
        )


CLOSED_PAGE = (
    "<html><body>"
    "<h1>后端开发实习生</h1>"
    "<div class='job-status'>该职位已停止招聘，已下架</div>"
    "<section class='recommend'>推荐职位 <a href='/apply'>立即投递</a></section>"
    "</body></html>"
)
OPEN_PAGE = (
    "<html><body><main class='job-detail'>"
    "<h1>后端开发实习生</h1><p>岗位职责：参与合成业务开发。</p>"
    "</main></body></html>"
)
EMPTY_PAGE = "<html><body></body></html>"


def mock_transport(requests_log: list[str], *, error: Exception | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requests_log.append(url)
        if error is not None:
            raise error
        path = urlsplit(url).path
        if path.startswith("/wecruit/positionInfo/listPositionDetail/"):
            return httpx.Response(
                200,
                json={
                    "state": "200",
                    "data": {
                        "postId": "hotjob-open-1",
                        "postName": "开放岗位",
                        "canDelivery": True,
                    },
                },
            )
        if path == "/J1":
            return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, content=EMPTY_PAGE.encode())
        if path == "/J3":
            return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, content=CLOSED_PAGE.encode())
        if path == "/J4":
            return httpx.Response(404, headers={"content-type": "text/html; charset=utf-8"}, content=b"Not Found")
        if path == "/J410":
            return httpx.Response(410, headers={"content-type": "text/html; charset=utf-8"}, content=b"Gone")
        if path == "/J7":
            return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, content=EMPTY_PAGE.encode())
        if path.startswith("/open/"):
            return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, content=OPEN_PAGE.encode())
        raise AssertionError(f"未预期的 HTTP 请求：{url}")

    return httpx.MockTransport(handler)


class JobExplorationAvailabilityTests(unittest.TestCase):
    def setUp(self):
        availability.clear_validation_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.registry = TrustedJobRegistry(Path(self.tmp.name) / "trusted.json")
        self.resume = make_resume()
        self.favorite_service = FavoriteService(MemoryFavoriteRepository())

    def build_service(
        self,
        jobs: list[Job],
        *,
        matching: MatchingService | None = None,
        assistant_service=None,
    ) -> JobExplorationService:
        radar = FakeProvider("job_radar", [j for j in jobs if j.source == "job_radar"])
        offerdao = FakeProvider("offerdao", [j for j in jobs if j.source == "offerdao"])
        self.providers = {"job_radar": radar, "offerdao": offerdao}
        return JobExplorationService(
            job_service=JobService(self.providers),
            favorite_service=self.favorite_service,
            matching_service=matching or MatchingService(),
            confirmed_resume_provider=lambda: self.resume,
            registry=self.registry,
            assistant_service=assistant_service,
            today_provider=lambda: TODAY,
        )

    def search(self, service: JobExplorationService, **overrides):
        payload = JobExplorationSearchRequest(cities=["杭州"], limit=20, **overrides)
        with self.env():
            return service.search(payload)

    def match(self, service: JobExplorationService, items, *, as_of: date = TODAY):
        refs = [
            JobReference(job_identity=item.job.identity, snapshot_hash=item.snapshot_hash)
            for item in items
        ]
        with self.env():
            return service.match_batch(
                JobExplorationMatchRequest(
                    scope="search", job_refs=refs, confirmed=True, as_of=as_of
                )
            )

    @staticmethod
    def env(**values: str):
        class _Env:
            def __enter__(self):
                self.patcher = patch.dict(os.environ, values, clear=False)
                self.patcher.start()
                return self

            def __exit__(self, *args):
                self.patcher.stop()

        return _Env()

    def test_search_uses_local_only_no_network_and_preserves_order_and_stats(self):
        jobs = build_day_jobs()
        service = self.build_service(jobs)
        with patch.dict(
            os.environ,
            {"OFFERPILOT_JOB_CHECK": "online", "OFFERPILOT_JOB_HOSTS": HOST},
            clear=False,
        ):
            with patch.object(
                link_probe, "_build_transport", side_effect=AssertionError("搜索不得发起外网请求")
            ), patch.object(availability, "assess_jobs", wraps=availability.assess_jobs) as spy:
                response = service.search(
                    JobExplorationSearchRequest(cities=["杭州"], limit=3, offset=2)
                )
        self.assertEqual(spy.call_args.kwargs["online"], False)
        self.assertEqual(spy.call_args.kwargs["today"], TODAY)
        by_id = {item.job.source_job_id: item for item in response.jobs}
        # 搜索保留来源顺序、分页字段与查询统计；不覆盖来源 status 和链接字段。
        expected_order = [j.identity for j in self.providers["job_radar"].jobs] + [
            j.identity for j in self.providers["offerdao"].jobs
        ]
        self.assertEqual([item.job.identity for item in response.jobs], expected_order)
        self.assertEqual((response.limit, response.offset), (3, 2))
        self.assertEqual(self.providers["job_radar"].queries[0].limit, 3)
        self.assertEqual(self.providers["job_radar"].queries[0].offset, 2)
        self.assertEqual(response.source_statuses[0].result_count, 5)
        self.assertEqual(by_id["J1"].availability_state, "closed")
        self.assertEqual(by_id["J1"].availability_reason, "source_closed")
        self.assertEqual(by_id["J1"].job.status, JobStatus.CLOSED)
        self.assertEqual(by_id["J2"].availability_state, "expired")
        self.assertEqual(by_id["J2"].availability_reason, "deadline_passed")
        for item in response.jobs[2:4] + [by_id["J7"]]:
            self.assertEqual(item.availability_state, "unknown")
            self.assertEqual(item.availability_reason, "unverified")
        # OfferDao 没有原始 URL 但有平台详情，不被过滤、不编造来源链接。
        for item in (by_id["88#0"], by_id["88#1"]):
            self.assertEqual(item.availability_state, "unknown")
            self.assertEqual(item.availability_reason, "no_url")
            self.assertEqual(item.availability_link, "missing")
            self.assertIsNone(item.job.source_url)
            self.assertEqual(item.job.detail_url, "https://offerdao.example.invalid/j/88")
            self.assertIsNone(item.job.apply_url)
        # 截止当天仍保留（不被判为过期）。
        self.assertEqual(by_id["88#1"].job.deadline, TODAY)

    def test_local_match_excludes_closed_and_expired_and_keeps_offerdao(self):
        jobs = build_day_jobs()
        service = self.build_service(jobs)
        search = self.search(service)
        result = self.match(service, search.jobs)
        self.assertEqual(result.counts["hard_mismatch"], 0)
        self.assertEqual(len(result.matches), 5)
        matched_ids = {m.item.job.identity for m in result.matches}
        self.assertEqual(
            matched_ids,
            {
                "job_radar:J3",
                "job_radar:J4",
                "offerdao:88#0",
                "offerdao:88#1",
                "job_radar:J7",
            },
        )
        self.assertEqual(len(result.excluded), 2)
        excluded = {item.job_identity: item for item in result.excluded}
        self.assertEqual(excluded["job_radar:J1"].state, "closed")
        self.assertEqual(excluded["job_radar:J1"].reason, "source_closed")
        self.assertEqual(excluded["job_radar:J2"].state, "expired")
        self.assertEqual(excluded["job_radar:J2"].reason, "deadline_passed")
        # suspect/unknown（含无 URL 与截止当天）保留匹配资格并带提示字段。
        by_id = {m.item.job.identity: m.item for m in result.matches}
        self.assertEqual(by_id["offerdao:88#0"].availability_reason, "no_url")
        self.assertEqual(by_id["offerdao:88#1"].availability_reason, "no_url")
        self.assertEqual(by_id["job_radar:J3"].availability_state, "unknown")
        self.assertTrue(any("已排除 2 个" in warning for warning in result.warnings))

    def test_invalid_mode_falls_back_to_local(self):
        jobs = build_day_jobs()
        service = self.build_service(jobs)
        with patch.dict(os.environ, {"OFFERPILOT_JOB_CHECK": "invalid-value"}, clear=False):
            search = service.search(JobExplorationSearchRequest(cities=["杭州"], limit=20))
            refs = [
                JobReference(job_identity=item.job.identity, snapshot_hash=item.snapshot_hash)
                for item in search.jobs
            ]
            result = service.match_batch(
                JobExplorationMatchRequest(
                    scope="search", job_refs=refs, confirmed=True, as_of=TODAY
                )
            )
        self.assertEqual(len(result.matches), 5)
        self.assertEqual(len(result.excluded), 2)

    def test_off_mode_preserves_original_behavior(self):
        jobs = build_day_jobs()
        service = self.build_service(jobs)
        with patch.dict(os.environ, {"OFFERPILOT_JOB_CHECK": "off"}, clear=False):
            search = service.search(JobExplorationSearchRequest(cities=["杭州"], limit=20))
            self.assertTrue(all(item.availability_state is None for item in search.jobs))
            refs = [
                JobReference(job_identity=item.job.identity, snapshot_hash=item.snapshot_hash)
                for item in search.jobs
            ]
            result = service.match_batch(
                JobExplorationMatchRequest(
                    scope="search", job_refs=refs, confirmed=True, as_of=TODAY
                )
            )
        self.assertEqual(len(result.matches), 7)
        self.assertEqual(result.excluded, [])
        self.assertEqual(result.warnings, [])
        self.assertTrue(all(m.item.availability_state is None for m in result.matches))
        by_id = {m.item.job.source_job_id: m for m in result.matches}
        self.assertEqual(by_id["J1"].category, "hard_mismatch")
        self.assertEqual(by_id["J2"].category, "hard_mismatch")

    def test_all_closed_returns_empty_without_calling_matcher(self):
        jobs = [
            make_job(source_job_id="C1", status=JobStatus.CLOSED),
            make_job(source_job_id="C2", deadline=date(2026, 12, 1)),
        ]
        matching = MatchingService()
        service = self.build_service(jobs, matching=matching)
        search = self.search(service)
        with patch.object(matching, "match", wraps=matching.match) as spy:
            result = self.match(service, search.jobs)
        spy.assert_not_called()
        self.assertEqual(result.matches, [])
        self.assertEqual(result.counts["condition_match"], 0)
        self.assertEqual(result.counts["needs_review"], 0)
        self.assertEqual(result.counts["hard_mismatch"], 0)
        self.assertEqual(len(result.excluded), 2)
        self.assertTrue(any("均已关闭或超过截止日期" in w for w in result.warnings))
        self.assertTrue(any("收藏与投递历史保持不变" in w for w in result.warnings))
        self.assertTrue(service.get_match_batch(result.batch_id).is_current)

    def test_online_page_closed_excludes_and_404_kept_as_suspect(self):
        jobs = build_day_jobs()
        service = self.build_service(jobs)
        # 搜索阶段只做本地判定，不触发 HTTP。
        with patch.dict(os.environ, {"OFFERPILOT_JOB_CHECK": "online"}, clear=False):
            with patch.object(
                link_probe, "_build_transport", side_effect=AssertionError("搜索不得发起外网请求")
            ):
                search = service.search(JobExplorationSearchRequest(cities=["杭州"], limit=20))
        requests_log: list[str] = []
        transport = mock_transport(requests_log)
        with patch.dict(
            os.environ,
            {"OFFERPILOT_JOB_CHECK": "online", "OFFERPILOT_JOB_HOSTS": HOST},
            clear=False,
        ):
            with patch.object(link_probe, "_build_transport", return_value=transport):
                refs = [
                    JobReference(job_identity=item.job.identity, snapshot_hash=item.snapshot_hash)
                    for item in search.jobs
                ]
                result = service.match_batch(
                    JobExplorationMatchRequest(
                        scope="search", job_refs=refs, confirmed=True, as_of=TODAY
                    )
                )
        self.assertEqual(
            sorted(urlsplit(url).path for url in requests_log),
            ["/J1", "/J3", "/J4", "/J7"],
        )
        self.assertEqual(len(result.matches), 4)
        excluded = {item.job_identity: item for item in result.excluded}
        self.assertEqual(excluded["job_radar:J3"].state, "closed")
        self.assertEqual(excluded["job_radar:J3"].reason, "page_closed")
        self.assertEqual(excluded["job_radar:J1"].state, "closed")
        self.assertEqual(excluded["job_radar:J2"].state, "expired")
        by_id = {m.item.job.identity: m.item for m in result.matches}
        # HTTP 404 只标记存疑并保留匹配资格，不排除。
        self.assertEqual(by_id["job_radar:J4"].availability_state, "suspect")
        self.assertEqual(by_id["job_radar:J4"].availability_reason, "http_404")
        self.assertEqual(by_id["job_radar:J4"].availability_link, "broken")
        self.assertIn("job_radar:J4", by_id)
        # OfferDao 未探测且保留。
        self.assertEqual(by_id["offerdao:88#0"].availability_reason, "no_url")
        self.assertEqual(by_id["offerdao:88#1"].availability_reason, "no_url")

    def test_http_410_marked_suspect_and_kept(self):
        job = make_job(source_job_id="J410")
        service = self.build_service([job])
        search = self.search(service)
        requests_log: list[str] = []
        with patch.dict(
            os.environ,
            {"OFFERPILOT_JOB_CHECK": "online", "OFFERPILOT_JOB_HOSTS": HOST},
            clear=False,
        ):
            with patch.object(link_probe, "_build_transport", return_value=mock_transport(requests_log)):
                result = self.match(service, search.jobs)
        self.assertEqual(result.excluded, [])
        self.assertEqual(len(result.matches), 1)
        item = result.matches[0].item
        self.assertEqual(item.availability_state, "suspect")
        self.assertEqual(item.availability_reason, "http_410")
        self.assertEqual(item.availability_link, "broken")

    def test_online_http_200_closed_single_job_returns_understandable_empty(self):
        job = make_job(source_job_id="J3")
        matching = MatchingService()
        service = self.build_service([job], matching=matching)
        search = self.search(service)
        requests_log: list[str] = []
        with patch.dict(
            os.environ,
            {"OFFERPILOT_JOB_CHECK": "online", "OFFERPILOT_JOB_HOSTS": HOST},
            clear=False,
        ):
            with patch.object(link_probe, "_build_transport", return_value=mock_transport(requests_log)):
                with patch.object(matching, "match", wraps=matching.match) as spy:
                    result = self.match(service, search.jobs)
        spy.assert_not_called()
        self.assertEqual(result.matches, [])
        self.assertEqual(len(result.excluded), 1)
        self.assertEqual(result.excluded[0].state, "closed")
        self.assertEqual(result.excluded[0].reason, "page_closed")
        self.assertTrue(any("均已关闭或超过截止日期" in w for w in result.warnings))

    def test_network_error_degrades_and_keeps_suspect_unknown(self):
        jobs = build_day_jobs()
        service = self.build_service(jobs)
        search = self.search(service)
        requests_log: list[str] = []
        transport = mock_transport(requests_log, error=httpx.ConnectError("合成网络故障"))
        with patch.dict(
            os.environ,
            {"OFFERPILOT_JOB_CHECK": "online", "OFFERPILOT_JOB_HOSTS": HOST},
            clear=False,
        ):
            with patch.object(link_probe, "_build_transport", return_value=transport):
                result = self.match(service, search.jobs)
        self.assertEqual(len(result.matches), 5)
        self.assertEqual(
            {item.job_identity for item in result.excluded},
            {"job_radar:J1", "job_radar:J2"},
        )
        self.assertTrue(any("原链接检测异常" in w for w in result.warnings))
        by_id = {m.item.job.identity: m.item for m in result.matches}
        for identity in ("job_radar:J3", "job_radar:J4", "job_radar:J7"):
            self.assertEqual(by_id[identity].availability_state, "unknown")
            self.assertEqual(by_id[identity].availability_reason, "probe_error")
        self.assertEqual(by_id["offerdao:88#0"].availability_reason, "no_url")

    def test_dependency_exception_still_blocks_closed_and_expired(self):
        jobs = build_day_jobs()
        service = self.build_service(jobs)
        with patch.dict(os.environ, {"OFFERPILOT_JOB_CHECK": "local"}, clear=False):
            with patch.object(availability, "assess_jobs", side_effect=RuntimeError("合成依赖异常")):
                search = service.search(JobExplorationSearchRequest(cities=["杭州"], limit=20))
                refs = [
                    JobReference(job_identity=item.job.identity, snapshot_hash=item.snapshot_hash)
                    for item in search.jobs
                ]
                result = service.match_batch(
                    JobExplorationMatchRequest(
                        scope="search", job_refs=refs, confirmed=True, as_of=TODAY
                    )
                )
        self.assertTrue(any("暂不可用" in w for w in search.warnings))
        self.assertEqual(len(result.matches), 5)
        self.assertEqual(
            {item.job_identity for item in result.excluded},
            {"job_radar:J1", "job_radar:J2"},
        )
        self.assertTrue(any("暂不可用" in w for w in result.warnings))

    def test_snapshot_favorite_and_original_job_unchanged(self):
        jobs = build_day_jobs()
        originals = {job.identity: job.model_copy(deep=True) for job in jobs}
        service = self.build_service(jobs)
        search = self.search(service)
        by_id = {item.job.identity: item for item in search.jobs}
        for job in jobs:
            item = by_id[job.identity]
            self.assertEqual(item.job, originals[job.identity])
            self.assertEqual(item.snapshot_hash, job_snapshot_hash(job))
        # OfferDao 无 URL 岗位仍可收藏，快照摘要与身份规则不变。
        offer_item = by_id["offerdao:88#0"]
        favorite = service.add_favorite_by_reference(
            JobReference(
                job_identity=offer_item.job.identity,
                snapshot_hash=offer_item.snapshot_hash,
            )
        )
        self.assertTrue(favorite.trusted)
        self.assertEqual(favorite.snapshot_hash, job_snapshot_hash(originals[offer_item.job.identity]))
        self.assertEqual(favorite.job, originals[offer_item.job.identity])
        favorites = service.list_favorites()
        self.assertEqual([item.job.identity for item in favorites], ["offerdao:88#0"])
        self.assertTrue(favorites[0].trusted)
        # 匹配后原始 Job 对象仍未被修改。
        self.match(service, search.jobs)
        for job in jobs:
            self.assertEqual(job.model_dump(), originals[job.identity].model_dump())

    def test_more_than_six_candidates_keeps_unprobed_eligible(self):
        jobs = [
            make_job(
                source_job_id=f"more-{index}",
                source_url=f"https://{HOST}/open/more-{index}",
            )
            for index in range(8)
        ]
        service = self.build_service(jobs)
        search = self.search(service)
        requests_log: list[str] = []
        transport = mock_transport(requests_log)
        original = {job.identity: job.model_copy(deep=True) for job in jobs}
        with patch.dict(
            os.environ,
            {"OFFERPILOT_JOB_CHECK": "online", "OFFERPILOT_JOB_HOSTS": HOST},
            clear=False,
        ):
            with patch.object(link_probe, "_build_transport", return_value=transport):
                result = self.match(service, search.jobs)
        self.assertEqual(len(result.matches), 8)
        self.assertEqual(result.excluded, [])
        # 超过 6 条探测上限的岗位不被误判为关闭或过期。
        for job in jobs:
            self.assertEqual(self.registry.require(job.identity, job_snapshot_hash(job)).job, original[job.identity])
        unprobed = {m.item.job.identity: m.item for m in result.matches}
        for job in jobs:
            self.assertNotIn(
                unprobed[job.identity].availability_state, ("closed", "expired")
            )

    def test_handoff_blocks_closed_until_cached_open_restores_it(self):
        class FakeAssistant:
            def __init__(self):
                self.set_calls = []
                self.bind_calls = []

            def set_trusted_jobs(self, session_id, jobs):
                self.set_calls.append((session_id, jobs))
                return {"storedCount": len(jobs), "sessionJobCount": len(jobs)}

            def bind_handoff_target(self, *args, **kwargs):
                self.bind_calls.append((args, kwargs))

        assistant = FakeAssistant()
        job = make_job(source_job_id="handoff-closed", status=JobStatus.CLOSED)
        service = self.build_service([job], assistant_service=assistant)
        with self.env(OFFERPILOT_JOB_CHECK="local"):
            search = self.search(service)
        item = search.jobs[0]
        payload = TrustedJobHandoffRequest(
            session_id="synthetic-handoff",
            job_identity=item.job.identity,
            snapshot_hash=item.snapshot_hash,
        )
        with self.env(OFFERPILOT_JOB_CHECK="local"):
            with self.assertRaises(JobExplorationInvalidRequestError):
                service.handoff_job(payload)
        self.assertEqual(assistant.set_calls, [])
        self.assertEqual(assistant.bind_calls, [])

        availability.get_validation_cache().set(
            make_validation_cache_key(
                job, detection_method=DETECTION_METHOD_PLATFORM
            ),
            {"state": "open", "link": "reachable", "reason": "source_open"},
            60,
        )
        with self.env(OFFERPILOT_JOB_CHECK="online"):
            response = service.handoff_job(payload)
        self.assertEqual(response.job_identity, job.identity)
        self.assertEqual(len(assistant.set_calls), 1)
        self.assertEqual(len(assistant.bind_calls), 1)

    def test_favorites_reload_reflects_closed_and_restored_open(self):
        job = make_job(source_job_id="favorite-closed", status=JobStatus.CLOSED)
        service = self.build_service([job])
        with self.env(OFFERPILOT_JOB_CHECK="local"):
            search = self.search(service)
            service.add_favorite_by_reference(
                JobReference(
                    job_identity=search.jobs[0].job.identity,
                    snapshot_hash=search.jobs[0].snapshot_hash,
                )
            )
            favorites = service.list_favorites()
        self.assertEqual(favorites[0].availability_state, "closed")
        self.assertEqual(favorites[0].availability_reason, "source_closed")

        availability.get_validation_cache().set(
            make_validation_cache_key(
                job, detection_method=DETECTION_METHOD_PLATFORM
            ),
            {"state": "open", "link": "reachable", "reason": "source_open"},
            60,
        )
        with self.env(OFFERPILOT_JOB_CHECK="online"):
            refreshed = service.list_favorites()
        self.assertEqual(refreshed[0].availability_state, "open")
        self.assertEqual(refreshed[0].availability_reason, "source_open")

    def test_match_batch_invalidates_after_effective_availability_changes(self):
        job = make_job(source_job_id="batch-reopen", status=JobStatus.CLOSED)
        service = self.build_service([job])
        with self.env(OFFERPILOT_JOB_CHECK="online", OFFERPILOT_JOB_HOSTS=HOST):
            search = self.search(service)
            requests_log: list[str] = []
            transport = mock_transport(requests_log)
            with patch.object(
                link_probe, "_build_transport", return_value=transport
            ):
                batch = self.match(service, search.jobs)
            self.assertTrue(batch.is_current)
            self.assertEqual(batch.excluded[0].state, "closed")

            availability.get_validation_cache().set(
                make_validation_cache_key(
                    job, detection_method=DETECTION_METHOD_PLATFORM
                ),
                {
                    "state": "open",
                    "link": "reachable",
                    "reason": "source_open",
                },
                60,
            )
            current = service.get_match_batch(batch.batch_id)
        self.assertFalse(current.is_current)
        self.assertIn("招聘状态已变化", current.stale_reason or "")

    def test_historical_as_of_does_not_bypass_current_expiry(self):
        job = make_job(
            source_job_id="historical-as-of",
            deadline=date(2026, 12, 29),
        )
        service = self.build_service([job])
        with self.env(OFFERPILOT_JOB_CHECK="local"):
            search = self.search(service)
            batch = self.match(service, search.jobs, as_of=date(2026, 12, 28))
        self.assertEqual(len(batch.excluded), 1)
        self.assertEqual(batch.excluded[0].state, "expired")
        self.assertEqual(batch.excluded[0].reason, "deadline_passed")

    def test_closed_hotjob_recovers_through_platform_and_enters_matching(self):
        job = make_job(
            source_job_id="hotjob-reopen",
            status=JobStatus.CLOSED,
            source_url=(
                "https://wecruit.hotjob.cn/SU6426c1e1bef57c1e26962897/"
                "pb/posDetail.html?postId=hotjob-open-1"
            ),
        )
        service = self.build_service([job])
        with self.env(
            OFFERPILOT_JOB_CHECK="online",
            OFFERPILOT_JOB_PLATFORM_ENABLED="1",
            OFFERPILOT_JOB_HOSTS="wecruit.hotjob.cn",
        ):
            search = self.search(service)
            requests_log: list[str] = []
            transport = mock_transport(requests_log)
            with patch.object(
                link_probe, "_build_transport", return_value=transport
            ):
                batch = self.match(service, search.jobs)
        self.assertEqual(batch.excluded, [])
        self.assertEqual(len(batch.matches), 1)
        item = batch.matches[0].item
        self.assertEqual(item.availability_state, "open")
        self.assertEqual(item.availability_reason, "source_open")
        self.assertEqual(item.job.status, JobStatus.CLOSED)
        self.assertTrue(
            any(
                urlsplit(url).path.startswith(
                    "/wecruit/positionInfo/listPositionDetail/"
                )
                for url in requests_log
            )
        )
        self.assertNotIn(
            "source_closed",
            [criterion.reason for criterion in batch.matches[0].criteria],
        )

    def test_web_match_uses_cached_closed_beyond_probe_budget(self):
        jobs = [
            make_job(
                source_job_id=f"web-cache-{index}",
                source_url=f"https://{HOST}/open/web-cache-{index}",
            )
            for index in range(7)
        ]
        service = self.build_service(jobs)
        availability.get_validation_cache().set(
            make_validation_cache_key(
                jobs[6], detection_method=DETECTION_METHOD_STATIC_HTTP
            ),
            {"state": "closed", "link": "reachable", "reason": "page_closed"},
            60,
        )
        with self.env(OFFERPILOT_JOB_CHECK="online", OFFERPILOT_JOB_HOSTS=HOST):
            search = self.search(service)
            requests_log: list[str] = []
            transport = mock_transport(requests_log)
            with patch.object(
                link_probe, "_build_transport", return_value=transport
            ):
                batch = self.match(service, search.jobs)
        self.assertEqual(len(batch.matches), 6)
        self.assertEqual(
            {item.job_identity for item in batch.excluded},
            {jobs[6].identity},
        )


if __name__ == "__main__":
    unittest.main()
