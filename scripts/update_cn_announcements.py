#!/usr/bin/env python3
"""Refresh announcement metadata for tracked A-share companies."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_COMPANIES_DIR = ROOT / "public" / "data" / "companies"
ROOT_COMPANIES_DIR = ROOT / "data" / "companies"
sys.path.insert(0, str(ROOT / "scripts"))

from research_pipeline import Target, fetch_cninfo_announcements, fetch_eastmoney_announcements  # noqa: E402

CATEGORY_LABELS = {
    "annual_report": ("Annual Report", "年报", "Annual report"),
    "q1_report": ("Quarterly Report", "一季报", "Quarterly report"),
    "half_year_report": ("Interim Report", "半年报", "Interim report"),
    "q3_report": ("Quarterly Report", "三季报", "Quarterly report"),
    "dividend": ("Dividend", "分红/权益分派", "Dividend"),
    "risk": ("Risk Announcement", "风险提示", "Risk announcement"),
    "investor_relations": ("Investor Relations", "投资者关系", "Investor relations"),
    "other": ("Announcement", "公告", "Announcement"),
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:58] or "announcement"


def source_id(report: dict[str, Any], announcement: dict[str, Any]) -> str:
    return f"{report['id']}-ann-{announcement.get('publishedAt', '')}-{slug(announcement.get('title', ''))}"


def source_payload(report: dict[str, Any], announcement: dict[str, Any]) -> dict[str, Any]:
    is_cninfo = announcement.get("source") == "CNINFO"
    category = announcement.get("category", "other")
    return {
        "id": source_id(report, announcement),
        "title": announcement["title"],
        "titleZh": announcement["title"],
        "titleEn": announcement["title"],
        "publisher": announcement.get("source") or "A-share announcement source",
        "url": announcement.get("url", ""),
        "publishedAt": announcement.get("publishedAt"),
        "accessedAt": today(),
        "type": "exchange" if is_cninfo else "news",
        "evidenceLevel": "strong" if is_cninfo else "medium",
        "evidenceLevelZh": "强证据" if is_cninfo else "中等证据",
        "evidenceLevelEn": "Strong" if is_cninfo else "Medium",
        "category": category,
    }


def upsert_source(report: dict[str, Any], source: dict[str, Any]) -> None:
    sources = report.setdefault("sources", [])
    for old in sources:
        if old.get("id") == source["id"]:
            old.update(source)
            return
    sources.append(source)


def filing_payload(announcement: dict[str, Any]) -> dict[str, Any]:
    category = announcement.get("category", "other")
    form, _, _ = CATEGORY_LABELS.get(category, CATEGORY_LABELS["other"])
    return {
        "form": form,
        "filedAt": announcement.get("publishedAt", ""),
        "reportDate": "",
        "title": announcement.get("title", ""),
        "url": announcement.get("url", ""),
    }


def news_payload(report: dict[str, Any], announcement: dict[str, Any]) -> dict[str, Any]:
    category = announcement.get("category", "other")
    _, category_zh, category_en = CATEGORY_LABELS.get(category, CATEGORY_LABELS["other"])
    title = announcement.get("title", "")
    date = announcement.get("publishedAt", today())
    if category in {"annual_report", "q1_report", "half_year_report", "q3_report"}:
        summary_zh = "公司发布定期报告，财务基准、收入结构和经营现金流需要以公告 PDF 为准继续复核。"
        summary_en = "The company released a periodic report; financial baseline, revenue mix, and operating cash flow should be reviewed against the announcement PDF."
        impact_zh = "用于提示财报基准可能需要人工更新；数值字段不从公告标题自动推断。"
        impact_en = "Flags that the financial baseline may need manual update; numeric fields are not inferred from announcement titles."
    elif category == "risk":
        summary_zh = "公司发布风险提示或异常波动公告，需要关注估值、传闻澄清、订单/产能和监管风险。"
        summary_en = "The company released a risk or abnormal-trading announcement; watch valuation, rumor clarification, orders/capacity, and regulatory risk."
        impact_zh = "作为风险跟踪线索，不直接视为基本面改善或恶化。"
        impact_en = "Used as a risk-monitoring lead, not as direct proof of fundamental improvement or deterioration."
    elif category == "investor_relations":
        summary_zh = "公司发布投资者关系或调研记录，可用于追踪客户需求、产能、产品进展和产业链位置。"
        summary_en = "The company released an investor-relations or research-meeting record; use it to track customer demand, capacity, product progress, and value-chain position."
        impact_zh = "需要阅读原文后再更新供应链、业务和趋势判断。"
        impact_en = "Read the source before updating supply-chain, business, and trend judgments."
    else:
        summary_zh = "公司发布公告，作为最新公开信息线索。"
        summary_en = "The company released an announcement, used as a latest public-information lead."
        impact_zh = "需要结合公告全文判断业务影响。"
        impact_en = "Business impact should be judged from the full announcement."

    return {
        "date": date,
        "title": title,
        "titleZh": title,
        "titleEn": title,
        "category": category_en,
        "categoryZh": category_zh,
        "categoryEn": category_en,
        "summary": summary_zh,
        "summaryZh": summary_zh,
        "summaryEn": summary_en,
        "impact": impact_zh,
        "impactZh": impact_zh,
        "impactEn": impact_en,
        "sourceIds": [source_id(report, announcement)],
    }


def fetch_announcements(report: dict[str, Any], limit: int) -> list[dict[str, Any]]:
    target = Target(
        query=str(report["ticker"]),
        market="CN",
        exchange=report.get("exchange"),
        name=report.get("name"),
    )
    announcements = fetch_cninfo_announcements(target, page_size=limit)
    if announcements:
        return announcements
    return fetch_eastmoney_announcements(target, page_size=limit)


def write_report(path: Path, report: dict[str, Any]) -> None:
    content = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    path.write_text(content, encoding="utf-8")
    mirror = ROOT_COMPANIES_DIR / path.name
    if mirror.exists():
        mirror.write_text(content, encoding="utf-8")


def update_report(path: Path, limit: int) -> bool:
    report = json.loads(path.read_text(encoding="utf-8"))
    if report.get("market") != "CN":
        return False

    announcements = fetch_announcements(report, limit)
    if not announcements:
        return False

    important = [item for item in announcements if item.get("category") != "other"]
    chosen = (important or announcements)[:12]
    for announcement in chosen:
        upsert_source(report, source_payload(report, announcement))

    filings = [filing_payload(item) for item in chosen]
    news_candidates = [news_payload(report, item) for item in chosen[:8]]
    existing_keys = {(item.get("date"), item.get("title")) for item in report.get("news", [])}
    news = list(report.get("news", []))
    for item in news_candidates:
        key = (item.get("date"), item.get("title"))
        if key not in existing_keys:
            news.append(item)
            existing_keys.add(key)
    news.sort(key=lambda entry: entry.get("date", ""), reverse=True)

    changed = report.get("filings") != filings or report.get("news") != news[:24]
    if changed:
        report["filings"] = filings
        report["news"] = news[:24]
        report["lastUpdated"] = utc_now()
        write_report(path, report)
    return changed


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh A-share announcement metadata.")
    parser.add_argument("--tickers", help="Comma-separated tickers or ids to update. Defaults to all CN companies.")
    parser.add_argument("--limit", type=int, default=40)
    args = parser.parse_args()

    selected = {item.strip().upper() for item in args.tickers.split(",")} if args.tickers else None
    changed = 0
    failures: list[dict[str, str]] = []
    for path in sorted(PUBLIC_COMPANIES_DIR.glob("*.json")):
        report = json.loads(path.read_text(encoding="utf-8"))
        if selected and report.get("ticker", "").upper() not in selected and report.get("id", "").upper() not in selected:
            continue
        if report.get("market") != "CN":
            continue
        try:
            if update_report(path, args.limit):
                changed += 1
                print(f"Updated CN announcements: {path.name}")
        except Exception as exc:  # noqa: BLE001
            failures.append({"file": path.name, "error": str(exc)})
            print(f"Warning: failed to update {path.name}: {exc}", file=sys.stderr)

    print(f"CN announcement refresh complete; changed={changed} failures={len(failures)}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
