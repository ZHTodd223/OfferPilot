"""可选 Playwright 浏览器岗位检测离线测试。

全部岗位、域名、页面与浏览器对象均为合成数据；通过 Fake Playwright 替身和
受控 DNS 返回值验证资格、识别、路由安全、并发/预算与资源释放，不访问真实网站。
"""
from __future__ import annotations

import asyncio
import builtins
import logging
import os
import socket
import time
import unittest
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

from career.jobs import browser_probe, link_probe
from career.jobs.models import Job

HOST = "jobs.example.invalid"
HOST2 = "jobs2.example.invalid"
DETAIL_URL = f"https://{HOST}/social/detail?jobAdId=8ff2f403-bb6c-4560-b45c-371fe7bf9235"
DETAIL_URL2 = f"https://{HOST}/campus/position/7699098131610503429/detail"


def make_job(
    *,
    source_job_id: str = "j1",
    source: str = "job_radar",
    title: str = "合成后端开发工程师",
    company: str = "合成星云科技有限公司",
    url: str | None = DETAIL_URL,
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


def visible_text_of(html: str) -> str:
    doc = link_probe._parse_html(html)
    return link_probe._visible_text(link_probe._find_body(doc))


class FakeResponse:
    def __init__(self, status: int | None) -> None:
        self.status = status


class FakeFrame:
    def __init__(self, parent: "FakeFrame | None" = None) -> None:
        self.parent_frame = parent


class FakeRequest:
    def __init__(
        self,
        url: str,
        resource_type: str = "document",
        *,
        frame: FakeFrame | None = None,
    ) -> None:
        self.url = url
        self.resource_type = resource_type
        self.frame = frame


class FakeRoute:
    def __init__(self, request: FakeRequest) -> None:
        self.request = request
        self.continued = False
        self.aborted = False

    async def continue_(self) -> None:
        self.continued = True

    async def abort(self) -> None:
        self.aborted = True


@dataclass
class Scenario:
    status: int | None = 200
    final_url: str | None = None
    html: str = ""
    visible_text: str | None = None
    goto_error: BaseException | None = None
    goto_delay: float = 0.0
    wait_delay: float = 0.0
    wait_error: BaseException | None = None
    content_error: BaseException | None = None
    new_page_error: BaseException | None = None
    close_delay: float = 0.0
    invoke_route: bool = False
    route_url: str | None = None

    def __post_init__(self) -> None:
        if self.visible_text is None:
            self.visible_text = visible_text_of(self.html)


class FakePage:
    def __init__(self, context: "FakeContext") -> None:
        self._context = context
        self._backend = context._backend
        self._url = "about:blank"
        self.main_frame = FakeFrame(None)
        self.scenario = Scenario()
        self._closed = False
        self.route_aborted = False

    @property
    def url(self) -> str:
        return self._url

    def is_closed(self) -> bool:
        return self._closed

    async def goto(
        self,
        url: str,
        *,
        wait_until: str = "commit",
        timeout: int | None = None,
    ) -> FakeResponse | None:
        scenario = self._backend.resolve(url)
        self.scenario = scenario
        self._url = url
        self._backend.record_goto(url, wait_until)
        if scenario.goto_delay > 0:
            await asyncio.sleep(scenario.goto_delay)
        if scenario.invoke_route:
            request = FakeRequest(
                scenario.route_url or url,
                "document",
                frame=self.main_frame,
            )
            route = FakeRoute(request)
            handler = self._context.routes.get("**/*")
            if handler is not None:
                await handler(route)
            self._backend.routes.append(route)
            if route.aborted:
                self.route_aborted = True
                raise RuntimeError("net::ERR_FAILED")
        if scenario.goto_error is not None:
            raise scenario.goto_error
        if scenario.final_url:
            self._url = scenario.final_url
        return FakeResponse(scenario.status) if scenario.status is not None else None

    async def wait_for_function(
        self,
        expression: str,
        *,
        arg: Any = None,
        timeout: int | None = None,
        polling: int | None = None,
    ) -> None:
        scenario = self.scenario
        if scenario.wait_error is not None:
            raise scenario.wait_error
        timeout_s = (timeout or 1000) / 1000.0
        if scenario.wait_delay > timeout_s:
            await asyncio.sleep(timeout_s)
            raise TimeoutError("wait timeout")
        if scenario.wait_delay > 0:
            await asyncio.sleep(scenario.wait_delay)

    async def content(self) -> str:
        if self.scenario.content_error is not None:
            raise self.scenario.content_error
        return self.scenario.html

    async def inner_text(self, selector: str) -> str:
        if self.scenario.content_error is not None:
            raise self.scenario.content_error
        return self.scenario.visible_text or ""

    async def close(self) -> None:
        self._closed = True


class FakeContext:
    def __init__(self, browser: "FakeBrowser") -> None:
        self._browser = browser
        self._backend = browser._backend
        self.kwargs: dict[str, Any] = {}
        self.routes: dict[str, Any] = {}
        self.ws_routes: dict[str, Any] = {}
        self.pages: list[FakePage] = []
        self.closed = False

    async def route(self, pattern: str, handler: Any) -> None:
        self.routes[pattern] = handler

    async def route_web_socket(self, pattern: str, handler: Any) -> None:
        self.ws_routes[pattern] = handler

    async def new_page(self) -> FakePage:
        scenario = self._backend.default_scenario
        if scenario.new_page_error is not None:
            raise scenario.new_page_error
        page = FakePage(self)
        self.pages.append(page)
        self._backend.active_pages += 1
        self._backend.max_active_pages = max(
            self._backend.max_active_pages, self._backend.active_pages
        )
        return page

    async def close(self) -> None:
        if self.closed:
            return
        delay = 0.0
        for page in self.pages:
            delay = max(delay, page.scenario.close_delay)
        if delay > 0:
            await asyncio.sleep(delay)
        self.closed = True
        if self.pages:
            self._backend.active_pages -= 1
        self._backend.contexts_closed += 1


class FakeBrowser:
    def __init__(self, backend: "FakeBackend") -> None:
        self._backend = backend
        self.connected = True
        self.closed = False

    def is_connected(self) -> bool:
        return self.connected and not self.closed

    async def new_context(self, **kwargs: Any) -> FakeContext:
        if self._backend.new_context_error is not None:
            raise self._backend.new_context_error
        context = FakeContext(self)
        context.kwargs = kwargs
        self._backend.contexts.append(context)
        return context

    async def close(self) -> None:
        self.closed = True
        self.connected = False
        self._backend.browser_closed = True


class FakeChromium:
    def __init__(self, backend: "FakeBackend") -> None:
        self._backend = backend

    async def launch(self, **kwargs: Any) -> FakeBrowser:
        self._backend.launch_calls.append(kwargs)
        if self._backend.launch_delay > 0:
            await asyncio.sleep(self._backend.launch_delay)
        if self._backend.launch_error is not None:
            raise self._backend.launch_error
        if self._backend.browser is None:
            self._backend.browser = FakeBrowser(self._backend)
        return self._backend.browser


class FakePlaywright:
    def __init__(self, backend: "FakeBackend") -> None:
        self.chromium = FakeChromium(backend)
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True


class FakePlaywrightContextManager:
    def __init__(self, backend: "FakeBackend") -> None:
        self._backend = backend

    async def start(self) -> FakePlaywright:
        self._backend.playwright = FakePlaywright(self._backend)
        return self._backend.playwright


@dataclass
class FakeBackend:
    scenarios: dict[str, Scenario] = field(default_factory=dict)
    default_scenario: Scenario = field(
        default_factory=lambda: Scenario(
            status=200,
            html=html_page(
                '<main class="job-detail"><h1>合成后端开发工程师</h1>'
                "<p>岗位职责：合成职责</p></main>"
            ),
        )
    )
    launch_error: BaseException | None = None
    launch_delay: float = 0.0
    new_context_error: BaseException | None = None
    launch_calls: list[dict[str, Any]] = field(default_factory=list)
    contexts: list[FakeContext] = field(default_factory=list)
    routes: list[FakeRoute] = field(default_factory=list)
    gotos: list[tuple[str, str]] = field(default_factory=list)
    active_pages: int = 0
    max_active_pages: int = 0
    contexts_closed: int = 0
    browser_closed: bool = False
    browser: FakeBrowser | None = None
    playwright: FakePlaywright | None = None

    def resolve(self, url: str) -> Scenario:
        return self.scenarios.get(url, self.default_scenario)

    def record_goto(self, url: str, wait_until: str) -> None:
        self.gotos.append((url, wait_until))


class BrowserTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.env_patch = patch.dict(
            "os.environ",
            {
                link_probe.ALLOWED_HOSTS_ENV: f"{HOST},{HOST2}",
                browser_probe.BROWSER_UNPINNED_NETWORK_ACK_ENV: "1",
            },
            clear=False,
        )
        self.env_patch.start()
        self._old_manager = browser_probe._MANAGER
        browser_probe._MANAGER = None

    def tearDown(self) -> None:
        browser_probe._shutdown_browser_probe()
        browser_probe._MANAGER = self._old_manager
        self.env_patch.stop()

    def run_fake(
        self,
        jobs: list[Job],
        *,
        backend: FakeBackend | None = None,
        budget_s: float = 4.0,
    ) -> tuple[dict[str, dict[str, str]], FakeBackend]:
        backend = backend or FakeBackend()
        loader = lambda: FakePlaywrightContextManager(backend)  # noqa: E731
        with patch.object(
            browser_probe, "_load_playwright", return_value=loader
        ), patch.object(
            link_probe,
            "_resolve_public_ips",
            return_value=["93.184.216.34"],
        ):
            results = browser_probe.probe_browser_jobs(jobs, budget_s=budget_s)
        return results, backend


class TestEligibilityAndUnavailable(BrowserTestBase):
    def test_ineligible_jobs_skipped_without_loading_playwright(self) -> None:
        jobs = [
            make_job(
                source_job_id="offerdao",
                source="offerdao",
                url=f"https://{HOST}/jobs/allowed-but-not-radar",
            ),
            make_job(source_job_id="no-url", url=None),
            make_job(source_job_id="http", url=f"http://{HOST}/jobs/http"),
            make_job(
                source_job_id="userinfo",
                url=f"https://user:secret@{HOST}/jobs/userinfo",
            ),
            make_job(source_job_id="port", url=f"https://{HOST}:8443/jobs/port"),
            make_job(source_job_id="ipv4", url="https://127.0.0.1/jobs/ip"),
            make_job(source_job_id="private", url="https://192.168.1.10/jobs/private"),
            make_job(source_job_id="outside", url="https://evil.example.com/jobs/a"),
            make_job(source_job_id="subdomain", url=f"https://sub.{HOST}/jobs/sub"),
            make_job(source_job_id="local", url="https://localhost/jobs/a"),
            make_job(source_job_id="backslash", url=f"https://{HOST}\\@evil/jobs/b"),
            make_job(source_job_id="space", url=f"https://{HOST}/jobs/a b"),
        ]
        with patch.object(
            browser_probe,
            "_load_playwright",
            side_effect=AssertionError("ineligible jobs must not load playwright"),
        ):
            results = browser_probe.probe_browser_jobs(jobs)
        self.assertEqual(set(results), {job.identity for job in jobs})
        for job in jobs:
            self.assertEqual(
                results[job.identity],
                {"state": "unknown", "link": "unchecked", "reason": "skipped"},
            )
        self.assertEqual(browser_probe.probe_browser_jobs([]), {})

    def test_empty_allowlist_rejects_everything(self) -> None:
        job = make_job()
        with patch.dict("os.environ", {link_probe.ALLOWED_HOSTS_ENV: ""}, clear=False):
            with patch.object(
                browser_probe,
                "_load_playwright",
                side_effect=AssertionError("empty allowlist must not load playwright"),
            ):
                results = browser_probe.probe_browser_jobs([job])
        self.assertEqual(results[job.identity]["reason"], "skipped")

    def test_non_positive_or_invalid_budget_skips_without_browser(self) -> None:
        job = make_job()
        for budget in (0, -1, 0.0, float("nan"), float("inf"), True):
            with self.subTest(budget=budget):
                with patch.object(
                    browser_probe,
                    "_load_playwright",
                    side_effect=AssertionError("invalid budget must not start browser"),
                ):
                    results = browser_probe.probe_browser_jobs([job], budget_s=budget)
                self.assertEqual(results[job.identity]["reason"], "skipped")

    def test_missing_playwright_dependency_returns_skipped(self) -> None:
        job = make_job()
        with patch.object(browser_probe, "_load_playwright", return_value=None):
            results = browser_probe.probe_browser_jobs([job])
        self.assertEqual(
            results[job.identity],
            {"state": "unknown", "link": "unchecked", "reason": "skipped"},
        )

    def test_unpinned_network_refused_without_explicit_ack(self) -> None:
        job = make_job()
        with patch.dict(
            os.environ,
            {browser_probe.BROWSER_UNPINNED_NETWORK_ACK_ENV: ""},
            clear=False,
        ):
            with patch.object(
                browser_probe,
                "_load_playwright",
                return_value=lambda: (_ for _ in ()).throw(
                    AssertionError("browser must not launch without network ack")
                ),
            ):
                results = browser_probe.probe_browser_jobs([job])
        self.assertEqual(
            results[job.identity],
            {"state": "unknown", "link": "unchecked", "reason": "skipped"},
        )

    def test_playwright_import_failure_does_not_break_probe(self) -> None:
        job = make_job()
        real_import = builtins.__import__

        def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "playwright" or name.startswith("playwright."):
                raise ImportError("playwright not installed")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            self.assertIsNone(browser_probe._load_playwright())
            results = browser_probe.probe_browser_jobs([job])
        self.assertEqual(
            results[job.identity],
            {"state": "unknown", "link": "unchecked", "reason": "skipped"},
        )

    def test_launch_failure_returns_skipped_not_exception(self) -> None:
        backend = FakeBackend(launch_error=FileNotFoundError("no browser"))
        job = make_job()
        results, backend = self.run_fake([job], backend=backend)
        self.assertEqual(
            results[job.identity],
            {"state": "unknown", "link": "unchecked", "reason": "skipped"},
        )
        self.assertGreaterEqual(len(backend.launch_calls), 1)
        self.assertEqual(backend.contexts, [])

    def test_batch_limit_processes_at_most_six(self) -> None:
        jobs = [
            make_job(
                source_job_id=f"job-{index}",
                url=f"https://{HOST}/jobs/detail?jobId=ext-{index}",
                title=f"合成岗位{index}",
            )
            for index in range(8)
        ]
        backend = FakeBackend()
        for job in jobs:
            body = html_page(
                f'<main class="job-detail"><h1>{job.title}</h1>'
                "<p>岗位职责：合成职责</p></main>"
            )
            backend.scenarios[job.source_url or ""] = Scenario(
                status=200, html=body
            )
        results, backend = self.run_fake(jobs, backend=backend)
        for job in jobs[:6]:
            self.assertEqual(results[job.identity]["reason"], "unverified")
        for job in jobs[6:]:
            self.assertEqual(results[job.identity]["reason"], "skipped")
        self.assertEqual(len(backend.contexts), 6)
        self.assertEqual(len(backend.launch_calls), 1)


class TestRoutePolicy(BrowserTestBase):
    def decide(
        self,
        url: str,
        resource_type: str = "script",
        *,
        allowed_hosts: frozenset[str] | None = None,
        dns_cache: dict[str, bool] | None = None,
        deadline: float | None = None,
    ) -> browser_probe._RouteDecision:
        hosts = allowed_hosts or frozenset({HOST})
        cache = dns_cache if dns_cache is not None else {}
        if deadline is None:
            deadline = time.monotonic() + 5.0
        return asyncio.run(
            browser_probe._decide_request(
                url, resource_type, hosts, cache, deadline
            )
        )

    def test_blocks_images_fonts_media_without_dns(self) -> None:
        for resource_type in ("image", "font", "media"):
            with self.subTest(resource_type=resource_type):
                with patch.object(
                    link_probe,
                    "_resolve_public_ips",
                    side_effect=AssertionError("blocked resource must not resolve DNS"),
                ):
                    decision = self.decide(
                        f"https://{HOST}/static/app.png",
                        resource_type,
                    )
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.category, "resource")

    def test_allows_scripts_xhr_fetch_stylesheet_and_public_subresources(self) -> None:
        with patch.object(
            link_probe,
            "_resolve_public_ips",
            return_value=["93.184.216.34"],
        ):
            for resource_type in ("script", "xhr", "fetch", "stylesheet", "other"):
                with self.subTest(resource_type=resource_type):
                    decision = self.decide(
                        f"https://cdn.example.invalid/assets/app.js",
                        resource_type,
                    )
                    self.assertTrue(decision.allowed)
            main_document = self.decide(
                f"https://{HOST}/social/detail?jobAdId=abc", "document"
            )
            self.assertTrue(main_document.allowed)
            self.assertFalse(
                self.decide("https://cdn.example.invalid/index.html", "document").allowed
            )

    def test_blocks_non_https_local_private_credentials_and_ports(self) -> None:
        urls = [
            "http://jobs.example.invalid/jobs/a",
            "file:///C:/Users/secret/resume.pdf",
            "data:text/html,<p>hi</p>",
            "ftp://jobs.example.invalid/file",
            "wss://jobs.example.invalid/socket",
            "https://user:pass@jobs.example.invalid/jobs/a",
            "https://jobs.example.invalid:8443/jobs/a",
            "https://127.0.0.1/jobs/a",
            "https://192.168.1.10/jobs/a",
            "https://[::1]/jobs/a",
            "https://localhost/jobs/a",
            "https://jobs.example.invalid\\@evil.invalid/a",
            "https://jobs.example.invalid/a b",
            "javascript:alert(1)",
        ]
        with patch.object(
            link_probe,
            "_resolve_public_ips",
            side_effect=AssertionError("invalid URLs must not resolve DNS"),
        ):
            for url in urls:
                with self.subTest(url=url):
                    decision = self.decide(url, "fetch")
                    self.assertFalse(decision.allowed)
                    self.assertEqual(decision.category, "url")

    def test_blocks_host_resolving_to_private_address_or_dns_error(self) -> None:
        with patch.object(
            link_probe,
            "_resolve_public_ips",
            side_effect=link_probe._DisallowedTarget("private"),
        ):
            decision = self.decide(f"https://{HOST}/api/data", "xhr")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.category, "address")
        with patch.object(
            link_probe,
            "_resolve_public_ips",
            side_effect=socket.gaierror("dns failure"),
        ):
            decision = self.decide(f"https://{HOST}/api/data", "fetch")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.category, "address")

    def test_expired_deadline_blocks_before_resolution(self) -> None:
        with patch.object(
            link_probe,
            "_resolve_public_ips",
            side_effect=AssertionError("expired deadline must not resolve DNS"),
        ):
            decision = self.decide(
                f"https://{HOST}/api/data",
                "xhr",
                deadline=time.monotonic() - 1,
            )
        self.assertFalse(decision.allowed)


