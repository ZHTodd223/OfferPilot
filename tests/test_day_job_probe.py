"""AI-B 网页有效性检测离线测试。

全部岗位、域名、页面与响应均为合成数据；通过 httpx.MockTransport 注入受控
响应，不访问真实网站，也不替换生产目录中的任何模块。
"""
from __future__ import annotations

import gzip
import ipaddress
import logging
import socket
import threading
import time
import unittest
from unittest.mock import patch

import httpcore
import httpx

from career.jobs import link_probe
from career.jobs.models import Job

HOST = "jobs.example.invalid"
HOST2 = "jobs2.example.invalid"
HOST3 = "jobs3.example.invalid"
HOST4 = "jobs4.example.invalid"


def make_job(
    *,
    source_job_id: str = "j3",
    source: str = "job_radar",
    title: str = "合成后端开发工程师",
    company: str = "合成星云科技有限公司",
    url: str | None = f"https://{HOST}/jobs/j3",
) -> Job:
    return Job(
        source=source,
        source_job_id=source_job_id,
        title=title,
        company=company,
        source_url=url,
    )


def html_page(body: str, *, title: str = "") -> str:
    return (
        "<!doctype html><html><head>"
        f"<title>{title}</title>"
        f"</head><body>{body}</body></html>"
    )


