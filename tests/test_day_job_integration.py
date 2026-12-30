"""AI-C 联调测试：真实调用 AI-A 的 availability 与 AI-B 的 link_probe。

只替换 HTTP 传输与必要的外部服务（岗位数据源、匹配器包装、解释服务替身），
不替换 A/B 模块。A、B 尚未合并到当前分支时整类跳过；合并后必须去掉替身
重新运行本文件，不能把替身当作联调通过。

固定 today=2026-12-30，共同验收样例 J1~J7。所有网址都是合成示例域名，
严禁把示例网址当成已实测网站。
"""
import importlib.util
import io
import os
import unittest
import urllib.error
import urllib.request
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
from career.agent_tools.models import ToolStatus
from career.agent_tools.session_state import ToolSessionStore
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

DAY_JOB_MODULES_AVAILABLE = (
    importlib.util.find_spec("career.jobs.availability") is not None
    and importlib.util.find_spec("career.jobs.link_probe") is not None
)

TODAY = date(2026, 12, 30)
CONFIRMED_AT = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
SESSION_ID = "synthetic-day-job-integration"
ALLOWED_HOST = "radar.example.invalid"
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


class FakeUrlopenResponse:
    def __init__(self, url: str, status: int, body: str):
        self.url = url
        self.status = status
        self.code = status
        self.headers = {"Content-Type": "text/html; charset=utf-8"}
        self._body = body.encode("utf-8")

    def read(self, *args):
        return self._body

    def getcode(self):
        return self.status

    def geturl(self):
        return self.url

    def info(self):
        return self.headers

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


# 合成页面：只用于触发 B 的明确停招 / 空壳判定，不代表真实网站结构。
CLOSED_PAGE = (
    "<html><body>"
    "<h1>后端开发实习生</h1>"
    "<div class='job-status'>该职位已停止招聘，已下架</div>"
    "<section class='recommend'>推荐职位 <a href='/apply'>立即投递</a></section>"
    "</body></html>"
)
EMPTY_SHELL_PAGE = "<html><body></body></html>"


def resolve_http_response(url: str) -> tuple[int, str]:
    path = urlsplit(url).path
    if path == "/J3":
        return 200, CLOSED_PAGE
    if path == "/J4":
        return 404, "Not Found"
    if path == "/J7":
        return 200, EMPTY_SHELL_PAGE
    raise AssertionError(f"未预期的 HTTP 请求，拒绝发真实网络请求：{url}")


@contextmanager
def fake_http_transport(requests_log: list[str], *, error: Exception | None = None):
    """只替换 HTTP 传输层：拦截 httpx 与 urllib，记录请求 URL。"""

    def get_response(url: str) -> tuple[int, str]:
        requests_log.append(url)
        if error is not None:
            raise error
        return resolve_http_response(url)

    def fake_send(self, request, *args, **kwargs):
        status, body = get_response(str(request.url))
        return httpx.Response(
            status_code=status,
            headers={"content-type": "text/html; charset=utf-8"},
            content=body.encode("utf-8"),
            request=request,
        )

    def fake_urlopen(url, *args, **kwargs):
        target = getattr(url, "full_url", str(url))
        status, body = get_response(target)
        if status >= 400:
            raise urllib.error.HTTPError(
                target, status, "Not Found", {"Content-Type": "text/html"}, io.BytesIO(body.encode("utf-8"))
            )
        return FakeUrlopenResponse(target, status, body)

    with patch.object(httpx.Client, "send", fake_send), patch.object(
        urllib.request, "urlopen", fake_urlopen
    ):
        with patch.dict(
            os.environ,
            {OFFERPILOT_JOB_HOSTS: ALLOWED_HOST},
            clear=False,
        ):
            yield


@unittest.skipUnless(
    DAY_JOB_MODULES_AVAILABLE,
    "AI-A/AI-B 模块尚未交付：联调测试骨架先跳过，合并后必须真实运行",
)
class DayJobIntegrationTests(unittest.TestCase):
    def setUp(self):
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
        self.assertIn("本地招聘状态初筛", search_result["summary"])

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

        # online：真实调用 A，A 调用 B；B 只收到 J3、J4、J7。
        requests_log = []
        with patch.dict(os.environ, {JOB_CHECK_ENV: "online"}, clear=False):
            with fake_http_transport(requests_log):
                online_result = self.invoke(match_tool, {"job_identities": identities})
        self.assertEqual(online_result["status"], ToolStatus.OK.value)
        self.assertEqual(
            sorted(urlsplit(url).path for url in requests_log),
            ["/J3", "/J4", "/J7"],
        )
        # J5/J6 为 OfferDao，不联网；J1/J2 已排除也不联网。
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

    def test_http_transport_failure_falls_back_to_local_and_marks_unverified(self):
        search_result, _ = self.search_jobs(env="online")
        self.assertEqual(search_result["status"], ToolStatus.OK.value)
        identities = [job.identity for job in self.jobs]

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
        self.assertGreater(len(requests_log), 0)
        self.assertIn("未核实", result["summary"])


if __name__ == "__main__":
    unittest.main()
