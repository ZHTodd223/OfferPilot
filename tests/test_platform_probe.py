"""招聘平台适配器探测测试；全部使用 MockTransport，不访问网络。"""
from __future__ import annotations

import json
import os
import time
import unittest
from unittest.mock import patch

import httpx

from career.jobs import platform_probe
from career.jobs.models import Job

BEISEN_OPEN_ID = "0f3a2ce3-7a29-4119-bb19-1713cac8557e"
BEISEN_CLOSED_ID = "8ff2f403-bb6c-4560-b45c-371fe7bf9235"
BEISEN_URL = f"https://5i5j.zhiye.com/social/detail?jobAdId={BEISEN_CLOSED_ID}"
BEISEN_HOSTS = (
    "5i5j.zhiye.com,starbucks.zhiye.com,laiyifen.zhiye.com,heytea.zhiye.com,"
    "zhaopin.xdf.cn,beisen.zhiye.com,ctyun.zhiye.com,cssc.zhiye.com,kelun.zhiye.com"
)
HOTJOB_HOSTS = "wecruit.hotjob.cn,faw-zhaopin.hotjob.cn,sinochem.hotjob.cn"
ALLOWED_HOSTS = ",".join([BEISEN_HOSTS, HOTJOB_HOSTS])


def make_job(source_job_id: str, source_url: str, title: str = "Java 工程师") -> Job:
    return Job(
        source="job_radar",
        source_job_id=source_job_id,
        title=title,
        company="示例公司",
        source_url=source_url,
    )


