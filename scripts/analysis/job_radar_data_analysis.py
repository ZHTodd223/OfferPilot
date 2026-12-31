#!/usr/bin/env python3
"""Job Radar 本地快照只读数据质量分析脚本。

只读访问当前活动快照（复用官方 local.snapshot 读租约与只读 SQLite 连接），
不联网、不修改数据库或生产代码。输出统计摘要、域名覆盖率、推荐精确主机名
清单与供 AI-B 使用的真实分层测试样本。
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qsl, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from career.jobs.job_radar import official_jobradar_environment, resolve_jobradar_home
from jobradar import local
from jobradar.source_catalog import catalog as load_source_catalog

SHANGHAI_TZ = timezone(timedelta(hours=8))
KB = 1024
MB = 1024 * 1024
REQUIRED_JOB_COLUMNS = {
    "id", "company_id", "source_id", "source_job_id", "url", "title",
    "recruit_type", "grad_year", "batch", "cities", "degree_min",
    "department", "first_seen", "last_seen", "closed_at", "miss_count",
    "apply_end", "publish_at",
}
LISTED_AVAILABILITY = ("observed_recently", "unconfirmed_stale", "unconfirmed_not_seen")
FRESHNESS_MAP = {
    "observed_recently": "recent",
    "unconfirmed_stale": "stale",
    "unconfirmed_not_seen": "not_seen",
}
DAY_WINDOWS = (1, 3, 7, 15, 30)

SENSITIVE_QUERY_RE = re.compile(
    r"(token|secret|passw|session|auth|signature|jwt|api[_-]?key|access[_-]?key|credential|ticket)",
    re.I,
)
HOST_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

DETAIL_PATH_RE = re.compile(
    r"(?:/|^)(?:detail|jobdetail|job-detail|job_detail|jobdesc|job_show|jobshow|posdetail|post_detail|zpdetail|position/detail)(?:/|\.|$)",
    re.I,
)
DETAIL_ID_PATH_RE = re.compile(
    r"/(?:position|positions|job|jobs|post|posting|postings|zp|zw|intern)/"
    r"(?:[^/?#]+/)*"
    r"(?:\d{2,}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|inn_[A-Za-z0-9]+)"
    r"(?:/|$)"
)
DETAIL_WORKDAY_PATH_RE = re.compile(r"/job/[^/]+/[^/]+/?$", re.I)
DETAIL_TWONUMS_RE = re.compile(r"/\d{2,}/\d{6,}/?$")
NOTICE_PATH_RE = re.compile(r"(?:notice|announcement|gonggao|tzgg|news|article|bulletin)", re.I)
LISTING_PATH_RE = re.compile(
    r"(?:position|positions|job|jobs|search|list|campus|social|intern|trainee|recruit|recruitment|join|opportunities|openings|vacancies)",
    re.I,
)
HOMEPAGE_PATHS = {
    "", "/", "/index", "/index.html", "/index.htm", "/home", "/join", "/join/",
    "/join-us", "/join-us/", "/jobs", "/careers",
}
STRONG_DETAIL_QUERY_KEYS = {
    "jobadid", "postid", "post_id", "positionid", "position_id", "jobid", "job_id",
    "jobunionid", "requisitionid", "jobreqid", "jobrequisitionid", "postingid", "posting_id",
}
CEC_POSITION_RE = re.compile(r"https://campus\.cec\.com\.cn/position/\d+")
CEC_LISTING_RE = re.compile(r"https://campus\.cec\.com\.cn/position\?positionType=[01]")


@dataclass(slots=True)
class JobRecord:
    job_id: str
    source_id: str
    url: str
    host: str
    title: str
    company: str
    recruit_type: str
    apply_end: str | None
    publish_at: str | None
    grad_year: int | None
    degree_min: str | None
    department: str | None
    batch: str | None
    category: str | None
    subcategory: str | None
    cities_json: str
    first_seen: str | None
    last_seen: str | None
    closed_at: str | None
    miss_count: int
    adapter: str
    source_kind: str
    record_kind: str
    enabled: bool | None
    availability: str
    status: str
    freshness: str
    is_closed: bool
    is_expired: bool
    is_open: bool
    age_days: float | None
    url_scope: str
    url_type: str
    platform_key: str
    platform_basis: str
    sensitive_url: bool
    probe_shape_ok: bool


def parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def utc_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def local_iso(value: datetime) -> str:
    return value.astimezone(SHANGHAI_TZ).isoformat(timespec="seconds")


def ratio(part: int, total: int) -> float:
    return round(part / total, 6) if total else 0.0


def parse_url(raw: str) -> dict[str, Any]:
    """与 career.jobs.job_radar._http_url 一致的 URL 合法性判断，并补充分析信息。"""
    result: dict[str, Any] = {
        "bucket": "empty",
        "host": "",
        "scheme": "",
        "parsed": None,
        "sensitive_params": [],
        "has_credentials": False,
        "nondefault_port": False,
        "probe_shape_ok": False,
    }
    if not isinstance(raw, str) or not raw.strip():
        return result
    text = raw.strip()
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError:
        result["bucket"] = "invalid"
        return result
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host or any(ch.isspace() for ch in text):
        result["bucket"] = "invalid"
        return result
    query_keys = [k for k, _ in parse_qsl(parsed.query, keep_blank_values=True)]
    if parsed.fragment and "?" in parsed.fragment:
        query_keys.extend(k for k, _ in parse_qsl(parsed.fragment.split("?", 1)[1], keep_blank_values=True))
    sensitive = sorted({k for k in query_keys if SENSITIVE_QUERY_RE.search(k)})
    labels = host.split(".")
    valid_hostname = (
        bool(host)
        and len(host) <= 253
        and not host.endswith(".")
        and ":" not in host
        and "%" not in host
        and host != "localhost"
        and not host.endswith(".localhost")
        and not host.replace(".", "").isdigit()
        and all(HOST_LABEL_RE.fullmatch(label) for label in labels)
    )
    result.update(
        bucket=scheme,
        host=host,
        scheme=scheme,
        parsed=parsed,
        sensitive_params=sensitive,
        has_credentials=parsed.username is not None or parsed.password is not None,
        nondefault_port=port not in (None, 443),
        probe_shape_ok=(
            scheme == "https"
            and valid_hostname
            and parsed.username is None
            and parsed.password is None
            and port in (None, 443)
        ),
    )
    return result


def official_url_scope(url: str, source_id: str, info: dict[str, Any]) -> str:
    """复用 jobradar.core.queries._annotate_url 的本地范围标注规则。"""
    cec_listing = source_id == "jsonportal-cec" and bool(
        CEC_POSITION_RE.fullmatch(url or "") or CEC_LISTING_RE.fullmatch(url or "")
    )
    if info.get("adapter") == "netease" or cec_listing:
        return "project_listing"
    if info.get("record_kind") == "recruitment_notice":
        return "source_notice"
    return "unknown"


def classify_url_type(parsed, url_scope: str) -> str:
    """基于官方范围标注 + URL 结构启发式分类；无法识别时返回 unknown。"""
    if url_scope == "source_notice":
        return "notice_like"
    if url_scope == "project_listing":
        return "project_listing"
    if parsed is None:
        return "unknown"
    raw_path = parsed.path or "/"
    fragment = parsed.fragment or ""
    fragment_route = ""
    fragment_query = ""
    if fragment:
        frag_path, _, rest = fragment.partition("?")
        fragment_query = rest
        if frag_path:
            fragment_route = frag_path if frag_path.startswith("/") else "/" + frag_path
    if raw_path in ("", "/") and fragment_route:
        route = fragment_route
        query_text = parsed.query + ("&" + fragment_query if parsed.query and fragment_query else fragment_query)
    else:
        route = raw_path or "/"
        query_text = parsed.query
    route_lower = route.lower()
    query_keys = {k.lower() for k, _ in parse_qsl(query_text, keep_blank_values=True)}
    unquoted_route = unquote(route)
    if (
        DETAIL_PATH_RE.search(route_lower)
        or DETAIL_ID_PATH_RE.search(route)
        or DETAIL_WORKDAY_PATH_RE.search(route)
        or ("/工作/" in unquoted_route and DETAIL_TWONUMS_RE.search(unquoted_route))
    ):
        return "detail_like"
    if query_keys & STRONG_DETAIL_QUERY_KEYS:
        return "detail_like"
    if NOTICE_PATH_RE.search(route):
        return "notice_like"
    normalized_route = route_lower.rstrip("/") or "/"
    if route in ("", "/") or normalized_route in HOMEPAGE_PATHS:
        return "homepage_like"
    if LISTING_PATH_RE.search(route):
        return "listing_like"
    return "unknown"


def classify_platform(host: str, source_id: str, info: dict[str, Any]) -> tuple[str, str]:
    """返回 (平台键, 判定依据)。依据来自官方 adapter 配置或明确域名后缀。"""
    adapter = info.get("adapter", "unknown")
    record_kind = info.get("record_kind", "unknown")
    if adapter == "feishu_atsx" or host == "jobs.feishu.cn" or host.endswith(".jobs.feishu.cn"):
        return "feishu_atsx", "catalog adapter=feishu_atsx / 域名后缀 .jobs.feishu.cn"
    if adapter in {"beisen", "beisen_legacy"} or host == "zhiye.com" or host.endswith(".zhiye.com"):
        return "beisen", "catalog adapter=beisen/beisen_legacy / 域名后缀 .zhiye.com"
    if adapter in {"hotjob", "hotjob_legacy"} or host == "hotjob.cn" or host.endswith(".hotjob.cn"):
        return "hotjob_dayee", "catalog adapter=hotjob/hotjob_legacy（大易云）/ 域名后缀 .hotjob.cn"
    if adapter == "workday" or host.endswith(".myworkdayjobs.com"):
        return "workday", "catalog adapter=workday / 域名后缀 .myworkdayjobs.com"
    if adapter == "tupu360" or host == "careersite.tupu360.com":
        return "tupu360", "catalog adapter=tupu360 / 域名 careersite.tupu360.com"
    if adapter == "shixiseng" or host == "www.shixiseng.com":
        return "shixiseng", "catalog adapter=shixiseng（实习僧，聚合）/ 域名 www.shixiseng.com"
    if adapter == "yunjiuye" or host.endswith(".bysjy.com.cn"):
        return "yunjiuye", "catalog adapter=yunjiuye / 域名后缀 .bysjy.com.cn"
    if adapter in {"campus", "jysd"} or record_kind == "recruitment_notice":
        return "campus_notice", "catalog adapter=campus/jysd 或 record_kind=recruitment_notice"
    if "moka" in host or "mokahr" in host or "moka" in adapter:
        return "moka", "域名/适配器含 moka"
    if adapter not in {"unknown", None}:
        return f"adapter:{adapter}", f"catalog adapter={adapter}"
    return "unknown", "catalog 未登记且域名规则未命中"


PLATFORM_LABELS = {
    "feishu_atsx": "飞书招聘（Feishu ATS）",
    "beisen": "北森（Beisen）",
    "hotjob_dayee": "大易云 hotjob（Dayee Cloud）",
    "workday": "Workday",
    "tupu360": "tupu360 招聘系统",
    "shixiseng": "实习僧 Shixiseng（聚合）",
    "yunjiuye": "云就业 bysjy",
    "campus_notice": "高校就业网/招聘公告（campus/jysd）",
    "moka": "Moka",
    "unknown": "unknown（未识别）",
}


def derive_availability(
    row: dict[str, Any],
    *,
    clock: datetime,
    today_text: str,
    last_ok: dict[str, datetime],
    enabled: bool | None,
) -> str:
    """与 jobradar.core.queries._source_annotations 一致的 availability 公式。"""
    stamp = last_ok.get(row["source_id"])
    observed = parse_ts(row["last_seen"])
    source_age_h = max(0.0, (clock - stamp).total_seconds() / 3600) if stamp else None
    job_age_h = max(0.0, (clock - observed).total_seconds() / 3600) if observed else None
    stale = source_age_h is None or source_age_h > 48
    job_stale = job_age_h is None or job_age_h > 48
    not_seen = bool(stamp and observed and observed < stamp)
    if row["closed_at"]:
        return "closed"
    if row["apply_end"] and row["apply_end"] < today_text:
        return "expired"
    if enabled is False:
        return "unconfirmed_disabled"
    if not_seen:
        return "unconfirmed_not_seen"
    if stale or job_stale:
        return "unconfirmed_stale"
    return "observed_recently"


def status_from_availability(row: dict[str, Any], availability: str) -> str:
    if row["closed_at"] or availability == "closed":
        return "closed"
    if availability == "expired":
        return "expired"
    if availability in LISTED_AVAILABILITY:
        return "listed"
    return "unknown"


def freshness_from_availability(availability: str, last_seen: str | None) -> str:
    if last_seen and availability:
        return FRESHNESS_MAP.get(availability, "unknown")
    return "unknown"


def is_url_safe_for_sample(parsed_info: dict[str, Any], raw_url: str) -> bool:
    if parsed_info["bucket"] != "https" or not parsed_info["host"]:
        return False
    if parsed_info["sensitive_params"] or parsed_info["has_credentials"] or parsed_info["nondefault_port"]:
        return False
    return parsed_info["probe_shape_ok"]


def build_records(
    conn: sqlite3.Connection,
    *,
    catalog: dict[str, dict[str, Any]],
    clock: datetime,
    today_text: str,
    last_ok: dict[str, datetime],
) -> tuple[list[JobRecord], dict[str, int]]:
    sql = """
        SELECT j.id, j.source_id, j.source_job_id, j.url, j.title, c.name AS company,
               j.recruit_type, j.apply_end, j.publish_at, j.grad_year, j.degree_min,
               j.department, j.batch, j.category, j.subcategory, j.cities,
               j.first_seen, j.last_seen, j.closed_at, j.miss_count
        FROM job j JOIN company c ON c.id = j.company_id
        ORDER BY j.id
    """
    records: list[JobRecord] = []
    url_shape_counters: dict[str, int] = Counter()
    for row in conn.execute(sql):
        data = dict(row)
        info = catalog.get(data["source_id"], {})
        adapter = info.get("adapter", "unknown")
        source_kind = info.get("source_kind", "unknown")
        record_kind = info.get("record_kind", "unknown")
        enabled = info.get("enabled")
        parsed_info = parse_url(data["url"])
        url_shape_counters[parsed_info["bucket"]] += 1
        scope = official_url_scope(data["url"], data["source_id"], info)
        url_type = classify_url_type(parsed_info["parsed"], scope)
        platform_key, platform_basis = classify_platform(parsed_info["host"], data["source_id"], info)
        availability = derive_availability(
            data, clock=clock, today_text=today_text, last_ok=last_ok, enabled=enabled,
        )
        status = status_from_availability(data, availability)
        last_seen_ts = parse_ts(data["last_seen"])
        age_days = max(0.0, (clock - last_seen_ts).total_seconds() / 86400) if last_seen_ts else None
        is_closed = bool(data["closed_at"])
        is_expired = (not is_closed) and bool(data["apply_end"] and data["apply_end"] < today_text)
        records.append(
            JobRecord(
                job_id=data["id"],
                source_id=data["source_id"],
                url=data["url"],
                host=parsed_info["host"],
                title=data["title"],
                company=data["company"],
                recruit_type=data["recruit_type"],
                apply_end=data["apply_end"],
                publish_at=data["publish_at"],
                grad_year=data["grad_year"],
                degree_min=data["degree_min"],
                department=data["department"],
                batch=data["batch"],
                category=data["category"],
                subcategory=data["subcategory"],
                cities_json=data["cities"],
                first_seen=data["first_seen"],
                last_seen=data["last_seen"],
                closed_at=data["closed_at"],
                miss_count=data["miss_count"] or 0,
                adapter=adapter,
                source_kind=source_kind,
                record_kind=record_kind,
                enabled=enabled,
                availability=availability,
                status=status,
                freshness=freshness_from_availability(availability, data["last_seen"]),
                is_closed=is_closed,
                is_expired=is_expired,
                is_open=not is_closed and not is_expired,
                age_days=age_days,
                url_scope=scope,
                url_type=url_type,
                platform_key=platform_key,
                platform_basis=platform_basis,
                sensitive_url=bool(parsed_info["sensitive_params"] or parsed_info["has_credentials"]),
                probe_shape_ok=parsed_info["probe_shape_ok"],
            )
        )
    return records, dict(url_shape_counters)


def file_metadata(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"exists": False}
    stat = path.stat()
    return {
        "exists": True,
        "size_bytes": stat.st_size,
        "size_mb": round(stat.st_size / MB, 2),
        "mtime_utc": utc_iso(datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)),
    }


def read_json_if_exists(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def table_columns(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    return [
        {"name": row["name"], "type": row["type"], "nullable": not bool(row["notnull"]), "pk": bool(row["pk"])}
        for row in conn.execute(f"PRAGMA table_info({table})")
    ]


def distribution(counter: Counter) -> list[dict[str, Any]]:
    return [
        {"value": key, "count": count, "ratio": ratio(count, sum(counter.values()))}
        for key, count in sorted(counter.items(), key=lambda item: (-item[1], str(item[0])))
    ]


def hamilton_allocation(weights: dict[str, int], total: int, minimum: int = 1) -> dict[str, int]:
    """按权重分配给每个 key 至少 minimum 的整数名额，确定且可重复。"""
    keys = list(weights)
    if not keys or total <= 0:
        return {}
    base = {key: min(minimum, total // len(keys)) for key in keys}
    remaining = total - sum(base.values())
    if remaining <= 0:
        return base
    total_weight = sum(weights.values()) or len(weights)
    quotas = {key: remaining * (weights.get(key, 1) / total_weight) for key in keys}
    allocation = {key: base[key] + math.floor(quotas[key]) for key in keys}
    leftover = total - sum(allocation.values())
    for key in sorted(keys, key=lambda k: (-(quotas[k] - math.floor(quotas[k])), k))[:leftover]:
        allocation[key] += 1
    return allocation


def sample_records(
    records: list[JobRecord],
    *,
    top_domains: list[str],
    long_tail_domains: list[str],
    shared_groups: dict[str, list[JobRecord]],
    rng: random.Random,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    open_records = [r for r in records if r.is_open and is_url_safe_record(r)]
    used: set[str] = set()
    selected: list[dict[str, Any]] = []
    by_domain: dict[str, list[JobRecord]] = defaultdict(list)
    for record in open_records:
        by_domain[record.host].append(record)

    def add(record: JobRecord, stratum: str, **extra: Any) -> None:
        assert record.job_id not in used
        used.add(record.job_id)
        selected.append(sample_payload(record, stratum=stratum, **extra))

    # 1. 主要域名：TOP20 域名共 100 条，每个域名至少 2 条，其余按岗位数比例分配。
    top20 = top_domains[:20]
    main_weights = {host: len(by_domain.get(host, [])) for host in top20}
    main_alloc = hamilton_allocation(main_weights, 100, minimum=2)
    for host in top20:
        count = min(main_alloc.get(host, 0), len(by_domain.get(host, [])))
        candidates = sorted(by_domain.get(host, []), key=lambda r: r.job_id)
        for record in rng.sample(candidates, count):
            add(record, "main_domain", domain_rank=top_domains.index(host) + 1)

    # 2. 长尾域名：TOP50 之外 30 条，优先每条来自不同域名。
    long_tail_by_domain = {host: by_domain.get(host, []) for host in long_tail_domains}
    available_long_tail = sorted(
        host for host, items in long_tail_by_domain.items()
        if any(r.job_id not in used for r in items)
    )
    chosen_long_tail = rng.sample(available_long_tail, min(30, len(available_long_tail)))
    for host in chosen_long_tail:
        candidates = sorted(
            [r for r in long_tail_by_domain[host] if r.job_id not in used], key=lambda r: r.job_id
        )
        if candidates:
            add(rng.choice(candidates), "long_tail_domain")

    # 3. 最近采集：距快照 data_as_of 不超过 1 天，20 条。
    recent = sorted(
        [r for r in open_records if r.job_id not in used and r.age_days is not None and r.age_days <= 1.0],
        key=lambda r: (-(parse_ts(r.last_seen) or datetime.min.replace(tzinfo=timezone.utc)).timestamp(), r.job_id),
    )
    for record in rng.sample(recent, min(20, len(recent))):
        add(record, "recent_1d")

    # 4. 长期未更新或连续缺失：10 条 miss_count>=2 + 10 条 last_seen >= 30 天。
    missing_candidates = sorted(
        [r for r in open_records if r.job_id not in used and r.miss_count >= 2],
        key=lambda r: (-r.miss_count, -(r.age_days or 0), r.job_id),
    )
    for record in rng.sample(missing_candidates, min(10, len(missing_candidates))):
        add(record, "stale_or_missing", selection_reason="miss_count_ge_2")
    old_candidates = sorted(
        [r for r in open_records if r.job_id not in used and r.age_days is not None and r.age_days >= 30],
        key=lambda r: (-(r.age_days or 0), r.job_id),
    )
    for record in rng.sample(old_candidates, min(10, len(old_candidates))):
        add(record, "stale_or_missing", selection_reason="last_seen_ge_30d")

    # 5. 历史关闭或过期：10 条 closed + 10 条 expired。
    closed_candidates = sorted(
        [r for r in records if r.is_closed and is_url_safe_record(r) and r.job_id not in used],
        key=lambda r: r.job_id,
    )
    for record in rng.sample(closed_candidates, min(10, len(closed_candidates))):
        add(record, "historical_closed_or_expired", selection_reason="closed")
    expired_candidates = sorted(
        [r for r in records if r.is_expired and is_url_safe_record(r) and r.job_id not in used],
        key=lambda r: r.job_id,
    )
    for record in rng.sample(expired_candidates, min(10, len(expired_candidates))):
        add(record, "historical_closed_or_expired", selection_reason="expired")

    # 6. 特殊岗位：共用链接（5 个共享组 × 2 条，共 10 条）；无链接岗位当前为 0。
    group_choices = sorted(
        (
            (url, group)
            for url, group in shared_groups.items()
            if len([r for r in group if r.job_id not in used and is_url_safe_record(r)]) >= 2
        ),
        key=lambda item: (-len(item[1]), item[0]),
    )
    picked_groups = 0
    for url, group in group_choices:
        if picked_groups >= 5:
            break
        candidates = sorted(
            [r for r in group if r.job_id not in used and is_url_safe_record(r)], key=lambda r: r.job_id
        )
        if len(candidates) < 2:
            continue
        for record in candidates[:2]:
            add(
                record, "shared_or_no_url",
                selection_reason="shared_url",
                shared_url_group_size=len(group),
            )
        picked_groups += 1
    special_count = sum(1 for item in selected if item["stratum"] == "shared_or_no_url")
    no_url_candidates = sorted(
        [r for r in records if not r.url.strip() and r.job_id not in used],
        key=lambda r: r.job_id,
    )
    for record in no_url_candidates[: max(0, 10 - special_count)]:
        add(record, "shared_or_no_url", selection_reason="no_url")

    # 若某层数量不足，用未使用的 open 岗位补足到 200，并记录补位。
    if len(selected) < 200:
        fill_candidates = sorted(
            [r for r in open_records if r.job_id not in used], key=lambda r: r.job_id
        )
        for record in rng.sample(fill_candidates, min(200 - len(selected), len(fill_candidates))):
            add(record, "fallback_fill")

    strata_counts = Counter(item["stratum"] for item in selected)
    return selected, {
        "count": len(selected),
        "unique_job_ids": len({item["source_job_id"] for item in selected}),
        "strata_counts": dict(sorted(strata_counts.items())),
    }


def is_url_safe_record(record: JobRecord) -> bool:
    return record.probe_shape_ok and not record.sensitive_url


def sample_payload(record: JobRecord, *, stratum: str, **extra: Any) -> dict[str, Any]:
    try:
        cities = json.loads(record.cities_json)
    except (ValueError, TypeError):
        cities = []
    payload: dict[str, Any] = {
        "source": "job_radar",
        "source_job_id": record.job_id,
        "title": record.title,
        "company": record.company,
        "source_url": record.url,
        "status": record.status,
        "deadline": record.apply_end,
        "observed_at": record.last_seen,
        "domain": record.host,
        "identity": f"job_radar:{record.job_id}",
        "source_id": record.source_id,
        "cities": cities,
        "recruit_type": record.recruit_type,
        "freshness": record.freshness,
        "availability": record.availability,
        "miss_count": record.miss_count,
        "closed_at": record.closed_at,
        "url_scope": record.url_scope,
        "url_type": record.url_type,
        "platform": record.platform_key,
        "stratum": stratum,
    }
    payload.update(extra)
    return payload


def select_business_samples(records: list[JobRecord], rng: random.Random) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """额外真实业务样本：Java/后端 + 成都/重庆；`exact_intern` 优先保留全部。"""
    open_safe = [r for r in records if r.is_open and is_url_safe_record(r)]
    exact = []
    related = []
    for record in open_safe:
        try:
            cities = set(json.loads(record.cities_json))
        except (ValueError, TypeError):
            cities = set()
        city_match = bool(cities & {"成都", "重庆"})
        if not city_match:
            continue
        title_lower = record.title.lower()
        role_match = "java" in title_lower or "后端" in record.title or "服务端" in record.title
        if not role_match:
            continue
        intern_match = record.recruit_type == "intern" or "实习" in record.title
        if intern_match:
            exact.append(record)
        else:
            related.append(record)
    exact = sorted(exact, key=lambda r: r.job_id)
    related = sorted(related, key=lambda r: r.job_id)
    picked: list[dict[str, Any]] = []
    for record in exact[:50]:
        picked.append(sample_payload(record, stratum="business_exact_intern", business_match="exact_java_backend_intern_cd_cq"))
    remaining = max(0, 50 - len(picked))
    if remaining and related:
        for record in rng.sample(related, min(remaining, len(related))):
            picked.append(sample_payload(record, stratum="business_related", business_match="related_java_backend_cd_cq"))
    summary = {
        "count": len(picked),
        "exact_intern_available": len(exact),
        "related_available": len(related),
        "exact_intern_selected": min(50, len(exact)),
        "related_selected": len(picked) - min(50, len(exact)),
        "exact_java_title_available": sum(1 for r in exact if "java" in r.title.lower()),
        "related_java_title_available": sum(1 for r in related if "java" in r.title.lower()),
        "selected_related_java_title": sum(
            1 for item in picked
            if item["stratum"] == "business_related" and "java" in item["title"].lower()
        ),
    }
    return picked, summary


def write_csv(path: Path, rows: list[dict[str, Any]], columns: list[str]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            serialized = dict(row)
            if isinstance(serialized.get("cities"), list):
                serialized["cities"] = json.dumps(serialized["cities"], ensure_ascii=False)
            writer.writerow(serialized)


def analyze(
    *,
    home: str,
    data_dir: Path,
    as_of_arg: str | None,
    today_arg: str | None,
    seed: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    jobs_db = data_dir / "jobs.db"
    if not jobs_db.is_file():
        raise FileNotFoundError(f"活动快照缺少 jobs.db: {jobs_db}")
    with closing(sqlite3.connect(jobs_db.absolute().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        tables = [r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )]
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(job)")}
        missing_columns = sorted(REQUIRED_JOB_COLUMNS - columns)
        if missing_columns:
            raise RuntimeError(f"jobs.db 缺少预期字段: {missing_columns}")
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        schema_version = conn.execute("PRAGMA schema_version").fetchone()[0]
        data_as_of_raw = conn.execute("SELECT MAX(ts) FROM source_run WHERE status='ok'").fetchone()[0]
        if not data_as_of_raw:
            data_as_of_raw = conn.execute("SELECT MAX(ts) FROM source_run").fetchone()[0]
        if not data_as_of_raw:
            raise RuntimeError("source_run 中没有可用时间戳，无法确定快照 data_as_of")
        as_of = parse_ts(as_of_arg) if as_of_arg else parse_ts(data_as_of_raw)
        if as_of is None:
            raise ValueError("无效的 --as-of 时间")
        today = date.fromisoformat(today_arg) if today_arg else as_of.astimezone(SHANGHAI_TZ).date()
        today_text = today.isoformat()
        last_ok_rows = conn.execute(
            "SELECT source_id, MAX(ts) FROM source_run WHERE status='ok' GROUP BY source_id"
        ).fetchall()
        last_ok = {row[0]: parse_ts(row[1]) for row in last_ok_rows if parse_ts(row[1]) is not None}
        catalog = load_source_catalog()
        records, url_buckets = build_records(
            conn, catalog=catalog, clock=as_of, today_text=today_text, last_ok=last_ok,
        )
        table_counts = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("job", "company", "source_run", "job_event")
        }
        distinct_sources = conn.execute("SELECT COUNT(DISTINCT source_id) FROM job").fetchone()[0]
        distinct_companies_in_jobs = conn.execute("SELECT COUNT(DISTINCT company_id) FROM job").fetchone()[0]
        table_schemas = {table: table_columns(conn, table) for table in ("job", "company", "source_run", "job_event")}
        source_run_status = {
            row["status"]: row["count"] for row in conn.execute(
                "SELECT status, COUNT(*) AS count FROM source_run GROUP BY status"
            )
        }

    if len(records) != table_counts["job"]:
        raise RuntimeError("读取岗位数与 job 表总数不一致")

    total = len(records)
    open_records = [r for r in records if r.is_open]
    closed_records = [r for r in records if r.is_closed]
    expired_records = [r for r in records if r.is_expired]
    total_open = len(open_records)

    # --- 基础质量统计 ---
    recruit_types = Counter(r.recruit_type for r in records)
    availability_all = Counter(r.availability for r in records)
    availability_open = Counter(r.availability for r in open_records)
    status_all = Counter(r.status for r in records)
    freshness_all = Counter(r.freshness for r in records)
    freshness_open = Counter(r.freshness for r in open_records)
    url_buckets = Counter(url_buckets)
    url_counter = Counter(r.url for r in records)
    nonempty_count = sum(1 for r in records if r.url and r.url.strip())
    distinct_nonempty = len(url_counter)
    shared_url_count = sum(1 for count in url_counter.values() if count >= 2)
    shared_jobs = sum(count for count in url_counter.values() if count >= 2)
    sensitive_url_count = sum(1 for r in records if r.sensitive_url)
    probe_shape_ok_count = sum(1 for r in records if r.probe_shape_ok)
    shared_by_host: Counter = Counter()
    shared_group_by_host: Counter = Counter()
    for url, count in url_counter.items():
        if count >= 2:
            host = parse_url(url)["host"]
            shared_by_host[host] += count
            shared_group_by_host[host] += 1
    top_shared = [
        {"host": host, "jobs_sharing": count, "shared_url_groups": shared_group_by_host[host]}
        for host, count in sorted(shared_by_host.items(), key=lambda item: (-item[1], item[0]))[:10]
    ]
    shared_url_ratio_all = ratio(shared_jobs, total)
    shared_url_ratio_nonempty = ratio(shared_jobs, nonempty_count)

    last_seen_days_all = {}
    last_seen_days_open = {}
    for window in DAY_WINDOWS:
        all_count = sum(1 for r in records if r.age_days is not None and 0 <= r.age_days <= window)
        open_count = sum(1 for r in open_records if r.age_days is not None and 0 <= r.age_days <= window)
        last_seen_days_all[str(window)] = {"count": all_count, "ratio": ratio(all_count, total)}
        last_seen_days_open[str(window)] = {"count": open_count, "ratio": ratio(open_count, total_open)}

    miss_counts = Counter(r.miss_count for r in records)
    miss_closed = Counter(r.miss_count for r in closed_records)
    field_missing = {
        "url_empty": sum(1 for r in records if not r.url or not r.url.strip()),
        "apply_end": sum(1 for r in records if not r.apply_end),
        "publish_at": sum(1 for r in records if not r.publish_at),
        "grad_year": sum(1 for r in records if r.grad_year is None),
        "degree_min": sum(1 for r in records if not r.degree_min),
        "department": sum(1 for r in records if not r.department),
        "batch": sum(1 for r in records if not r.batch),
        "category": sum(1 for r in records if not r.category),
        "subcategory": sum(1 for r in records if not r.subcategory),
        "cities_empty": sum(1 for r in records if r.cities_json in ("", "[]", None)),
        "closed_at": sum(1 for r in records if not r.closed_at),
        "first_seen": sum(1 for r in records if not r.first_seen),
        "last_seen": sum(1 for r in records if not r.last_seen),
    }
    field_missing_report = [
        {"field": field, "missing": count, "denominator": total, "missing_rate": ratio(count, total)}
        for field, count in field_missing.items()
    ]
    open_deadline_count = sum(1 for r in open_records if r.apply_end)
    open_without_deadline = total_open - open_deadline_count

    # --- 域名分析（分母：未关闭且未过期岗位） ---
    domain_counts = Counter(r.host for r in open_records if r.host)
    open_with_host = sum(domain_counts.values())
    ordered_domains = sorted(domain_counts.items(), key=lambda item: (-item[1], item[0]))
    top50_rows = []
    cumulative = 0
    for index, (domain, count) in enumerate(ordered_domains[:50], start=1):
        cumulative += count
        top50_rows.append({
            "rank": index,
            "domain": domain,
            "open_jobs": count,
            "share_of_open": ratio(count, total_open),
            "cumulative_jobs": cumulative,
            "cumulative_share_of_open": ratio(cumulative, total_open),
        })
    coverage = {}
    for k in (5, 10, 20, 50):
        jobs = sum(count for _, count in ordered_domains[:k])
        coverage[str(k)] = {
            "jobs": jobs,
            "denominator": total_open,
            "share": ratio(jobs, total_open),
        }
    top_domains = [domain for domain, _ in ordered_domains]
    top50_set = set(top_domains[:50])
    long_tail_domains = [domain for domain in top_domains if domain not in top50_set]

    # source_id <-> 域名关系
    source_domains: dict[str, Counter] = defaultdict(Counter)
    source_counts: Counter = Counter()
    source_companies: dict[str, set[str]] = defaultdict(set)
    source_meta: dict[str, dict[str, Any]] = {}
    for record in open_records:
        source_counts[record.source_id] += 1
        source_companies[record.source_id].add(record.company)
        source_meta.setdefault(record.source_id, {
            "adapter": record.adapter, "source_kind": record.source_kind,
            "record_kind": record.record_kind, "enabled": record.enabled,
        })
        if record.host:
            source_domains[record.source_id][record.host] += 1
    sources_single_domain = sum(1 for sid in source_counts if len(source_domains[sid]) == 1)
    sources_multi_domain = sum(1 for sid in source_counts if len(source_domains[sid]) > 1)
    domain_to_sources: dict[str, set[str]] = defaultdict(set)
    domain_to_companies: dict[str, set[str]] = defaultdict(set)
    domain_counts_by_source: dict[str, Counter] = defaultdict(Counter)
    for record in open_records:
        if not record.host:
            continue
        domain_to_sources[record.host].add(record.source_id)
        domain_to_companies[record.host].add(record.company)
        domain_counts_by_source[record.host][record.source_id] += 1
    top_shared_domains = [
        {
            "domain": domain,
            "open_jobs": domain_counts[domain],
            "distinct_sources": len(domain_to_sources[domain]),
            "distinct_companies": len(domain_to_companies[domain]),
            "top_source_id": domain_counts_by_source[domain].most_common(1)[0][0],
        }
        for domain, _ in sorted(
            domain_counts.items(), key=lambda item: (-len(domain_to_sources[item[0]]), -item[1], item[0])
        )[:20]
    ]
    top_sources_rows = [
        {
            "source_id": sid,
            "open_jobs": count,
            "distinct_domains": len(source_domains[sid]),
            "distinct_companies": len(source_companies[sid]),
            **source_meta[sid],
            "top_domains": [d for d, _ in source_domains[sid].most_common(3)],
        }
        for sid, count in sorted(source_counts.items(), key=lambda item: (-item[1], item[0]))[:30]
    ]
    multi_domain_examples = [
        {
            "source_id": sid,
            "open_jobs": source_counts[sid],
            "distinct_domains": len(source_domains[sid]),
            "domains": [d for d, _ in source_domains[sid].most_common(5)],
        }
        for sid in sorted(source_counts, key=lambda s: (-len(source_domains[s]), s))[:10]
        if len(source_domains[sid]) > 1
    ]

    # --- 平台与共享招聘系统 ---
    platform_stats: dict[str, dict[str, Any]] = {}
    for record in open_records:
        default_label = (
            f"来源专属适配器（{record.platform_key.split(':', 1)[1]}）"
            if record.platform_key.startswith("adapter:")
            else record.platform_key
        )
        bucket = platform_stats.setdefault(record.platform_key, {
            "platform_key": record.platform_key,
            "label": PLATFORM_LABELS.get(record.platform_key, default_label),
            "jobs": 0,
            "sources": set(),
            "companies": set(),
            "domains": set(),
            "basis": set(),
            "top_domains": Counter(),
        })
        bucket["jobs"] += 1
        bucket["sources"].add(record.source_id)
        bucket["companies"].add(record.company)
        if record.host:
            bucket["domains"].add(record.host)
            bucket["top_domains"][record.host] += 1
        bucket["basis"].add(record.platform_basis)
    platform_rows = []
    for key, bucket in sorted(platform_stats.items(), key=lambda item: (-item[1]["jobs"], item[0])):
        platform_rows.append({
            "platform_key": key,
            "label": bucket["label"],
            "jobs": bucket["jobs"],
            "share_of_open": ratio(bucket["jobs"], total_open),
            "distinct_sources": len(bucket["sources"]),
            "distinct_companies": len(bucket["companies"]),
            "distinct_domains": len(bucket["domains"]),
            "top_domains": [d for d, _ in bucket["top_domains"].most_common(5)],
            "basis": sorted(bucket["basis"]),
        })
    platform_by_key = {row["platform_key"]: row for row in platform_rows}
    adapter_stats: dict[str, dict[str, Any]] = {}
    for record in open_records:
        bucket = adapter_stats.setdefault(record.adapter, {
            "adapter": record.adapter, "jobs": 0, "sources": set(), "companies": set(),
            "domains": set(), "top_domains": Counter(),
        })
        bucket["jobs"] += 1
        bucket["sources"].add(record.source_id)
        bucket["companies"].add(record.company)
        if record.host:
            bucket["domains"].add(record.host)
            bucket["top_domains"][record.host] += 1
    adapter_rows = [
        {
            "adapter": adapter,
            "jobs": bucket["jobs"],
            "share_of_open": ratio(bucket["jobs"], total_open),
            "distinct_sources": len(bucket["sources"]),
            "distinct_companies": len(bucket["companies"]),
            "distinct_domains": len(bucket["domains"]),
            "top_domains": [d for d, _ in bucket["top_domains"].most_common(3)],
        }
        for adapter, bucket in sorted(adapter_stats.items(), key=lambda item: (-item[1]["jobs"], item[0]))
    ]
    moka_like = [
        r for r in open_records
        if "moka" in r.host or "mokahr" in r.host or "moka" in r.adapter
    ]
    suspected_systems = {
        "feishu_atsx": platform_by_key.get("feishu_atsx"),
        "moka": {
            "platform_key": "moka", "label": PLATFORM_LABELS["moka"],
            "jobs": len(moka_like), "share_of_open": ratio(len(moka_like), total_open),
            "note": "当前快照未发现 moka/mokahr 域名或 moka adapter 来源；无法确认存在",
        },
        "beisen": platform_by_key.get("beisen"),
        "hotjob_dayee": platform_by_key.get("hotjob_dayee"),
        "workday": platform_by_key.get("workday"),
    }

    # --- URL 范围与类型（分母：未关闭且未过期岗位） ---
    url_scope_open = Counter(r.url_scope for r in open_records)
    url_type_open = Counter(r.url_type for r in open_records)
    platform_url_types: dict[str, Counter] = defaultdict(Counter)
    for record in open_records:
        platform_url_types[record.platform_key][record.url_type] += 1
    url_types_by_platform = {
        row["platform_key"]: {
            "label": row["label"],
            "jobs": row["jobs"],
            "types": {
                key: {"count": count, "ratio": ratio(count, row["jobs"])}
                for key, count in sorted(platform_url_types[row["platform_key"]].items(), key=lambda item: (-item[1], item[0]))
            },
        }
        for row in platform_rows[:12]
    }

    # --- 推荐精确主机名（供 OFFERPILOT_JOB_HOSTS 使用） ---
    detail_by_host = Counter(r.host for r in open_records if r.url_type == "detail_like")
    platform_by_host = {r.host: r.platform_key for r in open_records if r.host}
    recommended_hosts = []
    cumulative = 0
    for index, (domain, count) in enumerate(ordered_domains[:50], start=1):
        cumulative += count
        recommended_hosts.append({
            "rank": index,
            "host": domain,
            "tier": "P1_top10" if index <= 10 else "P2_top20" if index <= 20 else "P3_top50",
            "open_jobs": count,
            "share_of_open": ratio(count, total_open),
            "cumulative_share_of_open": ratio(cumulative, total_open),
            "detail_like_jobs": detail_by_host.get(domain, 0),
            "platform": platform_by_host.get(domain, "unknown"),
        })

    # --- 测试样本 ---
    rng = random.Random(seed)
    shared_groups: dict[str, list[JobRecord]] = defaultdict(list)
    for record in records:
        if record.is_open and record.url and is_url_safe_record(record):
            shared_groups[record.url].append(record)
    shared_groups = {url: group for url, group in shared_groups.items() if len(group) >= 2}
    stratified_samples, stratified_summary = sample_records(
        records,
        top_domains=top_domains,
        long_tail_domains=long_tail_domains,
        shared_groups=shared_groups,
        rng=rng,
    )
    business_samples, business_summary = select_business_samples(records, rng)
    for sample_summary, samples in (
        (stratified_summary, stratified_samples),
        (business_summary, business_samples),
    ):
        sample_summary["status_counts"] = dict(sorted(Counter(item["status"] for item in samples).items()))
        sample_summary["url_type_counts"] = dict(sorted(Counter(item["url_type"] for item in samples).items()))
        sample_summary["strata_counts"] = dict(sorted(Counter(item["stratum"] for item in samples).items()))
        sample_summary["distinct_domains"] = len({item["domain"] for item in samples if item["domain"]})
        sample_summary["distinct_urls"] = len({item["source_url"] for item in samples})

    jd_text_meta: dict[str, Any] = {"exists": False, "tables": [], "jd_ref_rows": None}
    jd_text_path = data_dir / "jd_text.db"
    if jd_text_path.is_file():
        with closing(sqlite3.connect(jd_text_path.absolute().as_uri() + "?mode=ro", uri=True)) as text_conn:
            text_conn.execute("PRAGMA query_only=ON")
            jd_tables = [
                row[0] for row in text_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table','view') ORDER BY name"
                )
            ]
            jd_ref_rows = text_conn.execute("SELECT COUNT(*) FROM jd_ref").fetchone()[0]
        jd_text_meta = {"exists": True, "tables": jd_tables, "jd_ref_rows": jd_ref_rows}

    snapshot_meta = {
        "home": str(home),
        "data_dir": str(data_dir),
        "active_version": data_dir.name,
        "data_as_of_raw": data_as_of_raw,
        "analysis_as_of": utc_iso(as_of),
        "analysis_today_shanghai": today_text,
        "generated_at_utc": utc_iso(datetime.now(timezone.utc)),
        "files": {
            name: file_metadata(data_dir / name)
            for name in ("jobs.db", "jd_text.db", "calendar.db", ".sync.json")
        },
        "update_state": read_json_if_exists(Path(home) / "job_radar_update_state.json"),
        "sync_meta_summary": {
            key: value for key, value in (read_json_if_exists(data_dir / ".sync.json") or {}).items()
            if key in ("jobs.db.gz", "jd_text.db.gz", "calendar.db.gz")
        },
        "database": {
            "user_version": user_version,
            "schema_version": schema_version,
            "tables": tables,
            "table_counts": table_counts,
            "table_schemas": table_schemas,
            "distinct_sources_in_job": distinct_sources,
            "distinct_companies_in_job": distinct_companies_in_jobs,
            "source_catalog_entries": len(catalog),
            "source_run_status": source_run_status,
            "last_ok_sources": len(last_ok),
            "required_columns_present": True,
        },
        "jd_text_database": jd_text_meta,
    }
    quality = {
        "total_jobs": total,
        "total_companies": table_counts["company"],
        "total_companies_referenced_in_jobs": distinct_companies_in_jobs,
        "total_sources": distinct_sources,
        "catalog_sources": len(catalog),
        "closed_jobs": len(closed_records),
        "expired_jobs": len(expired_records),
        "open_unexpired_jobs": total_open,
        "closed_ratio": ratio(len(closed_records), total),
        "expired_ratio": ratio(len(expired_records), total),
        "open_unexpired_ratio": ratio(total_open, total),
        "availability": {
            "all": distribution(availability_all),
            "open_unexpired": distribution(availability_open),
        },
        "unified_job_status": {
            "all": distribution(status_all),
            "open_unexpired": distribution(Counter(r.status for r in open_records)),
        },
        "freshness": {
            "all": distribution(freshness_all),
            "open_unexpired": distribution(freshness_open),
        },
        "recruit_type": distribution(recruit_types),
        "url": {
            "empty": url_buckets.get("empty", 0),
            "invalid": url_buckets.get("invalid", 0),
            "http": url_buckets.get("http", 0),
            "https": url_buckets.get("https", 0),
            "denominator": total,
            "distinct_nonempty_urls": distinct_nonempty,
            "distinct_all_urls": len(set(r.url for r in records)),
            "shared_url_groups": shared_url_count,
            "jobs_sharing_url": shared_jobs,
            "share_of_all_jobs": shared_url_ratio_all,
            "share_of_nonempty_jobs": shared_url_ratio_nonempty,
            "share_of_distinct_urls": ratio(shared_url_count, distinct_nonempty),
            "sensitive_url_jobs": sensitive_url_count,
            "probe_shape_ok_jobs": probe_shape_ok_count,
            "top_shared": top_shared,
        },
        "last_seen_days": {
            "reference": utc_iso(as_of),
            "all": last_seen_days_all,
            "open_unexpired": last_seen_days_open,
        },
        "miss_count": {
            "distribution": [
                {"miss_count": key, "count": count, "ratio": ratio(count, total)}
                for key, count in sorted(miss_counts.items())
            ],
            "closed_by_miss_count": [
                {
                    "miss_count": key,
                    "total": count,
                    "closed": miss_closed.get(key, 0),
                    "closed_ratio": ratio(miss_closed.get(key, 0), count),
                }
                for key, count in sorted(miss_counts.items())
            ],
        },
        "field_missing": field_missing_report,
        "open_unexpired_deadline": {
            "present": open_deadline_count,
            "missing": open_without_deadline,
            "present_ratio": ratio(open_deadline_count, total_open),
            "denominator": total_open,
        },
        "unified_job_model": {
            "source": {"available": True, "value": "job_radar"},
            "source_job_id": {"available": True, "derivation": "DB job.id (仍含 source_id 前缀，例如 tencent:2079...)"},
            "source_embedded_source_id": {"available": True, "note": "实际上游 source_id 未单独保留在 Job 字段，仅存在于 source_job_id 前缀"},
            "title": {"available": True},
            "company": {"available": True},
            "cities": {"available": True, "nonempty": total - field_missing["cities_empty"]},
            "recruit_types": {"available": True},
            "recruit_labels": {"available": True},
            "description": {"available": True, "note": "来自 jd_text.db 的 job_text 视图；本分析未逐条读取正文"},
            "requirements": {"available": True, "note": "来自 jd_text.db 的 job_text 视图"},
            "degree_min": {"available": True, "present": total - field_missing["degree_min"]},
            "grad_year": {"available": True, "present": total - field_missing["grad_year"]},
            "published_at": {"available": True, "present": total - field_missing["publish_at"]},
            "deadline": {"available": True, "present": total - field_missing["apply_end"]},
            "observed_at": {"available": True, "present": total - field_missing["last_seen"]},
            "freshness": {"available": True, "derivation": "availability 映射；unconfirmed_disabled 为 unknown"},
            "status": {"available": True, "derivation": "closed_at/apply_end/availability 映射"},
            "validity_note": {"available": False, "present": 0, "note": "Job Radar 不提供"},
            "source_url": {"available": True, "present": total - url_buckets.get("empty", 0) - url_buckets.get("invalid", 0)},
            "detail_url": {"available": False, "present": 0, "note": "适配器留空，避免把未知范围链接冒充详情页"},
            "apply_url": {"available": False, "present": 0, "note": "适配器留空"},
            "url_scope": {"available": False, "note": "官方注解存在，但 row_to_job 未携带该字段"},
        },
    }
    domains = {
        "denominator_open_unexpired": total_open,
        "open_with_parseable_host": open_with_host,
        "distinct_domains": len(ordered_domains),
        "top50": top50_rows,
        "coverage": coverage,
        "shared_domains_by_source_count": top_shared_domains,
        "source_relation": {
            "sources_with_open_jobs": len(source_counts),
            "sources_single_domain": sources_single_domain,
            "sources_multi_domain": sources_multi_domain,
            "multi_domain_examples": multi_domain_examples,
            "top_sources": top_sources_rows,
        },
    }
    platforms = {
        "denominator_open_unexpired": total_open,
        "families": platform_rows,
        "adapters": adapter_rows,
        "suspected_systems": suspected_systems,
        "shared_system_evidence": [
            row for row in platform_rows
            if row["distinct_companies"] >= 10 or row["distinct_sources"] >= 10
        ],
    }
    url_types = {
        "denominator_open_unexpired": total_open,
        "official_url_scope": distribution(url_scope_open),
        "heuristic_url_type": distribution(url_type_open),
        "by_platform_top": url_types_by_platform,
        "rules_note": "先采用官方 url_scope（project_listing/source_notice）；其余按路径/查询参数结构启发式分类，无法识别记为 unknown",
    }
    summary = {
        "snapshot": snapshot_meta,
        "quality": quality,
        "domains": domains,
        "platforms": platforms,
        "url_types": url_types,
        "recommended_hosts": {
            "denominator_open_unexpired": total_open,
            "top50": recommended_hosts,
            "note": "OFFERPILOT_JOB_HOSTS 需要精确主机名，不支持通配符；tier 为建议优先级",
        },
        "samples": {
            "seed": seed,
            "stratified": stratified_summary,
            "business": business_summary,
        },
    }
    return summary, stratified_samples, business_samples


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Job Radar 本地快照只读数据质量分析")
    parser.add_argument("--home", default=None, help="Job Radar 数据根目录（含 .active.json 或 jobs.db）")
    parser.add_argument("--as-of", default=None, help="分析时钟（UTC ISO，如 2026-12-30T01:47:00Z）；默认取快照 data_as_of")
    parser.add_argument("--today", default=None, help="过期判断日期（YYYY-MM-DD，默认取 as_of 的北京时间日期）")
    parser.add_argument("--seed", type=int, default=20261230, help="样本抽样随机种子")
    parser.add_argument("--output-dir", default=None, help="本地临时输出目录（样本/CSV/JSON，不提交）")
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    args = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    home = resolve_jobradar_home(args.home)
    if not home:
        raise SystemExit("未找到 Job Radar 数据根目录；请传入 --home 或设置 JOBRADAR_HOME")
    output_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else (
        Path(__file__).resolve().parents[2] / ".runtime" / "job-data-analysis"
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    with official_jobradar_environment(home):
        with local.snapshot():
            data_dir = local.data_dir()
            summary, stratified_samples, business_samples = analyze(
                home=home,
                data_dir=data_dir,
                as_of_arg=args.as_of,
                today_arg=args.today,
                seed=args.seed,
            )

    stratified_json = output_dir / "job_radar_samples_200.json"
    stratified_csv = output_dir / "job_radar_samples_200.csv"
    business_json = output_dir / "job_radar_business_java_cd_cq.json"
    business_csv = output_dir / "job_radar_business_java_cd_cq.csv"
    summary_path = output_dir / "job_radar_analysis_summary.json"
    domain_csv = output_dir / "domain_coverage_top50.csv"
    hosts_json = output_dir / "recommended_probe_hosts.json"
    hosts_txt = output_dir / "recommended_probe_hosts.txt"

    sample_columns = [
        "source", "source_job_id", "title", "company", "source_url", "status",
        "deadline", "observed_at", "domain", "identity", "source_id", "cities",
        "recruit_type", "freshness", "availability", "miss_count", "closed_at",
        "url_scope", "url_type", "platform", "stratum", "domain_rank",
        "selection_reason", "shared_url_group_size", "business_match",
    ]
    metadata = summary["snapshot"]
    with stratified_json.open("w", encoding="utf-8") as handle:
        json.dump(
            {"metadata": metadata, "samples": stratified_samples},
            handle, ensure_ascii=False, indent=2,
        )
    write_csv(stratified_csv, stratified_samples, sample_columns)
    with business_json.open("w", encoding="utf-8") as handle:
        json.dump(
            {"metadata": metadata, "samples": business_samples},
            handle, ensure_ascii=False, indent=2,
        )
    write_csv(business_csv, business_samples, sample_columns)
    write_csv(domain_csv, summary["domains"]["top50"], [
        "rank", "domain", "open_jobs", "share_of_open", "cumulative_jobs", "cumulative_share_of_open",
    ])
    hosts_payload = summary["recommended_hosts"]["top50"]
    with hosts_json.open("w", encoding="utf-8") as handle:
        json.dump(
            {
                "note": summary["recommended_hosts"]["note"],
                "denominator_open_unexpired": summary["recommended_hosts"]["denominator_open_unexpired"],
                "hosts": hosts_payload,
            },
            handle, ensure_ascii=False, indent=2,
        )
    hosts_txt.write_text(
        ",".join(item["host"] for item in hosts_payload) + "\n", encoding="utf-8"
    )
    summary["output_files"] = {
        "summary_json": str(summary_path),
        "domain_coverage_csv": str(domain_csv),
        "recommended_hosts_json": str(hosts_json),
        "recommended_hosts_txt": str(hosts_txt),
        "stratified_samples_json": str(stratified_json),
        "stratified_samples_csv": str(stratified_csv),
        "business_samples_json": str(business_json),
        "business_samples_csv": str(business_csv),
    }
    summary["samples"]["stratified"]["file_json"] = str(stratified_json)
    summary["samples"]["stratified"]["file_csv"] = str(stratified_csv)
    summary["samples"]["business"]["file_json"] = str(business_json)
    summary["samples"]["business"]["file_csv"] = str(business_csv)
    with summary_path.open("w", encoding="utf-8") as handle:
        json.dump(summary, handle, ensure_ascii=False, indent=2)

    print(f"snapshot: {summary['snapshot']['data_dir']} (data_as_of={summary['snapshot']['data_as_of_raw']})")
    print(f"analysis_today={summary['snapshot']['analysis_today_shanghai']} total={summary['quality']['total_jobs']}")
    print(f"closed={summary['quality']['closed_jobs']} expired={summary['quality']['expired_jobs']} open={summary['quality']['open_unexpired_jobs']}")
    print(f"stratified={summary['samples']['stratified']['count']} business={summary['samples']['business']['count']}")
    print(f"output_dir={output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
