"""AI-A 离线规则与批量验证调度回归测试。

全部使用合成 Job 和测试替身；不访问网络、数据库或真实模型，B 通过
sys.modules 临时注入，不向生产目录写入假模块。
"""
from __future__ import annotations

import sys
import types
import unittest
import os
from contextlib import contextmanager
from datetime import date, datetime, timezone
from unittest.mock import patch

from career.jobs import availability, link_probe
from career.jobs.availability import MAX_PROBE_JOBS, PROBE_BUDGET_SECONDS, assess_jobs, evaluate_local
from career.jobs.models import Job, JobFreshness, JobStatus

TODAY = date(2026, 12, 30)


def make_job(source: str = "job_radar", source_job_id: str = "1", **updates: object) -> Job:
    values: dict[str, object] = {
        "source": source,
        "source_job_id": source_job_id,
        "title": "合成岗位",
        "company": "合成公司",
    }
    values.update(updates)
    return Job(**values)


@contextmanager
def probe_stub(handler):
    module = types.ModuleType("career.jobs.link_probe")
    module.probe_jobs = handler
    with patch.dict(sys.modules, {"career.jobs.link_probe": module}):
        yield


def sample_jobs() -> list[Job]:
    return [
        make_job(
            source_job_id="J1",
            title="合成岗位一",
            company="合成公司甲",
            status=JobStatus.CLOSED,
            source_url="https://jobs.example.invalid/radar/J1",
        ),
        make_job(
            source_job_id="J2",
            title="合成岗位二",
            company="合成公司乙",
            status=JobStatus.LISTED,
            deadline=date(2026, 12, 29),
            source_url="https://jobs.example.invalid/radar/J2",
        ),
        make_job(
            source_job_id="J3",
            title="合成岗位三",
            company="合成公司丙",
            source_url="https://jobs.example.invalid/radar/J3",
        ),
        make_job(
            source_job_id="J4",
            title="合成岗位四",
            company="合成公司丁",
            source_url="https://jobs.example.invalid/radar/J4",
        ),
        make_job(
            source="offerdao",
            source_job_id="88#0",
            title="合成岗位五",
            company="合成公司戊",
            detail_url="https://offerdao.ai/j/88",
            validity_note="招满即止",
        ),
        make_job(
            source="offerdao",
            source_job_id="88#1",
            title="合成岗位六",
            company="合成公司戊",
            detail_url="https://offerdao.ai/j/88",
            deadline=date(2026, 12, 30),
        ),
        make_job(
            source_job_id="J7",
            title="合成岗位七",
            company="合成公司己",
            source_url="https://jobs.example.invalid/radar/J7",
        ),
    ]


def remaining_identities(results: dict[str, dict[str, str]]) -> list[str]:
    return [
        identity
        for identity, result in results.items()
        if result["state"] not in ("closed", "expired")
    ]


