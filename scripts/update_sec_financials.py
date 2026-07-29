#!/usr/bin/env python3
"""Refresh SEC-backed financial metrics for tracked US companies.

This script is deliberately conservative: it updates only financial highlights,
trend series, SEC filing checkpoints, and SEC source metadata. It does not touch
business descriptions, supply-chain research, revenue segment mix, or labels.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_COMPANIES_DIR = ROOT / "public" / "data" / "companies"
ROOT_COMPANIES_DIR = ROOT / "data" / "companies"

SEC_COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
SEC_USER_AGENT = os.getenv("SEC_USER_AGENT", "Stock-Checking research bot contact@example.com")
REQUEST_TIMEOUT = 30

SEC_RELEVANT_FORMS = {"10-K", "10-Q", "8-K", "20-F", "40-F", "6-K"}
SEC_ANNUAL_FORMS = {"10-K", "20-F", "40-F"}
SEC_QUARTERLY_FORMS = {"10-Q", "6-K"}
SEC_SINGLE_QUARTER_FRAME = re.compile(r"^CY\d{4}Q[1-4]$")
SEC_INSTANT_FRAME = re.compile(r"^CY\d{4}Q[1-4]I?$")

FINANCIAL_CONCEPTS = {
    "revenue": [
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "RevenueFromContractsWithCustomers",
        "Revenue",
        "Revenues",
        "SalesRevenueNet",
    ],
    "net_income": ["NetIncomeLoss", "ProfitLossAttributableToOwnersOfParent", "ProfitLoss"],
    "assets": ["Assets"],
    "cash_from_operations": [
        "NetCashProvidedByUsedInOperatingActivities",
        "CashFlowsFromUsedInOperatingActivities",
        "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
    ],
}
FINANCIAL_TAXONOMIES = ("us-gaap", "ifrs-full")
FINANCIAL_UNITS = {"USD", "EUR", "TWD", "CNY"}

METRIC_LABELS = {
    "revenue": ("revenue", "收入", "revenue"),
    "net_income": ("net income / loss", "净利润 / 净亏损", "net income / loss"),
    "assets": ("total assets", "总资产", "total assets"),
    "cash_from_operations": ("operating cash flow", "经营现金流", "operating cash flow"),
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def request_json(url: str) -> Any:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": SEC_USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "gzip, deflate",
        },
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        raw = response.read()
        if response.headers.get("Content-Encoding", "").lower() == "gzip" or raw.startswith(b"\x1f\x8b"):
            raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def sec_companyfacts(cik: str) -> dict[str, Any]:
    return request_json(SEC_COMPANYFACTS_URL.format(cik=cik.zfill(10)))


def sec_submissions(cik: str) -> dict[str, Any]:
    return request_json(SEC_SUBMISSIONS_URL.format(cik=cik.zfill(10)))


def archive_url(cik: str, accession: str, primary_doc: str) -> str:
    cik_int = str(int(cik))
    accession_no_dash = accession.replace("-", "")
    return f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{accession_no_dash}/{primary_doc}"


def pick_unit(units: dict[str, Any]) -> str | None:
    for unit in units:
        if unit in FINANCIAL_UNITS:
            return unit
    return None


def fact_sort_key(item: dict[str, Any]) -> tuple[str, str]:
    return (str(item.get("filed", "")), str(item.get("end", "")))


def pick_fact_series(companyfacts: dict[str, Any], concepts: list[str]) -> dict[str, Any] | None:
    facts_by_taxonomy = companyfacts.get("facts", {})
    candidates: list[dict[str, Any]] = []
    for taxonomy_index, taxonomy in enumerate(FINANCIAL_TAXONOMIES):
        taxonomy_concepts = facts_by_taxonomy.get(taxonomy, {})
        for concept_index, concept in enumerate(concepts):
            concept_data = taxonomy_concepts.get(concept)
            if not concept_data:
                continue
            unit = pick_unit(concept_data.get("units", {}))
            if not unit:
                continue
            facts = concept_data["units"][unit]
            relevant = [
                fact
                for fact in facts
                if fact.get("form") in SEC_RELEVANT_FORMS and isinstance(fact.get("val"), (int, float))
            ]
            if not relevant:
                continue
            candidates.append(
                {
                    "sortKey": (*max(fact_sort_key(fact) for fact in relevant), -taxonomy_index, -concept_index),
                    "taxonomy": taxonomy,
                    "concept": concept,
                    "label": concept_data.get("label") or concept,
                    "unit": unit,
                    "facts": facts,
                }
            )
    return max(candidates, key=lambda item: item["sortKey"]) if candidates else None


def normalized_fact(item: dict[str, Any], unit: str) -> dict[str, Any]:
    return {
        "start": item.get("start"),
        "end": item.get("end"),
        "fy": item.get("fy"),
        "fp": item.get("fp"),
        "form": item.get("form"),
        "filed": item.get("filed"),
        "frame": item.get("frame"),
        "value": item.get("val"),
        "unit": unit,
        "accession": item.get("accn"),
    }


def parse_fact_date(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None


def fact_duration_days(fact: dict[str, Any]) -> int | None:
    start = parse_fact_date(fact.get("start"))
    end = parse_fact_date(fact.get("end"))
    if not start or not end:
        return None
    return (end - start).days + 1


def fact_scope(fact: dict[str, Any]) -> str:
    days = fact_duration_days(fact)
    if days is None:
        return "instant" if not fact.get("start") else "period"
    if days <= 2:
        return "instant"
    if 70 <= days <= 110:
        return "single-quarter"
    if 120 <= days <= 320:
        return "year-to-date"
    if 330 <= days <= 380:
        return "annual"
    return "period"


def is_single_quarter_fact(fact: dict[str, Any]) -> bool:
    if fact_scope(fact) == "single-quarter":
        return True
    frame = fact.get("frame")
    return not fact.get("start") and isinstance(frame, str) and bool(SEC_SINGLE_QUARTER_FRAME.match(frame))


def is_quarterly_reporting_period_fact(fact: dict[str, Any]) -> bool:
    scope = fact_scope(fact)
    return scope in {"single-quarter", "year-to-date"}


def is_annual_period_fact(fact: dict[str, Any]) -> bool:
    return str(fact.get("fp") or "").upper() == "FY" and fact_scope(fact) == "annual"


def is_instant_fact(fact: dict[str, Any]) -> bool:
    if fact_scope(fact) == "instant":
        return True
    frame = fact.get("frame")
    return not fact.get("start") and (not frame or (isinstance(frame, str) and bool(SEC_INSTANT_FRAME.match(frame))))


def latest_facts(
    series: dict[str, Any],
    *,
    forms: set[str],
    limit: int,
    fact_filter: Any | None = None,
) -> list[dict[str, Any]]:
    unit = series["unit"]
    candidates = [
        fact
        for fact in series["facts"]
        if fact.get("form") in forms
        and isinstance(fact.get("val"), (int, float))
        and (fact_filter is None or fact_filter(fact))
    ]
    unique: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
    for fact in candidates:
        key = (fact.get("start"), fact.get("end"), fact_scope(fact))
        old = unique.get(key)
        if old is None or fact_sort_key(fact) > fact_sort_key(old):
            unique[key] = fact

    picked = sorted(unique.values(), key=lambda fact: (str(fact.get("end", "")), str(fact.get("filed", ""))), reverse=True)
    return [normalized_fact(fact, unit) for fact in picked[:limit]]


def scale_money(value: float, unit: str) -> tuple[float, str]:
    absolute = abs(value)
    if unit in FINANCIAL_UNITS:
        if absolute >= 1_000_000_000_000:
            return round(value / 1_000_000_000_000, 4), f"{unit} trillions"
        if absolute >= 1_000_000_000:
            return round(value / 1_000_000_000, 4), f"{unit} billions"
        return round(value / 1_000_000, 4), f"{unit} millions"
    return value, unit


def fact_end_key(fact: dict[str, Any] | None) -> str:
    if not fact:
        return ""
    return str(fact.get("end") or "")


def period_name(fact: dict[str, Any], *, annual: bool = False) -> dict[str, str]:
    fy = fact.get("fy")
    fp = str(fact.get("fp") or "").upper()
    end = fact.get("end") or ""
    scope = fact_scope(fact)
    if scope == "year-to-date":
        value = f"YTD through {end}" if end else "Year-to-date period"
        return {"period": value, "periodZh": f"截至 {end} 的年初至今" if end else "年初至今", "periodEn": value}
    if annual or fp == "FY":
        value = f"FY{fy}" if fy else end
        return {"period": value, "periodZh": f"{fy} 财年" if fy else end, "periodEn": value}
    if fy and fp.startswith("Q"):
        value = f"{fp} FY{fy}"
        return {"period": f"Quarter ended {end}", "periodZh": f"截至 {end} 的季度", "periodEn": value}
    return {"period": end, "periodZh": end, "periodEn": end}


def label_for(metric: str, fact: dict[str, Any], *, annual: bool = False) -> dict[str, str]:
    label, zh, en = METRIC_LABELS[metric]
    if metric == "cash_from_operations" and fact_scope(fact) == "year-to-date":
        label = "YTD operating cash flow"
        zh = "年初至今经营现金流"
        en = "YTD operating cash flow"
    fy = fact.get("fy")
    fp = str(fact.get("fp") or "").upper()
    prefix = f"FY{fy}" if annual or fp == "FY" else f"{fp} FY{fy}" if fy and fp.startswith("Q") else ""
    base = f"{prefix} {label}".strip()
    zh_prefix = f"{fy} 财年" if annual or fp == "FY" else f"{fy} 财年{fp.replace('Q', '第 ')} 财季" if fy and fp.startswith("Q") else ""
    return {
        "label": base or label,
        "labelZh": f"{zh_prefix} {zh}".strip(),
        "labelEn": base or en,
    }


def highlight(metric: str, fact: dict[str, Any], source_id: str, *, annual: bool = False) -> dict[str, Any]:
    value, unit = scale_money(float(fact["value"]), fact["unit"])
    return {
        **label_for(metric, fact, annual=annual),
        "value": value,
        "unit": unit,
        **period_name(fact, annual=annual),
        "sourceIds": [source_id],
    }


def trend_point(fact: dict[str, Any]) -> dict[str, Any]:
    value, _ = scale_money(float(fact["value"]), fact["unit"])
    end = fact.get("end") or ""
    scope = fact_scope(fact)
    if scope == "annual":
        period = {
            "period": end,
            "periodZh": f"截至 {end} 的财年",
            "periodEn": f"Fiscal year ended {end}",
        }
    elif scope == "year-to-date":
        period = {
            "period": end,
            "periodZh": f"截至 {end} 的年初至今",
            "periodEn": f"YTD through {end}",
        }
    elif scope == "single-quarter":
        period = {
            "period": end,
            "periodZh": f"截至 {end} 的季度",
            "periodEn": f"Quarter ended {end}",
        }
    else:
        period = period_name(fact, annual=str(fact.get("fp") or "").upper() == "FY")
    return {
        "period": period["period"],
        "periodZh": period["periodZh"],
        "periodEn": period["periodEn"],
        "value": value,
    }


def trend_series(
    metric: str,
    facts: list[dict[str, Any]],
    source_id: str,
    *,
    cadence: str,
) -> dict[str, Any] | None:
    if len(facts) < 2:
        return None
    facts_chrono = sorted(facts, key=lambda fact: (str(fact.get("end", "")), str(fact.get("start", ""))))
    _, unit = scale_money(float(facts_chrono[-1]["value"]), facts_chrono[-1]["unit"])
    label, zh, en = METRIC_LABELS[metric]
    cadence_label = "Quarterly" if cadence == "quarterly" else "Annual"
    cadence_zh = "财季" if cadence == "quarterly" else "年度"
    note: dict[str, str] = {}
    if metric == "cash_from_operations" and any(fact_scope(fact) == "year-to-date" for fact in facts_chrono):
        label = "operating cash flow as reported"
        zh = "按披露周期经营现金流"
        en = "operating cash flow as reported"
        note = {
            "note": "SEC companyfacts often reports operating cash flow year-to-date for interim filings; periods are labeled by reporting-period end date.",
            "noteZh": "SEC companyfacts 常以年初至今口径披露中期经营现金流；趋势点以报告期截止日标注。",
            "noteEn": "SEC companyfacts often reports operating cash flow year-to-date for interim filings; periods are labeled by reporting-period end date.",
        }
    return {
        "id": f"{cadence}-{metric.replace('_', '-')}",
        "label": f"{cadence_label} {label}",
        "labelZh": f"{cadence_zh}{zh}",
        "labelEn": f"{cadence_label} {en}",
        "unit": unit,
        "cadence": cadence,
        "sourceIds": [source_id],
        **note,
        "points": [{**trend_point(fact), "sourceIds": [source_id]} for fact in facts_chrono],
    }


def source_payload(company_id: str, cik: str, name: str) -> dict[str, Any]:
    title = f"{name} SEC Companyfacts XBRL data"
    return {
        "id": f"{company_id}-sec-companyfacts",
        "title": title,
        "titleZh": f"{name} SEC Companyfacts XBRL 数据",
        "titleEn": title,
        "publisher": "SEC EDGAR",
        "url": SEC_COMPANYFACTS_URL.format(cik=cik.zfill(10)),
        "accessedAt": today(),
        "type": "sec",
        "evidenceLevel": "strong",
        "evidenceLevelZh": "强证据",
        "evidenceLevelEn": "Strong",
    }


def submissions_source_payload(company_id: str, cik: str, name: str) -> dict[str, Any]:
    title = f"{name} SEC submissions data"
    return {
        "id": f"{company_id}-sec-submissions",
        "title": title,
        "titleZh": f"{name} SEC submissions 数据",
        "titleEn": title,
        "publisher": "SEC EDGAR",
        "url": SEC_SUBMISSIONS_URL.format(cik=cik.zfill(10)),
        "accessedAt": today(),
        "type": "sec",
        "evidenceLevel": "strong",
        "evidenceLevelZh": "强证据",
        "evidenceLevelEn": "Strong",
    }


def upsert_source(report: dict[str, Any], source: dict[str, Any]) -> None:
    sources = report.setdefault("sources", [])
    for old in sources:
        if old.get("id") == source["id"]:
            old.update(source)
            return
    sources.append(source)


def extract_filings(submissions: dict[str, Any], cik: str, forms: set[str]) -> list[dict[str, Any]]:
    recent = submissions.get("filings", {}).get("recent", {})
    filings: list[dict[str, Any]] = []
    for index, form in enumerate(recent.get("form", [])):
        if form not in forms:
            continue
        accession = recent["accessionNumber"][index]
        primary_doc = recent["primaryDocument"][index]
        filed_at = recent["filingDate"][index]
        filings.append(
            {
                "form": form,
                "filedAt": filed_at,
                "reportDate": recent.get("reportDate", [""])[index],
                "title": f"{form} filed {filed_at}",
                "url": archive_url(cik, accession, primary_doc),
            }
        )
        if len(filings) >= 12:
            break
    return filings


def upsert_sec_news(report: dict[str, Any], filing: dict[str, Any], source_id: str) -> bool:
    if not filing:
        return False
    date = filing.get("filedAt") or today()
    form = filing.get("form", "filing")
    title = f"Latest SEC filing: {form}"
    news = report.setdefault("news", [])
    existing = next((item for item in news if item.get("title") == title and item.get("date") == date), None)
    payload = {
        "date": date,
        "title": title,
        "titleZh": f"最新 SEC 文件：{form}",
        "titleEn": title,
        "category": "SEC filing",
        "categoryZh": "SEC 文件",
        "categoryEn": "SEC filing",
        "summary": f"SEC submissions show a {form} filed on {date}; report date {filing.get('reportDate') or 'n/a'}.",
        "summaryZh": f"SEC submissions 显示公司于 {date} 提交 {form}；报告期为 {filing.get('reportDate') or 'n/a'}。",
        "summaryEn": f"SEC submissions show a {form} filed on {date}; report date {filing.get('reportDate') or 'n/a'}.",
        "impact": "Used as the latest public filing checkpoint; scheduled daily refresh remains paused.",
        "impactZh": "作为最新公开文件检查点；每日定时刷新仍暂停。",
        "impactEn": "Used as the latest public filing checkpoint; scheduled daily refresh remains paused.",
        "sourceIds": [source_id],
    }
    if existing:
        changed = existing != payload
        existing.update(payload)
    else:
        news.insert(0, payload)
        changed = True
    news.sort(key=lambda entry: entry.get("date", ""), reverse=True)
    report["news"] = news[:24]
    return changed


def build_financials(report: dict[str, Any], companyfacts: dict[str, Any], source_id: str) -> dict[str, Any] | None:
    series = {
        metric: pick_fact_series(companyfacts, concepts)
        for metric, concepts in FINANCIAL_CONCEPTS.items()
    }
    if not any(series.values()):
        return None

    highlights: list[dict[str, Any]] = []
    highlighted_metrics: set[str] = set()
    latest_quarter_label = ""
    latest_annual_label = ""
    latest_core_end = ""

    for metric in ("revenue", "net_income"):
        metric_series = series.get(metric)
        if not metric_series:
            continue
        facts = latest_facts(metric_series, forms=SEC_QUARTERLY_FORMS, limit=1, fact_filter=is_single_quarter_fact)
        if facts:
            highlights.append(highlight(metric, facts[0], source_id))
            highlighted_metrics.add(metric)
            latest_core_end = max(latest_core_end, fact_end_key(facts[0]))
            latest_quarter_label = latest_quarter_label or label_for(metric, facts[0])["label"].split(" revenue")[0]

    for metric in ("revenue", "net_income"):
        if metric in highlighted_metrics:
            continue
        metric_series = series.get(metric)
        if not metric_series:
            continue
        facts = latest_facts(metric_series, forms=SEC_ANNUAL_FORMS, limit=1, fact_filter=is_annual_period_fact)
        if facts:
            highlights.append(highlight(metric, facts[0], source_id, annual=True))
            highlighted_metrics.add(metric)
            latest_core_end = max(latest_core_end, fact_end_key(facts[0]))
            latest_annual_label = latest_annual_label or label_for(metric, facts[0], annual=True)["label"].split(" revenue")[0]

    assets_series = series.get("assets")
    if assets_series:
        facts = latest_facts(assets_series, forms=SEC_QUARTERLY_FORMS | SEC_ANNUAL_FORMS, limit=1, fact_filter=is_instant_fact)
        if facts:
            highlights.append(highlight("assets", facts[0], source_id))
            highlighted_metrics.add("assets")

    cfo_series = series.get("cash_from_operations")
    if cfo_series:
        facts = latest_facts(cfo_series, forms=SEC_QUARTERLY_FORMS, limit=1, fact_filter=is_quarterly_reporting_period_fact)
        if facts and (not latest_core_end or fact_end_key(facts[0]) >= latest_core_end):
            highlights.append(highlight("cash_from_operations", facts[0], source_id))
            highlighted_metrics.add("cash_from_operations")
        else:
            annual_facts = latest_facts(cfo_series, forms=SEC_ANNUAL_FORMS, limit=1, fact_filter=is_annual_period_fact)
            if annual_facts:
                highlights.append(highlight("cash_from_operations", annual_facts[0], source_id, annual=True))
                highlighted_metrics.add("cash_from_operations")

    if not highlights:
        for metric in ("revenue", "net_income", "assets", "cash_from_operations"):
            metric_series = series.get(metric)
            if not metric_series:
                continue
            facts = latest_facts(metric_series, forms=SEC_ANNUAL_FORMS, limit=1)
            if facts:
                highlights.append(highlight(metric, facts[0], source_id, annual=True))
                latest_annual_label = latest_annual_label or label_for(metric, facts[0], annual=True)["label"].split(" revenue")[0]
            if len(highlights) >= 4:
                break

    trends = []
    for metric in ("revenue", "net_income", "cash_from_operations"):
        metric_series = series.get(metric)
        if not metric_series:
            continue
        fact_filter = is_quarterly_reporting_period_fact if metric == "cash_from_operations" else is_single_quarter_fact
        facts = latest_facts(metric_series, forms=SEC_QUARTERLY_FORMS, limit=8, fact_filter=fact_filter)
        if metric == "cash_from_operations" and latest_core_end and facts and fact_end_key(facts[0]) < latest_core_end:
            continue
        trend = trend_series(metric, facts, source_id, cadence="quarterly")
        if trend:
            trends.append(trend)

    for metric in ("revenue", "net_income", "assets"):
        metric_series = series.get(metric)
        if not metric_series:
            continue
        facts = latest_facts(metric_series, forms=SEC_ANNUAL_FORMS, limit=5, fact_filter=is_annual_period_fact)
        trend = trend_series(metric, facts, source_id, cadence="annual")
        if trend:
            trends.append(trend)
            if not latest_annual_label:
                latest_annual_label = label_for(metric, facts[0], annual=True)["label"].split(" revenue")[0]

    old_financials = report.get("financials", {})
    latest_text_parts = []
    if latest_quarter_label:
        latest_text_parts.append(latest_quarter_label)
    if latest_annual_label:
        latest_text_parts.append(f"{latest_annual_label} baseline")
    latest_text = " / ".join(latest_text_parts) or "Latest SEC companyfacts candidates"

    return {
        **old_financials,
        "latestPeriod": latest_text,
        "latestPeriodZh": f"{latest_text}；使用 SEC companyfacts 可核验候选",
        "latestPeriodEn": f"{latest_text}; SEC companyfacts-backed candidates",
        "highlights": highlights or old_financials.get("highlights", []),
        "trends": trends or old_financials.get("trends", []),
    }


def load_report(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def write_report(path: Path, report: dict[str, Any]) -> None:
    content = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    path.write_text(content, encoding="utf-8")
    mirror = ROOT_COMPANIES_DIR / path.name
    if mirror.exists():
        mirror.write_text(content, encoding="utf-8")


def update_report(path: Path) -> bool:
    report = load_report(path)
    sec = report.get("automation", {}).get("sec")
    if not sec or not sec.get("cik"):
        return False
    cik = str(sec["cik"])
    company_id = report["id"]
    name = report.get("name") or report.get("legalName") or report["ticker"]
    forms = set(sec.get("forms", [])) or SEC_RELEVANT_FORMS

    facts = sec_companyfacts(cik)
    submissions = sec_submissions(cik)
    source = source_payload(company_id, cik, name)
    submissions_source = submissions_source_payload(company_id, cik, name)
    upsert_source(report, source)
    upsert_source(report, submissions_source)

    filings = extract_filings(submissions, cik, forms)
    changed = False
    if filings and report.get("filings") != filings:
        report["filings"] = filings
        changed = True

    financials = build_financials(report, facts, source["id"])
    if financials and report.get("financials") != financials:
        report["financials"] = financials
        changed = True

    if filings:
        changed = upsert_sec_news(report, filings[0], submissions_source["id"]) or changed

    if changed:
        report["lastUpdated"] = utc_now()
        write_report(path, report)
    return changed


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh SEC-backed financial metrics.")
    parser.add_argument("--tickers", help="Comma-separated tickers or ids to update. Defaults to all SEC-enabled companies.")
    parser.add_argument("--sleep", type=float, default=0.15, help="Delay between companies.")
    args = parser.parse_args()

    selected = {item.strip().upper() for item in args.tickers.split(",")} if args.tickers else None
    changed = 0
    failures: list[dict[str, str]] = []
    for path in sorted(PUBLIC_COMPANIES_DIR.glob("*.json")):
        report = load_report(path)
        if selected and report.get("ticker", "").upper() not in selected and report.get("id", "").upper() not in selected:
            continue
        if not report.get("automation", {}).get("sec"):
            continue
        try:
            if update_report(path):
                changed += 1
                print(f"Updated SEC financials: {path.name}")
        except Exception as exc:  # noqa: BLE001
            failures.append({"file": path.name, "error": str(exc)})
            print(f"Warning: failed to update {path.name}: {exc}", file=sys.stderr)
        time.sleep(args.sleep)

    print(f"SEC financial refresh complete; changed={changed} failures={len(failures)}")
    if failures:
        (ROOT / "research" / "drafts" / "sec-financial-refresh-failures.json").write_text(
            json.dumps({"generatedAt": utc_now(), "failures": failures}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
