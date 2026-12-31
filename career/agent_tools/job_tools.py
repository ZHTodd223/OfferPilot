"""求职业务的三个 Agent 工具：搜索、匹配、单岗位解释。

纪律（对应 ``docs/ARCHITECTURE.md`` 契约六）：

1. 工具只做参数校验、可信对象读取、Service 调用、结果摘要与异常映射，
   **不重复实现业务逻辑**：搜索走 ``JobService``，硬条件判定走 ``MatchingService``，
   模型解释走 ``MatchExplanationService``。
2. 工具**不向模型抛异常**，一律用 ``ToolResult.status`` 表达。
3. 工具返回 ``ToolResult`` 的 dict 形式；``data`` 只放摘要，不放完整 JD、
   不放完整简历、不放任何模型可以改写后回灌的可信对象。
4. 涉及把画像发给外部模型（``explain_job_match``）时，授权只能来自应用层写入
   ``ToolSessionState.consent_for_external_model`` 的**用户实际操作**。
   模型自己编一个 ``consented=True`` 参数没有任何作用 —— 这些工具根本不接受
   这种参数。
"""
import importlib
import logging
from datetime import date
from typing import Callable

from langchain_core.tools import tool
from langchain.tools import ToolRuntime

from career.agent_tools.models import ToolReason, ToolResult, ToolStatus
from career.agent_tools.session_state import (
    DEFAULT_SESSION_STORE,
    ToolSessionState,
    ToolSessionStore,
    today,
)
from career.jobs.availability import (
    JOB_CHECK_DEFAULT,
    JOB_CHECK_ENV,
    JOB_CHECK_LOCAL,
    JOB_CHECK_OFF,
    JOB_CHECK_ONLINE,
    effective_availability,
    job_for_effective_status,
    job_check_mode,
)
from career.jobs.models import Job, JobQuery, JobSearchResult, JobSearchStatus, RecruitType
from career.jobs.service import SOURCE_LABELS, JobService
from career.matching.errors import MatchingConsentRequired, MatchingInputError
from career.matching.explanation_models import ExplanationStatus
from career.matching.explanation_service import MatchExplanationService
from career.matching.models import CriterionResult, JobMatch, MatchVerdict
from career.matching.service import MatchingService
from career.schemas import ConfirmedResume
from career.ui import valid_web_url

# 单次搜索每个来源的数量上限。JobQuery 允许到 100，但工具是给对话用的：
# 一次把 100 条岗位塞进上下文既烧 token，也会让模型无从取舍。
MAX_TOOL_LIMIT = 20
DEFAULT_TOOL_LIMIT = 10
# 摘要里每条岗位的字段长度上限，防止个别来源的异常长标题撑爆上下文。
MAX_TITLE_CHARS = 80
MAX_COMPANY_CHARS = 60
MAX_CRITERIA_ITEMS = 8
MAX_GAP_ITEMS = 8
MAX_PREFERENCE_ITEMS = 5

SEARCH_STATUS_LABELS = {
    JobSearchStatus.OK: "成功",
    JobSearchStatus.EMPTY: "无匹配岗位",
    JobSearchStatus.FAILED: "查询失败",
    JobSearchStatus.UNAVAILABLE: "当前不可用",
}

# 给模型与用户的中文展示标签；工具数据里的原始枚举（recruit_types / freshness / verdict）
# 保持不变，证据仍可逐字核对。
RECRUIT_TYPE_LABELS = {
    "intern": "实习",
    "campus": "校招",
    "social": "社招",
    "full_time": "全职",
    "part_time": "兼职",
    "other": "其他",
}
FRESHNESS_LABELS = {
    "recent": "近期仍在招聘",
    "stale": "招聘信息可能已过期",
    "not_seen": "最近一次采集未重现，可能已过期",
    "unknown": "时效未知",
}
JOB_STATUS_LABELS = {
    "listed": "来源仍登记",
    "closed": "来源已关闭",
    "expired": "来源已过期",
    "unknown": "来源未说明",
}

VERDICT_LABELS = {
    MatchVerdict.PASS: "通过",
    MatchVerdict.FAIL: "明确不符合",
    MatchVerdict.UNKNOWN: "信息不足，待核实",
}

EXPLANATION_STATUS_LABELS = {
    ExplanationStatus.OK: "分析完成",
    ExplanationStatus.NEEDS_REVIEW: "分析完成但有待核对项",
    ExplanationStatus.NOT_REQUESTED: "未进行分析",
    ExplanationStatus.FAILED: "分析失败",
}

# 应用层把会话 ID 写进 ``config.configurable`` 的这个键。它是运行上下文，
# 不是工具参数：模型没有机会改它，也就不能跨对话读取别人的岗位结果。
SESSION_CONFIG_KEY = "careerflow_session_id"

# 岗位招聘状态检测开关统一由 career.jobs.availability 读取；
# 这里保留原有常量名以兼容现有调用方与测试。
# 只展示固定状态/原因/链接标签；A、B 返回的短码之外的任何网页文本都不进入工具输出。
JOB_CHECK_STATE_LABELS = {
    "closed": "已关闭",
    "expired": "已过期",
    "open": "来源显示在招",
    "suspect": "链接异常、待核实",
    "unknown": "在招情况未核实",
}
JOB_CHECK_EXCLUDED_STATES = ("closed", "expired")
JOB_CHECK_LINK_LABELS = {
    "missing": "缺少源链接",
    "unchecked": "未检测",
    "reachable": "链接可访问",
    "broken": "链接已失效",
    "restricted": "链接受限",
    "error": "链接检测异常",
}
JOB_CHECK_REASON_LABELS = {
    "source_closed": "来源标记已关闭",
    "source_open": "来源显示开放招聘",
    "deadline_passed": "已过截止日期",
    "no_url": "缺少来源链接",
    "unverified": "未核实",
    "probe_error": "检测异常",
    "page_closed": "详情页显示已关闭",
    "http_404": "链接返回 404",
    "http_410": "链接返回 410",
    "restricted": "链接访问受限",
    "skipped": "未检测",
}


