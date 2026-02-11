#!/usr/bin/env python3
"""
Download UWMP documents by year and agency from wuedata.water.ca.gov.
"""

from __future__ import annotations

import argparse
import csv
import concurrent.futures
import difflib
import html
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


BASE_URL = "https://wuedata.water.ca.gov"

UWMP_WEB_YEARS = ("2015", "2020")
BOX_ARCHIVE_YEARS = ("2000", "2005", "2010")
AVAILABLE_YEARS = tuple(sorted(UWMP_WEB_YEARS + BOX_ARCHIVE_YEARS))

BOX_SHARE_URLS = {
    # Source: current WUEdata homepage links.
    "2010": "https://cadwr.box.com/s/6e6b4fr5orcqulf2pbu8v23ep4mo93ar",
    "2005": "https://cadwr.box.com/s/s570qw3wi8y8ocz5ljr4df7y7xhsws89",
    "2000": "https://cadwr.app.box.com/s/bc69klp5oocilnf57hh0bs0htzbrdpfw?page=2",
}
FUZZY_2005_THRESHOLD = 0.80


@dataclass(frozen=True)
class AgencyPlan:
    year: str
    name: str
    plan_id: str


@dataclass(frozen=True)
class RemoteFile:
    year: str
    agency: str
    url: str
    filename: str
    description: str


@dataclass(frozen=True)
class BoxContext:
    share_name: str
    base_share_url: str


def fetch_text(url: str, *, timeout: int = 60) -> str:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            ),
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


def fetch_bytes(url: str, *, timeout: int = 120) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            ),
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def normalize_agency_name(raw: str) -> str:
    return " ".join(raw.split())


def normalize_for_fuzzy(name: str) -> str:
    # Expand compressed labels commonly used in 2005 archive names.
    value = re.sub(r"([a-z])([A-Z])", r"\1 \2", name)
    value = re.sub(r"([A-Za-z])([0-9])", r"\1 \2", value)
    value = re.sub(r"([0-9])([A-Za-z])", r"\1 \2", value)
    value = value.lower()
    substitutions = [
        (r"&", " and "),
        (r"\bpuc\b", "public utilities commission"),
        (r"\bmud\b", "municipal utility district"),
        (r"\bmwd\b", "municipal water district"),
        (r"\bwd\b", "water district"),
        (r"\bwa\b", "water agency"),
        (r"\bid\b", "irrigation district"),
        (r"\bdept\b", "department"),
        (r"\bco\b", "county"),
        (r"\bcityof\b", "city of"),
    ]
    for pattern, repl in substitutions:
        value = re.sub(pattern, repl, value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())


def core_name_tokens(name: str) -> set[str]:
    stop = {
        "water",
        "district",
        "municipal",
        "city",
        "county",
        "agency",
        "public",
        "utilities",
        "commission",
        "department",
        "service",
        "company",
        "of",
        "and",
        "the",
        "co",
        "wa",
        "wd",
        "mwd",
        "id",
        "valley",
        "san",
        "santa",
        "los",
    }
    return {t for t in normalize_for_fuzzy(name).split() if t not in stop and len(t) > 1}


def fuzzy_similarity(a: str, b: str) -> float:
    a_norm = normalize_for_fuzzy(a)
    b_norm = normalize_for_fuzzy(b)
    if not a_norm or not b_norm:
        return 0.0
    ratio = difflib.SequenceMatcher(None, a_norm, b_norm).ratio()
    a_tokens = set(a_norm.split())
    b_tokens = set(b_norm.split())
    jaccard = len(a_tokens & b_tokens) / max(1, len(a_tokens | b_tokens))
    return max(ratio, jaccard)


def slugify(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip())
    safe = re.sub(r"_+", "_", safe).strip("_")
    return safe or "untitled"


def get_listing_url(year: str) -> str:
    if year == "2015":
        return f"{BASE_URL}/uwmp_plans.asp"
    if year == "2020":
        return f"{BASE_URL}/uwmp_plans.asp?cmd=2020"
    raise ValueError(f"Unsupported year: {year}")


def extract_box_poststream(html_text: str) -> dict:
    match = re.search(r"Box\.postStreamData\s*=\s*(\{.*?\})\s*;</script>", html_text, re.DOTALL)
    if not match:
        raise ValueError("Could not locate Box.postStreamData in Box archive page")
    try:
        return json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Failed to parse Box embedded JSON: {exc}") from exc


