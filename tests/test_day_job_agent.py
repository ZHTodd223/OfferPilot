"""AI-C 离线测试：Agent 三个工具接入岗位状态检测（测试替身模拟 A）。

A、B 尚未交付时，本文件用 unittest.mock.patch.dict 临时注入
``career.jobs.availability`` 替身，验证 C 侧接入逻辑可以独立开发与回归。
全部使用合成数据，不联网、不调用真实模型。
"""
import os
import sys
import unittest
from contextlib import contextmanager
from datetime import date, datetime, timezone
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from career.agent_tools.job_tools import (
    JOB_CHECK_ENV,
    SESSION_CONFIG_KEY,
    job_check_mode,
    make_explain_job_match_tool,
    make_match_jobs_tool,
    make_search_jobs_tool,
)
from career.agent_tools.models import ToolReason, ToolStatus
from career.agent_tools.session_state import ToolSessionState, ToolSessionStore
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
from career.jobs.validation_cache import (
    DETECTION_METHOD_STATIC_HTTP,
    make_validation_cache_key,
)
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
SESSION_ID = "synthetic-day-job-session"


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
    *, source: str = "job_radar", source_job_id: str = "synthetic-1", **overrides: object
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


def entry(state: str, *, reason: str = "unverified", link: str = "unchecked") -> dict:
    return {"state": state, "link": link, "reason": reason}


class FakeAvailability:
    """A 的替身：按 identity 返回预设结果，或抛出指定异常。"""

    def __init__(self, results: dict[str, dict] | None = None, *, error: Exception | None = None):
        self.results = results or {}
        self.error = error
        self.calls: list[dict] = []

    def assess_jobs(self, jobs, *, today, online=False):
        self.calls.append(
            {
                "identities": [job.identity for job in jobs],
                "today": today,
                "online": online,
            }
        )
        if self.error is not None:
            raise self.error
        return self.results


@contextmanager
def injected_availability(fake: FakeAvailability, *, env: str = "local"):
    module = ModuleType("career.jobs.availability")
    module.assess_jobs = fake.assess_jobs
    with patch.dict(sys.modules, {"career.jobs.availability": module}):
        with patch.dict(os.environ, {JOB_CHECK_ENV: env}, clear=False):
            yield fake


@contextmanager
def missing_availability(*, env: str = "local"):
    """模拟依赖模块意外不可用（导入失败）。"""
    with patch.dict(sys.modules, {"career.jobs.availability": None}):
        with patch.dict(os.environ, {JOB_CHECK_ENV: env}, clear=False):
            yield


@contextmanager
def env_value(value: str):
    with patch.dict(os.environ, {JOB_CHECK_ENV: value}, clear=False):
        yield


class RecordingMatching:
    """包一层真实 MatchingService，记录送入匹配器的岗位身份与数量。"""

    def __init__(self):
        self.inner = MatchingService()
        self.calls: list[dict] = []

    def match(self, resume, jobs, *, as_of):
        self.calls.append(
            {"identities": [job.identity for job in jobs], "as_of": as_of}
        )
        if not jobs:
            raise AssertionError("不得用空列表调用匹配器")
        return self.inner.match(resume, jobs, as_of=as_of)


class StubExplanation:
    """解释服务替身：只记录是否被调用，不访问真实模型。"""

    def __init__(self, *, status: ExplanationStatus = ExplanationStatus.OK):
        self.status = status
        self.calls: list[dict] = []

    def explain(self, resume, job, *, as_of, consented):
        self.calls.append(
            {"identity": job.identity, "as_of": as_of, "consented": consented}
        )
        match = MatchingService().match_one(resume, job, as_of=as_of)
        if self.status is not ExplanationStatus.OK:
            return JobMatchExplanation(
                status=self.status,
                match=match,
                issues=[],
                message="合成解释：未请求模型分析。",
                resume_confirmed_at=resume.confirmed_at,
                job_identity=job.identity,
                job_fingerprint=job_fingerprint(job),
                as_of=as_of,
            )
        analysis = MatchAnalysis.model_validate(
            {"summary": "合成模型解释。", "match_points": [], "gaps": [], "advice": []}
        )
        return JobMatchExplanation(
            status=ExplanationStatus.OK,
            match=match,
            analysis=analysis,
            issues=[],
            message="合成模型解释已完成。",
            resume_confirmed_at=resume.confirmed_at,
            job_identity=job.identity,
            job_fingerprint=job_fingerprint(job),
            as_of=as_of,
            analyzed_at=datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc),
        )


class FakeJobProvider:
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