# --------------------------------------------------------------------------
# 摘要与参数处理：只做裁剪与转换，不涉及业务判定
# --------------------------------------------------------------------------


def _clip(text: object, limit: int) -> str:
    """把来源文本裁到固定长度，避免异常长字段撑爆上下文。"""
    value = "" if text is None else str(text)
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


def _runtime_session_id(runtime: ToolRuntime | None) -> str | None:
    """从运行时取应用层写入的会话 ID。"""
    config = getattr(runtime, "config", None) or {}
    configurable = config.get("configurable")
    if not isinstance(configurable, dict):
        return None
    session_id = configurable.get(SESSION_CONFIG_KEY)
    return session_id if isinstance(session_id, str) and session_id.strip() else None


def _require_session(
    runtime: ToolRuntime | None, store: ToolSessionStore, tool_name: str
) -> tuple[ToolSessionState | None, ToolResult | None]:
    """取当前对话的可信对象存储；缺失时给出明确的 unavailable。"""
    session_id = _runtime_session_id(runtime)
    if session_id is None:
        return None, ToolResult.unavailable(
            f"{tool_name} 无法确定当前对话，未执行任何操作。请在应用内重新发起本次请求。",
            reason=ToolReason.NO_SESSION_CONTEXT,
        )
    return store.for_session(session_id), None


def handoff_target_failure(state: ToolSessionState) -> ToolResult | None:
    """岗位探索交接的目标引用在执行前是否仍有效；失效时明确要求重新交接。"""
    target = state.handoff_target
    if target is None or state.handoff_target_is_current():
        return None
    return ToolResult.unavailable(
        "岗位探索交接的目标岗位快照已失效（岗位信息可能已更新）。未用旧快照执行本次分析，"
        "请回到岗位探索页重新搜索并重新交接该岗位后再试。",
        reason=ToolReason.HANDOFF_TARGET_INVALID,
        data={"job_identity": target.identity},
    )


def _confirmed_resume(
    state: ToolSessionState, tool_name: str
) -> tuple[ConfirmedResume | None, ToolResult | None]:
    """读取应用层保存的已确认画像。

    模型无法通过任何参数提供画像：``ConfirmedResume`` 只可能来自用户在本会话
    简历页面点击确认后写入的那一份。
    """
    resume = state.confirmed_resume
    if resume is None:
        return None, ToolResult.unavailable(
            f"{tool_name} 需要已确认的求职画像，但当前对话还没有。"
            "请先在简历管理页面完成结构化提取并确认画像，再重试。",
            reason=ToolReason.NO_CONFIRMED_RESUME,
        )
    if not isinstance(resume, ConfirmedResume):
        return None, ToolResult.unavailable(
            f"{tool_name} 读取到的画像类型不正确，已中止。请重新确认简历画像。",
            reason=ToolReason.NO_CONFIRMED_RESUME,
        )
    return resume, None


def _safe_url(url: str | None) -> str:
    """只返回通过现有校验的 HTTP(S) 链接，否则返回空字符串。

    复用 ``career.ui.valid_web_url``（页面展示用的是同一份判断），避免工具层
    另写一套 URL 规则。缺失、非法或非 HTTP(S) 一律留空，不猜测、不补全。
    """
    return url.strip() if valid_web_url(url) else ""


def _job_summary(job: Job) -> dict:
    """给模型看的岗位摘要：身份、名称、公司、城市、来源、状态与三类链接。

    不含 ``description`` / ``requirements``：完整 JD 不进模型上下文。
    需要正文时由用户在页面上查看，工具只提供身份与可核对的元数据。

    三种链接语义不同，**不互相顶替**：``source_url`` 是来源原始链接，
    ``detail_url`` 是平台详情页，``apply_url`` 只在来源明确给出投递入口时才有值。
    无法确认投递入口时留空字符串，不用详情页冒充。
    """
    return {
        "identity": job.identity,
        "title": _clip(job.title, MAX_TITLE_CHARS),
        "company": _clip(job.company, MAX_COMPANY_CHARS),
        "cities": list(job.cities),
        "source": job.source,
        "source_label": SOURCE_LABELS.get(job.source, job.source),
        "recruit_types": [item.value for item in job.recruit_types],
        "recruit_type_labels": [RECRUIT_TYPE_LABELS.get(item.value, item.value) for item in job.recruit_types],
        "status": job.status.value,
        "status_label": JOB_STATUS_LABELS.get(job.status.value, job.status.value),
        "freshness": job.freshness.value,
        "freshness_label": FRESHNESS_LABELS.get(job.freshness.value, job.freshness.value),
        "deadline": job.deadline.isoformat() if job.deadline else None,
        "degree_min": job.degree_min,
        "grad_year": job.grad_year,
        "source_url": _safe_url(job.source_url),
        "detail_url": _safe_url(job.detail_url),
        "apply_url": _safe_url(job.apply_url),
    }


