"""北森（zhiye.com / Beisen 新老门户）岗位状态适配器。"""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlsplit

from career.jobs import link_probe as lp
from career.jobs import platform_probe as pp
from career.jobs.models import Job

NAME = "beisen"
_NEW_DETAIL_PATH_RE = re.compile(r"^/[A-Za-z0-9_-]{1,64}/detail/?$")
_LEGACY_DETAIL_PATH_RE = re.compile(r"^/(?:zpdetail|job_show)/(\d{1,20})/?$")
_UNSUPPORTED_DETAIL_PATH_RE = re.compile(
    r"^/(?:socialxq|campusxq|internxq)/?$", re.IGNORECASE
)
_API_DETAIL_PATH_RE = re.compile(r"^/api/JobAd/GetJobAdInfo/?$", re.IGNORECASE)
_JOB_AD_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_LEGACY_CLOSED_PHRASE = "对不起此职位已停用"
_HTML_CLOSED_PHRASES = tuple(
    lp._norm_phrase(phrase)
    for phrase in (
        _LEGACY_CLOSED_PHRASE,
        "当前职位已停止招聘",
        "该职位已停止招聘",
        "该岗位已停止招聘",
        "职位已停止招聘",
        "岗位已停止招聘",
        "该职位已关闭",
        "该岗位已关闭",
        "职位已关闭",
        "岗位已关闭",
        "该职位已下线",
        "该岗位已下线",
        "职位已下线",
        "岗位已下线",
        "此职位已停用",
        "职位已停用",
    )
)


def _query_value(query: str, key: str) -> str | None:
    try:
        values = parse_qs(query, keep_blank_values=True).get(key)
    except ValueError:
        return None
    if not values:
        # 同时兼容大小写不同的查询键（jobAdId / jobadid）。
        lowered = {k.lower(): v for k, v in parse_qs(query, keep_blank_values=True).items()}
        values = lowered.get(key.lower())
    if not values:
        return None
    return values[0].strip()


def matches(job: Job, url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if host == "zhiye.com" or host.endswith(".zhiye.com"):
        return True
    source_job_id = (getattr(job, "source_job_id", "") or "").lower()
    if source_job_id.startswith("beisen"):
        return True
    # 白标域名：仅对可识别的北森公开链接形态生效，避免误路由到其他平台。
    path = parsed.path or ""
    if _NEW_DETAIL_PATH_RE.match(path) and _query_value(parsed.query, "jobAdId"):
        return True
    if _LEGACY_DETAIL_PATH_RE.match(path) or _UNSUPPORTED_DETAIL_PATH_RE.match(path):
        return True
    return bool(_API_DETAIL_PATH_RE.match(path))


def _build_detail_request(host: str, job_ad_id: str) -> pp.PlatformRequest | None:
    if not _JOB_AD_ID_RE.fullmatch(job_ad_id):
        return None
    return pp.PlatformRequest(
        url=f"https://{host}/api/JobAd/GetJobAdInfo",
        params=(("jobAdId", job_ad_id),),
        accept="json",
    )


def build_request(job: Job, url: str) -> pp.PlatformRequest | None:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    path = parsed.path or "/"

    if _NEW_DETAIL_PATH_RE.match(path):
        job_ad_id = _query_value(parsed.query, "jobAdId")
        if not job_ad_id:
            return None
        return _build_detail_request(host, job_ad_id)

    if _UNSUPPORTED_DETAIL_PATH_RE.match(path):
        # 该变体停招时仍渲染完整详情且无停招文案，无法可靠判断，明确标记为不支持。
        return None

    if _LEGACY_DETAIL_PATH_RE.match(path):
        return pp.PlatformRequest(
            url=f"https://{host}{path}",
            accept="html",
        )

    if _API_DETAIL_PATH_RE.match(path):
        job_ad_id = _query_value(parsed.query, "jobAdId")
        if not job_ad_id:
            return None
        return _build_detail_request(host, job_ad_id)

    return None


def _restricted_html(text: str) -> bool:
    try:
        doc = lp._parse_html(text)
    except Exception:
        return False
    try:
        return bool(lp._looks_restricted(doc))
    except Exception:
        return False


def _html_state(text: str) -> dict[str, str]:
    try:
        doc = lp._parse_html(text)
        body = lp._find_body(doc)
        visible = lp._visible_text(body)
    except Exception:
        return lp._probe_error()
    try:
        if lp._looks_restricted(doc):
            return lp._result("unknown", "restricted", "restricted")
    except Exception:
        pass
    normalized = lp._norm_phrase(visible)
    if any(phrase in normalized for phrase in _HTML_CLOSED_PHRASES):
        return lp._result("closed", "reachable", "page_closed")
    # 未识别到平台明确的停招证据时，不根据页面正常渲染推断在招。
    return lp._unverified()


def _json_restricted(text: str) -> bool:
    normalized = lp._norm_phrase(text)
    return any(phrase in normalized for phrase in lp._RESTRICTED_PHRASES)


def _interpret_api(request: pp.PlatformRequest, text: str) -> dict[str, str]:
    job_ad_id = dict(request.params).get("jobAdId", "")
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        if _restricted_html(text) or _json_restricted(text):
            return lp._result("unknown", "restricted", "restricted")
        return lp._probe_error()
    if not isinstance(payload, dict):
        return lp._probe_error()

    code = payload.get("Code")
    if isinstance(code, bool):
        return lp._probe_error()
    if isinstance(code, int):
        code_value = str(code)
    elif isinstance(code, str):
        code_value = code.strip()
    else:
        return lp._probe_error()
    if code_value != "200":
        message = payload.get("Message")
        if isinstance(message, str) and _json_restricted(message):
            return lp._result("unknown", "restricted", "restricted")
        return lp._probe_error()

    data = payload.get("Data")
    if not isinstance(data, dict):
        return lp._probe_error()

    target_ids = {
        str(value).strip().lower()
        for value in (data.get("Id"), data.get("JobAdId"))
        if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip()
    }
    if not target_ids:
        # 缺少目标 Id/JobAdId 时无法把 Data.Status 绑定到当前请求岗位，
        # 即使 Status=2 也不能直接判关闭。
        return lp._unverified()
    if job_ad_id.lower() not in target_ids:
        return lp._probe_error()

    status = data.get("Status")
    if isinstance(status, bool):
        return lp._probe_error()
    if isinstance(status, int):
        status_value = status
    elif isinstance(status, str) and status.strip().isdigit():
        status_value = int(status.strip())
    else:
        return lp._probe_error()

    if status_value == 2:
        return lp._result("closed", "reachable", "page_closed")
    if status_value == 1:
        # 只有响应明确返回且匹配目标岗位 ID 时，才允许显示“来源显示在招”。
        return lp._result("open", "reachable", "source_open")
    return lp._probe_error()


def interpret_ok(
    job: Job,
    request: pp.PlatformRequest,
    outcome: pp.PlatformFetchOutcome,
) -> dict[str, str]:
    if request.accept == "html":
        return _html_state(outcome.text)
    return _interpret_api(request, outcome.text)
