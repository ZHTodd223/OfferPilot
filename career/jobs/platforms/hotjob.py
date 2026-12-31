"""大易云 Hotjob（新版 /wecruit 门户）岗位状态适配器。"""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlsplit

from career.jobs import link_probe as lp
from career.jobs import platform_probe as pp
from career.jobs.models import Job

NAME = "hotjob"
_PATH_RE = re.compile(r"^/([A-Za-z0-9_-]{1,64})/pb/posDetail\.html/?$", re.IGNORECASE)
_TENANT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_POST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_CLOSED_MSG_MARKERS = ("该职位招聘已经关闭", "职位招聘已经关闭")
_SITE_CLOSED_MARKERS = ("官网已关闭", "网站已关闭", "无法继续访问")


def _query_value(query: str, key: str) -> str | None:
    try:
        parsed = parse_qs(query, keep_blank_values=True)
    except ValueError:
        return None
    values = parsed.get(key)
    if not values:
        lowered = {k.lower(): v for k, v in parsed.items()}
        values = lowered.get(key.lower())
    if not values:
        return None
    return values[0].strip()


def _parse_path(path: str) -> str | None:
    matched = _PATH_RE.match(path)
    if not matched:
        return None
    tenant = matched.group(1)
    if not _TENANT_RE.fullmatch(tenant):
        return None
    return "SU" + tenant[2:].lower() if re.fullmatch(r"[Ss][Uu][0-9a-fA-F]{24}", tenant) else tenant


def matches(job: Job, url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if host == "hotjob.cn" or host.endswith(".hotjob.cn"):
        return True
    source_job_id = (getattr(job, "source_job_id", "") or "").lower()
    if source_job_id.startswith("hotjob"):
        return True
    return bool(_PATH_RE.match(parsed.path or "") and _query_value(parsed.query, "postId"))


def build_request(job: Job, url: str) -> pp.PlatformRequest | None:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    tenant = _parse_path(parsed.path or "")
    if tenant is None:
        # 老版 /wt/{tenant}/... 门户停招页仍渲染详情且无停招文案，明确不支持。
        return None
    post_id = _query_value(parsed.query, "postId")
    if not post_id or not _POST_ID_RE.fullmatch(post_id):
        return None
    return pp.PlatformRequest(
        url=f"https://{host}/wecruit/positionInfo/listPositionDetail/{tenant}",
        params=(
            ("iSaJAx", "isAjax"),
            ("request_locale", "zh_CN"),
            ("postId", post_id),
        ),
        accept="json",
    )


def _restricted_text(text: str) -> bool:
    normalized = lp._norm_phrase(text)
    if any(phrase in normalized for phrase in lp._RESTRICTED_PHRASES):
        return True
    try:
        doc = lp._parse_html(text)
        return bool(lp._looks_restricted(doc))
    except Exception:
        return False


def interpret_ok(
    job: Job,
    request: pp.PlatformRequest,
    outcome: pp.PlatformFetchOutcome,
) -> dict[str, str]:
    try:
        payload = json.loads(outcome.text)
    except (ValueError, TypeError):
        if _restricted_text(outcome.text):
            return lp._result("unknown", "restricted", "restricted")
        return lp._probe_error()
    if not isinstance(payload, dict):
        return lp._probe_error()

    state = payload.get("state")
    if isinstance(state, bool):
        return lp._probe_error()
    if isinstance(state, int):
        state_value = str(state)
    elif isinstance(state, str):
        state_value = state.strip()
    else:
        return lp._probe_error()

    msg = payload.get("msg")
    msg_text = msg if isinstance(msg, str) else ""

    if state_value == "1017":
        # 真实调研中 1017 是平台岗位关闭/不可用的业务码，不存在的 postId 也返回
        # 同一业务码；msg 缺失不影响目标岗位不可用的业务结论。
        normalized = lp._norm_phrase(msg_text)
        if not msg_text.strip() or any(
            lp._norm_phrase(marker) in normalized for marker in _CLOSED_MSG_MARKERS
        ):
            return lp._result("closed", "reachable", "page_closed")
        return lp._probe_error()

    if state_value == "200":
        data = payload.get("data")
        if not isinstance(data, dict) or not data:
            return lp._probe_error()
        expected_post_id = dict(request.params).get("postId", "")
        actual_post_id = data.get("postId")
        if actual_post_id in (None, ""):
            # 缺少目标岗位 ID 时无法确认业务字段属于当前岗位，只标记不可核实。
            return lp._unverified()
        if str(actual_post_id).strip() != expected_post_id:
            return lp._probe_error()
        # state=200 只是接口成功；canDelivery 必须是严格布尔 True 才是岗位级
        # 开放证据。False/缺失/字符串/数字等一律保持未核实，不推断停招。
        if data.get("canDelivery") is not True:
            return lp._unverified()
        return lp._result("open", "reachable", "source_open")

    if state_value == "500":
        normalized = lp._norm_phrase(msg_text)
        if not msg_text.strip() or any(
            lp._norm_phrase(marker) in normalized for marker in _SITE_CLOSED_MARKERS
        ):
            # 招聘官网整体关闭属于站点级状态，不能视为单个岗位停招。
            return lp._unverified()
        return lp._probe_error()

    return lp._probe_error()
