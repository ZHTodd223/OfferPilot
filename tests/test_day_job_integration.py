"""AI-C 联调测试：真实调用 AI-A 的 availability 与 AI-B 的 link_probe。

只替换 HTTP 传输与必要的外部服务（岗位数据源、匹配器包装、解释服务替身），
不替换 A/B 模块。真实调用 availability.assess_jobs 与 link_probe.probe_jobs；
A/B 缺失时测试直接失败，不使用 skip 掩盖集成失败。

固定 today=2026-12-30，共同验收样例 J1~J7。所有网址都是合成示例域名，
严禁把示例网址当成已实测网站。
"""
import os
import unittest
from contextlib import contextmanager
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx

from career.agent_tools.job_tools import (
    JOB_CHECK_ENV,
    SESSION_CONFIG_KEY,
    make_explain_job_match_tool,
    make_match_jobs_tool,
    make_search_jobs_tool,
)
from career.agent_tools.models import ToolReason, ToolStatus
from career.agent_tools.session_state import ToolSessionStore
from career.jobs import availability, link_probe
from career.jobs.exploration_models import job_snapshot_hash
from career.jobs.models import (
    Job,
    JobSearchResult,
    JobSearchStatus,
    JobStatus,
    RecruitType,
)
from career.jobs.service import JobService
from career.matching.explanation_models import (
    ExplanationStatus,
    JobMatchExplanation,
    MatchAnalysis,
    job_fingerprint,
)
from career.matching.service import MatchingService
from career.schemas import (
    ConfirmedResume,
    EvidenceFact,
    JobPreferences,
    ResumeProfile,
    Skill,
)

TODAY = date(2026, 12, 30)
CONFIRMED_AT = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
SESSION_ID = "synthetic-day-job-integration"
ALLOWED_HOST = "radar.example.invalid"
ALLOWED_HOSTS = ("radar.example.invalid", "radar2.example.invalid", "radar3.example.invalid")
OFFERPILOT_JOB_HOSTS = "OFFERPILOT_JOB_HOSTS"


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
    }
    data.update(overrides)
    return Job(**data)


def build_acceptance_jobs() -> list[Job]:
    """共同验收样例 J1~J7（离线模拟，不是实测网站）。"""
    return [
        make_job(source_job_id="J1", status=JobStatus.CLOSED, source_url=f"https://{ALLOWED_HOST}/J1"),
        make_job(source_job_id="J2", deadline=date(2026, 12, 29), source_url=f"https://{ALLOWED_HOST}/J2"),
        make_job(source_job_id="J3", source_url=f"https://{ALLOWED_HOST}/J3"),
        make_job(source_job_id="J4", source_url=f"https://{ALLOWED_HOST}/J4"),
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
        make_job(source_job_id="J7", source_url=f"https://{ALLOWED_HOST}/J7"),
    ]


class FakeProvider:
    def __init__(self, source: str, jobs: list[Job]):
        self.source = source
        self.jobs = jobs
        self.queries = []

    def search(self, query):
        self.queries.append(query)
        return JobSearchResult(
            source=self.source, status=JobSearchStatus.OK, jobs=list(self.jobs)
        )


class RecordingMatching:
    def __init__(self):
        self.inner = MatchingService()
        self.calls: list[list[str]] = []

    def match(self, resume, jobs, *, as_of):
        self.calls.append([job.identity for job in jobs])
        if not jobs:
            raise AssertionError("不得用空列表调用匹配器")
        return self.inner.match(resume, jobs, as_of=as_of)


class StubExplanation:
    def __init__(self):
        self.calls: list[str] = []

    def explain(self, resume, job, *, as_of, consented):
        self.calls.append(job.identity)
        match = MatchingService().match_one(resume, job, as_of=as_of)
        analysis = MatchAnalysis.model_validate(
            {"summary": "合成联调解释。", "match_points": [], "gaps": [], "advice": []}
        )
        return JobMatchExplanation(
            status=ExplanationStatus.OK,
            match=match,
            analysis=analysis,
            issues=[],
            message="合成联调解释已完成。",
            resume_confirmed_at=resume.confirmed_at,
            job_identity=job.identity,
            job_fingerprint=job_fingerprint(job),
            as_of=as_of,
            analyzed_at=datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc),
        )


# 合成页面：只用于触发 B 的明确停招 / 空壳判定，不代表真实网站结构。
CLOSED_PAGE = (
    "<html><body>"
    "<h1>后端开发实习生</h1>"
    "<div class='job-status'>该职位已停止招聘，已下架</div>"
    "<section class='recommend'>推荐职位 <a href='/apply'>立即投递</a></section>"
    "</body></html>"
)
OPEN_PAGE = (
    "<html><body><main class='job-detail'>"
    "<h1>后端开发实习生</h1>"
    "<p>岗位职责：参与合成业务系统开发。</p>"
    "</main></body></html>"
)
EMPTY_SHELL_PAGE = "<html><body></body></html>"


