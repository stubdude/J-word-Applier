from __future__ import annotations

import base64
import logging
import time
import re
from typing import Iterable, List

import requests
from bs4 import BeautifulSoup
from markdown import markdown as md_to_html

from .config import (
    GITHUB_OWNER,
    GITHUB_REPO,
    GITHUB_README_PATH,
    GITHUB_OFFSEASON_README_PATH,
    GITHUB_REPO_REFS,
    GITHUB_VANSH_OWNER,
    GITHUB_VANSH_REPO,
    GITHUB_VANSH_README_PATH,
    GITHUB_VANSH_REPO_REFS,
    GITHUB_TOKEN,
    GITHUB_HTTP_TIMEOUT,
    GITHUB_MAX_RETRIES,
    Posting,
    get_logger,
)

logger: logging.Logger = get_logger(__name__)


def _request_with_retries(sess: requests.Session, url: str, headers: dict | None = None) -> requests.Response:
    headers = headers or {}
    if GITHUB_TOKEN:
        headers = {**headers, "Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"}
    last_exc: Exception | None = None
    for attempt in range(1, GITHUB_MAX_RETRIES + 1):
        try:
            resp = sess.get(url, headers=headers, timeout=GITHUB_HTTP_TIMEOUT)
            if resp.status_code == 200:
                return resp
            if resp.status_code in {429, 500, 502, 503, 504}:
                delay = min(2 ** attempt, 10)
                logger.warning("GitHub GET %s -> %s, retrying in %ss", url, resp.status_code, delay)
                time.sleep(delay)
                continue
            resp.raise_for_status()
            return resp
        except Exception as e:
            last_exc = e
            delay = min(2 ** attempt, 10)
            logger.warning("Request failed (attempt %d/%d): %s; retrying in %ss", attempt, GITHUB_MAX_RETRIES, e, delay)
            time.sleep(delay)
    if last_exc:
        raise last_exc
    raise RuntimeError("Unknown error during GitHub request")


def fetch_readme_markdown(session: requests.Session | None = None) -> str:
    """Fetch README content trying multiple refs and APIs."""
    sess = session or requests.Session()

    for ref in GITHUB_REPO_REFS:
        # Try raw first
        raw_url = f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}/{ref}/{GITHUB_README_PATH}"
        try:
            resp = _request_with_retries(sess, raw_url)
            if resp.status_code == 200 and resp.text:
                logger.info("Fetched README via raw on ref=%s", ref)
                return resp.text
        except Exception as e:
            logger.info("Raw fetch failed on ref=%s: %s", ref, e)

        # Fallback to contents API
        contents_api = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/contents/{GITHUB_README_PATH}?ref={ref}"
        try:
            resp = _request_with_retries(sess, contents_api)
            data = resp.json()
            if data.get("encoding") == "base64":
                logger.info("Fetched README via contents API on ref=%s", ref)
                return base64.b64decode(data.get("content", "")).decode("utf-8", errors="ignore")
        except Exception as e:
            logger.info("Contents API fetch failed on ref=%s: %s", ref, e)

    raise RuntimeError("Unable to fetch README.md from GitHub on any configured ref")


def fetch_offseason_markdown(session: requests.Session | None = None) -> str:
    """Fetch Off-Season README content trying multiple refs and APIs.

    Uses GITHUB_OFFSEASON_README_PATH, typically "README-Off-Season.md".
    """
    sess = session or requests.Session()

    for ref in GITHUB_REPO_REFS:
        # Try raw first
        raw_url = f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}/{ref}/{GITHUB_OFFSEASON_README_PATH}"
        try:
            resp = _request_with_retries(sess, raw_url)
            if resp.status_code == 200 and resp.text:
                logger.info("Fetched Off-Season README via raw on ref=%s", ref)
                return resp.text
        except Exception as e:
            logger.info("Off-Season raw fetch failed on ref=%s: %s", ref, e)

        # Fallback to contents API
        contents_api = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/contents/{GITHUB_OFFSEASON_README_PATH}?ref={ref}"
        try:
            resp = _request_with_retries(sess, contents_api)
            data = resp.json()
            if data.get("encoding") == "base64":
                logger.info("Fetched Off-Season README via contents API on ref=%s", ref)
                return base64.b64decode(data.get("content", "")).decode("utf-8", errors="ignore")
        except Exception as e:
            logger.info("Off-Season contents API fetch failed on ref=%s: %s", ref, e)

    raise RuntimeError("Unable to fetch Off-Season README from GitHub on any configured ref")