class EvaluateLocalTests(unittest.TestCase):
    def test_common_sample_local_mode(self):
        jobs = sample_jobs()
        results = assess_jobs(jobs, today=TODAY)

        self.assertEqual(list(results), [job.identity for job in jobs])
        self.assertEqual(
            results["job_radar:J1"],
            {"state": "closed", "link": "unchecked", "reason": "source_closed"},
        )
        self.assertEqual(
            results["job_radar:J2"],
            {"state": "expired", "link": "unchecked", "reason": "deadline_passed"},
        )
        self.assertEqual(
            results["job_radar:J3"],
            {"state": "unknown", "link": "unchecked", "reason": "unverified"},
        )
        self.assertEqual(
            results["job_radar:J4"],
            {"state": "unknown", "link": "unchecked", "reason": "unverified"},
        )
        self.assertEqual(
            results["offerdao:88#0"],
            {"state": "unknown", "link": "missing", "reason": "no_url"},
        )
        self.assertEqual(
            results["offerdao:88#1"],
            {"state": "unknown", "link": "missing", "reason": "no_url"},
        )
        self.assertEqual(
            results["job_radar:J7"],
            {"state": "unknown", "link": "unchecked", "reason": "unverified"},
        )
        self.assertEqual(
            remaining_identities(results),
            [
                "job_radar:J3",
                "job_radar:J4",
                "offerdao:88#0",
                "offerdao:88#1",
                "job_radar:J7",
            ],
        )

    def test_link_missing_or_unchecked_is_determined_before_state(self):
        closed_without_url = make_job(source_job_id="a", status=JobStatus.CLOSED)
        closed_with_url = make_job(
            source_job_id="b",
            status=JobStatus.CLOSED,
            source_url="https://jobs.example.invalid/radar/b",
        )
        expired_without_url = make_job(source_job_id="c", deadline=date(2026, 12, 29))
        unknown_without_url = make_job(source_job_id="d")
        unknown_with_url = make_job(
            source_job_id="e",
            source_url="https://jobs.example.invalid/radar/e",
        )
        self.assertEqual(
            evaluate_local(closed_without_url, today=TODAY),
            {"state": "closed", "link": "missing", "reason": "source_closed"},
        )
        self.assertEqual(
            evaluate_local(closed_with_url, today=TODAY),
            {"state": "closed", "link": "unchecked", "reason": "source_closed"},
        )
        self.assertEqual(
            evaluate_local(expired_without_url, today=TODAY),
            {"state": "expired", "link": "missing", "reason": "deadline_passed"},
        )
        self.assertEqual(
            evaluate_local(unknown_without_url, today=TODAY),
            {"state": "unknown", "link": "missing", "reason": "no_url"},
        )
        self.assertEqual(
            evaluate_local(unknown_with_url, today=TODAY),
            {"state": "unknown", "link": "unchecked", "reason": "unverified"},
        )

    def test_deadline_passed_wins_over_source_closed(self):
        job = make_job(
            source_job_id="closed-first",
            status=JobStatus.CLOSED,
            deadline=date(2026, 12, 1),
            source_url="https://jobs.example.invalid/radar/closed-first",
        )
        self.assertEqual(
            evaluate_local(job, today=TODAY),
            {"state": "expired", "link": "unchecked", "reason": "deadline_passed"},
        )

    def test_expired_status_uses_structured_status_only(self):
        job = make_job(source_job_id="source-expired", status=JobStatus.EXPIRED, deadline=date(2027, 1, 1))
        self.assertEqual(
            evaluate_local(job, today=TODAY),
            {"state": "expired", "link": "missing", "reason": "deadline_passed"},
        )

    def test_deadline_boundaries_keep_today_and_next_day(self):
        cases = (
            (date(2026, 12, 29), {"state": "expired", "link": "missing", "reason": "deadline_passed"}),
            (date(2026, 12, 30), {"state": "unknown", "link": "missing", "reason": "no_url"}),
            (date(2026, 12, 31), {"state": "unknown", "link": "missing", "reason": "no_url"}),
        )
        for deadline, expected in cases:
            with self.subTest(deadline=deadline):
                job = make_job(source_job_id="deadline", deadline=deadline)
                self.assertEqual(evaluate_local(job, today=TODAY), expected)

    def test_deadline_uses_passed_today_not_system_date(self):
        job = make_job(source_job_id="future", deadline=date(2031, 5, 1))
        self.assertEqual(
            evaluate_local(job, today=date(2031, 5, 1))["state"],
            "unknown",
        )
        self.assertEqual(
            evaluate_local(job, today=date(2031, 5, 2)),
            {"state": "expired", "link": "missing", "reason": "deadline_passed"},
        )

    def test_listed_and_recent_freshness_are_not_open_evidence(self):
        job = make_job(
            source_job_id="listed-recent",
            status=JobStatus.LISTED,
            freshness=JobFreshness.RECENT,
            observed_at=datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc),
            source_url="https://jobs.example.invalid/radar/listed-recent",
        )
        self.assertEqual(
            evaluate_local(job, today=TODAY),
            {"state": "unknown", "link": "unchecked", "reason": "unverified"},
        )

    def test_validity_note_is_preserved_and_not_interpreted(self):
        job = make_job(
            source="offerdao",
            source_job_id="note",
            validity_note="招满即止，2026年12月有效",
            detail_url="https://offerdao.ai/j/note",
        )
        before = job.model_dump()
        result = evaluate_local(job, today=TODAY)
        self.assertEqual(
            result,
            {"state": "unknown", "link": "missing", "reason": "no_url"},
        )
        self.assertEqual(job.validity_note, "招满即止，2026年12月有效")
        self.assertEqual(job.model_dump(), before)

    def test_detail_and_apply_url_are_not_source_url(self):
        job = make_job(
            source="offerdao",
            source_job_id="details-only",
            detail_url="https://offerdao.ai/j/details-only",
            apply_url="https://apply.example.invalid/jobs/details-only",
        )
        self.assertEqual(
            evaluate_local(job, today=TODAY),
            {"state": "unknown", "link": "missing", "reason": "no_url"},
        )

    def test_same_title_across_sources_keeps_distinct_identities(self):
        radar = make_job(
            source="job_radar",
            source_job_id="same-1",
            title="同名合成岗位",
            company="同名合成公司",
            source_url="https://jobs.example.invalid/radar/same-1",
        )
        offerdao = make_job(
            source="offerdao",
            source_job_id="88#0",
            title="同名合成岗位",
            company="同名合成公司",
            detail_url="https://offerdao.ai/j/88",
        )
        results = assess_jobs([radar, offerdao], today=TODAY)
        self.assertEqual(set(results), {"job_radar:same-1", "offerdao:88#0"})
        self.assertEqual(results["job_radar:same-1"]["state"], "unknown")
        self.assertEqual(results["offerdao:88#0"]["reason"], "no_url")

    def test_offerdao_subpositions_keep_suffix_and_judge_independently(self):
        first = make_job(
            source="offerdao",
            source_job_id="88#0",
            title="合成岗位",
            company="合成公司",
            detail_url="https://offerdao.ai/j/88",
            source_url="https://jobs.example.invalid/post/88",
            status=JobStatus.CLOSED,
        )
        second = make_job(
            source="offerdao",
            source_job_id="88#1",
            title="合成岗位",
            company="合成公司",
            detail_url="https://offerdao.ai/j/88",
            source_url="https://jobs.example.invalid/post/88",
            deadline=date(2026, 12, 30),
        )
        calls: list[tuple[list[Job], float]] = []

        def probe(jobs, *, budget_s):
            calls.append((list(jobs), budget_s))
            return {}

        with probe_stub(probe):
            results = assess_jobs([first, second], today=TODAY, online=True)

        self.assertEqual(set(results), {"offerdao:88#0", "offerdao:88#1"})
        self.assertEqual(
            results["offerdao:88#0"],
            {"state": "closed", "link": "unchecked", "reason": "source_closed"},
        )
        self.assertEqual(
            results["offerdao:88#1"],
            {"state": "unknown", "link": "unchecked", "reason": "unverified"},
        )
        self.assertEqual(calls, [])