class ToolTestBase(unittest.TestCase):
    def setUp(self):
        self.store = ToolSessionStore()
        self.state = self.store.for_session(SESSION_ID)
        self.addCleanup(self.store.clear)

    def runtime(self, session_id: str = SESSION_ID):
        return SimpleNamespace(
            config={"configurable": {SESSION_CONFIG_KEY: session_id}}
        )

    def invoke(self, tool, arguments: dict | None = None, *, session_id: str = SESSION_ID) -> dict:
        return tool.func(runtime=self.runtime(session_id), **(arguments or {}))


# --------------------------------------------------------------------------
# 开关读取
# --------------------------------------------------------------------------


class JobCheckModeTests(unittest.TestCase):
    def test_default_is_local(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(JOB_CHECK_ENV, None)
            self.assertEqual(job_check_mode(), "local")

    def test_valid_values(self):
        for raw, expected in (
            ("off", "off"),
            ("local", "local"),
            ("online", "online"),
            (" ONLINE ", "online"),
            ("Off", "off"),
        ):
            with self.subTest(raw=raw), env_value(raw):
                self.assertEqual(job_check_mode(), expected)

    def test_invalid_values_fall_back_to_local(self):
        for raw in ("", "on", "true", "network", "offline"):
            with self.subTest(raw=raw), env_value(raw):
                self.assertEqual(job_check_mode(), "local")


# --------------------------------------------------------------------------
# search_jobs：只做本地判定，不发网络请求
# --------------------------------------------------------------------------


class SearchJobsDayCheckTests(ToolTestBase):
    def setUp(self):
        super().setUp()
        self.jobs = [
            make_job(source_job_id="J1", status=JobStatus.CLOSED),
            make_job(source_job_id="J2", deadline=date(2026, 12, 29)),
            make_job(
                source="offerdao",
                source_job_id="88#0",
                source_url=None,
                apply_url=None,
            ),
        ]
        self.provider = FakeJobProvider("job_radar", self.jobs[:2])
        self.offerdao = FakeJobProvider("offerdao", self.jobs[2:])
        self.results = {
            "job_radar:J1": entry("closed", reason="source_closed"),
            "job_radar:J2": entry("expired", reason="deadline_passed"),
            "offerdao:88#0": entry("unknown", reason="no_url", link="missing"),
        }

    def make_tool(self):
        service = JobService({"job_radar": self.provider, "offerdao": self.offerdao})
        return make_search_jobs_tool(service, store=self.store, as_of=lambda: TODAY)

    def test_enabled_uses_local_summary_without_network_or_status_override(self):
        fake = FakeAvailability(self.results)
        tool = self.make_tool()
        with injected_availability(fake, env="online"):
            result = self.invoke(tool, {})

        self.assertEqual(result["status"], ToolStatus.OK.value)
        # online 模式下 search_jobs 仍然只做本地判定，不发网络请求。
        self.assertEqual(fake.calls[0]["online"], False)
        self.assertEqual(fake.calls[0]["today"], TODAY)
        self.assertEqual(fake.calls[0]["identities"], [j.identity for j in self.jobs])

        # 原顺序与会话登记不变；来源 status 不被本地结论覆盖。
        self.assertEqual(
            [item["identity"] for item in result["data"]["jobs"]],
            ["job_radar:J1", "job_radar:J2", "offerdao:88#0"],
        )
        self.assertEqual(
            [item["status"] for item in result["data"]["jobs"]],
            ["closed", "listed", "listed"],
        )
        self.assertEqual(self.state.job_count, 3)
        self.assertEqual(result["data"]["job_count"], 3)

        self.assertIn("招聘状态提示", result["summary"])
        self.assertIn("本次搜索未联网", result["summary"])
        self.assertIn("job_radar:J1 已关闭", result["message"])
        self.assertIn("job_radar:J2 已过期", result["message"])
        # 不把详情页当成投递入口。
        self.assertEqual(result["data"]["jobs"][2]["apply_url"], "")

    def test_uncleaned_web_text_from_dependency_is_not_echoed(self):
        results = {
            "job_radar:J1": {
                "state": "closed",
                "link": "broken",
                "reason": "<script>网页原文与令牌</script>",
                "raw": "未清洗网页正文",
            }
        }
        fake = FakeAvailability(results)
        tool = self.make_tool()
        with injected_availability(fake, env="local"):
            result = self.invoke(tool, {})

        self.assertEqual(result["status"], ToolStatus.OK.value)
        text = str(result)
        self.assertNotIn("未清洗网页正文", text)
        self.assertNotIn("<script>", text)
        self.assertNotIn("令牌", text)
        self.assertIn("job_radar:J1 已关闭", result["message"])

    def test_off_mode_keeps_original_path_and_does_not_import_dependency(self):
        tool = self.make_tool()
        with missing_availability(env="off"):
            result = self.invoke(tool, {})

        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(result["data"]["job_count"], 3)
        self.assertEqual(result["message"], "")
        self.assertNotIn("初筛", result["summary"])
        self.assertNotIn("未核实", result["summary"])

    def test_dependency_unavailable_keeps_results_and_marks_unverified(self):
        tool = self.make_tool()
        with missing_availability(env="local"):
            with self.assertLogs(
                "career.agent_tools.job_tools", level="WARNING"
            ) as captured:
                result = self.invoke(tool, {})
        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(result["data"]["job_count"], 3)
        self.assertIn("本次未核实", result["summary"])
        self.assertIn("job_check_dependency_unavailable", " ".join(captured.output))
        self.assertEqual(
            [item["identity"] for item in result["data"]["jobs"]],
            ["job_radar:J1", "job_radar:J2", "offerdao:88#0"],
        )

    def test_dependency_exception_keeps_results_and_marks_unverified(self):
        fake = FakeAvailability(error=RuntimeError("合成依赖故障"))
        tool = self.make_tool()
        with injected_availability(fake, env="local"):
            result = self.invoke(tool, {})
        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(result["data"]["job_count"], 3)
        self.assertIn("本次未核实", result["summary"])


# --------------------------------------------------------------------------
# match_jobs：身份/简历/授权之后，匹配之前一次 assess_jobs
# --------------------------------------------------------------------------


class MatchJobsDayCheckTests(ToolTestBase):
    def setUp(self):
        super().setUp()
        self.state.confirmed_resume = make_resume()
        self.assertTrue(self.state.grant_consent())
        self.matching = RecordingMatching()
        self.tool = make_match_jobs_tool(
            self.matching, store=self.store, as_of=lambda: TODAY
        )

    def remember(self, jobs: list[Job]):
        self.state.remember_jobs(jobs)
        return [job.identity for job in jobs]

    def test_explicit_online_open_restores_locally_closed_job(self):
        job = make_job(
            source_job_id="J1",
            status=JobStatus.CLOSED,
            deadline=date(2099, 1, 1),
        )
        identities = self.remember([job])
        fake = FakeAvailability(
            {job.identity: entry("open", reason="source_open")}
        )
        with injected_availability(fake, env="online"):
            result = self.invoke(self.tool, {"job_identities": identities})
        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertTrue(fake.calls[0]["online"])
        self.assertEqual(self.matching.calls[-1]["identities"], identities)
        self.assertEqual(result["data"]["matches"][0]["identity"], job.identity)
        self.assertEqual(
            result["data"]["matches"][0]["availability"]["state"], "open"
        )

    def test_cached_closed_seventh_job_is_excluded_by_agent_match(self):
        jobs = [
            make_job(
                source_job_id=f"agent-cache-{index}",
                source_url=f"https://radar.example.invalid/open/agent-cache-{index}",
            )
            for index in range(7)
        ]
        identities = self.remember(jobs)
        availability.clear_validation_cache()
        self.addCleanup(availability.clear_validation_cache)
        availability.get_validation_cache().set(
            make_validation_cache_key(
                jobs[6], detection_method=DETECTION_METHOD_STATIC_HTTP
            ),
            {"state": "closed", "link": "reachable", "reason": "page_closed"},
            60,
        )

        def probe(batch, *, budget_s):
            return {
                item.identity: entry(
                    "unknown", reason="unverified", link="reachable"
                )
                for item in batch
            }

        with patch.dict(
            os.environ,
            {
                JOB_CHECK_ENV: "online",
                "OFFERPILOT_JOB_HOSTS": "radar.example.invalid",
            },
            clear=False,
        ):
            with patch.object(link_probe, "probe_jobs", side_effect=probe):
                result = self.invoke(
                    self.tool, {"job_identities": identities}
                )
        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(result["data"]["skipped_count"], 1)
        self.assertEqual(
            result["data"]["skipped_jobs"][0]["identity"], jobs[6].identity
        )
        self.assertEqual(
            self.matching.calls[-1]["identities"], identities[:6]
        )

    def test_partial_skip_preserves_order_and_counts(self):
        jobs = [
            make_job(source_job_id="J1", status=JobStatus.CLOSED, deadline=date(2026, 1, 1)),
            make_job(source_job_id="J2", deadline=date(2026, 12, 29)),
            make_job(source_job_id="J4", source_url="https://radar.example.invalid/J4"),
            make_job(
                source="offerdao",
                source_job_id="88#0",
                source_url=None,
                detail_url="https://offerdao.example.invalid/j/88",
            ),
            make_job(source_job_id="J7", source_url="https://radar.example.invalid/J7"),
        ]
        identities = self.remember(jobs)
        results = {
            "job_radar:J1": entry("closed", reason="source_closed"),
            "job_radar:J2": entry("expired", reason="deadline_passed"),
            "job_radar:J4": entry("suspect", reason="http_404", link="broken"),
            "offerdao:88#0": entry("unknown", reason="no_url", link="missing"),
            "job_radar:J7": entry("unknown", reason="unverified"),
        }
        fake = FakeAvailability(results)
        with injected_availability(fake, env="local"):
            result = self.invoke(self.tool, {"job_identities": identities})

        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0]["today"], TODAY)
        self.assertEqual(fake.calls[0]["online"], False)
        self.assertEqual(fake.calls[0]["identities"], identities)

        # 只跳过 closed / expired；suspect、unknown 按原顺序送入匹配器。
        self.assertEqual(len(self.matching.calls), 1)
        self.assertEqual(
            self.matching.calls[0]["identities"],
            ["job_radar:J4", "offerdao:88#0", "job_radar:J7"],
        )
        self.assertEqual(self.matching.calls[0]["as_of"], TODAY)

        data = result["data"]
        self.assertEqual(data["requested_count"], 5)
        self.assertEqual(data["matched_count"], 3)
        self.assertEqual(data["skipped_count"], 2)
        self.assertEqual(
            [item["identity"] for item in data["skipped_jobs"]],
            ["job_radar:J1", "job_radar:J2"],
        )
        self.assertEqual(
            [item["state"] for item in data["skipped_jobs"]], ["closed", "expired"]
        )
        self.assertEqual([item["identity"] for item in data["matches"]],
                         ["job_radar:J4", "offerdao:88#0", "job_radar:J7"])
        # 跳过项不计入硬条件失败；这里被保留的岗位均未发现硬条件不符。
        self.assertEqual(data["hard_fail_count"], 0)
        self.assertEqual(data["hard_pass_count"], 3)
        self.assertIn("已排除 2 个", result["summary"])
        self.assertIn("硬条件通过不代表确认在招", result["summary"])
        self.assertIn("job_radar:J1", result["message"])

    def test_suspect_and_unknown_kept_jobs_are_not_reported_as_verified(self):
        jobs = [make_job(source_job_id="J4", source_url="https://radar.example.invalid/J4")]
        identities = self.remember(jobs)
        fake = FakeAvailability(
            {"job_radar:J4": entry("suspect", reason="http_404", link="broken")}
        )
        with injected_availability(fake, env="online"):
            result = self.invoke(self.tool, {"job_identities": identities})
        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(self.matching.calls[0]["identities"], identities)
        self.assertIn("招聘状态未核实", result["summary"])
        self.assertNotIn("确认在招", result["summary"].replace("不代表确认在招", ""))
        self.assertEqual(fake.calls[0]["online"], True)

    def test_online_result_excludes_page_closed_and_keeps_probe_anomaly(self):
        jobs = [
            make_job(source_job_id="J3", source_url="https://radar.example.invalid/J3"),
            make_job(source_job_id="J4", source_url="https://radar.example.invalid/J4"),
            make_job(source_job_id="J7", source_url="https://radar.example.invalid/J7"),
        ]
        identities = self.remember(jobs)
        results = {
            "job_radar:J3": entry("closed", reason="page_closed", link="reachable"),
            "job_radar:J4": entry("suspect", reason="http_404", link="broken"),
            "job_radar:J7": entry("unknown", reason="unverified", link="reachable"),
        }
        fake = FakeAvailability(results)
        with injected_availability(fake, env="online"):
            result = self.invoke(self.tool, {"job_identities": identities})
        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(fake.calls[0]["online"], True)
        self.assertEqual(
            self.matching.calls[0]["identities"], ["job_radar:J4", "job_radar:J7"]
        )
        self.assertEqual(result["data"]["matched_count"], 2)
        self.assertEqual(result["data"]["skipped_count"], 1)
        self.assertEqual(result["data"]["skipped_jobs"][0]["reason"], "page_closed")

    def test_all_closed_or_expired_does_not_call_matcher_or_model(self):
        jobs = [
            make_job(source_job_id="J1", status=JobStatus.CLOSED),
            make_job(source_job_id="J2", deadline=date(2026, 12, 29)),
        ]
        identities = self.remember(jobs)
        fake = FakeAvailability(
            {
                "job_radar:J1": entry("closed", reason="source_closed"),
                "job_radar:J2": entry("expired", reason="deadline_passed"),
            }
        )
        with injected_availability(fake, env="local"), patch(
            "career.matching.explanation_service.get_chat_model",
            side_effect=AssertionError("全部关闭时不应调用模型"),
        ):
            result = self.invoke(self.tool, {"job_identities": identities})

        self.assertEqual(result["status"], ToolStatus.EMPTY.value)
        self.assertEqual(self.matching.calls, [])
        self.assertEqual(result["data"]["matches"], [])
        self.assertEqual(result["data"]["matched_count"], 0)
        self.assertEqual(result["data"]["hard_fail_count"], 0)
        self.assertEqual(result["data"]["skipped_count"], 2)
        self.assertEqual(result["data"]["requested_count"], 2)
        self.assertTrue(
            "已关闭" in result["summary"] or "已过期" in result["summary"]
        )
        self.assertIn("未调用匹配器", result["summary"])
        self.assertIn("job_radar:J1", result["message"])

    def test_missing_identity_is_distinct_from_excluded(self):
        jobs = [make_job(source_job_id="J1", status=JobStatus.CLOSED)]
        identities = self.remember(jobs)
        fake = FakeAvailability(
            {"job_radar:J1": entry("closed", reason="source_closed")}
        )
        with injected_availability(fake, env="local"):
            result = self.invoke(
                self.tool, {"job_identities": identities + ["job_radar:ghost"]}
            )
        self.assertEqual(result["status"], ToolStatus.EMPTY.value)
        self.assertEqual(result["data"]["missing_identities"], ["job_radar:ghost"])
        self.assertEqual(result["data"]["skipped_count"], 1)
        self.assertEqual(
            [item["identity"] for item in result["data"]["skipped_jobs"]],
            ["job_radar:J1"],
        )
        self.assertEqual(result["data"]["requested_count"], 2)
        self.assertIn("未找到的 identity", result["message"])

    def test_partial_missing_and_partial_skip_are_both_reported(self):
        jobs = [
            make_job(source_job_id="J1", status=JobStatus.CLOSED),
            make_job(source_job_id="J4", source_url="https://radar.example.invalid/J4"),
        ]
        identities = self.remember(jobs)
        fake = FakeAvailability(
            {
                "job_radar:J1": entry("closed", reason="source_closed"),
                "job_radar:J4": entry("suspect", reason="http_404", link="broken"),
            }
        )
        with injected_availability(fake, env="local"):
            result = self.invoke(
                self.tool, {"job_identities": identities + ["job_radar:ghost"]}
            )
        self.assertEqual(result["status"], ToolStatus.OK.value)
        data = result["data"]
        self.assertEqual(data["requested_count"], 3)
        self.assertEqual(data["matched_count"], 1)
        self.assertEqual(data["skipped_count"], 1)
        self.assertEqual(data["missing_identities"], ["job_radar:ghost"])
        self.assertEqual(data["reason"], ToolReason.JOB_NOT_FOUND.value)
        self.assertEqual(self.matching.calls[0]["identities"], ["job_radar:J4"])
        self.assertIn("job_radar:ghost", result["message"])
        self.assertIn("job_radar:J1", result["message"])

    def test_dependency_unavailable_keeps_all_jobs_and_marks_unverified(self):
        jobs = [
            make_job(source_job_id="J1", status=JobStatus.CLOSED),
            make_job(source_job_id="J4"),
        ]
        identities = self.remember(jobs)
        with missing_availability(env="local"):
            result = self.invoke(self.tool, {"job_identities": identities})

        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(
            self.matching.calls[0]["identities"], ["job_radar:J4"]
        )
        self.assertEqual(result["data"]["matched_count"], 1)
        self.assertEqual(result["data"]["skipped_count"], 1)
        self.assertIn("本次未核实", result["summary"])

    def test_dependency_exception_keeps_original_business(self):
        jobs = [make_job(source_job_id="J4")]
        identities = self.remember(jobs)
        fake = FakeAvailability(error=RuntimeError("合成依赖异常"))
        with injected_availability(fake, env="local"):
            result = self.invoke(self.tool, {"job_identities": identities})
        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(self.matching.calls[0]["identities"], identities)
        self.assertIn("本次未核实", result["summary"])

    def test_malformed_entries_are_unverified_and_not_skipped(self):
        jobs = [
            make_job(source_job_id="J1"),
            make_job(source_job_id="J2"),
        ]
        identities = self.remember(jobs)
        fake = FakeAvailability({"job_radar:J2": {"state": "bogus"}})
        with injected_availability(fake, env="local"):
            result = self.invoke(self.tool, {"job_identities": identities})
        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(self.matching.calls[0]["identities"], identities)
        self.assertEqual(result["data"]["skipped_count"], 0)
        self.assertIn("本次未核实", result["summary"])

    def test_off_mode_keeps_original_behavior_without_assess(self):
        jobs = [make_job(source_job_id="J1", status=JobStatus.CLOSED)]
        identities = self.remember(jobs)
        with missing_availability(env="off"):
            result = self.invoke(self.tool, {"job_identities": identities})
        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(self.matching.calls[0]["identities"], identities)
        self.assertEqual(result["data"]["matched_count"], 1)
        self.assertNotIn("skipped_count", result["data"])
        self.assertNotIn("skipped_jobs", result["data"])
        self.assertNotIn("未核实", result["summary"])
        self.assertNotIn("初筛", result["summary"])

    def test_unauthorized_is_denied_before_assess_or_match(self):
        self.state.revoke_consent()
        jobs = [make_job(source_job_id="J1")]
        identities = self.remember(jobs)
        fake = FakeAvailability({"job_radar:J1": entry("closed", reason="source_closed")})
        with injected_availability(fake, env="local"):
            result = self.invoke(self.tool, {"job_identities": identities})
        self.assertEqual(result["status"], ToolStatus.DENIED.value)
        self.assertEqual(result["data"]["reason"], ToolReason.CONSENT_REQUIRED.value)
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.matching.calls, [])
        self.assertNotIn("matches", result["data"])
        self.assertNotIn("杭州", str(result))

    def test_missing_resume_is_blocked_before_assess(self):
        self.state.confirmed_resume = None
        jobs = [make_job(source_job_id="J1")]
        identities = self.remember(jobs)
        fake = FakeAvailability({"job_radar:J1": entry("closed", reason="source_closed")})
        with injected_availability(fake, env="local"):
            result = self.invoke(self.tool, {"job_identities": identities})
        self.assertEqual(result["status"], ToolStatus.UNAVAILABLE.value)
        self.assertEqual(result["data"]["reason"], ToolReason.NO_CONFIRMED_RESUME.value)
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.matching.calls, [])

    def test_invalid_handoff_target_is_rejected_before_assess(self):
        job = make_job(source_job_id="target-1", deadline=date(2099, 1, 1))
        self.state.remember_jobs([job])
        self.state.bind_handoff_target(
            job.identity,
            job_snapshot_hash(job),
            validator=lambda identity, snapshot_hash: False,
        )
        fake = FakeAvailability({job.identity: entry("closed", reason="source_closed")})
        with injected_availability(fake, env="local"):
            result = self.invoke(self.tool)
        self.assertEqual(result["status"], ToolStatus.UNAVAILABLE.value)
        self.assertEqual(result["data"]["reason"], ToolReason.HANDOFF_TARGET_INVALID.value)
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.matching.calls, [])