def fetch_vansh_readme_markdown(session: requests.Session | None = None) -> str:
    """Fetch Vansh/Ouckah board README, trying multiple refs and APIs."""
    sess = session or requests.Session()
    # Raw first
    for ref in GITHUB_VANSH_REPO_REFS:
        raw_url = f"https://raw.githubusercontent.com/{GITHUB_VANSH_OWNER}/{GITHUB_VANSH_REPO}/{ref}/{GITHUB_VANSH_README_PATH}"
        try:
            resp = _request_with_retries(sess, raw_url)
            if resp.status_code == 200 and resp.text:
                logger.info("Fetched Vansh README via raw on ref=%s", ref)
                return resp.text
        except Exception as e:
            logger.info("Vansh raw fetch failed on ref=%s: %s", ref, e)
        contents_api = f"https://api.github.com/repos/{GITHUB_VANSH_OWNER}/{GITHUB_VANSH_REPO}/contents/{GITHUB_VANSH_README_PATH}?ref={ref}"
        try:
            resp = _request_with_retries(sess, contents_api)
            data = resp.json()
            if data.get("encoding") == "base64":
                logger.info("Fetched Vansh README via contents API on ref=%s", ref)
                return base64.b64decode(data.get("content", "")).decode("utf-8", errors="ignore")
        except Exception as e:
            logger.info("Vansh contents API fetch failed on ref=%s: %s", ref, e)
    raise RuntimeError("Unable to fetch Vansh README on any configured ref")


def _norm(text: str) -> str:
    return (text or "").strip().lower().replace(" ", "")