class AssessJobsOfflineTests(unittest.TestCase):
    def test_empty_list_returns_empty_without_importing_or_calling_probe(self):
        with patch.dict(sys.modules, {"career.jobs.link_probe": None}):
            self.assertEqual(assess_jobs([], today=TODAY), {})
            self.assertEqual(assess_jobs([], today=TODAY, online=True), {})

    def test_online_false_never_calls_probe(self):
        calls: list[object] = []

        def probe(jobs, *, budget_s):
            calls.append((jobs, budget_s))
            return {}

        with probe_stub(probe):
            results = assess_jobs(sample_jobs(), today=TODAY, online=False)
        self.assertEqual(calls, [])
        self.assertEqual(len(remaining_identities(results)), 5)

    def test_no_eligible_jobs_skips_probe_in_online_mode(self):
        jobs = [
            make_job(
                source_job_id="closed",
                status=JobStatus.CLOSED,
                source_url="https://jobs.example.invalid/radar/closed",
            ),
            make_job(
                source_job_id="no-url",
            ),
            make_job(
                source="offerdao",
                source_job_id="88#0",
                source_url="https://jobs.example.invalid/post/88",
            ),
            make_job(
                source="manual",
                source_job_id="manual-1",
                source_url="https://jobs.example.invalid/manual/1",
            ),
        ]
        calls: list[object] = []

        def probe(batch, *, budget_s):
            calls.append((batch, budget_s))
            return {}

        with probe_stub(probe):
            results = assess_jobs(jobs, today=TODAY, online=True)
        self.assertEqual(calls, [])
        self.assertEqual(results["job_radar:closed"]["state"], "closed")
        self.assertEqual(results["job_radar:no-url"]["reason"], "no_url")
        self.assertEqual(results["offerdao:88#0"]["state"], "unknown")
        self.assertEqual(results["manual:manual-1"]["state"], "unknown")

    def test_manual_job_never_probed_even_with_url(self):
        job = make_job(
            source="manual",
            source_job_id="manual-url",
            source_url="https://jobs.example.invalid/manual/manual-url",
            deadline=date(2026, 12, 30),
        )
        calls: list[object] = []

        def probe(batch, *, budget_s):
            calls.append((batch, budget_s))
            return {}

        with probe_stub(probe):
            results = assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(calls, [])
        self.assertEqual(
            results["manual:manual-url"],
            {"state": "unknown", "link": "unchecked", "reason": "unverified"},
        )

    def test_online_probe_is_one_call_with_original_order_and_budget(self):
        calls: list[tuple[list[Job], float]] = []
        probe_results = {
            "job_radar:J3": {"state": "closed", "link": "reachable", "reason": "page_closed"},
            "job_radar:J4": {"state": "suspect", "link": "broken", "reason": "http_404"},
            "job_radar:J7": {"state": "unknown", "link": "reachable", "reason": "unverified"},
        }

        def probe(jobs, *, budget_s):
            calls.append((list(jobs), budget_s))
            return {job.identity: dict(probe_results[job.identity]) for job in jobs}

        jobs = sample_jobs()
        before = [job.model_dump() for job in jobs]
        with probe_stub(probe):
            results = assess_jobs(jobs, today=TODAY, online=True)

        self.assertEqual(len(calls), 1)
        passed, budget_s = calls[0]
        self.assertEqual(
            [job.identity for job in passed],
            ["job_radar:J3", "job_radar:J4", "job_radar:J7"],
        )
        self.assertGreater(budget_s, PROBE_BUDGET_SECONDS - 0.25)
        self.assertLessEqual(budget_s, PROBE_BUDGET_SECONDS)
        self.assertEqual([job.model_dump() for job in jobs], before)
        self.assertEqual(
            [job.identity for job in jobs],
            [
                "job_radar:J1",
                "job_radar:J2",
                "job_radar:J3",
                "job_radar:J4",
                "offerdao:88#0",
                "offerdao:88#1",
                "job_radar:J7",
            ],
        )

        self.assertEqual(
            results["job_radar:J3"],
            {"state": "closed", "link": "reachable", "reason": "page_closed"},
        )
        self.assertEqual(
            results["job_radar:J4"],
            {"state": "suspect", "link": "broken", "reason": "http_404"},
        )
        self.assertEqual(
            results["job_radar:J7"],
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )
        self.assertEqual(
            remaining_identities(results),
            ["job_radar:J4", "offerdao:88#0", "offerdao:88#1", "job_radar:J7"],
        )

    def test_unexpected_identities_from_probe_are_ignored(self):
        job = make_job(
            source_job_id="only",
            source_url="https://jobs.example.invalid/radar/only",
        )
        raw = {
            "job_radar:only": {"state": "unknown", "link": "reachable", "reason": "unverified"},
            "job_radar:forged": {"state": "closed", "link": "reachable", "reason": "page_closed"},
            "offerdao:88#9": {"state": "closed", "link": "reachable", "reason": "page_closed"},
        }

        def probe(jobs, *, budget_s):
            return dict(raw)

        with probe_stub(probe):
            results = assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(set(results), {"job_radar:only"})
        self.assertNotIn("job_radar:forged", results)
        self.assertNotIn("offerdao:88#9", results)

    def test_probe_cannot_override_closed_expired_or_other_source_results(self):
        closed = make_job(
            source_job_id="closed",
            status=JobStatus.CLOSED,
            source_url="https://jobs.example.invalid/radar/closed",
        )
        expired = make_job(
            source_job_id="expired",
            deadline=date(2026, 12, 29),
            source_url="https://jobs.example.invalid/radar/expired",
        )
        other = make_job(
            source="offerdao",
            source_job_id="88#0",
            source_url="https://jobs.example.invalid/post/88",
        )
        eligible = make_job(
            source_job_id="eligible",
            source_url="https://jobs.example.invalid/radar/eligible",
        )
        raw = {
            "job_radar:eligible": {"state": "unknown", "link": "reachable", "reason": "unverified"},
            "job_radar:closed": {"state": "unknown", "link": "reachable", "reason": "unverified"},
            "job_radar:expired": {"state": "closed", "link": "reachable", "reason": "page_closed"},
            "offerdao:88#0": {"state": "closed", "link": "reachable", "reason": "page_closed"},
        }
        passed: list[str] = []

        def probe(jobs, *, budget_s):
            passed.extend(job.identity for job in jobs)
            return dict(raw)

        with probe_stub(probe):
            results = assess_jobs([closed, expired, other, eligible], today=TODAY, online=True)

        self.assertEqual(passed, ["job_radar:eligible"])
        self.assertEqual(results["job_radar:closed"]["reason"], "source_closed")
        self.assertEqual(results["job_radar:expired"]["reason"], "deadline_passed")
        self.assertEqual(results["offerdao:88#0"]["state"], "unknown")
        self.assertEqual(results["job_radar:eligible"]["state"], "unknown")

    def test_only_six_eligible_identities_are_probed_in_original_order(self):
        jobs = [
            make_job(
                source_job_id="r00",
                status=JobStatus.CLOSED,
                source_url="https://jobs.example.invalid/radar/r00",
            )
        ]
        for index in range(1, 9):
            jobs.append(
                make_job(
                    source_job_id=f"r{index:02d}",
                    source_url=f"https://jobs.example.invalid/radar/r{index:02d}",
                )
            )
        calls: list[tuple[list[Job], float]] = []

        def probe(batch, *, budget_s):
            calls.append((list(batch), budget_s))
            raw = {
                job.identity: {"state": "unknown", "link": "reachable", "reason": "unverified"}
                for job in batch
            }
            raw["job_radar:r07"] = {"state": "closed", "link": "reachable", "reason": "page_closed"}
            raw["job_radar:r08"] = {"state": "closed", "link": "reachable", "reason": "page_closed"}
            return raw

        with probe_stub(probe):
            results = assess_jobs(jobs, today=TODAY, online=True)

        self.assertEqual(len(calls), 1)
        passed, budget_s = calls[0]
        self.assertEqual(
            [job.identity for job in passed],
            [f"job_radar:r{index:02d}" for index in range(1, 7)],
        )
        self.assertGreater(budget_s, PROBE_BUDGET_SECONDS - 0.25)
        self.assertLessEqual(budget_s, PROBE_BUDGET_SECONDS)
        self.assertEqual(results["job_radar:r00"]["reason"], "source_closed")
        for index in range(1, 7):
            identity = f"job_radar:r{index:02d}"
            self.assertEqual(
                results[identity],
                {"state": "unknown", "link": "reachable", "reason": "unverified"},
            )
        for identity in ("job_radar:r07", "job_radar:r08"):
            self.assertEqual(
                results[identity],
                {"state": "unknown", "link": "unchecked", "reason": "unverified"},
            )
        self.assertEqual(MAX_PROBE_JOBS, 6)