# --------------------------------------------------------------------------
# explain_job_match：调用解释服务前核实选定岗位
# --------------------------------------------------------------------------


class ExplainJobMatchDayCheckTests(ToolTestBase):
    def setUp(self):
        super().setUp()
        self.state.confirmed_resume = make_resume()
        self.assertTrue(self.state.grant_consent())
        self.explanation = StubExplanation()
        self.tool = make_explain_job_match_tool(
            self.explanation, store=self.store, as_of=lambda: TODAY
        )

    def remember(self, job: Job) -> str:
        self.state.remember_jobs([job])
        return job.identity

    def test_closed_and_expired_jobs_stop_before_explanation_service(self):
        for state, reason in (("closed", "source_closed"), ("expired", "deadline_passed")):
            with self.subTest(state=state):
                self.store.clear()
                state_obj = self.store.for_session(SESSION_ID)
                state_obj.confirmed_resume = make_resume()
                self.assertTrue(state_obj.grant_consent())
                self.state = state_obj
                job = make_job(source_job_id=f"J-{state}")
                identity = self.remember(job)
                fake = FakeAvailability({identity: entry(state, reason=reason)})
                with injected_availability(fake, env="local"):
                    result = self.invoke(self.tool, {"job_identity": identity})
                self.assertEqual(result["status"], ToolStatus.EMPTY.value)
                self.assertEqual(
                    result["data"]["reason"], ToolReason.EXPLANATION_NOT_REQUESTED.value
                )
                self.assertEqual(result["data"]["availability"]["state"], state)
                self.assertEqual(result["data"]["job_identity"], identity)
                self.assertEqual(self.explanation.calls, [])
                self.assertEqual(len(fake.calls), 1)
                self.assertEqual(fake.calls[0]["online"], False)
                self.assertIn("未调用模型", result["summary"])
                self.assertIn(
                    "已关闭" if state == "closed" else "已过期", result["message"]
                )

    def test_unknown_or_suspect_still_analyzes_with_pending_note(self):
        cases = [
            ("unknown", "no_url", "missing", "缺少来源链接"),
            ("suspect", "http_404", "broken", "链接返回 404"),
            ("unknown", "unverified", "reachable", None),
        ]
        for state, reason, link, expected_text in cases:
            with self.subTest(state=state, reason=reason):
                self.store.clear()
                self.state = self.store.for_session(SESSION_ID)
                self.state.confirmed_resume = make_resume()
                self.assertTrue(self.state.grant_consent())
                self.explanation.calls.clear()
                job = make_job(
                    source_job_id=f"J-{reason}",
                    source_url=None if reason == "no_url" else "https://radar.example.invalid/J",
                )
                identity = self.remember(job)
                fake = FakeAvailability(
                    {identity: entry(state, reason=reason, link=link)}
                )
                with injected_availability(fake, env="online"):
                    result = self.invoke(self.tool, {"job_identity": identity})
                self.assertEqual(result["status"], ToolStatus.OK.value)
                self.assertEqual(len(self.explanation.calls), 1)
                self.assertEqual(self.explanation.calls[0]["identity"], identity)
                self.assertEqual(self.explanation.calls[0]["as_of"], TODAY)
                self.assertIn("在招情况待核实", result["summary"])
                self.assertIn("在招情况待核实", result["message"])
                self.assertNotIn("已确认在招", result["summary"].replace("不代表已确认在招", ""))
                if expected_text:
                    self.assertIn(expected_text, result["summary"])
                self.assertEqual(fake.calls[0]["online"], True)

    def test_dependency_unavailable_continues_with_unverified_note(self):
        job = make_job(source_job_id="J4")
        identity = self.remember(job)
        with missing_availability(env="local"):
            result = self.invoke(self.tool, {"job_identity": identity})
        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(len(self.explanation.calls), 1)
        self.assertIn("本次未核实", result["summary"])

    def test_dependency_exception_does_not_add_extra_model_or_break_analysis(self):
        job = make_job(source_job_id="J4")
        identity = self.remember(job)
        fake = FakeAvailability(error=RuntimeError("合成依赖异常"))
        with injected_availability(fake, env="online"):
            result = self.invoke(self.tool, {"job_identity": identity})
        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(len(self.explanation.calls), 1)
        self.assertIn("本次未核实", result["summary"])

    def test_off_mode_does_not_assess_and_keeps_original_output(self):
        job = make_job(source_job_id="J1", status=JobStatus.CLOSED)
        identity = self.remember(job)
        with missing_availability(env="off"):
            result = self.invoke(self.tool, {"job_identity": identity})
        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(len(self.explanation.calls), 1)
        self.assertNotIn("岗位状态提示", result["summary"])
        self.assertNotIn("本次未核实", result["summary"])
        self.assertNotIn("availability", result["data"])

    def test_unauthorized_does_not_assess_or_call_explanation(self):
        self.state.revoke_consent()
        job = make_job(source_job_id="J1")
        identity = self.remember(job)
        fake = FakeAvailability({identity: entry("closed", reason="source_closed")})
        with injected_availability(fake, env="local"):
            result = self.invoke(self.tool, {"job_identity": identity})
        self.assertEqual(result["status"], ToolStatus.DENIED.value)
        self.assertEqual(result["data"]["reason"], ToolReason.CONSENT_REQUIRED.value)
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.explanation.calls, [])
        self.assertNotIn("杭州", str(result))

    def test_unknown_identity_does_not_assess_or_call_explanation(self):
        fake = FakeAvailability({})
        with injected_availability(fake, env="local"):
            result = self.invoke(self.tool, {"job_identity": "job_radar:ghost"})
        self.assertEqual(result["status"], ToolStatus.UNAVAILABLE.value)
        self.assertEqual(result["data"]["reason"], ToolReason.JOB_NOT_FOUND.value)
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.explanation.calls, [])

    def test_invalid_handoff_target_blocks_before_assess(self):
        job = make_job(source_job_id="target-1", deadline=date(2099, 1, 1))
        self.state.remember_jobs([job])
        self.state.bind_handoff_target(
            job.identity,
            job_snapshot_hash(job),
            validator=lambda identity, snapshot_hash: False,
        )
        fake = FakeAvailability({job.identity: entry("closed", reason="source_closed")})
        with injected_availability(fake, env="local"):
            result = self.invoke(self.tool)
        self.assertEqual(result["status"], ToolStatus.UNAVAILABLE.value)
        self.assertEqual(result["data"]["reason"], ToolReason.HANDOFF_TARGET_INVALID.value)
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.explanation.calls, [])