def resolve_http_response(url: str) -> tuple[int, str]:
    path = urlsplit(url).path
    if path == "/J1":
        # 本地 CLOSED 会进入在线复检；空壳页没有明确开放证据，必须保留关闭。
        return 200, EMPTY_SHELL_PAGE
    if path == "/J3":
        return 200, CLOSED_PAGE
    if path == "/J4":
        return 404, "Not Found"
    if path == "/J410":
        return 410, "Gone"
    if path == "/J7":
        return 200, EMPTY_SHELL_PAGE
    if path.startswith("/open/"):
        return 200, OPEN_PAGE
    raise AssertionError(f"未预期的 HTTP 请求，拒绝发真实网络请求：{url}")


@contextmanager
def fake_http_transport(requests_log: list[str], *, error: Exception | None = None):
    """只替换 HTTP 传输层：优先使用 B 的 _build_transport + httpx.MockTransport。"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requests_log.append(url)
        if error is not None:
            raise error
        status, body = resolve_http_response(url)
        return httpx.Response(
            status_code=status,
            headers={"content-type": "text/html; charset=utf-8"},
            content=body.encode("utf-8"),
            request=request,
        )

    transport = httpx.MockTransport(handler)
    with patch.object(link_probe, "_build_transport", return_value=transport):
        with patch.dict(
            os.environ,
            {OFFERPILOT_JOB_HOSTS: ",".join(ALLOWED_HOSTS)},
            clear=False,
        ):
            yield


class DayJobIntegrationTests(unittest.TestCase):
    def setUp(self):
        availability.clear_validation_cache()
        self.store = ToolSessionStore()
        self.state = self.store.for_session(SESSION_ID)
        self.addCleanup(self.store.clear)
        self.state.confirmed_resume = make_resume()
        self.assertTrue(self.state.grant_consent())
        self.jobs = build_acceptance_jobs()
        self.provider = FakeProvider("job_radar", [job for job in self.jobs if job.source == "job_radar"])
        self.offerdao = FakeProvider("offerdao", [job for job in self.jobs if job.source == "offerdao"])
        self.service = JobService(
            {"job_radar": self.provider, "offerdao": self.offerdao}
        )

    def runtime(self):
        return SimpleNamespace(
            config={"configurable": {SESSION_CONFIG_KEY: SESSION_ID}}
        )

    def invoke(self, tool, arguments: dict | None = None) -> dict:
        return tool.func(runtime=self.runtime(), **(arguments or {}))

    def search_jobs(self, *, env: str) -> tuple[dict, list[str]]:
        requests_log: list[str] = []
        search_tool = make_search_jobs_tool(
            self.service, store=self.store, as_of=lambda: TODAY
        )
        with patch.dict(os.environ, {JOB_CHECK_ENV: env}, clear=False):
            with fake_http_transport(requests_log):
                result = self.invoke(search_tool)
        return result, requests_log

    def test_common_demo_local_five_online_four_with_real_a_and_b(self):
        originals = {job.identity: job.model_copy(deep=True) for job in self.jobs}
        # search_jobs 即使 online 模式也不发网络请求，保留原顺序与会话登记。
        search_result, search_requests = self.search_jobs(env="online")
        self.assertEqual(search_result["status"], ToolStatus.OK.value)
        self.assertEqual(search_requests, [])
        identities = [item["identity"] for item in search_result["data"]["jobs"]]
        # 保持 Service 返回顺序与会话登记顺序，不因检测重排。
        self.assertEqual(
            identities,
            [job.identity for job in self.provider.jobs]
            + [job.identity for job in self.offerdao.jobs],
        )
        self.assertEqual(len(identities), 7)
        self.assertIn("招聘状态提示", search_result["summary"])

        # off 对照：全部 7 条按原行为进入匹配器。
        matching = RecordingMatching()
        match_tool = make_match_jobs_tool(
            matching, store=self.store, as_of=lambda: TODAY
        )
        requests_log: list[str] = []
        with patch.dict(os.environ, {JOB_CHECK_ENV: "off"}, clear=False):
            with fake_http_transport(requests_log):
                off_result = self.invoke(match_tool, {"job_identities": identities})
        self.assertEqual(off_result["status"], ToolStatus.OK.value)
        self.assertEqual(len(matching.calls[-1]), 7)
        self.assertEqual(requests_log, [])
        self.assertNotIn("skipped_count", off_result["data"])

        # local：5 条进入匹配器，J1/J2 被排除，不联网。
        requests_log = []
        with patch.dict(os.environ, {JOB_CHECK_ENV: "local"}, clear=False):
            with fake_http_transport(requests_log):
                local_result = self.invoke(match_tool, {"job_identities": identities})
        self.assertEqual(local_result["status"], ToolStatus.OK.value)
        self.assertEqual(requests_log, [])
        self.assertEqual(
            matching.calls[-1],
            [item for item in identities if item not in ("job_radar:J1", "job_radar:J2")],
        )
        self.assertEqual(local_result["data"]["matched_count"], 5)
        self.assertEqual(local_result["data"]["skipped_count"], 2)
        self.assertEqual(local_result["data"]["requested_count"], 7)

        # online：真实调用 A，A 调用 B；本地 CLOSED 的 J1 也会复检，
        # 但空壳页无明确开放证据仍保留关闭。
        requests_log = []
        with patch.dict(os.environ, {JOB_CHECK_ENV: "online"}, clear=False):
            with fake_http_transport(requests_log):
                online_result = self.invoke(match_tool, {"job_identities": identities})
        self.assertEqual(online_result["status"], ToolStatus.OK.value)
        self.assertEqual(
            sorted(urlsplit(url).path for url in requests_log),
            ["/J1", "/J3", "/J4", "/J7"],
        )
        # J5/J6 为 OfferDao，不联网；J2 明确过期，不联网。
        self.assertNotIn("offerdao", " ".join(requests_log))

        self.assertEqual(
            matching.calls[-1],
            [
                item
                for item in identities
                if item not in ("job_radar:J1", "job_radar:J2", "job_radar:J3")
            ],
        )
        data = online_result["data"]
        self.assertEqual(data["requested_count"], 7)
        self.assertEqual(data["matched_count"], 4)
        self.assertEqual(data["skipped_count"], 3)
        skipped = {item["identity"]: item for item in data["skipped_jobs"]}
        self.assertEqual(skipped["job_radar:J1"]["state"], "closed")
        self.assertEqual(skipped["job_radar:J1"]["reason"], "source_closed")
        self.assertEqual(skipped["job_radar:J2"]["state"], "expired")
        self.assertEqual(skipped["job_radar:J2"]["reason"], "deadline_passed")
        self.assertEqual(skipped["job_radar:J3"]["state"], "closed")
        self.assertEqual(skipped["job_radar:J3"]["reason"], "page_closed")
        kept = {item["identity"] for item in data["matches"]}
        self.assertEqual(
            kept,
            {"job_radar:J4", "offerdao:88#0", "offerdao:88#1", "job_radar:J7"},
        )
        self.assertIn("硬条件通过不代表确认在招", online_result["summary"])

        # 解释服务：J3 明确关闭时不调用；J4/J5 仍可分析并提示在招情况待核实。
        explanation = StubExplanation()
        explain_tool = make_explain_job_match_tool(
            explanation, store=self.store, as_of=lambda: TODAY
        )
        requests_log = []
        with patch.dict(os.environ, {JOB_CHECK_ENV: "online"}, clear=False):
            with fake_http_transport(requests_log):
                blocked = self.invoke(explain_tool, {"job_identity": "job_radar:J3"})
                j4 = self.invoke(explain_tool, {"job_identity": "job_radar:J4"})
                j5 = self.invoke(explain_tool, {"job_identity": "offerdao:88#0"})
        self.assertEqual(blocked["status"], ToolStatus.EMPTY.value)
        self.assertIn("已关闭", blocked["message"])
        self.assertNotIn("job_radar:J3", explanation.calls)
        self.assertIn("job_radar:J4", explanation.calls)
        self.assertIn("offerdao:88#0", explanation.calls)
        self.assertIn("在招情况待核实", j4["summary"])
        # J5 缺少 source_url，仅保留平台详情，不联网但可分析。
        self.assertIn("在招情况待核实", j5["summary"])
        self.assertIn("缺少来源链接", j5["summary"])
        self.assertNotIn("/J5", " ".join(requests_log))

        # OfferDao 同帖多个岗位保持身份独立，均保留且不合并。
        self.assertEqual(
            {item["identity"] for item in data["skipped_jobs"]},
            {"job_radar:J1", "job_radar:J2", "job_radar:J3"},
        )
        self.assertIn("offerdao:88#0", kept)
        self.assertIn("offerdao:88#1", kept)

        # 原始 Job 对象、会话岗位快照不受检测影响（无收藏/投递写入）。
        for job in self.jobs:
            stored = self.state.job(job.identity)
            self.assertEqual(stored, originals[job.identity])
            self.assertEqual(
                job_snapshot_hash(stored), job_snapshot_hash(originals[job.identity])
            )
            self.assertEqual(job.model_dump(), originals[job.identity].model_dump())

    def test_http_transport_failure_falls_back_to_local_and_marks_unverified(self):
        search_result, _ = self.search_jobs(env="online")
        self.assertEqual(search_result["status"], ToolStatus.OK.value)
        identities = [item["identity"] for item in search_result["data"]["jobs"]]

        matching = RecordingMatching()
        match_tool = make_match_jobs_tool(
            matching, store=self.store, as_of=lambda: TODAY
        )
        requests_log: list[str] = []
        with patch.dict(os.environ, {JOB_CHECK_ENV: "online"}, clear=False):
            with fake_http_transport(
                requests_log, error=httpx.ConnectError("合成网络故障")
            ):
                result = self.invoke(match_tool, {"job_identities": identities})

        self.assertEqual(result["status"], ToolStatus.OK.value)
        # 网络失败只降级为本地判断：J1/J2 仍被排除，其余 5 条保留。
        self.assertEqual(result["data"]["matched_count"], 5)
        self.assertEqual(result["data"]["skipped_count"], 2)
        self.assertEqual(
            {item["identity"] for item in result["data"]["skipped_jobs"]},
            {"job_radar:J1", "job_radar:J2"},
        )
        self.assertGreater(len(requests_log), 0)
        self.assertIn("未核实", result["summary"])

    def test_410_marked_suspect_and_kept(self):
        job = make_job(
            source_job_id="J410", source_url=f"https://{ALLOWED_HOST}/J410"
        )
        self.state.remember_jobs([job])
        requests_log: list[str] = []
        matching = RecordingMatching()
        match_tool = make_match_jobs_tool(
            matching, store=self.store, as_of=lambda: TODAY
        )
        with patch.dict(os.environ, {JOB_CHECK_ENV: "online"}, clear=False):
            with fake_http_transport(requests_log):
                assessed = availability.assess_jobs([job], today=TODAY, online=True)
                result = self.invoke(
                    match_tool, {"job_identities": [job.identity]}
                )
        self.assertEqual(
            assessed[job.identity],
            {"state": "suspect", "link": "broken", "reason": "http_410"},
        )
        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(result["data"]["skipped_count"], 0)
        self.assertEqual(result["data"]["matched_count"], 1)
        self.assertEqual(matching.calls[-1], [job.identity])

    def test_more_than_six_candidates_not_misjudged(self):
        jobs = [
            make_job(
                source_job_id=f"more-{index}",
                source_url=f"https://{ALLOWED_HOSTS[index % len(ALLOWED_HOSTS)]}/open/{index}",
            )
            for index in range(8)
        ]
        identities = [job.identity for job in jobs]
        self.state.remember_jobs(jobs)
        requests_log: list[str] = []
        matching = RecordingMatching()
        match_tool = make_match_jobs_tool(
            matching, store=self.store, as_of=lambda: TODAY
        )
        with patch.dict(os.environ, {JOB_CHECK_ENV: "online"}, clear=False):
            with fake_http_transport(requests_log):
                assessed = availability.assess_jobs(jobs, today=TODAY, online=True)
                result = self.invoke(
                    match_tool, {"job_identities": identities}
                )
        # 超出 6 条探测上限的岗位保持本地未核实结论，不能被误判为关闭/过期。
        for job in jobs[6:]:
            entry = assessed[job.identity]
            self.assertEqual(entry["state"], "unknown")
            self.assertNotIn(entry["state"], ("closed", "expired"))
        self.assertEqual(assessed[jobs[6].identity]["reason"], "unverified")
        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(result["data"]["matched_count"], 8)
        self.assertEqual(result["data"]["skipped_count"], 0)
        self.assertEqual(
            [item["identity"] for item in result["data"]["matches"]], identities
        )
        self.assertEqual(matching.calls[-1], identities)

    def test_unauthorized_preserves_original_protection(self):
        search_result, _ = self.search_jobs(env="local")
        identities = [item["identity"] for item in search_result["data"]["jobs"]]
        self.state.revoke_consent()
        matching = RecordingMatching()
        match_tool = make_match_jobs_tool(
            matching, store=self.store, as_of=lambda: TODAY
        )
        explanation = StubExplanation()
        explain_tool = make_explain_job_match_tool(
            explanation, store=self.store, as_of=lambda: TODAY
        )
        requests_log: list[str] = []
        with patch.dict(os.environ, {JOB_CHECK_ENV: "online"}, clear=False):
            with fake_http_transport(requests_log):
                denied_match = self.invoke(
                    match_tool, {"job_identities": identities}
                )
                denied_explain = self.invoke(
                    explain_tool, {"job_identity": "job_radar:J3"}
                )
        for denied in (denied_match, denied_explain):
            self.assertEqual(denied["status"], ToolStatus.DENIED.value)
            self.assertEqual(
                denied["data"]["reason"], ToolReason.CONSENT_REQUIRED.value
            )
        self.assertEqual(matching.calls, [])
        self.assertEqual(explanation.calls, [])
        self.assertEqual(requests_log, [])


if __name__ == "__main__":
    unittest.main()