def parse_markdown_table(md_text: str) -> List[Posting]:
    """Parse the internships table from README markdown, filtering Age == 0d."""
    # 1) Markdown -> HTML -> parse table
    try:
        html = md_to_html(md_text, extensions=["tables"])  # type: ignore[arg-type]
        soup = BeautifulSoup(html, "lxml")
        postings: list[Posting] = []
        for table in soup.find_all("table"):
            headers = [th.get_text(strip=True) for th in table.find_all("th")]
            header_map = {h.lower(): idx for idx, h in enumerate(headers)}
            if not {"company", "role"}.issubset(header_map.keys()):
                continue
            comp_idx = header_map.get("company")
            role_idx = header_map.get("role")
            loc_idx = header_map.get("location")
            app_idx = header_map.get("application")
            age_idx = header_map.get("age")
            if comp_idx is None or role_idx is None or app_idx is None or age_idx is None:
                continue

            last_company: str | None = None
            for tr in table.find_all("tr"):
                tds = tr.find_all("td")
                if not tds:
                    continue

                def cell(idx: int | None) -> str:
                    if idx is None or idx >= len(tds):
                        return ""
                    return tds[idx].get_text(" ", strip=True)

                company_raw = cell(comp_idx)
                role = cell(role_idx)
                location = cell(loc_idx) if loc_idx is not None else None
                age_text = cell(age_idx)

                # Filter: Age must be exactly 0d (ignoring spaces/case)
                if _norm(age_text) != "0d":
                    continue

                if not role:
                    continue

                company = company_raw
                if company.startswith("↳") or company == "":
                    company = last_company or company_raw.lstrip("↳ ")
                else:
                    last_company = company_raw

                app_cell = tds[app_idx] if app_idx < len(tds) else None
                link = None
                if app_cell:
                    a = app_cell.find("a")
                    if a and a.get("href"):
                        link = a["href"].strip()
                if not link:
                    link = extract_first_link(app_cell.get_text(" ", strip=True) if app_cell else "")
                if not link:
                    continue

                postings.append(Posting(company=strip_markdown(company), role=strip_markdown(role), location=strip_markdown(location) if location else None, link=link))

            if postings:
                return postings
    except Exception as e:
        logger.info("HTML table parse failed, will fallback: %s", e)

    # 2) Fallback: pipe table heuristic
    lines = [line.strip() for line in md_text.splitlines() if line.strip()]
    table_start_idx = None
    header_regex = re.compile(r"\bCompany\b.*\bRole\b.*\bApplication\b", re.IGNORECASE)
    for i, line in enumerate(lines):
        if "|" in line and header_regex.search(line):
            table_start_idx = i
            break
    if table_start_idx is None:
        logger.warning("Could not find table header with Company/Role; returning empty list")
        return []

    header_parts = [h.strip().lower() for h in lines[table_start_idx].split("|")[1:-1]]
    header_map = {h: idx for idx, h in enumerate(header_parts)}
    comp_idx = header_map.get("company")
    role_idx = header_map.get("role")
    loc_idx = header_map.get("location")
    app_idx = header_map.get("application")
    age_idx = header_map.get("age")
    if comp_idx is None or role_idx is None or app_idx is None or age_idx is None:
        logger.warning("Header missing required columns; returning empty list")
        return []

    table_lines: list[str] = []
    for line in lines[table_start_idx:]:
        if "|" not in line:
            break
        table_lines.append(line)

    postings: list[Posting] = []
    data_rows = [row for row in table_lines[2:] if row.count("|") >= 2]
    last_company: str | None = None
    for row in data_rows:
        parts = [col.strip() for col in row.split("|")[1:-1]]
        if len(parts) < len(header_parts):
            continue
        company_raw = parts[comp_idx]
        role = parts[role_idx]
        location = parts[loc_idx] if loc_idx is not None else None
        application_html = parts[app_idx]
        age_text = parts[age_idx]

        if _norm(age_text) != "0d":
            continue

        company = company_raw
        if company.startswith("↳") or company == "":
            company = last_company or company_raw.lstrip("↳ ")
        else:
            last_company = company_raw

        link = extract_first_link(application_html)
        if not link:
            continue
        postings.append(Posting(company=strip_markdown(company), role=strip_markdown(role), location=strip_markdown(location) if location else None, link=link, raw_row=None))

    return postings