# --------------------------------------------------------------------------
# 共同验收数据的 C 侧替身版（真实 A/B 联调见 test_day_job_integration.py）
# --------------------------------------------------------------------------


class DayJobAcceptanceWithFakeTests(ToolTestBase):
    """固定 today=2026-12-30，用替身重现 local 5 条 / online 4 条送入匹配器。"""

    def build_jobs(self) -> list[Job]:
        return [
            make_job(source_job_id="J1", status=JobStatus.CLOSED, source_url="https://radar.example.invalid/J1"),
            make_job(source_job_id="J2", deadline=date(2026, 12, 29), source_url="https://radar.example.invalid/J2"),
            make_job(source_job_id="J3", source_url="https://radar.example.invalid/J3"),
            make_job(source_job_id="J4", source_url="https://radar.example.invalid/J4"),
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
            make_job(source_job_id="J7", source_url="https://radar.example.invalid/J7"),
        ]

    def local_results(self) -> dict[str, dict]:
        return {
            "job_radar:J1": entry("closed", reason="source_closed"),
            "job_radar:J2": entry("expired", reason="deadline_passed"),
            "job_radar:J3": entry("unknown", reason="unverified"),
            "job_radar:J4": entry("unknown", reason="unverified"),
            "offerdao:88#0": entry("unknown", reason="no_url", link="missing"),
            "offerdao:88#1": entry("unknown", reason="no_url", link="missing"),
            "job_radar:J7": entry("unknown", reason="unverified"),
        }

    def online_results(self) -> dict[str, dict]:
        results = self.local_results()
        results["job_radar:J3"] = entry("closed", reason="page_closed", link="reachable")
        results["job_radar:J4"] = entry("suspect", reason="http_404", link="broken")
        results["job_radar:J7"] = entry("unknown", reason="unverified", link="reachable")
        return results

    def test_local_five_jobs_enter_matcher(self):
        state = self.store.for_session(SESSION_ID)
        self.state = state
        state.confirmed_resume = make_resume()
        self.assertTrue(state.grant_consent())
        jobs = self.build_jobs()
        state.remember_jobs(jobs)
        matching = RecordingMatching()
        tool = make_match_jobs_tool(matching, store=self.store, as_of=lambda: TODAY)
        fake = FakeAvailability(self.local_results())
        identities = [job.identity for job in jobs]
        with injected_availability(fake, env="local"):
            result = self.invoke(tool, {"job_identities": identities})
        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(len(matching.calls), 1)
        self.assertEqual(len(matching.calls[0]["identities"]), 5)
        self.assertEqual(
            matching.calls[0]["identities"],
            ["job_radar:J3", "job_radar:J4", "offerdao:88#0", "offerdao:88#1", "job_radar:J7"],
        )
        self.assertEqual(result["data"]["matched_count"], 5)
        self.assertEqual(result["data"]["skipped_count"], 2)

    def test_online_four_jobs_enter_matcher_and_j3_stops_explain(self):
        state = self.store.for_session(SESSION_ID)
        self.state = state
        state.confirmed_resume = make_resume()
        self.assertTrue(state.grant_consent())
        jobs = self.build_jobs()
        state.remember_jobs(jobs)
        matching = RecordingMatching()
        tool = make_match_jobs_tool(matching, store=self.store, as_of=lambda: TODAY)
        fake = FakeAvailability(self.online_results())
        identities = [job.identity for job in jobs]
        with injected_availability(fake, env="online"):
            result = self.invoke(tool, {"job_identities": identities})
        self.assertEqual(result["status"], ToolStatus.OK.value)
        self.assertEqual(
            matching.calls[0]["identities"],
            ["job_radar:J4", "offerdao:88#0", "offerdao:88#1", "job_radar:J7"],
        )
        self.assertEqual(result["data"]["matched_count"], 4)
        self.assertEqual(result["data"]["skipped_count"], 3)

        explanation = StubExplanation()
        explain_tool = make_explain_job_match_tool(
            explanation, store=self.store, as_of=lambda: TODAY
        )
        with injected_availability(fake, env="online"):
            blocked = self.invoke(explain_tool, {"job_identity": "job_radar:J3"})
            kept = self.invoke(explain_tool, {"job_identity": "job_radar:J7"})
        self.assertEqual(blocked["status"], ToolStatus.EMPTY.value)
        self.assertEqual(explanation.calls[0]["identity"], "job_radar:J7")
        self.assertEqual(len(explanation.calls), 1)
        self.assertIn("在招情况待核实", kept["summary"])


if __name__ == "__main__":
    unittest.main()