class PlatformProbeTests(unittest.TestCase):
    def run_probe(self, jobs, handler, *, hosts=ALLOWED_HOSTS, budget_s=2.0):
        calls: list[httpx.Request] = []

        def wrapped(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return handler(request)

        transport_factory = lambda: httpx.MockTransport(wrapped)
        with patch.dict(os.environ, {"OFFERPILOT_JOB_HOSTS": hosts}, clear=False):
            with patch.object(platform_probe, "_build_transport", side_effect=transport_factory):
                results = platform_probe.probe_platform_jobs(jobs, budget_s=budget_s)
        return results, calls

    # ------------------------------------------------------------------
    # 安全边界与不支持范围
    # ------------------------------------------------------------------
    def test_host_not_allowlisted_is_skipped_without_request(self):
        job = make_job("beisen-5i5j:1", BEISEN_URL)
        results, calls = self.run_probe(jobs=[job], handler=lambda request: httpx.Response(200, json={}), hosts="example.com")
        self.assertEqual(results[job.identity], {"state": "unknown", "link": "unchecked", "reason": "skipped"})
        self.assertEqual(calls, [])

    def test_non_https_and_port_and_credentials_are_skipped(self):
        jobs = [
            make_job("beisen-a:1", f"http://5i5j.zhiye.com/social/detail?jobAdId={BEISEN_CLOSED_ID}"),
            make_job("beisen-a:2", f"https://5i5j.zhiye.com:8443/social/detail?jobAdId={BEISEN_CLOSED_ID}"),
            make_job("beisen-a:3", f"https://user:pass@5i5j.zhiye.com/social/detail?jobAdId={BEISEN_CLOSED_ID}"),
        ]
        results, calls = self.run_probe(jobs=jobs, handler=lambda request: httpx.Response(200, json={}))
        for job in jobs:
            self.assertEqual(results[job.identity]["reason"], "skipped")
        self.assertEqual(calls, [])

    def test_unsupported_platform_is_skipped(self):
        job = make_job("other-1:1", "https://jobs.example.com/job/1")
        results, calls = self.run_probe(jobs=[job], handler=lambda request: httpx.Response(200, text="ok"))
        self.assertEqual(results[job.identity], {"state": "unknown", "link": "unchecked", "reason": "skipped"})
        self.assertEqual(calls, [])

    def test_beisen_unsupported_variants_are_skipped(self):
        jobs = [
            make_job("beisen-x:1", "https://zofund.zhiye.com/socialxq?jobId=123"),
            make_job("beisen-x:2", "https://smics.zhiye.com/campusxq?jobId=123&jc=2"),
            make_job("beisen-x:3", "https://x.zhiye.com/internxq?jobId=123"),
            make_job("beisen-x:4", "https://x.zhiye.com/social/detail?jobAdId=not-a-uuid"),
        ]
        results, calls = self.run_probe(jobs=jobs, handler=lambda request: httpx.Response(200, text="<html></html>"))
        for job in jobs:
            self.assertEqual(results[job.identity]["reason"], "skipped")
        self.assertEqual(calls, [])

    # ------------------------------------------------------------------
    # 北森新门户 JSON API
    # ------------------------------------------------------------------
    def test_beisen_api_closed_and_open(self):
        closed_job = make_job("beisen-5i5j:1", BEISEN_URL)
        open_url = f"https://5i5j.zhiye.com/social/detail?jobAdId={BEISEN_OPEN_ID}"
        open_job = make_job("beisen-5i5j:2", open_url)

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/api/JobAd/GetJobAdInfo")
            job_ad_id = request.url.params.get("jobAdId")
            if job_ad_id == BEISEN_CLOSED_ID:
                return httpx.Response(200, json={
                    "Code": 200,
                    "Data": {"Id": BEISEN_CLOSED_ID, "JobAdId": "", "Status": 2, "JobAdName": "已停招岗位"},
                })
            if job_ad_id == BEISEN_OPEN_ID:
                return httpx.Response(200, json={
                    "Code": 200,
                    "Data": {"Id": BEISEN_OPEN_ID, "Status": 1, "JobAdName": "开放岗位"},
                })
            return httpx.Response(404)

        results, calls = self.run_probe(jobs=[closed_job, open_job], handler=handler)
        self.assertEqual(len(calls), 2)
        self.assertEqual(results[closed_job.identity], {
            "state": "closed", "link": "reachable", "reason": "page_closed",
        })
        # 仅当响应明确返回且匹配目标岗位 ID 时才标记来源开放。
        self.assertEqual(results[open_job.identity], {
            "state": "open", "link": "reachable", "reason": "source_open",
        })

    def test_beisen_api_closed_requires_matching_target_identity(self):
        job = make_job("beisen-5i5j:1", BEISEN_URL)
        for data in (
            {"Status": 2},
            {"Status": 2, "Id": "", "JobAdId": None},
            {"Status": 2, "Id": True, "JobAdId": False},
        ):
            with self.subTest(data=data):
                results, _ = self.run_probe(
                    jobs=[job],
                    handler=lambda request, data=data: httpx.Response(
                        200, json={"Code": 200, "Data": data}
                    ),
                )
                self.assertEqual(
                    results[job.identity],
                    {
                        "state": "unknown",
                        "link": "reachable",
                        "reason": "unverified",
                    },
                )

    def test_beisen_api_open_requires_matching_target_identity(self):
        job = make_job("beisen-5i5j:1", BEISEN_URL)
        results, _ = self.run_probe(
            jobs=[job],
            handler=lambda request: httpx.Response(200, json={
                "Code": 200, "Data": {"Status": 1},
            }),
        )
        self.assertEqual(results[job.identity], {
            "state": "unknown", "link": "reachable", "reason": "unverified",
        })
        results, _ = self.run_probe(
            jobs=[job],
            handler=lambda request: httpx.Response(200, json={
                "Code": 200,
                "Data": {"Id": "11111111-1111-1111-1111-111111111111", "Status": 1},
            }),
        )
        self.assertEqual(results[job.identity], {
            "state": "unknown", "link": "error", "reason": "probe_error",
        })

    def test_beisen_api_identity_mismatch_and_errors(self):
        job = make_job("beisen-5i5j:1", BEISEN_URL)

        cases = [
            (200, {"Code": 200, "Data": {"Id": "11111111-1111-1111-1111-111111111111", "Status": 2}}),
            (200, {"Code": 500, "Message": "参数错误", "Data": None}),
            (200, {"Code": 200, "Data": {"Id": BEISEN_CLOSED_ID, "Status": 99}}),
            (200, {"Code": 200, "Data": {"Id": BEISEN_CLOSED_ID}}),
            (200, []),
        ]
        for status, payload in cases:
            with self.subTest(payload=payload):
                results, _ = self.run_probe(
                    jobs=[job],
                    handler=lambda request, status=status, payload=payload: httpx.Response(status, json=payload),
                )
                self.assertEqual(results[job.identity], {
                    "state": "unknown", "link": "error", "reason": "probe_error",
                })

    def test_beisen_api_malformed_and_restricted_and_404(self):
        job = make_job("beisen-5i5j:1", BEISEN_URL)
        results, _ = self.run_probe(
            jobs=[job],
            handler=lambda request: httpx.Response(200, text="<html><body>请先登录后查看</body></html>"),
        )
        self.assertEqual(results[job.identity], {
            "state": "unknown", "link": "restricted", "reason": "restricted",
        })

        results, _ = self.run_probe(
            jobs=[job],
            handler=lambda request: httpx.Response(403, text="forbidden"),
        )
        self.assertEqual(results[job.identity], {
            "state": "unknown", "link": "restricted", "reason": "restricted",
        })

        results, _ = self.run_probe(
            jobs=[job],
            handler=lambda request: httpx.Response(404, text="not found"),
        )
        self.assertEqual(results[job.identity], {
            "state": "suspect", "link": "broken", "reason": "http_404",
        })

        results, _ = self.run_probe(
            jobs=[job],
            handler=lambda request: httpx.Response(200, text="not json"),
        )
        self.assertEqual(results[job.identity], {
            "state": "unknown", "link": "error", "reason": "probe_error",
        })

    def test_beisen_white_label_host(self):
        job = make_job(
            "beisen-xdf:1",
            "https://zhaopin.xdf.cn/social/detail?jobAdId=c2c25679-aaaf-46ae-947d-8342ce8bd92f",
        )

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.host, "zhaopin.xdf.cn")
            self.assertEqual(request.url.params.get("jobAdId"), "c2c25679-aaaf-46ae-947d-8342ce8bd92f")
            return httpx.Response(200, json={
                "Code": 200,
                "Data": {"Id": "c2c25679-aaaf-46ae-947d-8342ce8bd92f", "Status": 2},
            })

        results, calls = self.run_probe(jobs=[job], handler=handler)
        self.assertEqual(len(calls), 1)
        self.assertEqual(results[job.identity]["state"], "closed")

    # ------------------------------------------------------------------
    # 北森旧版服务端渲染 HTML
    # ------------------------------------------------------------------
    def test_beisen_legacy_html_closed_and_open(self):
        closed_job = make_job("beisen-ctyun:1", "https://ctyun.zhiye.com/zpdetail/123456")
        open_job = make_job("beisen-ctyun:2", "https://ctyun.zhiye.com/zpdetail/123457")
        job_show = make_job("beisen-kelun:3", "https://kelun.zhiye.com/job_show/789")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/123456"):
                return httpx.Response(200, text="<html><body><p>对不起，此职位已停用。</p></body></html>")
            if request.url.path.endswith("/789"):
                return httpx.Response(200, text="<html><body><p>对不起，此职位已停用。</p></body></html>")
            return httpx.Response(200, text="<html><body><h1>Java 工程师</h1><p>工作职责：开发</p></body></html>")

        results, calls = self.run_probe(jobs=[closed_job, open_job, job_show], handler=handler)
        self.assertEqual(len(calls), 3)
        self.assertEqual(results[closed_job.identity], {
            "state": "closed", "link": "reachable", "reason": "page_closed",
        })
        self.assertEqual(results[job_show.identity], {
            "state": "closed", "link": "reachable", "reason": "page_closed",
        })
        self.assertEqual(results[open_job.identity], {
            "state": "unknown", "link": "reachable", "reason": "unverified",
        })

    def test_beisen_legacy_html_restricted(self):
        job = make_job("beisen-ctyun:1", "https://ctyun.zhiye.com/zpdetail/123456")
        results, _ = self.run_probe(
            jobs=[job],
            handler=lambda request: httpx.Response(200, text="<html><body>请登录后查看完整职位</body></html>"),
        )
        self.assertEqual(results[job.identity], {
            "state": "unknown", "link": "restricted", "reason": "restricted",
        })

    # ------------------------------------------------------------------
    # 大易云 Hotjob 新版 JSON API
    # ------------------------------------------------------------------
    def test_hotjob_api_closed_open_and_site_closed(self):
        tenant = "SU6426c1e1bef57c1e26962897"
        closed_id = "6b28c345cb4f7ed097d0bbb6"
        open_id = "6aa35481ded00b8cb69ba952"
        base = f"https://wecruit.hotjob.cn/{tenant}/pb/posDetail.html"
        closed_job = make_job("hotjob-1:1", f"{base}?postId={closed_id}&postType=campus")
        open_job = make_job("hotjob-1:2", f"{base}?postId={open_id}&postType=campus")
        site_closed_job = make_job("hotjob-1:3", f"{base}?postId=abcdef123456&postType=social")

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, f"/wecruit/positionInfo/listPositionDetail/{tenant}")
            self.assertEqual(request.url.params.get("iSaJAx"), "isAjax")
            self.assertEqual(request.url.params.get("request_locale"), "zh_CN")
            post_id = request.url.params.get("postId")
            if post_id == closed_id:
                return httpx.Response(200, json={
                    "state": "1017", "msg": "该职位招聘已经关闭，请关注其他职位，谢谢!",
                })
            if post_id == open_id:
                return httpx.Response(200, json={
                    "state": "200", "data": {"postId": open_id, "postName": "开放岗位", "canDelivery": True},
                })
            return httpx.Response(200, json={"state": "500", "msg": "该官网已关闭，无法继续访问!"})

        results, calls = self.run_probe(jobs=[closed_job, open_job, site_closed_job], handler=handler)
        self.assertEqual(len(calls), 3)
        self.assertEqual(results[closed_job.identity], {
            "state": "closed", "link": "reachable", "reason": "page_closed",
        })
        self.assertEqual(results[open_job.identity], {
            "state": "open", "link": "reachable", "reason": "source_open",
        })
        # 官网整体关闭不是单个岗位停招。
        self.assertEqual(results[site_closed_job.identity], {
            "state": "unknown", "link": "reachable", "reason": "unverified",
        })

    def test_hotjob_custom_host_and_query_order(self):
        job = make_job(
            "hotjob-faw:1",
            "https://faw-zhaopin.hotjob.cn/SU64bb3226bef57c7e364a7a2c/pb/posDetail.html"
            "?postType=social&postId=69d8cbb9abe720345e5e069c",
        )

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.host, "faw-zhaopin.hotjob.cn")
            self.assertEqual(
                request.url.path,
                "/wecruit/positionInfo/listPositionDetail/SU64bb3226bef57c7e364a7a2c",
            )
            self.assertEqual(request.url.params.get("postId"), "69d8cbb9abe720345e5e069c")
            return httpx.Response(200, json={"state": "1017", "msg": "该职位招聘已经关闭，请关注其他职位，谢谢!"})

        results, calls = self.run_probe(jobs=[job], handler=handler)
        self.assertEqual(len(calls), 1)
        self.assertEqual(results[job.identity]["state"], "closed")

    def test_hotjob_state_only_responses(self):
        job = make_job(
            "hotjob-1:1",
            "https://wecruit.hotjob.cn/SU6426c1e1bef57c1e26962897/pb/posDetail.html?postId=abcdef123456",
        )
        results, _ = self.run_probe(
            jobs=[job],
            handler=lambda request: httpx.Response(200, json={"state": "1017"}),
        )
        self.assertEqual(results[job.identity]["state"], "closed")

        results, _ = self.run_probe(
            jobs=[job],
            handler=lambda request: httpx.Response(200, json={"state": "500"}),
        )
        self.assertEqual(results[job.identity], {
            "state": "unknown", "link": "reachable", "reason": "unverified",
        })

    def test_hotjob_open_requires_matching_post_id(self):
        job = make_job(
            "hotjob-1:1",
            "https://wecruit.hotjob.cn/SU6426c1e1bef57c1e26962897/pb/posDetail.html?postId=abcdef123456",
        )
        results, _ = self.run_probe(
            jobs=[job],
            handler=lambda request: httpx.Response(200, json={
                "state": "200", "data": {"postName": "开放岗位"},
            }),
        )
        self.assertEqual(results[job.identity], {
            "state": "unknown", "link": "reachable", "reason": "unverified",
        })

    def test_hotjob_open_requires_strict_boolean_can_delivery(self):
        post_id = "abcdef123456"
        job = make_job(
            "hotjob-1:1",
            "https://wecruit.hotjob.cn/SU6426c1e1bef57c1e26962897/pb/posDetail.html"
            f"?postId={post_id}",
        )
        payloads = [
            {"postId": post_id},
            {"postId": post_id, "canDelivery": None},
            {"postId": post_id, "canDelivery": False},
            {"postId": post_id, "canDelivery": "true"},
            {"postId": post_id, "canDelivery": 1},
        ]
        for data in payloads:
            with self.subTest(data=data):
                results, _ = self.run_probe(
                    jobs=[job],
                    handler=lambda request, data=data: httpx.Response(
                        200, json={"state": "200", "data": data}
                    ),
                )
                self.assertEqual(
                    results[job.identity],
                    {
                        "state": "unknown",
                        "link": "reachable",
                        "reason": "unverified",
                    },
                )

    def test_hotjob_malformed_errors_and_unsupported(self):
        job = make_job(
            "hotjob-1:1",
            "https://wecruit.hotjob.cn/SU6426c1e1bef57c1e26962897/pb/posDetail.html?postId=abcdef123456",
        )
        cases = [
            httpx.Response(200, text="<html><body>请完成人机验证</body></html>"),
            httpx.Response(200, json={"state": "1000", "msg": "职位ID不能为空！"}),
            httpx.Response(200, json={"state": "1017", "msg": "其他错误"}),
            httpx.Response(200, json={"state": "200", "data": {}}),
            httpx.Response(200, json={"state": "200", "data": {"postId": "other"}}),
            httpx.Response(200, json=[]),
        ]
        for response in cases:
            with self.subTest(response=response):
                results, _ = self.run_probe(jobs=[job], handler=lambda request, response=response: response)
                if response.status_code == 200 and response.text.startswith("<html>"):
                    self.assertEqual(results[job.identity]["link"], "restricted")
                else:
                    self.assertEqual(results[job.identity], {
                        "state": "unknown", "link": "error", "reason": "probe_error",
                    })

        old_job = make_job(
            "hotjob-yili:1",
            "https://yili.hotjob.cn/wt/yili/web/index/webPositionN300!getOnePosition?postId=1",
        )
        missing_post = make_job(
            "hotjob-1:2",
            "https://wecruit.hotjob.cn/SU6426c1e1bef57c1e26962897/pb/posDetail.html",
        )
        results, calls = self.run_probe(jobs=[old_job, missing_post], handler=lambda request: httpx.Response(200, json={}))
        self.assertEqual(results[old_job.identity]["reason"], "skipped")
        self.assertEqual(results[missing_post.identity]["reason"], "skipped")
        self.assertEqual(calls, [])

    # ------------------------------------------------------------------
    # 调度、去重、批大小与预算
    # ------------------------------------------------------------------
    def test_duplicate_url_is_fetched_once_but_results_are_independent(self):
        job_a = make_job("beisen-5i5j:a", BEISEN_URL)
        job_b = make_job("beisen-5i5j:b", BEISEN_URL)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "Code": 200,
                "Data": {"Id": BEISEN_CLOSED_ID, "Status": 2},
            })

        results, calls = self.run_probe(jobs=[job_a, job_b], handler=handler)
        self.assertEqual(len(calls), 1)
        self.assertEqual(results[job_a.identity]["state"], "closed")
        self.assertEqual(results[job_b.identity]["state"], "closed")

    def test_batch_limit_and_zero_budget(self):
        jobs = [
            make_job(f"beisen-h{i}:{i}", f"https://h{i}.zhiye.com/social/detail?jobAdId={BEISEN_CLOSED_ID}")
            for i in range(7)
        ]
        hosts = ",".join(f"h{i}.zhiye.com" for i in range(7))
        results, calls = self.run_probe(
            jobs=jobs,
            hosts=hosts,
            handler=lambda request: httpx.Response(200, json={
                "Code": 200,
                "Data": {"Id": BEISEN_CLOSED_ID, "Status": 2},
            }),
            budget_s=5.0,
        )
        self.assertEqual(len(calls), 6)
        self.assertEqual(results[jobs[-1].identity]["reason"], "skipped")

        results, calls = self.run_probe(
            jobs=jobs[:1],
            hosts=hosts,
            handler=lambda request: httpx.Response(200, json={}),
            budget_s=0,
        )
        self.assertEqual(calls, [])
        self.assertEqual(results[jobs[0].identity]["reason"], "skipped")

    def test_budget_expiry_does_not_hang(self):
        job = make_job("beisen-5i5j:1", BEISEN_URL)

        def slow_handler(request: httpx.Request) -> httpx.Response:
            time.sleep(0.15)
            return httpx.Response(200, json={
                "Code": 200,
                "Data": {"Id": BEISEN_CLOSED_ID, "Status": 2},
            })

        started = time.monotonic()
        results, _ = self.run_probe(jobs=[job], handler=slow_handler, budget_s=0.05)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.0)
        self.assertEqual(results[job.identity], {
            "state": "unknown", "link": "error", "reason": "probe_error",
        })
        time.sleep(0.2)


if __name__ == "__main__":
    unittest.main()
