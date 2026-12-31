"""Job Radar 岗位浏览器渲染检测真实对照验证工具。

真实调用 ``career.jobs.browser_probe.probe_browser_jobs``，支持读取 JSON/CSV
样本、样本 ID 顺序、精确域名允许名单、分批执行、断点记录，并与上一轮人工
浏览器对照结果和静态 HTTP 结果比较。脚本只输出脱敏统计（样本编号、域名、
结果短码、耗时与进程内存），不保存完整页面、查询参数、标题或链接。

安全约束：
- 仅通过 ``OFFERPILOT_JOB_HOSTS`` 精确允许名单探测；
- 不携带登录态、Cookie 或用户凭据，不绕过访问限制，不自动投递；
- 每批最多 6 条，默认整批预算 8 秒，批次间冷却等待。
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import re
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from career.jobs import browser_probe, link_probe  # noqa: E402
from career.jobs.models import Job, JobStatus  # noqa: E402

LOGGER_NAME = "career.jobs.browser_probe"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _split_hosts(text: str) -> list[str]:
    hosts: list[str] = []
    for part in text.replace("\n", ",").replace(";", ",").split(","):
        host = part.strip().lower()
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def _load_samples(path: Path) -> list[dict[str, Any]]:
    suffix = path.suffix.lower()
    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data = data.get("samples", [])
        if not isinstance(data, list):
            raise ValueError("JSON 样本必须是数组或 {\"samples\": [...]}")
        return [item for item in data if isinstance(item, dict)]
    if suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            return [dict(row) for row in csv.DictReader(handle)]
    raise ValueError("样本文件仅支持 .json 或 .csv")


def _parse_job(item: dict[str, Any]) -> tuple[Job, str, str]:
    sample_id = str(item.get("sample_id") or "").strip()
    source = str(item.get("source") or "job_radar").strip()
    source_job_id = str(item.get("source_job_id") or "").strip()
    title = str(item.get("title") or "").strip()
    company = str(item.get("company") or "").strip() or "（未知单位）"
    source_url = str(item.get("source_url") or item.get("url") or "").strip() or None
    if not sample_id or not source_job_id or not title:
        raise ValueError("样本缺少 sample_id、source_job_id 或 title")
    kwargs: dict[str, Any] = {
        "source": source,
        "source_job_id": source_job_id,
        "title": title,
        "company": company,
        "source_url": source_url,
    }
    status_value = str(item.get("status") or "").strip().lower()
    if status_value:
        try:
            kwargs["status"] = JobStatus(status_value)
        except ValueError:
            pass
    host = ""
    if source_url:
        try:
            host = (urlsplit(source_url).hostname or "").lower()
        except ValueError:
            host = ""
    return Job(**kwargs), sample_id, host


def _load_sample_ids(args: argparse.Namespace) -> list[str] | None:
    ids: list[str] = []
    if args.sample_ids:
        ids.extend(
            part.strip()
            for part in args.sample_ids.replace("\n", ",").split(",")
            if part.strip()
        )
    if args.ids_file:
        for line in Path(args.ids_file).read_text(encoding="utf-8").splitlines():
            value = line.strip()
            if value and not value.startswith("#") and value not in ids:
                ids.append(value)
    return ids or None


def _load_allowlist(args: argparse.Namespace) -> list[str]:
    hosts: list[str] = []
    if args.hosts:
        hosts.extend(_split_hosts(args.hosts))
    if args.hosts_file:
        hosts.extend(_split_hosts(Path(args.hosts_file).read_text(encoding="utf-8")))
    if not hosts:
        hosts.extend(_split_hosts(os.environ.get(link_probe.ALLOWED_HOSTS_ENV, "")))
    unique: list[str] = []
    for host in hosts:
        if host not in unique and link_probe._valid_hostname(host):
            unique.append(host)
    if not unique:
        raise ValueError("必须通过 --hosts/--hosts-file 提供精确域名允许名单")
    return unique


def _load_human_check(path: Path | None) -> dict[str, dict[str, Any]]:
    if path is None:
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    cases = data.get("cases", []) if isinstance(data, dict) else data
    mapping: dict[str, dict[str, Any]] = {}
    for case in cases:
        if not isinstance(case, dict):
            continue
        sample_id = str(case.get("sample_id") or "")
        if sample_id:
            mapping[sample_id] = case
    return mapping


class _LogCollector(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[dict[str, str]] = []

    def clear(self) -> None:
        self.records.clear()

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if not message.startswith("job_browser_probe_"):
            return
        kind = "item" if message.startswith("job_browser_probe_item") else (
            "batch" if message.startswith("job_browser_probe_batch") else "other"
        )
        values: dict[str, str] = {"kind": kind}
        for key, value in re.findall(r"(\w+)=([^\s]+)", message):
            values[key] = value
        self.records.append(values)


def _item_records(records: list[dict[str, str]]) -> list[dict[str, str]]:
    return [item for item in records if item.get("kind") == "item"]


def _batch_record(records: list[dict[str, str]]) -> dict[str, str]:
    for item in reversed(records):
        if item.get("kind") == "batch":
            return item
    return {}


def _percentile(values: list[float], ratio: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(math.ceil(ratio * len(ordered)), 1)
    return ordered[min(rank, len(ordered)) - 1]


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def _powershell_processes() -> list[dict[str, Any]]:
    if os.name != "nt":
        return []
    script = (
        "$procs = Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -match '^(msedge|chrome|chromium|headless_shell).*\\.exe$' } | "
        "Select-Object ProcessId,ParentProcessId,Name,CommandLine,WorkingSetSize; "
        "$procs | ConvertTo-Json -Compress"
    )
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True,
            timeout=15,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        text = completed.stdout.decode("utf-8", "replace").strip()
        if not text:
            return []
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return [parsed]
        return [item for item in parsed if isinstance(item, dict)]
    except Exception:
        return []


def _browser_process_tree() -> dict[str, Any]:
    processes = _powershell_processes()
    if not processes:
        return {"root_count": 0, "process_count": 0, "working_set_mb": 0.0}
    by_pid: dict[int, dict[str, Any]] = {}
    for item in processes:
        try:
            pid = int(item.get("ProcessId"))
        except (TypeError, ValueError):
            continue
        by_pid[pid] = item
    roots: set[int] = set()
    for pid, item in by_pid.items():
        command = str(item.get("CommandLine") or "").lower()
        if "--remote-debugging-pipe" in command and "headless" in command:
            roots.add(pid)
    selected = set(roots)
    changed = True
    while changed:
        changed = False
        for pid, item in by_pid.items():
            if pid in selected:
                continue
            try:
                parent = int(item.get("ParentProcessId"))
            except (TypeError, ValueError):
                continue
            if parent in selected:
                selected.add(pid)
                changed = True
    working_set = 0
    for pid in selected:
        try:
            working_set += int(by_pid[pid].get("WorkingSetSize") or 0)
        except (TypeError, ValueError):
            continue
    return {
        "root_count": len(roots),
        "process_count": len(selected),
        "working_set_mb": round(working_set / (1024 * 1024), 1),
    }


def _domain_of(sample: dict[str, Any]) -> str:
    try:
        return (urlsplit(str(sample.get("source_url") or "")).hostname or "").lower()
    except ValueError:
        return ""


def _record_from_checkpoint(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "sample_id": entry["sample_id"],
        "domain": entry.get("domain", ""),
        "layer": entry.get("layer", ""),
        "browser_result": entry.get("browser_result", {}),
        "batch_index": entry.get("batch_index"),
        "batch_elapsed_s": entry.get("batch_elapsed_s"),
    }


def _attach_comparison(
    record: dict[str, Any],
    human: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    case = human.get(record["sample_id"], {})
    record["human_verdict_group"] = case.get("verdict_group", "")
    record["human_category"] = (case.get("browser") or {}).get("category", "")
    static_result = (case.get("program") or {}).get("result")
    record["static_result"] = static_result if isinstance(static_result, dict) else {}
    record["static_http_status"] = (case.get("program") or {}).get("http_status")
    return record


def _is_closed_result(result: dict[str, Any]) -> bool:
    return result.get("state") == "closed" and result.get("reason") == "page_closed"


def _is_broken_result(result: dict[str, Any]) -> bool:
    return result.get("state") == "suspect" and result.get("reason") in {"http_404", "http_410"}


def _build_summary(
    records: list[dict[str, Any]],
    batch_stats: list[dict[str, Any]],
    memory_series: list[dict[str, Any]],
    shutdown_memory: dict[str, Any] | None,
) -> dict[str, Any]:
    human_categories = Counter(record.get("human_category") for record in records)
    verdicts = Counter(record.get("human_verdict_group") for record in records)
    browser_reasons = Counter(
        record["browser_result"].get("reason") for record in records
    )
    states = Counter(record["browser_result"].get("state") for record in records)

    normal_open = [
        record
        for record in records
        if record.get("human_category") in {"normal_detail_open", "target_title_visible_only"}
    ]
    false_closed_normal = [
        record
        for record in normal_open
        if record["browser_result"].get("state") in {"closed", "suspect"}
    ]
    known_closed_phrase = [
        record for record in records if record.get("human_category") == "closed_phrase"
    ]
    known_not_found = [
        record for record in records if record.get("human_category") == "page_not_found"
    ]
    missed_prior = [
        record for record in records if record.get("human_verdict_group") == "漏判"
    ]

    def fixed_missed(record: dict[str, Any]) -> bool:
        result = record["browser_result"]
        if record.get("human_category") == "page_not_found":
            return _is_broken_result(result)
        return _is_closed_result(result)

    unconfirmed = [
        record
        for record in records
        if record["browser_result"].get("state") == "unknown"
    ]
    rendered_success = [
        record
        for record in records
        if record["browser_result"].get("reason")
        not in {"probe_error", "skipped"}
    ]
    unverified = [
        record
        for record in records
        if record["browser_result"].get("reason") == "unverified"
    ]
    probe_errors = [
        record
        for record in records
        if record["browser_result"].get("reason") == "probe_error"
    ]
    skipped = [
        record
        for record in records
        if record["browser_result"].get("reason") == "skipped"
    ]
    restricted = [
        record
        for record in records
        if record["browser_result"].get("reason") == "restricted"
    ]

    batch_elapsed = [float(item["elapsed_s"]) for item in batch_stats]
    item_durations: list[float] = []
    for item in batch_stats:
        item_durations.extend(item.get("item_elapsed_ms", []))
    cold_batches = [item for item in batch_stats if item.get("startup_kind") == "cold"]
    warm_batches = [item for item in batch_stats if item.get("startup_kind") == "warm"]
    accepted_total = sum(int(item["accepted"]) for item in batch_stats)
    completed_total = sum(int(item["completed"]) for item in batch_stats)

    domain_summary: dict[str, dict[str, Any]] = {}
    for record in records:
        domain = record.get("domain") or "unknown"
        entry = domain_summary.setdefault(
            domain,
            {
                "samples": 0,
                "closed": 0,
                "suspect": 0,
                "unverified": 0,
                "probe_error": 0,
                "skipped": 0,
                "restricted": 0,
            },
        )
        entry["samples"] += 1
        reason = record["browser_result"].get("reason")
        state = record["browser_result"].get("state")
        if reason == "page_closed":
            entry["closed"] += 1
        elif state == "suspect":
            entry["suspect"] += 1
        elif reason in {"unverified", "probe_error", "skipped", "restricted"}:
            entry[reason] += 1

    return {
        "generated_at": _now_iso(),
        "sample_count": len(records),
        "by_domain": domain_summary,
        "human_verdicts": dict(verdicts),
        "human_categories": dict(human_categories),
        "browser_states": dict(states),
        "browser_reasons": dict(browser_reasons),
        "known_closed_phrase": {
            "total": len(known_closed_phrase),
            "correct": sum(1 for r in known_closed_phrase if _is_closed_result(r["browser_result"])),
        },
        "known_not_found": {
            "total": len(known_not_found),
            "correct": sum(1 for r in known_not_found if _is_broken_result(r["browser_result"])),
        },
        "prior_missed_fixed": {
            "total": len(missed_prior),
            "fixed": sum(1 for r in missed_prior if fixed_missed(r)),
        },
        "normal_open_total": len(normal_open),
        "normal_open_false_closed": len(false_closed_normal),
        "false_closed_sample_ids": [r["sample_id"] for r in false_closed_normal],
        "human_unconfirmed_closed": [
            {
                "sample_id": record["sample_id"],
                "domain": record.get("domain", ""),
                "human_category": record.get("human_category", ""),
                "browser_reason": record["browser_result"].get("reason"),
            }
            for record in records
            if record.get("human_verdict_group") == "无法确认"
            and record["browser_result"].get("state") in {"closed", "suspect"}
        ],
        "unconfirmed_total": len(unconfirmed),
        "unconfirmed_reasons": {
            "unverified": len(unverified),
            "probe_error": len(probe_errors),
            "skipped": len(skipped),
            "restricted": len(restricted),
        },
        "rendered_success": len(rendered_success),
        "rendered_success_rate": round(len(rendered_success) / len(records), 4) if records else None,
        "batch_timing": {
            "batch_count": len(batch_stats),
            "avg_s": round(_mean(batch_elapsed), 3) if batch_elapsed else None,
            "p95_s": round(_percentile(batch_elapsed, 0.95), 3) if batch_elapsed else None,
            "max_s": round(max(batch_elapsed), 3) if batch_elapsed else None,
        },
        "item_timing_ms": {
            "count": len(item_durations),
            "avg": round(_mean(item_durations), 1) if item_durations else None,
            "p95": round(_percentile(item_durations, 0.95), 1) if item_durations else None,
            "max": round(max(item_durations), 1) if item_durations else None,
        },
        "budget_completion": {
            "accepted": accepted_total,
            "completed_valid_outcome": completed_total,
            "completion_rate": round(completed_total / accepted_total, 4) if accepted_total else None,
        },
        "cold_start": {
            "batches": len(cold_batches),
            "startup_ms": cold_batches[0].get("startup_ms") if cold_batches else None,
            "first_page_ms": cold_batches[0].get("first_page_ms") if cold_batches else None,
            "elapsed_s": [item["elapsed_s"] for item in cold_batches],
        },
        "warm_start": {
            "batches": len(warm_batches),
            "startup_ms": [item.get("startup_ms") for item in warm_batches],
            "first_page_ms": [item.get("first_page_ms") for item in warm_batches],
            "elapsed_s": [item["elapsed_s"] for item in warm_batches],
        },
        "memory": {
            "series": memory_series,
            "peak_working_set_mb": max(
                (item["browser_memory"]["working_set_mb"] for item in memory_series),
                default=0.0,
            ),
            "final_after_shutdown": shutdown_memory,
        },
        "batches": batch_stats,
    }


def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="岗位浏览器渲染检测真实对照验证")
    parser.add_argument("--samples", required=True, help="JSON/CSV 样本文件")
    parser.add_argument("--sample-ids", default="", help="逗号分隔的样本编号")
    parser.add_argument("--ids-file", default="", help="每行一个样本编号的文件")
    parser.add_argument("--hosts", default="", help="逗号分隔精确域名允许名单")
    parser.add_argument("--hosts-file", default="", help="每行一个域名允许名单文件")
    parser.add_argument("--human-check", default="", help="上一轮人工对照 JSON")
    parser.add_argument("--batch-size", type=int, default=6)
    parser.add_argument("--budget", type=float, default=browser_probe.DEFAULT_BUDGET_S)
    parser.add_argument("--interval", type=float, default=1.0, help="批次间冷却秒数")
    parser.add_argument("--settle", type=float, default=0.6, help="批次后等待资源回收秒数")
    parser.add_argument("--out-dir", default="")
    parser.add_argument("--checkpoint", default="", help="断点 JSONL 文件（不写仓库）")
    args = parser.parse_args()

    if not 1 <= args.batch_size <= browser_probe.MAX_BATCH:
        raise SystemExit(
            f"--batch-size 必须在 1 到 {browser_probe.MAX_BATCH} 之间"
        )
    hosts = _load_allowlist(args)
    os.environ[link_probe.ALLOWED_HOSTS_ENV] = ",".join(hosts)

    raw_samples = _load_samples(Path(args.samples))
    selected_ids = _load_sample_ids(args)
    by_id: dict[str, dict[str, Any]] = {}
    for item in raw_samples:
        sample_id = str(item.get("sample_id") or "").strip()
        if sample_id:
            by_id[sample_id] = item
    if selected_ids is None:
        selected_ids = list(by_id)
    unknown_ids = [item for item in selected_ids if item not in by_id]
    if unknown_ids:
        raise SystemExit(f"样本文件缺少编号: {','.join(unknown_ids[:10])}")

    human = _load_human_check(Path(args.human_check)) if args.human_check else {}
    out_dir = Path(args.out_dir) if args.out_dir else None
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_path = Path(args.checkpoint) if args.checkpoint else (
        out_dir / "checkpoint.jsonl" if out_dir is not None else None
    )

    records: dict[str, dict[str, Any]] = {}
    if checkpoint_path is not None and checkpoint_path.exists():
        for line in checkpoint_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            sample_id = str(entry.get("sample_id") or "")
            if sample_id in selected_ids:
                records[sample_id] = _record_from_checkpoint(entry)

    pending: list[tuple[dict[str, Any], Job, str]] = []
    for sample_id in selected_ids:
        if sample_id in records:
            continue
        job, _, host = _parse_job(by_id[sample_id])
        pending.append((by_id[sample_id], job, host))

    collector = _LogCollector()
    probe_logger = logging.getLogger(LOGGER_NAME)
    probe_logger.addHandler(collector)
    probe_logger.setLevel(logging.INFO)
    batch_stats: list[dict[str, Any]] = []
    memory_series: list[dict[str, Any]] = []
    total_batches = math.ceil(len(pending) / args.batch_size) if pending else 0

    for batch_index in range(1, total_batches + 1):
        batch_items = pending[(batch_index - 1) * args.batch_size : batch_index * args.batch_size]
        collector.clear()
        jobs = [item[1] for item in batch_items]
        started = time.monotonic()
        results = browser_probe.probe_browser_jobs(jobs, budget_s=args.budget)
        elapsed_s = time.monotonic() - started
        log_records = list(collector.records)
        batch_log = _batch_record(log_records)
        items = _item_records(log_records)
        item_elapsed_ms = [
            float(item["elapsed_ms"]) for item in items if "elapsed_ms" in item
        ]
        valid_outcomes = [
            result
            for result in results.values()
            if result.get("reason") not in {"skipped", "probe_error"}
        ]
        for sample, job, host in batch_items:
            result = results.get(job.identity, {})
            record = {
                "sample_id": sample["sample_id"],
                "domain": host or _domain_of(sample),
                "layer": sample.get("layer", ""),
                "browser_result": result,
                "batch_index": batch_index,
                "batch_elapsed_s": round(elapsed_s, 3),
            }
            records[sample["sample_id"]] = record
            if checkpoint_path is not None:
                with checkpoint_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
        batch_stat = {
            "batch_index": batch_index,
            "sample_ids": [item[0]["sample_id"] for item in batch_items],
            "accepted": len(jobs),
            "completed": len(valid_outcomes),
            "closed": sum(1 for r in results.values() if r.get("reason") == "page_closed"),
            "suspect": sum(1 for r in results.values() if r.get("state") == "suspect"),
            "unverified": sum(1 for r in results.values() if r.get("reason") == "unverified"),
            "probe_error": sum(1 for r in results.values() if r.get("reason") == "probe_error"),
            "skipped": sum(1 for r in results.values() if r.get("reason") == "skipped"),
            "restricted": sum(1 for r in results.values() if r.get("reason") == "restricted"),
            "elapsed_s": round(elapsed_s, 3),
            "startup_kind": batch_log.get("startup_kind"),
            "startup_ms": float(batch_log["startup_ms"]) if batch_log.get("startup_ms") else None,
            "first_page_ms": (
                float(batch_log["first_page_ms"]) if batch_log.get("first_page_ms") else None
            ),
            "pages_opened": int(batch_log.get("pages_opened", 0)),
            "pages_closed": int(batch_log.get("pages_closed", 0)),
            "item_elapsed_ms": item_elapsed_ms,
        }
        batch_stats.append(batch_stat)
        if args.settle > 0:
            time.sleep(args.settle)
        memory = _browser_process_tree()
        memory_series.append(
            {
                "batch_index": batch_index,
                "elapsed_s": round(elapsed_s, 3),
                "browser_memory": memory,
            }
        )
        print(
            f"[{batch_index}/{total_batches}] ids={','.join(batch_stat['sample_ids'])} "
            f"elapsed={elapsed_s:.2f}s startup={batch_stat['startup_kind']} "
            f"startup_ms={batch_stat['startup_ms']} first_page_ms={batch_stat['first_page_ms']} "
            f"closed={batch_stat['closed']} suspect={batch_stat['suspect']} "
            f"unverified={batch_stat['unverified']} error={batch_stat['probe_error']} "
            f"skipped={batch_stat['skipped']} pages={batch_stat['pages_opened']}/"
            f"{batch_stat['pages_closed']} mem={memory['working_set_mb']}MB/"
            f"{memory['process_count']}proc",
            flush=True,
        )
        if batch_index < total_batches and args.interval > 0:
            time.sleep(args.interval)

    probe_logger.removeHandler(collector)
    for record in records.values():
        _attach_comparison(record, human)
    ordered_records = [records[sample_id] for sample_id in selected_ids if sample_id in records]

    for record in ordered_records:
        result = record["browser_result"]
        record["comparison"] = {
            "human_verdict_group": record.get("human_verdict_group"),
            "human_category": record.get("human_category"),
            "static_state": record["static_result"].get("state"),
            "static_reason": record["static_result"].get("reason"),
            "browser_state": result.get("state"),
            "browser_link": result.get("link"),
            "browser_reason": result.get("reason"),
        }

    browser_probe._shutdown_browser_probe()
    if args.settle > 0:
        time.sleep(args.settle)
    shutdown_memory = _browser_process_tree()

    summary = _build_summary(
        ordered_records,
        batch_stats,
        memory_series,
        shutdown_memory,
    )
    if out_dir is not None:
        _write_json(out_dir / "browser_validation_stats.json", summary)
        _write_json(
            out_dir / "browser_validation_cases.json",
            {"cases": ordered_records},
        )
    print(json.dumps(
        {
            "sample_count": summary["sample_count"],
            "human_verdicts": summary["human_verdicts"],
            "browser_reasons": summary["browser_reasons"],
            "known_closed_phrase": summary["known_closed_phrase"],
            "known_not_found": summary["known_not_found"],
            "prior_missed_fixed": summary["prior_missed_fixed"],
            "normal_open_false_closed": summary["normal_open_false_closed"],
            "human_unconfirmed_closed": summary["human_unconfirmed_closed"],
            "unconfirmed_reasons": summary["unconfirmed_reasons"],
            "rendered_success_rate": summary["rendered_success_rate"],
            "budget_completion": summary["budget_completion"],
            "batch_timing": summary["batch_timing"],
            "item_timing_ms": summary["item_timing_ms"],
            "cold_start": summary["cold_start"],
            "warm_start": summary["warm_start"],
            "peak_memory_mb": summary["memory"]["peak_working_set_mb"],
            "shutdown_memory": shutdown_memory,
        },
        ensure_ascii=False,
        indent=2,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