def html_response(
    body: str | bytes,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    merged = {"content-type": "text/html; charset=utf-8"}
    if headers:
        merged.update(headers)
    content = body.encode("utf-8") if isinstance(body, str) else body
    return httpx.Response(status, content=content, headers=merged)


class ProbeTestBase(unittest.TestCase):
    def setUp(self) -> None:
        env = patch.dict(
            "os.environ",
            {link_probe.ALLOWED_HOSTS_ENV: f"{HOST},{HOST2},{HOST3},{HOST4}"},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def run_probe(
        self,
        jobs: list[Job],
        handler,
        *,
        budget_s: float = 2.0,
    ):
        requests: list[httpx.Request] = []

        def wrapped(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return handler(request)

        transport = httpx.MockTransport(wrapped)
        with patch.object(link_probe, "_build_transport", return_value=transport):
            results = link_probe.probe_jobs(jobs, budget_s=budget_s)
        return results, requests


class TestRejectedTargets(ProbeTestBase):
    def test_rejected_targets_return_skipped_without_any_request(self) -> None:
        jobs = [
            make_job(
                source_job_id="offerdao-bypass",
                source="offerdao",
                url=f"https://{HOST}/jobs/allowed-but-not-radar",
            ),
            make_job(source_job_id="no-url", url=None),
            make_job(source_job_id="http", url=f"http://{HOST}/jobs/http"),
            make_job(
                source_job_id="userinfo",
                url=f"https://user:secret@{HOST}/jobs/userinfo",
            ),
            make_job(
                source_job_id="port",
                url=f"https://{HOST}:8443/jobs/port",
            ),
            make_job(source_job_id="ipv4", url="https://127.0.0.1/jobs/ip"),
            make_job(source_job_id="ipv6", url="https://[::1]/jobs/ip"),
            make_job(
                source_job_id="private-ip",
                url="https://192.168.1.10/jobs/private",
            ),
            make_job(source_job_id="outside", url="https://evil.example.com/jobs/a"),
            make_job(
                source_job_id="subdomain",
                url=f"https://sub.{HOST}/jobs/sub",
            ),
            make_job(source_job_id="trailing-dot", url=f"https://{HOST}./jobs/dot"),
            make_job(
                source_job_id="backslash",
                url=f"https://{HOST}\\@evil.example.com/jobs/b",
            ),
            make_job(source_job_id="space", url=f"https://{HOST}/jobs/a b"),
        ]
        with patch.object(
            link_probe,
            "_build_transport",
            side_effect=AssertionError("rejected target must not create transport"),
        ):
            results = link_probe.probe_jobs(jobs)
        self.assertEqual(set(results), {job.identity for job in jobs})
        for job in jobs:
            with self.subTest(identity=job.identity):
                self.assertEqual(
                    results[job.identity],
                    {"state": "unknown", "link": "unchecked", "reason": "skipped"},
                )

    def test_empty_allowlist_rejects_everything_without_request(self) -> None:
        job = make_job()
        with patch.dict("os.environ", {link_probe.ALLOWED_HOSTS_ENV: ""}, clear=False):
            with patch.object(
                link_probe,
                "_build_transport",
                side_effect=AssertionError("empty allowlist must not connect"),
            ):
                results = link_probe.probe_jobs([job])
        self.assertEqual(
            results[job.identity],
            {"state": "unknown", "link": "unchecked", "reason": "skipped"},
        )

    def test_allowlist_cannot_enable_ip_or_localhost(self) -> None:
        jobs = [
            make_job(source_job_id="allow-ip", url="https://127.0.0.1/jobs/a"),
            make_job(source_job_id="allow-private", url="https://10.0.0.8/jobs/a"),
            make_job(source_job_id="allow-localhost", url="https://localhost/jobs/a"),
        ]
        with patch.dict(
            "os.environ",
            {link_probe.ALLOWED_HOSTS_ENV: "127.0.0.1,10.0.0.8,localhost"},
            clear=False,
        ), patch.object(
            link_probe,
            "_build_transport",
            side_effect=AssertionError("unsafe allowlist target must not connect"),
        ):
            results = link_probe.probe_jobs(jobs)
        for job in jobs:
            self.assertEqual(results[job.identity]["reason"], "skipped")

    def test_non_positive_budget_does_not_send_request(self) -> None:
        job = make_job()
        with patch.object(
            link_probe,
            "_build_transport",
            side_effect=AssertionError("zero budget must not connect"),
        ):
            results = link_probe.probe_jobs([job], budget_s=0)
        self.assertEqual(results[job.identity]["reason"], "skipped")

    def test_public_ip_classification_and_dns_guard(self) -> None:
        for address in (
            "127.0.0.1",
            "10.1.2.3",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.1.1",
            "0.0.0.0",
            "240.0.0.1",
            "::1",
            "fe80::1",
            "fc00::1",
        ):
            with self.subTest(address=address):
                self.assertFalse(link_probe._is_public_ip(ipaddress.ip_address(address)))
        for address in ("93.184.216.34", "2606:4700:4700::1111"):
            self.assertTrue(link_probe._is_public_ip(ipaddress.ip_address(address)))

        private_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.7", 443))]
        with patch("socket.getaddrinfo", return_value=private_info):
            with self.assertRaises(link_probe._DisallowedTarget):
                link_probe._resolve_public_ips(HOST, 443)
        public_info = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ]
        with patch("socket.getaddrinfo", return_value=public_info):
            self.assertEqual(link_probe._resolve_public_ips(HOST, 443), ["93.184.216.34"])

    def test_pinned_backend_connects_only_to_validated_ip(self) -> None:
        backend = link_probe._PinnedBackend()
        sentinel = object()
        with patch.object(
            link_probe, "_resolve_public_ips", return_value=["93.184.216.34"]
        ), patch.object(
            httpcore.SyncBackend, "connect_tcp", return_value=sentinel
        ) as parent_connect:
            result = backend.connect_tcp(HOST, 443)
        self.assertIs(result, sentinel)
        parent_connect.assert_called_once_with(
            "93.184.216.34",
            443,
            timeout=None,
            local_address=None,
            socket_options=None,
        )
        with patch.object(
            link_probe,
            "_resolve_public_ips",
            side_effect=link_probe._DisallowedTarget("private"),
        ), patch.object(
            httpcore.SyncBackend, "connect_tcp"
        ) as parent_connect:
            with self.assertRaises(link_probe._DisallowedTarget):
                backend.connect_tcp(HOST, 443)
        parent_connect.assert_not_called()


class TestCommonSamples(ProbeTestBase):
    def test_j3_target_closed_ignores_recommend_apply_button(self) -> None:
        job = make_job(
            source_job_id="j3",
            url=f"https://{HOST}/jobs/j3?jobId=9001&token=keep-me",
        )
        body = html_page(
            """
            <main class="job-detail">
              <h1>合成后端开发工程师</h1>
              <p>当前职位已停止招聘</p>
            </main>
            <section class="recommend-list">
              <div class="job-card">
                <h3>合成推荐岗位</h3>
                <button>立即投递</button>
              </div>
            </section>
            """,
            title="合成后端开发工程师 - 合成星云科技有限公司",
        )
        results, requests = self.run_probe(
            [job], lambda request: html_response(body)
        )
        self.assertEqual(
            results[job.identity],
            {"state": "closed", "link": "reachable", "reason": "page_closed"},
        )
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].method, "GET")
        self.assertIn("token=keep-me", str(requests[0].url))
        self.assertNotIn("authorization", requests[0].headers)
        self.assertNotIn("cookie", requests[0].headers)

    def test_j4_404_is_suspect_not_closed(self) -> None:
        job = make_job(source_job_id="j4", url=f"https://{HOST}/jobs/j4")
        results, requests = self.run_probe(
            [job], lambda request: html_response("not found", status=404)
        )
        self.assertEqual(
            results[job.identity],
            {"state": "suspect", "link": "broken", "reason": "http_404"},
        )
        self.assertEqual(len(requests), 1)

    def test_http_410_is_suspect_broken(self) -> None:
        job = make_job(source_job_id="j410", url=f"https://{HOST}/jobs/gone")
        results, requests = self.run_probe(
            [job], lambda request: html_response("gone", status=410)
        )
        self.assertEqual(
            results[job.identity],
            {"state": "suspect", "link": "broken", "reason": "http_410"},
        )
        self.assertEqual(len(requests), 1)

    def test_j7_200_empty_shell_is_unverified(self) -> None:
        job = make_job(source_job_id="j7", url=f"https://{HOST}/jobs/j7")
        body = html_page(
            '<div id="app"></div><script>var closed = "当前职位已停止招聘";</script>'
        )
        results, requests = self.run_probe(
            [job], lambda request: html_response(body)
        )
        self.assertEqual(
            results[job.identity],
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )
        self.assertEqual(len(requests), 1)

    def test_recommendation_closed_does_not_close_normal_target(self) -> None:
        job = make_job(source_job_id="rec-closed", url=f"https://{HOST}/jobs/rec")
        body = html_page(
            """
            <main class="job-detail">
              <h1>合成后端开发工程师</h1>
              <button>立即投递</button>
            </main>
            <section class="similar-jobs">
              <div class="job-card">
                <h3>合成推荐岗位</h3>
                <p>该职位已下线</p>
              </div>
            </section>
            """
        )
        results, _ = self.run_probe([job], lambda request: html_response(body))
        self.assertEqual(
            results[job.identity],
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )

    def test_hidden_closed_templates_and_ignored_areas_do_not_trigger(self) -> None:
        job = make_job(source_job_id="hidden", url=f"https://{HOST}/jobs/hidden")
        body = html_page(
            """
            <main class="job-detail">
              <h1>合成后端开发工程师</h1>
              <template><p>当前职位已停止招聘</p></template>
              <div hidden>该职位已下线</div>
              <div style="display: none">职位已关闭</div>
              <div class="hidden">岗位已失效</div>
              <div data-template="closed">停止招聘</div>
              <script>window.status = "当前职位已停止招聘";</script>
              <style>.closed::before { content: "职位已下线"; }</style>
              <nav>该职位已下线</nav>
              <footer>停止招聘</footer>
            </main>
            """
        )
        results, _ = self.run_probe([job], lambda request: html_response(body))
        self.assertEqual(
            results[job.identity],
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )

    def test_unowned_closed_text_and_modal_are_unknown(self) -> None:
        cases = [
            "<p>当前职位已停止招聘</p>",
            "<p>已结束</p>",
            '<div role="dialog"><p>该职位已下线</p><button>知道了</button></div>',
            "<main><h1>另一个无关岗位</h1><p>当前职位已停止招聘</p></main>",
        ]
        for index, body in enumerate(cases):
            job = make_job(
                source_job_id=f"unowned-{index}",
                url=f"https://{HOST}/jobs/unowned/{index}",
            )
            with self.subTest(body=body):
                results, _ = self.run_probe(
                    [job], lambda request, body=body: html_response(html_page(body))
                )
                self.assertEqual(
                    results[job.identity],
                    {"state": "unknown", "link": "reachable", "reason": "unverified"},
                )

    def test_internal_snapshot_id_is_not_a_web_job_identifier(self) -> None:
        job = make_job(
            source_job_id="17",
            title="合成后端开发工程师",
            url=f"https://{HOST}/jobs/external-9001",
        )
        body = html_page(
            """
            <main class="job-detail" data-job-id="17">
              <h1>另一个无关岗位</h1>
              <p>当前职位已停止招聘</p>
            </main>
            """,
            title="另一个无关岗位",
        )
        results, _ = self.run_probe([job], lambda request: html_response(body))
        self.assertEqual(
            results[job.identity],
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )

    def test_url_external_identifier_can_establish_identity(self) -> None:
        job = make_job(
            source_job_id="snapshot-17",
            title="合成后端开发工程师",
            url=f"https://{HOST}/jobs/detail?jobId=ext-9001",
        )
        body = html_page(
            """
            <main class="job-detail" data-job-id="ext-9001">
              <p>该职位已下线</p>
            </main>
            """
        )
        results, _ = self.run_probe([job], lambda request: html_response(body))
        self.assertEqual(
            results[job.identity],
            {"state": "closed", "link": "reachable", "reason": "page_closed"},
        )

    def test_conflicting_disjoint_target_regions_return_unknown(self) -> None:
        job = make_job(source_job_id="conflict", url=f"https://{HOST}/jobs/conflict")
        body = html_page(
            """
            <main class="job-detail">
              <h1>合成后端开发工程师</h1>
              <p>当前职位已停止招聘</p>
            </main>
            <main class="job-detail">
              <h1>合成后端开发工程师</h1>
              <button>立即投递</button>
            </main>
            """
        )
        results, _ = self.run_probe([job], lambda request: html_response(body))
        self.assertEqual(
            results[job.identity],
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )


class TestStatusAndTransportResults(ProbeTestBase):
    def test_401_403_429_and_login_or_captcha_are_restricted(self) -> None:
        for index, status in enumerate((401, 403, 429)):
            job = make_job(
                source_job_id=f"status-{status}",
                url=f"https://{HOST}/jobs/status/{status}",
            )
            with self.subTest(status=status):
                results, _ = self.run_probe(
                    [job],
                    lambda request, status=status: html_response("blocked", status=status),
                )
                self.assertEqual(
                    results[job.identity],
                    {"state": "unknown", "link": "restricted", "reason": "restricted"},
                )
        login_body = html_page(
            '<form><input name="user"><input type="password" name="pwd"></form>'
        )
        captcha_body = html_page("<p>请完成安全验证后继续访问</p>")
        for index, body in enumerate((login_body, captcha_body)):
            job = make_job(
                source_job_id=f"wall-{index}",
                url=f"https://{HOST}/jobs/wall/{index}",
            )
            with self.subTest(kind=index):
                results, _ = self.run_probe(
                    [job], lambda request, body=body: html_response(body)
                )
                self.assertEqual(
                    results[job.identity],
                    {"state": "unknown", "link": "restricted", "reason": "restricted"},
                )

    def test_5xx_network_error_and_non_html(self) -> None:
        cases = [
            ("server-error", lambda request: html_response("oops", status=503), "probe_error"),
            (
                "connect-error",
                lambda request: (_ for _ in ()).throw(httpx.ConnectError("boom")),
                "probe_error",
            ),
            (
                "read-timeout",
                lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("slow")),
                "probe_error",
            ),
            (
                "pdf",
                lambda request: httpx.Response(
                    200,
                    content=b"%PDF-1.7 synthetic",
                    headers={"content-type": "application/pdf"},
                ),
                "unverified",
            ),
        ]
        for source_id, handler, reason in cases:
            job = make_job(
                source_job_id=source_id,
                url=f"https://{HOST}/jobs/{source_id}",
            )
            with self.subTest(source_id=source_id):
                results, _ = self.run_probe([job], handler)
                if reason == "probe_error":
                    self.assertEqual(
                        results[job.identity],
                        {"state": "unknown", "link": "error", "reason": "probe_error"},
                    )
                else:
                    self.assertEqual(
                        results[job.identity],
                        {"state": "unknown", "link": "reachable", "reason": "unverified"},
                    )

    def test_redirect_to_internal_is_not_followed(self) -> None:
        job = make_job(source_job_id="redirect", url=f"https://{HOST}/jobs/redirect")
        results, requests = self.run_probe(
            [job],
            lambda request: httpx.Response(
                302,
                headers={"location": "http://127.0.0.1/admin", "content-type": "text/html"},
                content=b"",
            ),
        )
        self.assertEqual(
            results[job.identity],
            {"state": "unknown", "link": "unchecked", "reason": "skipped"},
        )
        self.assertEqual(len(requests), 1)
        self.assertEqual(str(requests[0].url), f"https://{HOST}/jobs/redirect")

    def test_oversized_decompressed_page_is_not_judged_closed(self) -> None:
        job = make_job(source_job_id="huge", url=f"https://{HOST}/jobs/huge")
        marker = "<p>当前职位已停止招聘</p>"
        payload = (
            "<html><body><main class=\"job-detail\"><h1>合成后端开发工程师</h1>"
            + marker
            + ("<!-- padding -->" * 40000)
            + "</main></body></html>"
        ).encode("utf-8")
        compressed = gzip.compress(payload)
        self.assertLess(len(compressed), link_probe.MAX_HTML_BYTES)
        self.assertGreater(len(payload), link_probe.MAX_HTML_BYTES)
        results, requests = self.run_probe(
            [job],
            lambda request: httpx.Response(
                200,
                content=compressed,
                headers={
                    "content-type": "text/html; charset=utf-8",
                    "content-encoding": "gzip",
                },
            ),
        )
        self.assertEqual(
            results[job.identity],
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )
        self.assertEqual(len(requests), 1)

    def test_chunked_slow_stream_stops_near_deadline(self) -> None:
        job = make_job(
            source_job_id="drip", url=f"https://{HOST}/jobs/drip"
        )

        class SlowStream(httpx.SyncByteStream):
            def __iter__(self):
                for _ in range(20):
                    time.sleep(0.1)
                    yield b"<p>chunk</p>"

        before = {
            thread.ident
            for thread in threading.enumerate()
            if thread.name.startswith("job-probe-")
        }
        results, requests = self.run_probe(
            [job],
            lambda request: httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                stream=SlowStream(),
            ),
            budget_s=0.15,
        )
        self.assertEqual(len(requests), 1)
        self.assertEqual(results[job.identity]["state"], "unknown")
        self.assertIn(results[job.identity]["reason"], {"probe_error", "skipped"})
        # 超时后分块读取应尽快退出，而不是陪慢响应把全部数据读完。
        stop_deadline = time.monotonic() + 0.6
        alive = []
        while time.monotonic() < stop_deadline:
            alive = [
                thread
                for thread in threading.enumerate()
                if thread.name.startswith("job-probe-")
                and thread.ident not in before
            ]
            if not alive:
                break
            time.sleep(0.02)
        self.assertEqual(alive, [], "探测线程在预算结束后仍长期占用资源")

    def test_repeated_batches_do_not_accumulate_beyond_global_cap(self) -> None:
        hosts = (HOST, HOST2, HOST3)
        jobs = [
            make_job(
                source_job_id=f"repeat-{index}",
                url=f"https://{hosts[index]}/jobs/repeat/{index}",
            )
            for index in range(3)
        ]
        lock = threading.Lock()
        active = {"now": 0, "max": 0}

        def slow_handler(request: httpx.Request) -> httpx.Response:
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            try:
                time.sleep(0.5)
                return html_response(html_page("<div></div>"))
            finally:
                with lock:
                    active["now"] -= 1

        started = time.monotonic()
        _, first_requests = self.run_probe(jobs, slow_handler, budget_s=0.2)
        second_results, second_requests = self.run_probe(
            jobs, slow_handler, budget_s=0.1
        )
        elapsed = time.monotonic() - started
        self.assertEqual(len(first_requests), 3)
        self.assertLess(elapsed, 0.45)
        self.assertLessEqual(active["max"], link_probe.MAX_GLOBAL_CONCURRENCY)
        self.assertEqual(second_requests, [])
        for job in jobs:
            with self.subTest(identity=job.identity):
                self.assertEqual(second_results[job.identity]["state"], "unknown")
                self.assertEqual(second_results[job.identity]["reason"], "skipped")
        cleanup_deadline = time.monotonic() + 1.0
        while time.monotonic() < cleanup_deadline and active["now"] > 0:
            time.sleep(0.02)
        self.assertEqual(active["now"], 0)
        third_results, third_requests = self.run_probe(
            jobs,
            lambda request: html_response(html_page("<div></div>")),
            budget_s=0.5,
        )
        self.assertEqual(len(third_requests), 3)
        self.assertTrue(all(r["state"] == "unknown" for r in third_results.values()))

    def test_log_filter_does_not_hide_other_threads(self) -> None:
        with self.assertLogs("httpx", level="INFO") as captured:
            logging.getLogger("httpx").info("business-log-visible")
        self.assertTrue(
            any("business-log-visible" in line for line in captured.output)
        )

    def test_slow_response_respects_batch_budget(self) -> None:
        jobs = [
            make_job(
                source_job_id=f"slow-{index}",
                url=f"https://{HOST}/jobs/slow/{index}",
            )
            for index in range(3)
        ]

        def slow_handler(request: httpx.Request) -> httpx.Response:
            time.sleep(1.0)
            return html_response(html_page("<div></div>"))

        started = time.monotonic()
        results, _ = self.run_probe(jobs, slow_handler, budget_s=0.15)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.6, f"batch waited for slow workers: {elapsed:.3f}s")
        self.assertEqual(results[jobs[0].identity]["reason"], "probe_error")
        for job in jobs:
            with self.subTest(identity=job.identity):
                self.assertEqual(results[job.identity]["state"], "unknown")
                self.assertIn(results[job.identity]["reason"], {"probe_error", "skipped"})

    def test_concurrency_limits_and_same_url_dedupe(self) -> None:
        # 同域不同 URL 串行，最多 1。
        same_host = [
            make_job(
                source_job_id=f"same-{index}",
                url=f"https://{HOST}/jobs/same/{index}",
            )
            for index in range(3)
        ]
        lock = threading.Lock()
        active = {"now": 0, "max": 0}

        def per_host_handler(request: httpx.Request) -> httpx.Response:
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            time.sleep(0.08)
            with lock:
                active["now"] -= 1
            return html_response(html_page("<div></div>"))

        results, requests = self.run_probe(same_host, per_host_handler, budget_s=2.0)
        self.assertEqual(len(requests), 3)
        self.assertEqual(active["max"], 1)
        self.assertTrue(all(r["state"] == "unknown" for r in results.values()))

        # 跨域并发生效但全局不超过 3。
        cross_host = [
            make_job(
                source_job_id=f"cross-{index}",
                url=f"https://{('jobs', 'jobs2', 'jobs3', 'jobs4')[index]}.example.invalid/jobs/{index}",
            )
            for index in range(4)
        ]
        active = {"now": 0, "max": 0}

        def cross_handler(request: httpx.Request) -> httpx.Response:
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            time.sleep(0.15)
            with lock:
                active["now"] -= 1
            return html_response(html_page("<div></div>"))

        results, requests = self.run_probe(cross_host, cross_handler, budget_s=2.0)
        self.assertEqual(len(requests), 4)
        self.assertLessEqual(active["max"], 3)
        self.assertGreaterEqual(active["max"], 2)
        self.assertTrue(all(r["state"] == "unknown" for r in results.values()))

    def test_same_url_fetched_once_and_evaluated_independently(self) -> None:
        url = f"https://{HOST}/jobs/shared?jobId=shared-1"
        first = make_job(source_job_id="A", title="合成岗位甲", url=url)
        second = make_job(source_job_id="B", title="合成岗位乙", url=url)
        body = html_page(
            """
            <main class="job-detail">
              <h1>合成岗位甲</h1>
              <p>该职位已下线</p>
            </main>
            """
        )
        results, requests = self.run_probe(
            [first, second], lambda request: html_response(body)
        )
        self.assertEqual(len(requests), 1)
        self.assertEqual(
            results[first.identity],
            {"state": "closed", "link": "reachable", "reason": "page_closed"},
        )
        self.assertEqual(
            results[second.identity],
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )

    def test_same_url_two_target_regions_judged_separately(self) -> None:
        url = f"https://{HOST}/jobs/two"
        first = make_job(source_job_id="two-a", title="合成岗位甲", url=url)
        second = make_job(source_job_id="two-b", title="合成岗位乙", url=url)
        body = html_page(
            """
            <main class="job-detail">
              <h1>合成岗位甲</h1>
              <p>当前职位已停止招聘</p>
            </main>
            <main class="job-detail">
              <h1>合成岗位乙</h1>
              <button>立即投递</button>
            </main>
            """
        )
        results, requests = self.run_probe(
            [first, second], lambda request: html_response(body)
        )
        self.assertEqual(len(requests), 1)
        self.assertEqual(results[first.identity]["state"], "closed")
        self.assertEqual(results[second.identity]["state"], "unknown")

    def test_batch_cap_six_jobs(self) -> None:
        jobs = [
            make_job(
                source_job_id=f"cap-{index}",
                url=f"https://{HOST}/jobs/cap/{index}",
            )
            for index in range(8)
        ]
        results, requests = self.run_probe(
            jobs,
            lambda request: html_response(html_page("<div></div>")),
            budget_s=2.0,
        )
        self.assertEqual(len(requests), 6)
        for job in jobs[:6]:
            self.assertEqual(results[job.identity]["reason"], "unverified")
        for job in jobs[6:]:
            self.assertEqual(results[job.identity]["reason"], "skipped")

    def test_logs_do_not_contain_query_or_response_body(self) -> None:
        job = make_job(
            source_job_id="log-check",
            url=f"https://{HOST}/jobs/log?token=secret-token-123",
        )
        body = html_page(
            """
            <main class="job-detail">
              <h1>合成后端开发工程师</h1>
              <p>SENSITIVE_BODY_MARKER 当前职位已停止招聘</p>
            </main>
            """
        )
        records: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        root = logging.getLogger()
        old_level = root.level
        capture = Capture()
        root.addHandler(capture)
        root.setLevel(logging.DEBUG)
        try:
            results, _ = self.run_probe(
                [job], lambda request: html_response(body)
            )
        finally:
            root.removeHandler(capture)
            root.setLevel(old_level)
        self.assertEqual(results[job.identity]["state"], "closed")
        logged = "\n".join(record.getMessage() for record in records)
        self.assertNotIn("secret-token-123", logged)
        self.assertNotIn("SENSITIVE_BODY_MARKER", logged)
        self.assertNotIn("当前职位已停止招聘", logged)

    def test_default_transport_uses_pinned_backend_without_request(self) -> None:
        transport = link_probe._build_transport()
        try:
            self.assertIsInstance(transport, link_probe._PinnedHTTPTransport)
            self.assertIsInstance(
                transport._pool._network_backend, link_probe._PinnedBackend
            )
        finally:
            transport.close()


if __name__ == "__main__":
    unittest.main()