def parse_box_share_name(share_url: str) -> str:
    parsed = urllib.parse.urlparse(share_url)
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 2 and parts[0] == "s":
        return parts[1]
    raise ValueError(f"Invalid Box share URL: {share_url}")


def box_base_share_url(share_url: str) -> str:
    share_name = parse_box_share_name(share_url)
    return f"https://cadwr.box.com/s/{share_name}"


def build_box_url(base_share_url: str, folder_id: str | None = None, page: int = 1) -> str:
    url = base_share_url
    if folder_id:
        url = f"{url}/folder/{folder_id}"
    if page > 1:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}page={page}"
    return url


def get_box_context(year: str) -> BoxContext:
    share_url = BOX_SHARE_URLS[year]
    return BoxContext(
        share_name=parse_box_share_name(share_url),
        base_share_url=box_base_share_url(share_url),
    )


def list_box_folder_items(ctx: BoxContext, folder_id: str | None = None) -> tuple[str, str, list[dict]]:
    page = 1
    all_items: list[dict] = []
    current_folder_id = ""
    current_folder_name = ""
    while True:
        url = build_box_url(ctx.base_share_url, folder_id=folder_id, page=page)
        body = fetch_text(url)
        post = extract_box_poststream(body)
        folder_data = post.get("/app-api/enduserapp/shared-folder")
        if not isinstance(folder_data, dict):
            raise ValueError("Box shared-folder payload missing in archive response")

        current_folder_id = str(folder_data.get("currentFolderID", ""))
        current_folder_name = str(folder_data.get("currentFolderName", ""))
        items = folder_data.get("items", [])
        if isinstance(items, list):
            all_items.extend(items)

        page_count = int(folder_data.get("pageCount", 1) or 1)
        page_number = int(folder_data.get("pageNumber", page) or page)
        if page_number >= page_count:
            break
        page += 1

    return current_folder_id, current_folder_name, all_items


def list_box_agencies_for_year(year: str) -> list[AgencyPlan]:
    ctx = get_box_context(year)
    _folder_id, _folder_name, items = list_box_folder_items(ctx, folder_id=None)
    plans: list[AgencyPlan] = []
    seen: set[tuple[str, str]] = set()

    for item in items:
        if item.get("type") != "folder":
            continue
        plan_id = str(item.get("id", "")).strip()
        name = normalize_agency_name(str(item.get("name", "")).strip())
        if not plan_id or not name:
            continue
        key = (name.lower(), plan_id)
        if key in seen:
            continue
        seen.add(key)
        plans.append(AgencyPlan(year=year, name=name, plan_id=plan_id))

    plans.sort(key=lambda p: p.name.lower())
    return plans


def list_agencies_for_year(year: str) -> list[AgencyPlan]:
    if year in UWMP_WEB_YEARS:
        page = fetch_text(get_listing_url(year))
        pattern = re.compile(
            r"displayUWMPDocuments\('([^']+)',\s*([0-9]+),\s*'UWMPDocs'\)",
            flags=re.IGNORECASE,
        )
        seen: set[tuple[str, str]] = set()
        plans: list[AgencyPlan] = []
        for raw_name, plan_id in pattern.findall(page):
            name = normalize_agency_name(html.unescape(raw_name))
            key = (name.lower(), plan_id)
            if key in seen:
                continue
            seen.add(key)
            plans.append(AgencyPlan(year=year, name=name, plan_id=plan_id))
        plans.sort(key=lambda p: p.name.lower())
        return plans

    if year in BOX_ARCHIVE_YEARS:
        return list_box_agencies_for_year(year)

    raise ValueError(f"Unsupported year: {year}")