class TestRenderedAnalysis(unittest.TestCase):
    def analyze(
        self,
        html: str,
        *,
        job: Job | None = None,
        original_url: str = DETAIL_URL,
        final_url: str | None = None,
        status: int | None = 200,
        visible_text: str | None = None,
    ) -> dict[str, str]:
        job = job or make_job()
        return browser_probe._analyze_rendered_page(
            job,
            original_url,
            final_url or original_url,
            status=status,
            html=html,
            visible_text=(
                visible_text if visible_text is not None else visible_text_of(html)
            ),
        )

    def test_static_target_region_closed(self) -> None:
        html = html_page(
            '<main class="job-detail"><h1>合成后端开发工程师</h1>'
            "<p>当前职位已停止招聘</p></main>"
        )
        self.assertEqual(
            self.analyze(html),
            {"state": "closed", "link": "reachable", "reason": "page_closed"},
        )

    def test_generic_beisen_stop_page_without_title(self) -> None:
        html = html_page(
            '<div class="convoyui-empty">'
            '<p class="convoyui-empty-description">'
            "当前职位已停止招聘，去看看其他机会吧</p>"
            "</div>"
        )
        self.assertEqual(
            self.analyze(
                html,
                final_url=f"https://{HOST}/job/empty",
            ),
            {"state": "closed", "link": "reachable", "reason": "page_closed"},
        )

    def test_generic_tupu_offline_page_without_title(self) -> None:
        url = f"https://{HOST}/astrazeneca/position/detail?positionId=6ae090ed5643cc5f6a59ea00"
        html = html_page(
            '<div class="card position-detail-box"><div class="card-body">'
            "该职位已下线</div></div>"
        )
        self.assertEqual(
            self.analyze(html, original_url=url, final_url=url),
            {"state": "closed", "link": "reachable", "reason": "page_closed"},
        )

    def test_bytedance_style_site_headings_outside_main_do_not_block_closed(self) -> None:
        url = DETAIL_URL2
        html = html_page(
            '<h1 id="for-seo">校园招聘</h1>'
            '<h2>你的AI求职搭子来了</h2>'
            '<main class="content-wrap"><div class="NoLongerAvailable">'
            '<span class="noDataText">该职位已下线</span>'
            "</div></main>"
        )
        self.assertEqual(
            self.analyze(html, original_url=url, final_url=url),
            {"state": "closed", "link": "reachable", "reason": "page_closed"},
        )

    def test_conflicting_other_job_title_in_same_main_stays_unknown(self) -> None:
        url = f"https://{HOST}/jobs/detail?jobId=ext-9001"
        html = html_page(
            "<main><h1>另一个无关岗位</h1>"
            "<p>当前职位已停止招聘</p></main>"
        )
        self.assertEqual(
            self.analyze(html, original_url=url, final_url=url),
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )

    def test_unowned_closed_text_without_job_reference_stays_unknown(self) -> None:
        html = html_page("<p>当前职位已停止招聘</p>")
        url = f"https://{HOST}/"
        self.assertEqual(
            self.analyze(html, original_url=url, final_url=url),
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )

    def test_recommendation_closed_does_not_close_normal_target(self) -> None:
        html = html_page(
            '<main class="job-detail"><h1>合成后端开发工程师</h1>'
            "<p>岗位职责：合成职责</p><button>立即投递</button></main>"
            '<section class="recommend-list"><div class="job-card">'
            "<h3>合成推荐岗位</h3><p>该职位已下线</p>"
            "<button>立即投递</button></div></section>"
        )
        self.assertEqual(
            self.analyze(html),
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )

    def test_recommendation_apply_buttons_do_not_override_target_closed_modal(self) -> None:
        html = html_page(
            '<main class="job-detail"><h1>合成后端开发工程师</h1>'
            "<p>岗位职责：合成职责</p></main>"
            '<div role="dialog"><p>当前职位已停止招聘</p>'
            "<button>知道了</button></div>"
            '<section class="recommend-list"><div class="job-card">'
            "<h3>合成推荐岗位</h3><button>立即投递</button></div></section>"
        )
        self.assertEqual(
            self.analyze(html),
            {"state": "closed", "link": "reachable", "reason": "page_closed"},
        )

    def test_hidden_template_nav_footer_closed_ignored(self) -> None:
        html = html_page(
            '<main class="job-detail"><h1>合成后端开发工程师</h1>'
            "<template><p>当前职位已停止招聘</p></template>"
            '<div hidden>该职位已下线</div>'
            '<div style="display: none">职位已关闭</div>'
            '<div class="hidden">岗位已失效</div>'
            '<div data-template="closed">停止招聘</div>'
            '<script>window.status = "当前职位已停止招聘";</script>'
            "<style>.closed::before { content: \"职位已下线\"; }</style>"
            "</main><nav>该职位已下线</nav><footer>停止招聘</footer>"
        )
        self.assertEqual(
            self.analyze(html),
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )

    def test_externally_hidden_closed_phrase_not_visible_is_ignored(self) -> None:
        html = html_page(
            '<main class="job-detail"><h1>合成后端开发工程师</h1>'
            '<div class="css-hidden-node">该职位已下线</div></main>'
        )
        self.assertEqual(
            self.analyze(html, visible_text="合成后端开发工程师 岗位职责：合成职责"),
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )

    def test_http_status_mapping(self) -> None:
        html = html_page("<p>blocked</p>")
        self.assertEqual(
            self.analyze(html, status=404, visible_text="not found"),
            {"state": "suspect", "link": "broken", "reason": "http_404"},
        )
        self.assertEqual(
            self.analyze(html, status=410, visible_text="gone"),
            {"state": "suspect", "link": "broken", "reason": "http_410"},
        )
        for status in (401, 403, 429):
            with self.subTest(status=status):
                self.assertEqual(
                    self.analyze(html, status=status, visible_text="blocked"),
                    {"state": "unknown", "link": "restricted", "reason": "restricted"},
                )
        self.assertEqual(
            self.analyze(html, status=500, visible_text="error"),
            {"state": "unknown", "link": "error", "reason": "probe_error"},
        )

    def test_rendered_not_found_phrase_with_200_is_suspect(self) -> None:
        url = f"https://{HOST}/工作/剑桥/director/3036/47403920832"
        html = html_page(
            "<main><h1>很抱歉，我们无法找到您要查找的内容。</h1>"
            "<h2>关注我们</h2></main>"
        )
        self.assertEqual(
            self.analyze(html, original_url=url, final_url=url, status=200),
            {"state": "suspect", "link": "broken", "reason": "http_404"},
        )

    def test_login_or_captcha_restricted(self) -> None:
        login_html = html_page(
            '<form><input type="password" name="pwd"></form>'
        )
        self.assertEqual(
            self.analyze(login_html, visible_text="请输入密码"),
            {"state": "unknown", "link": "restricted", "reason": "restricted"},
        )
        captcha_html = html_page("<main><p>请完成验证后继续</p></main>")
        self.assertEqual(
            self.analyze(captcha_html),
            {"state": "unknown", "link": "restricted", "reason": "restricted"},
        )

    def test_identity_conflict_redirect_to_other_job_stays_unknown(self) -> None:
        original = f"https://{HOST}/position/detail?positionId=111111111111111111"
        final = f"https://{HOST}/position/detail?positionId=222222222222222222"
        html = html_page('<main><p>该职位已下线</p></main>')
        self.assertEqual(
            self.analyze(html, original_url=original, final_url=final),
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )

    def test_normal_open_page_unverified(self) -> None:
        html = html_page(
            '<main class="job-detail"><h1>合成后端开发工程师</h1>'
            "<p>岗位职责：合成职责</p><button>立即投递</button></main>"
        )
        self.assertEqual(
            self.analyze(html),
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )


class TestFakeBrowserProbe(BrowserTestBase):
    def test_returns_closed_unverified_and_404_with_cleanup(self) -> None:
        closed_job = make_job(
            source_job_id="closed",
            url=f"https://{HOST}/social/detail?jobAdId=8ff2f403-bb6c-4560-b45c-371fe7bf9235",
        )
        normal_job = make_job(
            source_job_id="normal",
            url=f"https://{HOST}/jobs/detail?jobId=ext-9001",
        )
        missing_job = make_job(
            source_job_id="missing",
            url=f"https://{HOST}/工作/剑桥/director/3036/47403920832",
        )
        backend = FakeBackend()
        backend.scenarios[closed_job.source_url or ""] = Scenario(
            status=200,
            final_url=f"https://{HOST}/job/empty",
            html=html_page(
                '<div class="convoyui-empty"><p>当前职位已停止招聘，去看看其他机会吧</p></div>'
            ),
        )
        backend.scenarios[normal_job.source_url or ""] = Scenario(
            status=200,
            html=html_page(
                '<main class="job-detail"><h1>合成后端开发工程师</h1>'
                "<p>岗位职责：合成职责</p><button>立即投递</button></main>"
            ),
        )
        backend.scenarios[missing_job.source_url or ""] = Scenario(
            status=404,
            html=html_page("<main><h1>很抱歉，我们无法找到您要查找的内容。</h1></main>"),
        )
        jobs = [closed_job, normal_job, missing_job]
        results, backend = self.run_fake(jobs, backend=backend, budget_s=4.0)

        self.assertEqual(
            results[closed_job.identity],
            {"state": "closed", "link": "reachable", "reason": "page_closed"},
        )
        self.assertEqual(
            results[normal_job.identity],
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )
        self.assertEqual(
            results[missing_job.identity],
            {"state": "suspect", "link": "broken", "reason": "http_404"},
        )
        self.assertEqual(len(backend.launch_calls), 1)
        self.assertEqual(len(backend.contexts), 3)
        self.assertEqual(backend.contexts_closed, 3)
        self.assertEqual(backend.active_pages, 0)
        self.assertTrue(all(context.closed for context in backend.contexts))
        for context in backend.contexts:
            self.assertEqual(context.kwargs.get("service_workers"), "block")
            self.assertIs(context.kwargs.get("accept_downloads"), False)
            self.assertIn("**/*", context.routes)
            self.assertIn("**/*", context.ws_routes)

    def test_route_setup_failure_disables_browser_verification(self) -> None:
        job = make_job()
        backend = FakeBackend()

        async def broken_route(pattern: str, handler: Any) -> None:
            raise RuntimeError("routing unavailable")

        original_new_context = FakeBrowser.new_context

        async def new_context(self: FakeBrowser, **kwargs: Any) -> FakeContext:
            context = await original_new_context(self, **kwargs)
            context.route = broken_route  # type: ignore[assignment]
            return context

        with patch.object(FakeBrowser, "new_context", new_context):
            results, backend = self.run_fake([job], backend=backend)
        self.assertEqual(
            results[job.identity],
            {"state": "unknown", "link": "unchecked", "reason": "skipped"},
        )
        self.assertEqual(backend.contexts_closed, 1)

    def test_route_handler_allows_allowed_main_document(self) -> None:
        job = make_job()
        backend = FakeBackend()
        backend.scenarios[job.source_url or ""] = Scenario(
            status=200,
            invoke_route=True,
            html=html_page("<main><h1>合成后端开发工程师</h1></main>"),
        )
        results, backend = self.run_fake([job], backend=backend)
        self.assertEqual(results[job.identity]["reason"], "unverified")
        self.assertEqual(len(backend.routes), 1)
        self.assertTrue(backend.routes[0].continued)
        self.assertFalse(backend.routes[0].aborted)

    def test_route_blocked_main_navigation_returns_skipped(self) -> None:
        job = make_job()
        backend = FakeBackend()
        backend.scenarios[job.source_url or ""] = Scenario(
            status=200,
            invoke_route=True,
            route_url="https://evil.example.com/login",
            html=html_page("<main><h1>合成后端开发工程师</h1></main>"),
        )
        results, backend = self.run_fake([job], backend=backend)
        self.assertEqual(results[job.identity]["reason"], "skipped")
        self.assertEqual(len(backend.routes), 1)
        self.assertTrue(backend.routes[0].aborted)
        self.assertEqual(backend.contexts_closed, 1)

    def test_final_url_outside_allowlist_returns_skipped(self) -> None:
        job = make_job()
        backend = FakeBackend()
        backend.scenarios[job.source_url or ""] = Scenario(
            status=200,
            final_url="https://evil.example.com/jobs/detail?jobId=1",
            html=html_page("<main><h1>合成后端开发工程师</h1></main>"),
        )
        results, backend = self.run_fake([job], backend=backend)
        self.assertEqual(results[job.identity]["reason"], "skipped")
        self.assertEqual(backend.contexts_closed, 1)

    def test_concurrency_never_exceeds_two_pages(self) -> None:
        backend = FakeBackend()
        jobs = []
        for index in range(6):
            job = make_job(
                source_job_id=f"concurrent-{index}",
                title=f"合成岗位{index}",
                url=f"https://{HOST}/jobs/detail?jobId=ext-{index}",
            )
            jobs.append(job)
            backend.scenarios[job.source_url or ""] = Scenario(
                status=200,
                goto_delay=0.05,
                html=html_page(
                    f'<main class="job-detail"><h1>{job.title}</h1>'
                    "<p>岗位职责：合成职责</p></main>"
                ),
            )
        results, backend = self.run_fake(jobs, backend=backend, budget_s=3.0)
        for job in jobs:
            self.assertEqual(results[job.identity]["reason"], "unverified")
        self.assertEqual(backend.max_active_pages, 2)
        self.assertEqual(backend.active_pages, 0)
        self.assertEqual(backend.contexts_closed, 6)

    def test_browser_reused_across_calls_records_cold_and_warm(self) -> None:
        backend = FakeBackend(launch_delay=0.02)
        job1 = make_job(source_job_id="warm-1", url=f"https://{HOST}/jobs/detail?jobId=ext-1")
        job2 = make_job(source_job_id="warm-2", url=f"https://{HOST}/jobs/detail?jobId=ext-2")
        backend.scenarios[job1.source_url or ""] = Scenario(
            status=200,
            html=html_page(
                '<main class="job-detail"><h1>合成后端开发工程师</h1>'
                "<p>岗位职责：合成职责</p></main>"
            ),
        )
        backend.scenarios[job2.source_url or ""] = Scenario(
            status=200,
            html=html_page(
                '<main class="job-detail"><h1>合成后端开发工程师</h1>'
                "<p>岗位职责：合成职责</p></main>"
            ),
        )
        records: list[str] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record.getMessage())

        handler = Capture()
        logger = logging.getLogger("career.jobs.browser_probe")
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        try:
            first, backend = self.run_fake([job1], backend=backend)
            second, backend = self.run_fake([job2], backend=backend)
        finally:
            logger.removeHandler(handler)
        self.assertEqual(len(backend.launch_calls), 1)
        self.assertEqual(first[job1.identity]["reason"], "unverified")
        self.assertEqual(second[job2.identity]["reason"], "unverified")
        batch_records = [
            item for item in records if item.startswith("job_browser_probe_batch")
        ]
        self.assertEqual(len(batch_records), 2)
        self.assertIn("startup_kind=cold", batch_records[0])
        self.assertIn("startup_kind=warm", batch_records[1])
        self.assertIn("pages_opened=1 pages_closed=1", batch_records[0])
        self.assertIn("pages_opened=1 pages_closed=1", batch_records[1])

    def test_timeout_returns_probe_error_and_closes_context(self) -> None:
        job = make_job()
        backend = FakeBackend()
        backend.scenarios[job.source_url or ""] = Scenario(
            status=200,
            goto_delay=5.0,
            html=html_page("<main><h1>合成后端开发工程师</h1></main>"),
        )
        started = time.monotonic()
        results, backend = self.run_fake([job], backend=backend, budget_s=0.3)
        elapsed = time.monotonic() - started
        self.assertEqual(
            results[job.identity],
            {"state": "unknown", "link": "error", "reason": "probe_error"},
        )
        self.assertLess(elapsed, 1.5)
        self.assertEqual(backend.contexts_closed, 1)
        self.assertEqual(backend.active_pages, 0)

    def test_wait_timeout_on_loaded_page_returns_unverified(self) -> None:
        job = make_job()
        backend = FakeBackend()
        backend.scenarios[job.source_url or ""] = Scenario(
            status=200,
            wait_delay=5.0,
            html=html_page(
                '<main class="job-detail"><h1>合成后端开发工程师</h1></main>'
            ),
        )
        results, backend = self.run_fake([job], backend=backend, budget_s=0.5)
        self.assertEqual(
            results[job.identity],
            {"state": "unknown", "link": "reachable", "reason": "unverified"},
        )
        self.assertEqual(backend.contexts_closed, 1)

    def test_wait_context_destroyed_retries_until_closed_signal(self) -> None:
        job = make_job()
        backend = FakeBackend()
        backend.scenarios[job.source_url or ""] = Scenario(
            status=200,
            wait_error=RuntimeError("Execution context was destroyed"),
            html=html_page(
                '<div class="convoyui-empty"><p>当前职位已停止招聘</p></div>'
            ),
        )
        results, backend = self.run_fake([job], backend=backend, budget_s=0.4)
        # 模拟上下文持续销毁时不会误报错误，预算耗尽后仍按已读取页面判停招。
        self.assertEqual(
            results[job.identity],
            {"state": "closed", "link": "reachable", "reason": "page_closed"},
        )
        self.assertEqual(backend.contexts_closed, 1)

    def test_queued_targets_skipped_and_running_marked_error_at_budget(self) -> None:
        backend = FakeBackend()
        jobs = []
        for index in range(6):
            job = make_job(
                source_job_id=f"budget-{index}",
                url=f"https://{HOST}/jobs/detail?jobId=ext-{index}",
            )
            jobs.append(job)
            backend.scenarios[job.source_url or ""] = Scenario(
                status=200,
                goto_delay=3.0,
                html=html_page("<main><h1>合成后端开发工程师</h1></main>"),
            )
        started = time.monotonic()
        results, backend = self.run_fake(jobs, backend=backend, budget_s=0.35)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.5)
        reasons = [results[job.identity]["reason"] for job in jobs]
        self.assertEqual(reasons.count("probe_error"), 2)
        self.assertEqual(reasons.count("skipped"), 4)
        self.assertEqual(backend.contexts_closed, 2)
        self.assertEqual(backend.active_pages, 0)

    def test_content_and_new_page_errors_cleanup(self) -> None:
        content_job = make_job(
            source_job_id="content-error",
            url=f"https://{HOST}/jobs/detail?jobId=ext-content",
        )
        page_job = make_job(
            source_job_id="page-error",
            url=f"https://{HOST}/jobs/detail?jobId=ext-page",
        )
        backend = FakeBackend()
        backend.scenarios[content_job.source_url or ""] = Scenario(
            status=200,
            content_error=RuntimeError("page crashed"),
            html="",
        )
        results, backend = self.run_fake(
            [content_job], backend=backend, budget_s=0.4
        )
        self.assertEqual(results[content_job.identity]["reason"], "probe_error")
        self.assertEqual(backend.contexts_closed, 1)

        browser_probe._shutdown_browser_probe()
        browser_probe._MANAGER = None
        backend2 = FakeBackend()
        backend2.default_scenario = Scenario(new_page_error=RuntimeError("new page failed"))
        results2, backend2 = self.run_fake(
            [page_job], backend=backend2, budget_s=2.0
        )
        self.assertEqual(results2[page_job.identity]["reason"], "probe_error")
        self.assertEqual(backend2.contexts_closed, 1)


if __name__ == "__main__":
    unittest.main()