def parse_vansh_table(md_text: str, only_today: bool = False) -> List[Posting]:
    """Parse Vansh/Ouckah README table which is formatted by Date Posted instead of Age.

    - Columns expected: Company, Role, Location, Application/Link, Date Posted
    - Include all rows with an application link; ignore header/empty rows
    """
    try:
        from datetime import datetime
        today = datetime.now().date()

        def _is_today(text: str) -> bool:
            s = (text or "").strip()
            if not s:
                return False
            low = s.lower()
            if any(t in low for t in ["today", "posted today"]):
                return True
            # Accept formats like "Sep 23", "September 23"
            import re as _re
            m = _re.search(r"([A-Za-z]{3,9})\s+([0-9]{1,2})", s)
            if not m:
                return False
            mon_name = m.group(1)
            day = int(m.group(2))
            try:
                # Try both short and full month names
                for fmt in ("%b", "%B"):
                    try:
                        mon = datetime.strptime(mon_name, fmt).month
                        break
                    except Exception:
                        mon = None
                if not mon:
                    return False
                return today.month == mon and today.day == day
            except Exception:
                return False

        html = md_to_html(md_text, extensions=["tables"])  # type: ignore[arg-type]
        soup = BeautifulSoup(html, "lxml")
        postings: list[Posting] = []
        for table in soup.find_all("table"):
            headers = [th.get_text(strip=True) for th in table.find_all("th")]
            header_map = {h.lower(): idx for idx, h in enumerate(headers)}
            # Flexible app header
            app_idx = None
            for k in ("application/link", "application / link", "application", "link"):
                if k in header_map:
                    app_idx = header_map[k]
                    break
            comp_idx = header_map.get("company")
            role_idx = header_map.get("role")
            loc_idx = header_map.get("location")
            date_idx = header_map.get("date posted")
            if comp_idx is None or role_idx is None or app_idx is None:
                continue
            last_company: str | None = None
            for tr in table.find_all("tr"):
                tds = tr.find_all("td")
                if not tds:
                    continue
                def cell(idx: int | None) -> str:
                    if idx is None or idx >= len(tds):
                        return ""
                    return tds[idx].get_text(" ", strip=True)
                company_raw = cell(comp_idx)
                role = cell(role_idx)
                location = cell(loc_idx) if loc_idx is not None else None
                date_posted = cell(date_idx) if date_idx is not None else ""
                app_cell = tds[app_idx] if (app_idx is not None and app_idx < len(tds)) else None
                link = None
                if app_cell:
                    a = app_cell.find("a")
                    if a and a.get("href"):
                        link = a["href"].strip()
                if not link:
                    link = extract_first_link(app_cell.get_text(" ", strip=True) if app_cell else "")
                if not role or not (company_raw or last_company) or not link:
                    continue
                if only_today and not _is_today(date_posted):
                    continue
                company = company_raw
                if company.startswith("↳") or company == "":
                    company = last_company or company_raw.lstrip("↳ ")
                else:
                    last_company = company_raw
                postings.append(Posting(company=strip_markdown(company), role=strip_markdown(role), location=strip_markdown(location) if location else None, link=link))
            if postings:
                return postings
    except Exception as e:
        logger.info("Vansh HTML parse failed, will fallback: %s", e)

    # Fallback: pipe table heuristic without Age filter
    from datetime import datetime
    today = datetime.now().date()
    def _is_today(text: str) -> bool:
        s = (text or "").strip()
        if not s:
            return False
        low = s.lower()
        if any(t in low for t in ["today", "posted today"]):
            return True
        import re as _re
        m = _re.search(r"([A-Za-z]{3,9})\s+([0-9]{1,2})", s)
        if not m:
            return False
        mon_name = m.group(1)
        day = int(m.group(2))
        try:
            for fmt in ("%b", "%B"):
                try:
                    mon = datetime.strptime(mon_name, fmt).month
                    break
                except Exception:
                    mon = None
            if not mon:
                return False
            return today.month == mon and today.day == day
        except Exception:
            return False

    lines = [line.strip() for line in md_text.splitlines() if line.strip()]
    header_regex = re.compile(r"\bCompany\b.*\bRole\b.*\b(Application|Link)\b", re.IGNORECASE)
    table_start_idx = None
    for i, line in enumerate(lines):
        if "|" in line and header_regex.search(line):
            table_start_idx = i
            break
    if table_start_idx is None:
        return []

    header_parts = [h.strip().lower() for h in lines[table_start_idx].split("|")[1:-1]]
    header_map = {h: idx for idx, h in enumerate(header_parts)}
    comp_idx = header_map.get("company")
    role_idx = header_map.get("role")
    # Flexible app column
    app_idx = None
    for k in ("application/link", "application / link", "application", "link"):
        if k in header_map:
            app_idx = header_map[k]
            break
    loc_idx = header_map.get("location")
    date_idx = header_map.get("date posted")
    if comp_idx is None or role_idx is None or app_idx is None:
        return []

    postings: list[Posting] = []
    table_lines: list[str] = []
    for line in lines[table_start_idx:]:
        if "|" not in line:
            break
        table_lines.append(line)
    data_rows = [row for row in table_lines[2:] if row.count("|") >= 2]
    last_company: str | None = None
    for row in data_rows:
        parts = [col.strip() for col in row.split("|")[1:-1]]
        if len(parts) < len(header_parts):
            continue
        company_raw = parts[comp_idx]
        role = parts[role_idx]
        location = parts[loc_idx] if loc_idx is not None else None
        date_posted = parts[date_idx] if date_idx is not None and date_idx < len(parts) else ""
        application_html = parts[app_idx]
        link = extract_first_link(application_html)
        if not role or not (company_raw or last_company) or not link:
            continue
        if only_today and not _is_today(date_posted):
            continue
        company = company_raw
        if company.startswith("↳") or company == "":
            company = last_company or company_raw.lstrip("↳ ")
        else:
            last_company = company_raw
        postings.append(Posting(company=strip_markdown(company), role=strip_markdown(role), location=strip_markdown(location) if location else None, link=link))
    return postings