def fetch_documents_for_plan(plan: AgencyPlan) -> list[RemoteFile]:
    if plan.year in UWMP_WEB_YEARS:
        query = urllib.parse.urlencode(
            {
                "wuedata_plan_report_year": plan.year,
                "wuedata_plan_id": plan.plan_id,
                "doc_type": "UWMPDocs",
            }
        )
        url = f"{BASE_URL}/uwmp_plans_ajax.asp?{query}"
        body = fetch_text(url)
        link_pattern = re.compile(
            r'<a[^>]*href="([^"]+)"[^>]*>([^<]+)</a>',
            flags=re.IGNORECASE,
        )
        desc_pattern = re.compile(
            r"<td style=\"white-space: nowrap;\">[^<]*</td>\s*<td>([^<]*)</td>\s*<td><a",
            flags=re.IGNORECASE,
        )
        descriptions = [html.unescape(x).strip() for x in desc_pattern.findall(body)]
        docs: list[RemoteFile] = []
        for idx, (href, link_text) in enumerate(link_pattern.findall(body)):
            filename = html.unescape(link_text).strip()
            if not filename:
                continue
            absolute = urllib.parse.urljoin(BASE_URL, html.unescape(href).strip())
            description = descriptions[idx] if idx < len(descriptions) else ""
            docs.append(
                RemoteFile(
                    year=plan.year,
                    agency=plan.name,
                    url=absolute,
                    filename=filename,
                    description=description,
                )
            )
        return docs

    if plan.year in BOX_ARCHIVE_YEARS:
        ctx = get_box_context(plan.year)
        queue = [plan.plan_id]
        seen_folders: set[str] = set()
        docs: list[RemoteFile] = []

        while queue:
            folder_id = queue.pop(0)
            if folder_id in seen_folders:
                continue
            seen_folders.add(folder_id)
            _current_id, current_folder_name, items = list_box_folder_items(ctx, folder_id=folder_id)
            for item in items:
                item_type = str(item.get("type", ""))
                item_id = str(item.get("id", "")).strip()
                item_name = str(item.get("name", "")).strip()
                if item_type == "folder" and item_id:
                    queue.append(item_id)
                    continue
                if item_type != "file" or not item_id or not item_name:
                    continue

                download_url = (
                    "https://cadwr.app.box.com/index.php?rm=box_download_shared_file"
                    f"&shared_name={urllib.parse.quote(ctx.share_name)}"
                    f"&file_id=f_{urllib.parse.quote(item_id)}"
                )
                docs.append(
                    RemoteFile(
                        year=plan.year,
                        agency=plan.name,
                        url=download_url,
                        filename=item_name,
                        description=current_folder_name,
                    )
                )
        return docs

    raise ValueError(f"Unsupported year: {plan.year}")


def filter_agencies(
    plans: Iterable[AgencyPlan], contains: list[str], regex: list[str]
) -> list[AgencyPlan]:
    contains_l = [c.lower() for c in contains]
    regexes = [re.compile(r, flags=re.IGNORECASE) for r in regex]
    result: list[AgencyPlan] = []
    for plan in plans:
        name_l = plan.name.lower()
        if contains_l and not all(term in name_l for term in contains_l):
            continue
        if regexes and not all(rx.search(plan.name) for rx in regexes):
            continue
        result.append(plan)
    return result


def download_one(remote: RemoteFile, output_dir: Path, overwrite: bool) -> tuple[str, str]:
    agency_dir = output_dir / remote.year / slugify(remote.agency)
    agency_dir.mkdir(parents=True, exist_ok=True)
    destination = agency_dir / remote.filename
    if destination.exists() and not overwrite:
        return ("skip", str(destination))
    data = fetch_bytes(remote.url)
    destination.write_bytes(data)
    return ("ok", str(destination))