def _source_summary(result: JobSearchResult) -> dict:
    """单个来源的查询状态。**每个来源都保留**，绝不把部分失败说成全部成功。"""
    return {
        "source": result.source,
        "source_label": SOURCE_LABELS.get(result.source, result.source),
        "status": result.status.value,
        "status_label": SEARCH_STATUS_LABELS[result.status],
        "job_count": len(result.jobs),
        "message": result.message,
    }


def _criteria_summary(criteria: list[CriterionResult]) -> list[dict]:
    return [
        {
            "kind": item.kind.value,
            "verdict": item.verdict.value,
            "verdict_label": VERDICT_LABELS[item.verdict],
            "requirement": item.requirement,
            "reason": item.reason,
        }
        for item in criteria[:MAX_CRITERIA_ITEMS]
    ]


def _match_summary(match: JobMatch) -> dict:
    """单个岗位的确定性判定摘要：硬条件、偏好差异、待核实信息。

    ``hard_pass=True`` 的含义是"未发现明确不符合的硬条件"，不是"完全匹配"。
    """
    return {
        "identity": match.job.identity,
        "title": _clip(match.job.title, MAX_TITLE_CHARS),
        "company": _clip(match.job.company, MAX_COMPANY_CHARS),
        "hard_pass": match.hard_pass,
        "hard_pass_note": (
            "未发现明确不符合的硬条件，不代表已确认满足全部招聘要求"
            if match.hard_pass
            else "存在明确不符合的硬条件"
        ),
        "criteria": _criteria_summary(match.criteria),
        "preference_mismatches": [
            {
                "kind": item.kind.value,
                "preference": item.preference,
                "actual": item.actual,
            }
            for item in match.preference_mismatches[:MAX_PREFERENCE_ITEMS]
        ],
        "gaps": list(match.gaps[:MAX_GAP_ITEMS]),
    }


def _explanation_summary(explanation) -> dict:
    """``JobMatchExplanation`` 的摘要。

    ``analysis`` 是**已经过证据校验的模型输出**，只在授权成立、状态为
    ok/needs_review 时才会存在；其余状态一律不带分析内容。
    """
    summary: dict = {
        "status": explanation.status.value,
        "status_label": EXPLANATION_STATUS_LABELS[explanation.status],
        "message": explanation.message,
        "issues": list(explanation.issues),
        "job_identity": explanation.job_identity,
        "as_of": explanation.as_of.isoformat(),
        "match": _match_summary(explanation.match),
    }
    analysis = explanation.analysis
    if analysis is not None:
        summary["analysis"] = {
            "summary": analysis.summary,
            "match_points": [
                {"kind": item.kind.value, "subject": item.subject, "claim": item.claim}
                for item in analysis.match_points
            ],
            "gaps": [
                {"kind": item.kind.value, "skill": item.skill, "note": item.note}
                for item in analysis.gaps
            ],
            "advice": [
                {"action": item.action, "rationale": item.rationale}
                for item in analysis.advice
            ],
        }
    return summary


def _parse_recruit_types(values: list[str] | None) -> list[RecruitType]:
    """把模型给的类型字符串转成枚举；无法识别的值直接报错，不静默丢弃。"""
    if values is None:
        return []
    if isinstance(values, str) or not isinstance(values, (list, tuple)):
        raise ValueError("recruit_types 必须是字符串列表")
    parsed: list[RecruitType] = []
    for value in values:
        if not isinstance(value, str):
            raise ValueError("recruit_types 必须是字符串列表")
        try:
            parsed.append(RecruitType(value.strip()))
        except ValueError:
            allowed = "、".join(item.value for item in RecruitType)
            raise ValueError(f"无法识别的招聘类型「{value}」，可选值：{allowed}") from None
    return list(dict.fromkeys(parsed))


def _parse_cities(values: list[str] | None) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str) or not isinstance(values, (list, tuple)):
        raise ValueError("cities 必须是字符串列表")
    cities: list[str] = []
    for value in values:
        if not isinstance(value, str):
            raise ValueError("cities 必须是字符串列表")
        city = value.strip()
        if not city:
            raise ValueError("cities 不能包含空字符串；不限城市请省略该参数")
        if city not in cities:
            cities.append(city)
    return cities