class ProbeResultMergingTests(unittest.TestCase):
    def _single(self, entry: object, *, identity: str = "job_radar:probe-1") -> dict[str, str]:
        job = make_job(
            source_job_id="probe-1",
            source_url="https://jobs.example.invalid/radar/probe-1",
        )

        def probe(batch, *, budget_s):
            return {job.identity: entry}

        with probe_stub(probe):
            results = assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(set(results), {identity})
        return results[identity]

    def test_404_and_410_are_only_suspect(self):
        for reason in ("http_404", "http_410"):
            with self.subTest(reason=reason):
                result = self._single(
                    {"state": "suspect", "link": "broken", "reason": reason}
                )
                self.assertEqual(
                    result,
                    {"state": "suspect", "link": "broken", "reason": reason},
                )
                self.assertNotIn(result["state"], ("closed", "expired"))

    def test_other_valid_probe_results_are_merged(self):
        cases = (
            {"state": "unknown", "link": "restricted", "reason": "restricted"},
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
            {"state": "unknown", "link": "error", "reason": "probe_error"},
            {"state": "unknown", "link": "unchecked", "reason": "skipped"},
        )
        for entry in cases:
            with self.subTest(entry=entry):
                self.assertEqual(self._single(dict(entry)), entry)

    def test_missing_entries_degrade_only_affected_jobs(self):
        jobs = [
            make_job(source_job_id=f"m{index}", source_url=f"https://jobs.example.invalid/radar/m{index}")
            for index in range(3)
        ]

        def probe(batch, *, budget_s):
            return {
                "job_radar:m0": {"state": "closed", "link": "reachable", "reason": "page_closed"},
                "job_radar:m2": {"state": "suspect", "link": "broken", "reason": "http_410"},
            }

        with probe_stub(probe):
            with self.assertLogs("career.jobs.availability", level="WARNING") as logs:
                results = assess_jobs(jobs, today=TODAY, online=True)

        self.assertEqual(results["job_radar:m0"]["state"], "closed")
        self.assertEqual(
            results["job_radar:m1"],
            {"state": "unknown", "link": "error", "reason": "probe_error"},
        )
        self.assertEqual(
            results["job_radar:m2"],
            {"state": "suspect", "link": "broken", "reason": "http_410"},
        )
        self.assertTrue(any("category=missing" in line for line in logs.output))

    def test_malformed_entries_degrade_to_probe_error(self):
        bad_entries = (
            "not-a-dict",
            {},
            {"state": "closed", "link": "reachable"},
            {"state": "closed", "link": "broken", "reason": "page_closed"},
            {"state": "closed", "link": "reachable", "reason": "unverified"},
            {"state": "expired", "link": "reachable", "reason": "deadline_passed"},
            {"state": "suspect", "link": "reachable", "reason": "http_404"},
            {"state": "unknown", "link": "reachable", "reason": "http_404"},
            {"state": "open", "link": "reachable", "reason": "unverified"},
            {"state": "unknown", "link": "reachable", "reason": "whatever"},
            {"state": "unknown", "link": None, "reason": "unverified"},
        )
        for entry in bad_entries:
            with self.subTest(entry=entry):
                self.assertEqual(
                    self._single(entry),
                    {"state": "unknown", "link": "error", "reason": "probe_error"},
                )

    def test_invalid_batch_type_degrades_all_probed_jobs(self):
        jobs = [
            make_job(source_job_id="t0", source_url="https://jobs.example.invalid/radar/t0"),
            make_job(source_job_id="t1", source_url="https://jobs.example.invalid/radar/t1"),
        ]

        def probe(batch, *, budget_s):
            return ["not", "a", "dict"]

        with probe_stub(probe):
            with self.assertLogs("career.jobs.availability", level="WARNING") as logs:
                results = assess_jobs(jobs, today=TODAY, online=True)
        for identity in ("job_radar:t0", "job_radar:t1"):
            self.assertEqual(
                results[identity],
                {"state": "unknown", "link": "error", "reason": "probe_error"},
            )
        self.assertTrue(any("category=invalid_batch_type" in line for line in logs.output))

    def test_probe_exception_degrades_batch_without_logging_message_or_url(self):
        closed = make_job(
            source_job_id="safe-closed",
            status=JobStatus.CLOSED,
            source_url="https://jobs.example.invalid/radar/safe-closed",
        )
        jobs = [
            closed,
            make_job(source_job_id="x0", source_url="https://jobs.example.invalid/radar/x0"),
            make_job(source_job_id="x1", source_url="https://jobs.example.invalid/radar/x1"),
        ]

        def probe(batch, *, budget_s):
            raise RuntimeError("secret-token https://jobs.example.invalid/j?token=abc")

        with probe_stub(probe):
            with self.assertLogs("career.jobs.availability", level="WARNING") as logs:
                results = assess_jobs(jobs, today=TODAY, online=True)

        for identity in ("job_radar:x0", "job_radar:x1"):
            self.assertEqual(
                results[identity],
                {"state": "unknown", "link": "error", "reason": "probe_error"},
            )
        self.assertEqual(results["job_radar:safe-closed"]["reason"], "source_closed")
        text = "\n".join(logs.output)
        self.assertIn("RuntimeError", text)
        self.assertNotIn("secret-token", text)
        self.assertNotIn("token=abc", text)

    def test_probe_budget_uses_remaining_shared_deadline_clock(self):
        job = make_job(
            source_job_id="clock-budget",
            source_url="https://jobs.example.invalid/radar/clock-budget",
        )
        seen: list[float] = []

        def probe(batch, *, budget_s):
            seen.append(budget_s)
            return {
                item.identity: {
                    "state": "unknown",
                    "link": "reachable",
                    "reason": "unverified",
                }
                for item in batch
            }

        with patch.object(
            availability.time, "monotonic", side_effect=[100.0, 100.5]
        ):
            with probe_stub(probe):
                assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(seen, [1.5])

    def test_missing_link_probe_module_degrades_instead_of_raising(self):
        job = make_job(
            source_job_id="no-b",
            source_url="https://jobs.example.invalid/radar/no-b",
        )
        with patch.dict(sys.modules, {"career.jobs.link_probe": None}):
            with self.assertLogs("career.jobs.availability", level="WARNING") as logs:
                results = assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(
            results["job_radar:no-b"],
            {"state": "unknown", "link": "error", "reason": "probe_error"},
        )
        self.assertTrue(any("ModuleNotFoundError" in line for line in logs.output))