def parse_years(raw_years: str) -> list[str]:
    years = [y.strip() for y in raw_years.split(",") if y.strip()]
    invalid = [y for y in years if y not in AVAILABLE_YEARS]
    if invalid:
        valid = ", ".join(AVAILABLE_YEARS)
        raise ValueError(f"Unsupported year(s): {', '.join(invalid)}. Valid years: {valid}")
    if not years:
        raise ValueError("No years specified.")
    return years


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="List and download UWMP documents from wuedata.water.ca.gov"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    years_cmd = sub.add_parser("years", help="Show available years")
    years_cmd.set_defaults(command="years")

    agencies_cmd = sub.add_parser("agencies", help="List agencies for year(s)")
    agencies_cmd.add_argument("--years", default="2000,2005,2010,2015,2020", help="Comma-separated years")
    agencies_cmd.add_argument(
        "--contains",
        action="append",
        default=[],
        help="Case-insensitive text filter; repeatable",
    )
    agencies_cmd.add_argument(
        "--regex",
        action="append",
        default=[],
        help="Regex filter; repeatable",
    )

    docs_cmd = sub.add_parser("docs", help="List files that match filters")
    docs_cmd.add_argument("--years", default="2000,2005,2010,2015,2020", help="Comma-separated years")
    docs_cmd.add_argument("--contains", action="append", default=[])
    docs_cmd.add_argument("--regex", action="append", default=[])
    docs_cmd.add_argument(
        "--include-non-pdf",
        action="store_true",
        help="Include non-PDF files in output",
    )
    docs_cmd.add_argument(
        "--discovery-workers",
        type=int,
        default=8,
        help="Parallel workers for metadata discovery (default: 8)",
    )

    dl_cmd = sub.add_parser("download", help="Download files that match filters")
    dl_cmd.add_argument("--years", default="2000,2005,2010,2015,2020", help="Comma-separated years")
    dl_cmd.add_argument("--contains", action="append", default=[])
    dl_cmd.add_argument("--regex", action="append", default=[])
    dl_cmd.add_argument(
        "--include-non-pdf",
        action="store_true",
        help="Also download non-PDF files",
    )
    dl_cmd.add_argument("--output-dir", default="./downloads", help="Output directory")
    dl_cmd.add_argument("--overwrite", action="store_true", help="Overwrite existing files")
    dl_cmd.add_argument(
        "--workers",
        type=int,
        default=6,
        help="Parallel download workers (default: 6)",
    )
    dl_cmd.add_argument(
        "--discovery-workers",
        type=int,
        default=8,
        help="Parallel workers for metadata discovery (default: 8)",
    )

    batch_cmd = sub.add_parser(
        "batch",
        help="Download from a spreadsheet-style CSV (columns: agency, years)",
    )
    batch_cmd.add_argument(
        "--input",
        required=True,
        help="CSV file path with headers (agency, years)",
    )
    batch_cmd.add_argument(
        "--default-years",
        default="2000,2005,2010,2015,2020",
        help="Fallback years when a row omits years",
    )
    batch_cmd.add_argument(
        "--include-non-pdf",
        action="store_true",
        help="Also download non-PDF files",
    )
    batch_cmd.add_argument("--output-dir", default="./downloads", help="Output directory")
    batch_cmd.add_argument("--overwrite", action="store_true", help="Overwrite existing files")
    batch_cmd.add_argument(
        "--workers",
        type=int,
        default=6,
        help="Parallel download workers (default: 6)",
    )
    batch_cmd.add_argument(
        "--discovery-workers",
        type=int,
        default=8,
        help="Parallel workers for metadata discovery (default: 8)",
    )

    return parser