def _parse_limit(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("limit 必须是整数")
    if value < 1:
        raise ValueError("limit 至少为 1")
    if value > MAX_TOOL_LIMIT:
        raise ValueError(f"limit 最多为 {MAX_TOOL_LIMIT}")
    return value


def _aggregate_status(results: dict[str, JobSearchResult]) -> ToolStatus:
    """把各来源状态合成工具状态，**保留部分失败**。

    - 至少一个来源 ok：``ok``（摘要里逐源列出其余来源的失败）
    - 全部 empty：``empty``
    - 全部 failed：``failed``
    - 其余（含全部 unavailable、或失败与不可用混合）：``unavailable``
    """
    statuses = {result.status for result in results.values()}
    if JobSearchStatus.OK in statuses:
        return ToolStatus.OK
    if statuses == {JobSearchStatus.EMPTY}:
        return ToolStatus.EMPTY
    if statuses == {JobSearchStatus.FAILED}:
        return ToolStatus.FAILED
    return ToolStatus.UNAVAILABLE


def _search_message(results: dict[str, JobSearchResult]) -> str:
    """拼出"哪些来源失败/不可用"的可读说明，绝不写成"全部成功"或"没有岗位"。"""
    problems = []
    for source, result in results.items():
        if result.status in (JobSearchStatus.FAILED, JobSearchStatus.UNAVAILABLE):
            label = SOURCE_LABELS.get(source, source)
            detail = result.message or SEARCH_STATUS_LABELS[result.status]
            problems.append(f"{label} {SEARCH_STATUS_LABELS[result.status]}：{detail}")
    return "；".join(problems)


def _source_failure_reason(results: dict[str, JobSearchResult]) -> ToolReason:
    statuses = {result.status for result in results.values()}
    if statuses == {JobSearchStatus.FAILED}:
        return ToolReason.ALL_SOURCES_FAILED
    return ToolReason.ALL_SOURCES_UNAVAILABLE


# --------------------------------------------------------------------------
# 岗位招聘状态检测接入（AI-C）
# --------------------------------------------------------------------------


logger = logging.getLogger(__name__)


def _assess_job_availability(
    jobs: list[Job], *, day: date, online: bool
) -> dict[str, dict] | None:
    """调用 A 的批量判定入口；依赖缺失或异常返回 None，由调用方保留原业务。"""
    try:
        availability = importlib.import_module("career.jobs.availability")
        result = availability.assess_jobs(jobs, today=day, online=online)
    except Exception as error:
        # 记录依赖故障类别（不记录异常文本或网页内容），避免延迟导入失败被静默吞掉。
        logger.warning(
            "job_check_dependency_unavailable category=%s", type(error).__name__
        )
        return None
    if not isinstance(result, dict):
        logger.warning("job_check_dependency_unavailable category=InvalidResult")
        return None
    return result


def _job_check_entry(results: dict, identity: str) -> dict[str, str] | None:
    """按 identity 对齐单条判定结果；结构不合法时返回 None，按未核实处理。"""
    entry = results.get(identity)
    if not isinstance(entry, dict):
        return None
    state = entry.get("state")
    if state not in JOB_CHECK_STATE_LABELS:
        return None
    raw_reason = entry.get("reason")
    reason = (
        raw_reason
        if isinstance(raw_reason, str) and raw_reason in JOB_CHECK_REASON_LABELS
        else "unverified"
    )
    raw_link = entry.get("link")
    link = (
        raw_link
        if isinstance(raw_link, str) and raw_link in JOB_CHECK_LINK_LABELS
        else ""
    )
    return {"state": state, "link": link, "reason": reason}


def _unverified_entry() -> dict[str, str]:
    return {"state": "unknown", "link": "", "reason": "unverified"}


def _job_check_label(entry: dict[str, str]) -> str:
    state_label = JOB_CHECK_STATE_LABELS.get(
        entry.get("state", ""), "在招情况未核实"
    )
    reason_label = JOB_CHECK_REASON_LABELS.get(entry.get("reason", ""))
    return f"{state_label}（{reason_label}）" if reason_label else state_label


def _with_note(text: str, note: str) -> str:
    """把补充说明接到已有摘要/消息后面；没有说明时保持原文不变。"""
    if not note:
        return text
    if not text:
        return note
    return f"{text} {note}"


def _search_job_check_notes(jobs: list[Job], *, day: date) -> tuple[str, str]:
    """search_jobs 的本地状态提示：只做本地规则，绝不发起网络请求。"""
    if job_check_mode() == JOB_CHECK_OFF or not jobs:
        return "", ""
    results = _assess_job_availability(jobs, day=day, online=False)
    if results is None:
        return "岗位招聘状态本地检查暂不可用，本次未核实各岗位在招情况。", ""
    counts = {state: 0 for state in JOB_CHECK_STATE_LABELS}
    details: list[str] = []
    unverified_count = 0
    for job in jobs:
        entry = _job_check_entry(results, job.identity)
        if job_check_mode() == JOB_CHECK_ONLINE:
            effective = _job_check_entry(
                {job.identity: effective_availability(job, today=day)},
                job.identity,
            )
            if effective is not None:
                entry = effective
        if entry is None:
            unverified_count += 1
            entry = _unverified_entry()
        counts[entry["state"]] += 1
        details.append(f"{job.identity} {_job_check_label(entry)}")
    parts = [
        f"{JOB_CHECK_STATE_LABELS[state]} {counts[state]} 个"
        for state in ("closed", "expired", "open", "suspect", "unknown")
        if counts[state]
    ]
    prefix = (
        "本地招聘状态初筛（未联网核实，不代表已确认在招）："
        if job_check_mode() != JOB_CHECK_ONLINE
        else "招聘状态提示（本次搜索未联网，仅读取本地规则与有效缓存）："
    )
    summary = (
        prefix
        + "、".join(parts)
        + "。在招情况仍需核实，不代表已确认可投递。"
    )
    if unverified_count:
        summary += f" 其中 {unverified_count} 个岗位没有得到有效判定，本次未核实。"
    details_prefix = (
        "本地状态初筛：" if job_check_mode() != JOB_CHECK_ONLINE else "状态提示："
    )
    return summary, details_prefix + "；".join(details)


def _all_jobs_skipped_result(
    *,
    identities: list[str],
    missing: list[str],
    skipped: list[dict[str, str]],
    reference_day: "date",
    resume_confirmed_at: str,
) -> dict:
    """所有已找到岗位都被排除时，不调用匹配器，返回明确的空结果。"""
    excluded = "、".join(
        f"{item['identity']}（{JOB_CHECK_STATE_LABELS.get(item['state'], '已排除')}"
        f"：{JOB_CHECK_REASON_LABELS.get(item['reason'], '状态不满足')}）"
        for item in skipped
    )
    parts = ["均已关闭或已过期并被排除，未调用匹配器，未产生任何匹配结论"]
    if missing:
        parts.append(f"另有 {len(missing)} 个 identity 不在当前对话结果中")
    summary = f"请求的 {len(identities)} 个岗位中，" + "；".join(parts) + "。"
    message = f"已排除岗位：{excluded}" if excluded else ""
    if missing:
        message = _with_note(message, "未找到的 identity：" + "、".join(missing))
    data = {
        "resume_confirmed_at": resume_confirmed_at,
        "as_of": reference_day.isoformat(),
        "matches": [],
        "matched_count": 0,
        "hard_pass_count": 0,
        "hard_fail_count": 0,
        "missing_identities": missing,
        "requested_count": len(identities),
        "skipped_count": len(skipped),
        "skipped_jobs": skipped,
        "reason": ToolReason.NO_MATCHING_JOBS.value,
    }
    return ToolResult.empty(summary, data=data, message=message).as_dict()


# --------------------------------------------------------------------------
# 工具工厂
# --------------------------------------------------------------------------


def make_search_jobs_tool(
    service: JobService,
    *,
    store: ToolSessionStore = DEFAULT_SESSION_STORE,
    as_of: Callable[[], "date"] = today,
):
    """绑定 ``JobService`` 的 ``search_jobs`` 工具。

    ``service`` 与 ``store`` 由工厂注入：工具内不 new 服务、不读配置，测试可以
    换成假服务与独立存储。
    """

    @tool
    def search_jobs(
        keyword: str | None = None,
        cities: list[str] | None = None,
        recruit_types: list[str] | None = None,
        limit: int = DEFAULT_TOOL_LIMIT,
        runtime: ToolRuntime = None,
    ) -> dict:
        """按关键词、城市与招聘类型查询岗位，默认同时查询两个数据源。

        只返回岗位身份、名称、公司、城市、来源与状态摘要，不返回完整 JD。
        每个数据源的查询状态都会单独列出：某个来源失败不代表其他来源没有岗位，
        也不代表整体没有岗位。查询到的岗位会被记住，之后可以用返回的 identity
        调用 match_jobs 或 explain_job_match。
        """
        state, failure = _require_session(runtime, store, "岗位搜索")
        if failure is not None:
            return failure.as_dict()

        try:
            parsed_limit = _parse_limit(limit)
            parsed_cities = _parse_cities(cities)
            parsed_types = _parse_recruit_types(recruit_types)
            parsed_keyword = None
            if keyword is not None:
                if not isinstance(keyword, str):
                    raise ValueError("keyword 必须是字符串")
                parsed_keyword = keyword.strip() or None
            query = JobQuery(
                keyword=parsed_keyword,
                cities=parsed_cities,
                recruit_types=parsed_types,
                limit=parsed_limit,
            )
        except ValueError as exc:
            return ToolResult.failed(
                f"岗位查询参数不合法：{exc}。本次没有调用任何数据源。",
                reason=ToolReason.INVALID_ARGUMENT,
            ).as_dict()

        try:
            response = service.search(query)
        except Exception as exc:
            return ToolResult.failed(
                f"岗位查询未能发起（{type(exc).__name__}）。本次没有得到任何岗位结果。",
                reason=ToolReason.SERVICE_ERROR,
            ).as_dict()

        results = response.results
        status = _aggregate_status(results)
        sources = [_source_summary(results[source]) for source in response.sources]
        # 只有成功来源的岗位才进入会话存储；失败来源没有任何岗位可存。
        preserved_before = state.handoff_snapshot_preserved
        remembered = state.remember_jobs(response.jobs) if response.jobs else []
        preserved_count = state.handoff_snapshot_preserved - preserved_before
        # 搜索本身不发网络请求；启用检测时只用本地规则补充提示，不覆盖来源 status。
        check_summary, check_message = _search_job_check_notes(remembered, day=as_of())
        data = {
            "query": {
                "keyword": query.keyword,
                "cities": query.cities,
                "recruit_types": [item.value for item in query.recruit_types],
                "limit": query.limit,
                "sources": list(response.sources),
            },
            "sources": sources,
            "jobs": [_job_summary(job) for job in remembered],
            "job_count": len(remembered),
            "session_job_count": state.job_count,
            "dropped_job_count": state.dropped,
            "handoff_snapshot_preserved_count": preserved_count,
            "is_partial": any(
                item["status"] in (JobSearchStatus.FAILED.value, JobSearchStatus.UNAVAILABLE.value)
                for item in sources
            ),
        }
        problems = _search_message(results)

        if status is ToolStatus.OK:
            summary = (
                f"共查询 {len(sources)} 个来源，取得 {len(remembered)} 条岗位；"
                "岗位 identity 可直接用于 match_jobs 或 explain_job_match。"
            )
            if preserved_count:
                summary += (
                    " 已交接的目标岗位继续使用交接时的服务端可信快照，本次搜索没有覆盖它；"
                    "如需更新快照，请让用户回到岗位探索页重新交接。"
                )
            if data["is_partial"]:
                return ToolResult(
                    status=ToolStatus.OK,
                    summary=_with_note("部分来源未返回结果。" + summary, check_summary),
                    data={**data, "reason": ToolReason.PARTIAL_SOURCE_FAILURE.value},
                    message=_with_note(problems, check_message),
                ).as_dict()
            return ToolResult(
                status=ToolStatus.OK,
                summary=_with_note(summary, check_summary),
                data=data,
                message=check_message,
            ).as_dict()

        if status is ToolStatus.EMPTY:
            return ToolResult.empty(
                f"共查询 {len(sources)} 个来源，均未返回匹配岗位；"
                "这是查询成功但没有结果，不是来源故障。",
                data={**data, "reason": ToolReason.NO_MATCHING_JOBS.value},
            ).as_dict()

        return ToolResult(
            status=status,
            summary=f"没有取得任何岗位：{problems}",
            data={**data, "reason": _source_failure_reason(results).value},
            message=problems,
        ).as_dict()

    return search_jobs


def make_match_jobs_tool(
    matching: MatchingService,
    *,
    store: ToolSessionStore = DEFAULT_SESSION_STORE,
    as_of: Callable[[], "date"] = today,
):
    """绑定 ``MatchingService`` 的 ``match_jobs`` 工具。

    岗位身份只能来自程序维护的当前会话岗位结果：模型传的是 identity 字符串，
    工具自己从会话存储里取出真实 ``Job``。模型无法构造岗位对象，也无法指定
    使用哪份简历 —— 简历只来自应用层保存的已确认画像。

    **虽然本工具不调用模型，仍然要求授权。** 理由：它的返回会作为 ToolMessage
    进入下一轮模型上下文，而其中的 ``preference_mismatches`` 含有用户的意向城市
    与目标岗位。也就是说"确定性计算"与"个人数据外发"是两件事，后者需要授权。
    """

    @tool
    def match_jobs(job_identities: list[str] | None = None, runtime: ToolRuntime = None) -> dict:
        """对当前对话已查询到的岗位做硬条件筛选与偏好判定。

        参数是 search_jobs 返回的 identity 列表（形如 ``job_radar:12345``），
        不是岗位对象。如果本会话已从岗位探索页交接了目标岗位，可以省略
        job_identities，工具会直接使用服务端绑定的目标岗位及其可信快照（无需重新搜索）。
        只做确定性判定，不调用大模型，不返回完整 JD。
        hard_pass=True 只表示"未发现明确不符合的硬条件"，不代表完全匹配。
        需要用户已在界面上授权使用简历画像，否则返回 denied。
        """
        state, failure = _require_session(runtime, store, "岗位匹配")
        if failure is not None:
            return failure.as_dict()

        # 顺序：参数校验 → 有无画像 → 授权 → 目标有效性 → 读取并使用画像。
        # 前三步都不读画像内容，所以不会把画像信息带进未授权的返回值。
        target = state.handoff_target
        if job_identities is None:
            # 岗位探索交接：目标身份来自服务端可信上下文，不依赖模型理解提示词。
            if target is None:
                return ToolResult.failed(
                    "当前会话没有岗位探索交接的目标岗位；请传入 search_jobs 返回的岗位 identity 列表。",
                    reason=ToolReason.INVALID_ARGUMENT,
                ).as_dict()
            job_identities = [target.identity]
        if not isinstance(job_identities, (list, tuple)) or isinstance(job_identities, str):
            return ToolResult.failed(
                "job_identities 必须是岗位 identity 字符串列表。",
                reason=ToolReason.INVALID_ARGUMENT,
            ).as_dict()
        identities: list[str] = []
        for value in job_identities:
            if not isinstance(value, str) or not value.strip():
                return ToolResult.failed(
                    "job_identities 只能包含非空字符串。",
                    reason=ToolReason.INVALID_ARGUMENT,
                ).as_dict()
            identity = value.strip()
            if identity not in identities:
                identities.append(identity)
        if not identities:
            return ToolResult.failed(
                "job_identities 不能为空；请先调用 search_jobs 取得岗位 identity。",
                reason=ToolReason.INVALID_ARGUMENT,
            ).as_dict()

        resume, failure = _confirmed_resume(state, "岗位匹配")
        if failure is not None:
            return failure.as_dict()

        # 虽然本工具不调用模型，它的返回仍会进入下一轮模型上下文，
        # 其中 preference_mismatches 含用户意向城市与目标岗位，因此同样需要授权。
        if state.consent_for_external_model is not True:
            return ToolResult.denied(
                "尚未获得使用简历画像的授权，未执行岗位匹配，也未返回任何画像信息。"
                "请在对话页勾选授权后再试。",
                reason=ToolReason.CONSENT_REQUIRED,
            ).as_dict()

        if target is not None and target.identity in identities:
            target_failure = handoff_target_failure(state)
            if target_failure is not None:
                return target_failure.as_dict()

        # 逐个按身份取真实岗位。任何不存在的身份都明确报告，不做模糊匹配、
        # 不用同名岗位顶替，也不静默跳过。
        jobs: list[Job] = []
        missing: list[str] = []
        for identity in identities:
            job = state.job(identity)
            if job is None:
                missing.append(identity)
            else:
                jobs.append(job)

        if not jobs:
            return ToolResult.unavailable(
                "这些岗位 identity 不在当前对话的查询结果里，未做任何匹配。"
                "请先调用 search_jobs 取得真实岗位，再使用它返回的 identity。",
                reason=ToolReason.JOB_NOT_FOUND,
                data={"missing_identities": missing},
            ).as_dict()

        reference_day = as_of()
        mode = job_check_mode()
        kept_jobs = jobs
        skipped: list[dict[str, str]] = []
        availability_entries: dict[str, dict[str, str]] = {}
        check_summary = ""
        check_message = ""
        availability_failed = False
        if mode != JOB_CHECK_OFF:
            # 校验顺序与授权不变；只在真正调用匹配器之前做一次批量状态判定。
            assessments = _assess_job_availability(
                jobs, day=reference_day, online=(mode == JOB_CHECK_ONLINE)
            )
            if assessments is None:
                availability_failed = True
                check_summary = (
                    "岗位招聘状态检查暂不可用，本次未核实各岗位在招情况，已按原有规则完成匹配。"
                )
                assessments = {
                    job.identity: effective_availability(
                        job, today=reference_day
                    )
                    for job in jobs
                }
            kept_jobs = []
            unverified_count = 0
            for job in jobs:
                entry = _job_check_entry(assessments, job.identity)
                if entry is None:
                    unverified_count += 1
                    kept_jobs.append(job)
                elif entry["state"] in JOB_CHECK_EXCLUDED_STATES:
                    skipped.append(
                        {
                            "identity": job.identity,
                            "state": entry["state"],
                            "reason": entry["reason"],
                        }
                    )
                else:
                    availability_entries[job.identity] = entry
                    kept_jobs.append(
                        job_for_effective_status(job, entry)
                    )
            if not kept_jobs:
                return _all_jobs_skipped_result(
                    identities=identities,
                    missing=missing,
                    skipped=skipped,
                    reference_day=reference_day,
                    resume_confirmed_at=resume.confirmed_at.isoformat(),
                )
            notes = []
            if skipped:
                notes.append(
                    f"已排除 {len(skipped)} 个已关闭或已过期的岗位，未计入硬条件判定。"
                )
            if unverified_count:
                notes.append(
                    f"有 {unverified_count} 个岗位没有得到有效状态判定，本次未核实。"
                )
            notes.append(
                "招聘状态未核实（仅依据来源状态、截止日期或链接结果初筛），"
                "硬条件通过不代表确认在招。"
            )
            check_summary = " ".join(notes)
            if availability_failed:
                check_summary = (
                    "岗位招聘状态检查暂不可用，本次未核实各岗位在招情况；"
                    + check_summary
                )
            if skipped:
                check_message = "已排除岗位：" + "、".join(
                    f"{item['identity']}（{JOB_CHECK_STATE_LABELS[item['state']]}）"
                    for item in skipped
                )

        try:
            batch = matching.match(resume, kept_jobs, as_of=reference_day)
        except Exception as exc:
            return ToolResult.failed(
                f"岗位匹配未能完成（{type(exc).__name__}）。未产生任何匹配结论。",
                reason=ToolReason.SERVICE_ERROR,
            ).as_dict()

        matches = []
        for match in batch.matches:
            summary = _match_summary(match)
            entry = availability_entries.get(match.job.identity)
            if entry is not None:
                summary["availability"] = dict(entry)
            matches.append(summary)
        failed_count = sum(1 for item in matches if not item["hard_pass"])
        passed_count = len(matches) - failed_count
        data = {
            "resume_confirmed_at": batch.resume_confirmed_at.isoformat(),
            "as_of": reference_day.isoformat(),
            "matches": matches,
            "matched_count": len(matches),
            "hard_pass_count": passed_count,
            "hard_fail_count": failed_count,
            "missing_identities": missing,
            "requested_count": len(identities),
        }
        if mode != JOB_CHECK_OFF:
            data["skipped_count"] = len(skipped)
            data["skipped_jobs"] = skipped

        summary = (
            f"已对 {len(matches)} 个岗位完成确定性匹配："
            f"{passed_count} 个未发现明确不符合的硬条件，"
            f"{failed_count} 个存在明确不符合的硬条件。"
            "该结论不含模型判断，也不代表完全匹配。"
        )
        message = ""
        if missing:
            summary = f"有 {len(missing)} 个岗位 identity 不在当前对话结果中，已跳过。" + summary
            message = "未找到的 identity：" + "、".join(missing)
            data["reason"] = ToolReason.JOB_NOT_FOUND.value
        summary = _with_note(summary, check_summary)
        message = _with_note(message, check_message)
        return ToolResult(
            status=ToolStatus.OK, summary=summary, data=data, message=message
        ).as_dict()

    return match_jobs


def make_explain_job_match_tool(
    explanation: MatchExplanationService,
    *,
    store: ToolSessionStore = DEFAULT_SESSION_STORE,
    as_of: Callable[[], "date"] = today,
):
    """绑定 ``MatchExplanationService`` 的 ``explain_job_match`` 工具。

    授权门有两层：``MatchExplanationService`` 自己会在 ``get_chat_model()`` 之前
    检查 ``consented``；工具这里做的是"把应用层的用户授权翻译成服务参数"——
    **模型无法提供 consented 参数**，这个工具没有这样的入参。
    """

    @tool
    def explain_job_match(job_identity: str | None = None, runtime: ToolRuntime = None) -> dict:
        """对当前对话中的一个岗位做 AI 匹配解释与技能差距分析。

        参数是 search_jobs 返回的单个 identity。如果本会话已从岗位探索页交接了
        目标岗位，可以省略 job_identity，工具会直接使用服务端绑定的目标岗位
        及其可信快照（无需重新搜索）。会把简历画像与岗位内容发送给外部模型，
        因此必须先由用户在界面上明确授权；未授权时返回 denied 且不调用模型、
        不返回画像信息。存在明确不符合的硬条件时默认不分析。
        """
        state, failure = _require_session(runtime, store, "AI 匹配解释")
        if failure is not None:
            return failure.as_dict()

        # 顺序：参数校验 → 有无画像 → 授权 → 目标有效性 → 读取并使用画像。
        # 前三步都不读画像内容，因此未授权时返回值里没有任何画像信息。
        if job_identity is None:
            target = state.handoff_target
            if target is None:
                return ToolResult.failed(
                    "job_identity 必须是非空字符串，来自 search_jobs 的返回结果。",
                    reason=ToolReason.INVALID_ARGUMENT,
                ).as_dict()
            identity = target.identity
        else:
            if not isinstance(job_identity, str) or not job_identity.strip():
                return ToolResult.failed(
                    "job_identity 必须是非空字符串，来自 search_jobs 的返回结果。",
                    reason=ToolReason.INVALID_ARGUMENT,
                ).as_dict()
            identity = job_identity.strip()

        resume, failure = _confirmed_resume(state, "AI 匹配解释")
        if failure is not None:
            return failure.as_dict()

        # 授权只认应用层写入的状态。模型给的任何"同意"都不算数 ——
        # 这个工具根本没有 consented 参数。
        if state.consent_for_external_model is not True:
            return ToolResult.denied(
                "尚未获得把简历画像与岗位数据发送给外部模型的授权，未调用模型，"
                "也未返回任何画像信息。请在对话页勾选授权后再试。",
                reason=ToolReason.CONSENT_REQUIRED,
            ).as_dict()

        if state.handoff_target is not None and identity == state.handoff_target.identity:
            target_failure = handoff_target_failure(state)
            if target_failure is not None:
                return target_failure.as_dict()

        job = state.job(identity)
        if job is None:
            return ToolResult.unavailable(
                f"岗位 {identity} 不在当前对话的查询结果里，未调用任何模型。"
                "请先调用 search_jobs 取得真实岗位。",
                reason=ToolReason.JOB_NOT_FOUND,
                data={"job_identity": identity},
            ).as_dict()

        day = as_of()
        mode = job_check_mode()
        check_note = ""
        explanation_job = job
        availability_failed = False
        if mode != JOB_CHECK_OFF:
            # 在真正调用解释服务（可能触发模型请求）之前先核实选定岗位的招聘状态。
            assessments = _assess_job_availability(
                [job], day=day, online=(mode == JOB_CHECK_ONLINE)
            )
            if assessments is None:
                availability_failed = True
                check_note = "岗位招聘状态检查暂不可用，本次未核实该岗位在招情况。"
                assessments = {
                    job.identity: effective_availability(job, today=day)
                }
            entry = _job_check_entry(assessments, job.identity)
            if entry is None:
                check_note = (
                    "该岗位没有得到有效状态判定，本次未核实是否仍在招，"
                    "在招情况待核实。"
                )
            elif entry["state"] in JOB_CHECK_EXCLUDED_STATES:
                label = _job_check_label(entry)
                return ToolResult.empty(
                    f"该岗位{label}，已停止 AI 匹配解释，未调用模型。",
                    data={
                        "job_identity": identity,
                        "availability": {
                            "state": entry["state"],
                            "link": entry["link"],
                            "reason": entry["reason"],
                        },
                        "reason": ToolReason.EXPLANATION_NOT_REQUESTED.value,
                    },
                    message=f"该岗位{label}，未调用解释模型，也未产生任何分析结论。",
                ).as_dict()
            else:
                explanation_job = job_for_effective_status(job, entry)
                if not availability_failed:
                    check_note = (
                        f"岗位状态提示：{_job_check_label(entry)}；"
                        "在招情况待核实，本次分析不代表已确认在招。"
                    )

        try:
            result = explanation.explain(
                resume, explanation_job, as_of=day, consented=True
            )
        except MatchingConsentRequired:
            # 服务层自己又拦了一次：说明两层之间授权不一致，如实报告。
            return ToolResult.denied(
                "服务层未确认授权，未调用模型。请在对话页重新确认授权。",
                reason=ToolReason.CONSENT_REQUIRED,
            ).as_dict()
        except MatchingInputError as exc:
            return ToolResult.unavailable(
                f"AI 匹配解释的输入不满足要求，未调用模型：{exc}",
                reason=ToolReason.NO_CONFIRMED_RESUME,
            ).as_dict()
        except Exception as exc:
            return ToolResult.failed(
                f"AI 匹配解释未能完成（{type(exc).__name__}）。确定性匹配结果未受影响。",
                reason=ToolReason.SERVICE_ERROR,
            ).as_dict()

        data = _explanation_summary(result)
        status_label = EXPLANATION_STATUS_LABELS[result.status]

        if result.status is ExplanationStatus.FAILED:
            detail = "；".join(result.issues[:3]) if result.issues else result.message
            return ToolResult.failed(
                _with_note(
                    f"AI 匹配解释未展示结论：{detail}。"
                    "这是事实依据校验的正常拦截，未伪造解释；确定性规则匹配结果未改变。",
                    check_note,
                ),
                reason=ToolReason.EXPLANATION_FAILED,
                data=data,
            ).as_dict()
        if result.status is ExplanationStatus.NOT_REQUESTED:
            return ToolResult.empty(
                _with_note(f"该岗位未进行 AI 分析：{result.message}", check_note),
                data={**data, "reason": ToolReason.EXPLANATION_NOT_REQUESTED.value},
                message=_with_note(result.message, check_note),
            ).as_dict()

        return ToolResult(
            status=ToolStatus.OK,
            summary=_with_note(
                f"已完成该岗位的 AI 匹配解释（{status_label}）。"
                "解释不改变硬条件判定，也不代表完全匹配，请核对证据与待核实项。",
                check_note,
            ),
            data=data,
            message=_with_note(result.message, check_note),
        ).as_dict()

    return explain_job_match


__all__ = [
    "DEFAULT_TOOL_LIMIT",
    "MAX_TOOL_LIMIT",
    "SESSION_CONFIG_KEY",
    "make_explain_job_match_tool",
    "make_match_jobs_tool",
    "make_search_jobs_tool",
]