def parse_offseason_table(md_text: str, season: str) -> List[Posting]:
    """Parse the internships table for a specific off-season (e.g., "Winter 2025").

    Strategy:
    - Convert markdown to HTML and locate the heading containing the season text.
    - Parse the first table after that heading. Columns are flexible: "Application", "Application/Link" or "Link".
    - Do not filter by Age; include all rows with a valid application link.
    - Fallback to pipe-table heuristic under the same season sub-block.
    """
    season_low = (season or "").strip().lower()

    # 1) HTML path
    try:
        html = md_to_html(md_text, extensions=["tables"])  # type: ignore[arg-type]
        soup = BeautifulSoup(html, "lxml")

        # Find the heading whose text contains the season keyword
        heading = None
        for tag in soup.find_all(["h1", "h2", "h3", "h4"]):
            if season_low in (tag.get_text(" ", strip=True) or "").lower():
                heading = tag
                break
        # If not found, try a looser search
        if heading is None:
            for tag in soup.find_all(True):
                if tag.name and tag.name.startswith("h") and season_low in (tag.get_text(" ", strip=True) or "").lower():
                    heading = tag
                    break

        start_node = heading if heading is not None else soup
        table = start_node.find_next("table") if start_node is not None else None
        if table is not None:
            headers = [th.get_text(strip=True) for th in table.find_all("th")]
            header_map = {h.lower(): idx for idx, h in enumerate(headers)}
            # Flexible application header name
            app_idx = None
            for k in ("application", "application/link", "application / link", "link"):
                if k in header_map:
                    app_idx = header_map[k]
                    break
            comp_idx = header_map.get("company")
            role_idx = header_map.get("role")
            loc_idx = header_map.get("location")
            if comp_idx is not None and role_idx is not None and app_idx is not None:
                postings: list[Posting] = []
                last_company: str | None = None
                for tr in table.find_all("tr"):
                    tds = tr.find_all("td")
                    if not tds:
                        continue
                    def cell(idx: int | None) -> str:
                        if idx is None or idx >= len(tds):
                            return ""
                        return tds[idx].get_text(" ", strip=True)
                    company_raw = cell(comp_idx)
                    role = cell(role_idx)
                    location = cell(loc_idx) if loc_idx is not None else None
                    app_cell = tds[app_idx] if app_idx < len(tds) else None
                    link = None
                    if app_cell:
                        a = app_cell.find("a")
                        if a and a.get("href"):
                            link = a["href"].strip()
                    if not link:
                        link = extract_first_link(app_cell.get_text(" ", strip=True) if app_cell else "")
                    if not role or not (company_raw or last_company) or not link:
                        continue
                    company = company_raw
                    if company.startswith("↳") or company == "":
                        company = last_company or company_raw.lstrip("↳ ")
                    else:
                        last_company = company_raw
                    postings.append(Posting(company=strip_markdown(company), role=strip_markdown(role), location=strip_markdown(location) if location else None, link=link))
                return postings
    except Exception as e:
        logger.info("Off-season HTML table parse failed, will fallback: %s", e)

    # 2) Pipe table heuristic inside the season block
    try:
        lines = md_text.splitlines()
        # Find season header line index
        start_idx = None
        for i, line in enumerate(lines):
            if line.strip().startswith("#") and season_low in line.lower():
                start_idx = i
                break
        if start_idx is None:
            # Try plain contains
            for i, line in enumerate(lines):
                if season_low in line.lower():
                    start_idx = i
                    break
        # Collect until next header
        block = []
        if start_idx is not None:
            for j in range(start_idx + 1, len(lines)):
                if lines[j].strip().startswith("#"):
                    break
                block.append(lines[j])
        else:
            block = lines

        # Find header row of the first pipe table in the block
        header_regex = re.compile(r"\bCompany\b.*\bRole\b.*\b(Application|Link)\b", re.IGNORECASE)
        table_start_idx = None
        for i, line in enumerate(block):
            if "|" in line and header_regex.search(line):
                table_start_idx = i
                break
        if table_start_idx is None:
            return []

        header_parts = [h.strip().lower() for h in block[table_start_idx].split("|")[1:-1]]
        header_map = {h: idx for idx, h in enumerate(header_parts)}
        comp_idx = header_map.get("company")
        role_idx = header_map.get("role")
        # Flexible app column
        app_idx = None
        for k in ("application", "application/link", "application / link", "link"):
            if k in header_map:
                app_idx = header_map[k]
                break
        loc_idx = header_map.get("location")
        if comp_idx is None or role_idx is None or app_idx is None:
            return []

        # Gather table lines
        table_lines: list[str] = []
        for line in block[table_start_idx:]:
            if "|" not in line:
                break
            table_lines.append(line)

        postings: list[Posting] = []
        data_rows = [row for row in table_lines[2:] if row.count("|") >= 2]
        last_company: str | None = None
        for row in data_rows:
            parts = [col.strip() for col in row.split("|")[1:-1]]
            if len(parts) < len(header_parts):
                continue
            company_raw = parts[comp_idx]
            role = parts[role_idx]
            location = parts[loc_idx] if loc_idx is not None else None
            application_html = parts[app_idx]
            link = extract_first_link(application_html)
            if not role or not (company_raw or last_company) or not link:
                continue
            company = company_raw
            if company.startswith("↳") or company == "":
                company = last_company or company_raw.lstrip("↳ ")
            else:
                last_company = company_raw
            postings.append(Posting(company=strip_markdown(company), role=strip_markdown(role), location=strip_markdown(location) if location else None, link=link, raw_row=None))
        return postings
    except Exception:
        return []