def gather_plans(
    years: list[str], contains: list[str], regex: list[str], discovery_workers: int = 8
) -> list[AgencyPlan]:
    plans: list[AgencyPlan] = []
    workers = max(1, min(int(discovery_workers), len(years)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(list_agencies_for_year, year): year for year in years}
        for future in concurrent.futures.as_completed(futures):
            plans.extend(future.result())
    return filter_agencies(plans, contains, regex)


def is_pdf(filename: str) -> bool:
    return filename.lower().endswith(".pdf")


def command_years() -> int:
    print("Available UWMP years on WUEdata:")
    for year in AVAILABLE_YEARS:
        print(f"- {year}")
    return 0


def command_agencies(args: argparse.Namespace) -> int:
    years = parse_years(args.years)
    plans = gather_plans(years, args.contains, args.regex)
    if not plans:
        print("No agencies matched filters.", file=sys.stderr)
        return 1
    for plan in plans:
        print(f"{plan.year}\t{plan.plan_id}\t{plan.name}")
    print(f"\nMatched agencies: {len(plans)}", file=sys.stderr)
    return 0


def collect_docs(
    plans: list[AgencyPlan], include_non_pdf: bool, discovery_workers: int = 8
) -> list[RemoteFile]:
    docs: list[RemoteFile] = []
    workers = max(1, min(int(discovery_workers), len(plans)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(fetch_documents_for_plan, plan): plan for plan in plans}
        for future in concurrent.futures.as_completed(futures):
            plan_docs = future.result()
            for doc in plan_docs:
                if include_non_pdf or is_pdf(doc.filename):
                    docs.append(doc)
    return docs


def command_docs(args: argparse.Namespace) -> int:
    years = parse_years(args.years)
    plans = gather_plans(
        years, args.contains, args.regex, discovery_workers=args.discovery_workers
    )
    if not plans:
        print("No agencies matched filters.", file=sys.stderr)
        return 1
    docs = collect_docs(
        plans,
        include_non_pdf=args.include_non_pdf,
        discovery_workers=args.discovery_workers,
    )
    for doc in docs:
        print(f"{doc.year}\t{doc.agency}\t{doc.filename}\t{doc.url}")
    print(f"\nMatched agencies: {len(plans)} | Matched files: {len(docs)}", file=sys.stderr)
    return 0


def command_download(args: argparse.Namespace) -> int:
    years = parse_years(args.years)
    plans = gather_plans(
        years, args.contains, args.regex, discovery_workers=args.discovery_workers
    )
    if not plans:
        print("No agencies matched filters.", file=sys.stderr)
        return 1
    docs = collect_docs(
        plans,
        include_non_pdf=args.include_non_pdf,
        discovery_workers=args.discovery_workers,
    )
    if not docs:
        print("No files matched filters.", file=sys.stderr)
        return 1

    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    print(
        f"Downloading {len(docs)} file(s) from {len(plans)} agency plan(s) "
        f"into {output_dir}"
    )

    ok = 0
    skipped = 0
    failed = 0
    workers = max(1, int(args.workers))

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        future_map = {
            executor.submit(download_one, doc, output_dir, args.overwrite): doc for doc in docs
        }
        for future in concurrent.futures.as_completed(future_map):
            doc = future_map[future]
            try:
                status, path = future.result()
            except (OSError, urllib.error.URLError) as exc:
                failed += 1
                print(f"[ERR] {doc.agency} ({doc.year}) {doc.filename}: {exc}", file=sys.stderr)
                continue
            if status == "ok":
                ok += 1
                print(f"[OK] {path}")
            else:
                skipped += 1
                print(f"[SKIP] {path}")

    print(f"Done. downloaded={ok} skipped={skipped} failed={failed}", file=sys.stderr)
    return 0 if failed == 0 else 2


def canonical_row_key_map(row: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in row.items():
        if key is None:
            continue
        norm_key = key.strip().lower().replace(" ", "_")
        out[norm_key] = (value or "").strip()
    return out


def first_present(row: dict[str, str], candidates: list[str]) -> str:
    for name in candidates:
        if name in row and row[name]:
            return row[name]
    return ""


def read_batch_requests(input_csv: str, default_years: str) -> list[tuple[int, str, list[str]]]:
    requests: list[tuple[int, str, list[str]]] = []
    with open(input_csv, "r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError("CSV appears to be empty or missing headers.")
        for line_no, raw_row in enumerate(reader, start=2):
            row = canonical_row_key_map(raw_row)
            agency = first_present(row, ["agency", "water_agency", "supplier", "agency_name"])
            if not agency:
                continue
            years_raw = first_present(row, ["years", "year"]) or default_years
            years = parse_years(years_raw)
            requests.append((line_no, normalize_agency_name(agency), years))
    if not requests:
        raise ValueError("No valid rows found. Expected at least one row with an agency value.")
    return requests


def find_agency_plans_for_request(
    agency: str, years: list[str], plans_by_year: dict[str, list[AgencyPlan]]
) -> tuple[list[AgencyPlan], list[str]]:
    target = normalize_agency_name(agency).lower()
    matches: list[AgencyPlan] = []
    notes: list[str] = []

    for year in years:
        year_plans = plans_by_year.get(year, [])

        exact = [plan for plan in year_plans if plan.name.lower() == target]
        if exact:
            matches.extend(exact)
            continue

        startswith = [plan for plan in year_plans if plan.name.lower().startswith(target)]
        if startswith:
            matches.extend(startswith)
            continue

        contains = [plan for plan in year_plans if target in plan.name.lower()]
        if contains:
            matches.extend(contains)
            continue

        if year != "2005":
            continue

        # 2005 names are often abbreviated (e.g., MWD, PUC, CoWA).
        scored: list[tuple[float, int, int, AgencyPlan]] = []
        query_core = core_name_tokens(agency)
        for plan in year_plans:
            score = fuzzy_similarity(agency, plan.name)
            plan_core = core_name_tokens(plan.name)
            overlap = len(query_core & plan_core)
            subset = 1 if plan_core and plan_core.issubset(query_core) else 0
            scored.append((score, overlap, subset, plan))
        scored.sort(key=lambda x: (x[2], x[1], x[0]), reverse=True)
        if scored:
            best_score, best_overlap, best_subset, best_plan = scored[0]
        else:
            continue
        query_core_size = max(1, len(query_core))
        overlap_recall = best_overlap / query_core_size

        confident = best_score >= FUZZY_2005_THRESHOLD
        token_supported = (
            best_overlap >= 2 and best_score >= 0.68
        ) or (
            best_overlap >= 1 and overlap_recall >= 0.50 and best_score >= 0.62
        )
        subset_supported = (
            best_subset == 1
            and best_score >= 0.35
            and (
                best_overlap >= 2
                or (best_overlap == 1 and len(query_core) <= 2)
            )
        )

        if confident or token_supported or subset_supported:
            matches.append(best_plan)
            notes.append(
                "2005 fuzzy matched "
                f"'{agency}' -> '{best_plan.name}' "
                f"(score={best_score:.2f}, token_overlap={best_overlap}, "
                f"recall={overlap_recall:.2f}, subset={best_subset})"
            )
            continue

        # Final fallback for unique long token aliases (e.g., "Metropolitan").
        for token in sorted(query_core, key=len, reverse=True):
            if len(token) < 8:
                continue
            token_candidates = [
                plan
                for plan in year_plans
                if token in normalize_for_fuzzy(plan.name).split()
            ]
            if len(token_candidates) == 1:
                chosen = token_candidates[0]
                matches.append(chosen)
                notes.append(
                    "2005 token matched "
                    f"'{agency}' -> '{chosen.name}' "
                    f"(token={token})"
                )
                break

    dedup: dict[tuple[str, str], AgencyPlan] = {}
    for plan in matches:
        dedup[(plan.year, plan.plan_id)] = plan
    return list(dedup.values()), notes


def command_batch(args: argparse.Namespace) -> int:
    requests = read_batch_requests(args.input, args.default_years)
    years_needed = sorted({year for _line, _agency, years in requests for year in years})

    plans_by_year: dict[str, list[AgencyPlan]] = {}
    workers = max(1, min(int(args.discovery_workers), len(years_needed)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(list_agencies_for_year, year): year for year in years_needed}
        for future in concurrent.futures.as_completed(futures):
            year = futures[future]
            plans_by_year[year] = future.result()

    selected_plans: dict[tuple[str, str], AgencyPlan] = {}
    unresolved: list[tuple[int, str]] = []
    fuzzy_notes: list[tuple[int, str]] = []
    for line_no, agency, years in requests:
        matches, notes = find_agency_plans_for_request(agency, years, plans_by_year)
        if not matches:
            unresolved.append((line_no, agency))
            continue
        for note in notes:
            fuzzy_notes.append((line_no, note))
        for plan in matches:
            selected_plans[(plan.year, plan.plan_id)] = plan

    if unresolved:
        for line_no, agency in unresolved:
            print(
                f"[WARN] No agency match for row {line_no}: {agency}",
                file=sys.stderr,
            )
    if fuzzy_notes:
        for line_no, note in fuzzy_notes:
            print(f"[INFO] Row {line_no}: {note}", file=sys.stderr)

    plans = list(selected_plans.values())
    if not plans:
        print("No agencies matched from CSV.", file=sys.stderr)
        return 1

    docs = collect_docs(
        plans,
        include_non_pdf=args.include_non_pdf,
        discovery_workers=args.discovery_workers,
    )
    if not docs:
        print("No files matched from CSV selections.", file=sys.stderr)
        return 1

    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    print(
        f"Batch downloading {len(docs)} file(s) from {len(plans)} agency plan(s) "
        f"into {output_dir}"
    )

    ok = 0
    skipped = 0
    failed = 0
    workers = max(1, int(args.workers))

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        future_map = {
            executor.submit(download_one, doc, output_dir, args.overwrite): doc for doc in docs
        }
        for future in concurrent.futures.as_completed(future_map):
            doc = future_map[future]
            try:
                status, path = future.result()
            except (OSError, urllib.error.URLError) as exc:
                failed += 1
                print(f"[ERR] {doc.agency} ({doc.year}) {doc.filename}: {exc}", file=sys.stderr)
                continue
            if status == "ok":
                ok += 1
                print(f"[OK] {path}")
            else:
                skipped += 1
                print(f"[SKIP] {path}")

    print(
        f"Done. downloaded={ok} skipped={skipped} failed={failed} "
        f"unresolved_rows={len(unresolved)}",
        file=sys.stderr,
    )
    return 0 if failed == 0 else 2


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "years":
            return command_years()
        if args.command == "agencies":
            return command_agencies(args)
        if args.command == "docs":
            return command_docs(args)
        if args.command == "download":
            return command_download(args)
        if args.command == "batch":
            return command_batch(args)
        parser.error(f"Unknown command: {args.command}")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except urllib.error.URLError as exc:
        print(f"Network error: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