class ClosedOnlineRecheckTests(unittest.TestCase):
    """本地 CLOSED 仅在 online 下进入受控复检，且只有明确 OPEN 能恢复。"""

    OPEN = {"state": "open", "link": "reachable", "reason": "source_open"}
    UNVERIFIED = {"state": "unknown", "link": "reachable", "reason": "unverified"}
    PROBE_ERROR = {"state": "unknown", "link": "error", "reason": "probe_error"}
    CLOSED_LOCAL = {"state": "closed", "link": "unchecked", "reason": "source_closed"}

    def setUp(self) -> None:
        availability.clear_validation_cache()

    def tearDown(self) -> None:
        availability.clear_validation_cache()

    def _env(self):
        return patch.dict(
            os.environ,
            {
                "OFFERPILOT_JOB_CHECK": "online",
                "OFFERPILOT_JOB_HOSTS": "jobs.example.invalid",
            },
            clear=False,
        )

    def _closed_job(self, source_job_id: str) -> Job:
        return make_job(
            source_job_id=source_job_id,
            status=JobStatus.CLOSED,
            source_url=f"https://jobs.example.invalid/radar/{source_job_id}",
        )

    def test_local_closed_to_online_explicit_open(self) -> None:
        job = self._closed_job("reopened")
        with self._env():
            with patch.object(
                link_probe, "probe_jobs", return_value={job.identity: dict(self.OPEN)}
            ) as probe:
                result = assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(result[job.identity], self.OPEN)
        self.assertEqual(probe.call_count, 1)

    def test_local_closed_to_online_unknown_or_error_keeps_closed(self) -> None:
        for probe_result in (self.UNVERIFIED, self.PROBE_ERROR):
            with self.subTest(probe_result=probe_result):
                availability.clear_validation_cache()
                job = self._closed_job(
                    "keep-closed-" + probe_result["reason"]
                )
                with self._env():
                    with patch.object(
                        link_probe,
                        "probe_jobs",
                        return_value={job.identity: dict(probe_result)},
                    ):
                        result = assess_jobs([job], today=TODAY, online=True)
                self.assertEqual(result[job.identity], self.CLOSED_LOCAL)

    def test_closed_and_past_deadline_is_hard_expired_without_probe(self) -> None:
        job = make_job(
            source_job_id="closed-expired",
            status=JobStatus.CLOSED,
            deadline=date(2026, 12, 29),
            source_url="https://jobs.example.invalid/radar/closed-expired",
        )
        with self._env():
            with patch.object(
                link_probe, "probe_jobs", side_effect=AssertionError("expired must not probe")
            ):
                result = assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(
            result[job.identity],
            {"state": "expired", "link": "unchecked", "reason": "deadline_passed"},
        )

    def test_local_and_off_never_probe_closed_job(self) -> None:
        job = self._closed_job("local-closed")
        with patch.object(
            link_probe, "probe_jobs", side_effect=AssertionError("offline must not probe")
        ):
            with patch.dict(os.environ, {"OFFERPILOT_JOB_CHECK": "local"}, clear=False):
                local = assess_jobs([job], today=TODAY, online=False)
            with patch.dict(os.environ, {"OFFERPILOT_JOB_CHECK": "off"}, clear=False):
                off = assess_jobs([job], today=TODAY, online=False)
        self.assertEqual(local[job.identity], self.CLOSED_LOCAL)
        self.assertEqual(off[job.identity], self.CLOSED_LOCAL)

    def test_closed_job_host_outside_allowlist_does_not_consume_probe(self) -> None:
        job = make_job(
            source_job_id="not-allowed",
            status=JobStatus.CLOSED,
            source_url="https://not-allowed.example.invalid/radar/not-allowed",
        )
        with self._env():
            with patch.object(
                link_probe, "probe_jobs", side_effect=AssertionError("host not allowlisted")
            ):
                result = assess_jobs([job], today=TODAY, online=True)
        self.assertEqual(result[job.identity], self.CLOSED_LOCAL)


if __name__ == "__main__":
    unittest.main()