def strip_markdown(text: str) -> str:
    text = re.sub(r"\[(.*?)\]\((.*?)\)", r"\1", text)
    text = re.sub(r"`|\*|_", "", text)
    return text.strip()


def extract_first_link(html_fragment: str) -> str | None:
    try:
        soup = BeautifulSoup(html_fragment, "lxml")
        a = soup.find("a")
        if a and a.get("href"):
            return a["href"].strip()
    except Exception:
        pass
    m = re.search(r"\((https?://[^)]+)\)", html_fragment)
    return m.group(1).strip() if m else None


def dedupe_postings(postings: Iterable[Posting]) -> list[Posting]:
    """Return at most one posting per (company, role), ignoring differing links.

    This prevents generating multiple resumes for the same position when the table
    contains duplicate rows or alternative application links.
    """
    import re as _re

    def _norm_company(name: str) -> str:
        s = (name or "").lower()
        s = _re.sub(r"[^a-z0-9]+", "_", s)
        s = _re.sub(r"_+", "_", s).strip("_")
        return s

    def _norm_role(role: str) -> str:
        s = (role or "").lower()
        s = _re.sub(r"\s+", " ", s).strip()
        return s

    seen: set[tuple[str, str]] = set()
    unique: list[Posting] = []
    for p in postings:
        key = (_norm_company(p.company), _norm_role(p.role))
        if key in seen:
            continue
        seen.add(key)
        unique.append(p)
    return unique
