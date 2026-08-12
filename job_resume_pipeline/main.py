from __future__ import annotations

import argparse
import logging
import re
from datetime import datetime
from pathlib import Path
import shutil
from urllib.parse import urlparse, unquote

import requests

from .config import (
    BASELINE_RESUME_TEX,
    RESUMES_DIR,
    ensure_project_dirs,
    configure_logging,
    get_logger,
    SCRAPES_DIR,
    DB_PATH,
    LOG_CSV_PATH,
    LOG_XLSX_PATH,
    Posting,
)
from .fetch_postings import (
    dedupe_postings,
    fetch_readme_markdown,
    parse_markdown_table,
    fetch_offseason_markdown,
    parse_offseason_table,
    fetch_vansh_readme_markdown,
    parse_vansh_table,
)
from .tracker import append_log_row, filter_unseen, init_db, mark_seen, clear_db, has_processed, mark_processed, clear_db_for_date, clear_logs_for_date
from .scrape_jobs import scrape_job_description
from .resume_editor import generate_skills_section, replace_skills_section
from .compiler import compile_latex_to_pdf, get_pdf_page_count_from_log

logger: logging.Logger = get_logger(__name__)


def _posting_from_url(url: str, company: str | None = None, role: str | None = None) -> Posting:
    """Build a Posting from a job URL, deriving company/role from URL if not provided."""
    url = (url or "").strip()
    if not url:
        raise ValueError("URL is required")
    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").strip("/")

    if not company:
        # e.g. careers-zs.icims.com -> ZS; jobs.lever.co -> lever
        if "careers-" in host and ".icims.com" in host:
            company = host.split(".")[0].replace("careers-", "").upper()
        elif "icims.com" in host:
            company = host.split(".")[0].replace("careers-", "").upper() or "Company"
        else:
            company = host.split(".")[0].replace("-", " ").title() or "Company"

    if not role:
        # e.g. /jobs/23409/applied-ai-scientist-intern-%28north-america---university-students%29/job
        segments = [s for s in path.split("/") if s and s != "jobs" and s != "job"]
        if len(segments) >= 2:
            slug = segments[-1]  # job title slug
        else:
            slug = segments[0] if segments else "Role"
        raw = unquote(slug)
        role = re.sub(r"[-_]+", " ", raw).strip().title() or "Role"

    return Posting(company=company, role=role, location=None, link=url)


def _sanitize_ascii_filename_part(text: str) -> str:
    """Strip emojis/non-ASCII and unsafe chars for filenames.

    - Remove all non-ASCII bytes (including emojis)
    - Replace spaces with underscores
    - Collapse any remaining non [A-Za-z0-9._-] into underscores
    - Collapse repeated underscores and trim
    """
    s = (text or "")
    # Remove non-ASCII (including emoji)
    s = re.sub(r"[^\x00-\x7F]+", "", s)
    # Normalize whitespace to underscores
    s = s.replace(" ", "_")
    # Keep only safe filename chars
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", s)
    # Collapse multiple underscores and trim
    s = re.sub(r"_+", "_", s).strip("_")
    return s or "file"


def process_single_posting(p: Posting, today: datetime) -> Path | None:
    """Generate a tailored resume PDF for a single posting and log it.

    Returns the final PDF path or None on failure.
    """
    # Scrape job description
    sr = scrape_job_description(p.link)
    if not sr.success or not sr.text:
        logger.warning("Skipping due to scrape failure for %s (status=%s): %s", sr.url, sr.status, sr.error)
        return None

    # Save scraped text for inspection
    try:
        stamped = (
            f"{_sanitize_ascii_filename_part(p.company)}_"
            f"{_sanitize_ascii_filename_part(p.role)}_"
            f"{today.strftime('%Y%m%d')}"
        )
        scrape_txt = SCRAPES_DIR / f"{stamped}.txt"
        scrape_txt.parent.mkdir(parents=True, exist_ok=True)
        scrape_txt.write_text(sr.text, encoding="utf-8")
    except Exception as e:
        logger.warning("Failed to write scraped text for %s | %s: %s", p.company, p.role, e)

    # Generate skills (pass role title to tune categories)
    skills_line = generate_skills_section(sr.text, role_title=p.role)

    # Prepare output tex
    out_tex = RESUMES_DIR / f"{stamped}.tex"
    try:
        replace_skills_section(BASELINE_RESUME_TEX, out_tex, skills_line)
    except Exception as e:
        logger.error("Failed to prepare LaTeX for %s | %s: %s", p.company, p.role, e)
        return None

    # Compile to PDF (first pass)
    try:
        pdf_path = compile_latex_to_pdf(out_tex, RESUMES_DIR)

        def _sanitize_company(name: str) -> str:
            safe = re.sub(r"[^A-Za-z0-9]+", "_", name)
            safe = re.sub(r"_+", "_", safe).strip("_")
            return safe or "Company"

        desired_name = f"Lorenzo_Price_{_sanitize_company(p.company)}.pdf"
        desired_path = RESUMES_DIR / desired_name
        # Overwrite existing pretty-named file to avoid suffix clutter
        try:
            if desired_path.exists():
                desired_path.unlink(missing_ok=True)
            pdf_path.rename(desired_path)
            pdf_path = desired_path
        except Exception as e:
            logger.warning("Failed to move PDF to %s: %s", desired_path.name, e)
    except Exception as e:
        logger.error("LaTeX compilation failed for %s | %s: %s", p.company, p.role, e)
        return None

    # Optional: rewrite bullets for ATS optimization (skip Education section)
    try:
        from .config import ATS_REWRITE_ENABLED, ATS_REWRITE_MAX_BULLETS
        from .resume_editor import extract_bullets_for_rewrite_with_sections, rewrite_bullets_batched, apply_rewritten_bullets, remove_one_bullet_for_length_control, shrink_skills_block_one_step
        if ATS_REWRITE_ENABLED:
            original_bullets, original_sections = extract_bullets_for_rewrite_with_sections(out_tex, ATS_REWRITE_MAX_BULLETS)
            if original_bullets:
                logger.info("Attempting ATS bullet rewrite (max=%d). Extracted %d bullets.", ATS_REWRITE_MAX_BULLETS, len(original_bullets))
                rewritten = rewrite_bullets_batched(sr.text, p.role, original_bullets, sections=original_sections)
                changed = sum(1 for o, r in zip(original_bullets, rewritten) if (o or "").strip() != (r or "").strip())
                logger.info("ATS rewrite result: %d/%d bullets changed", changed, len(original_bullets))
                # Write to a new TEX and recompile
                out_tex_rewritten = out_tex
                apply_rewritten_bullets(out_tex, out_tex_rewritten, original_bullets, rewritten)
                pdf_path = compile_latex_to_pdf(out_tex_rewritten, RESUMES_DIR)
                # Ensure final output uses preferred pretty name, overwriting prior
                try:
                    desired_name = f"Lorenzo_Price_{_sanitize_company(p.company)}.pdf"
                    desired_path = RESUMES_DIR / desired_name
                    if desired_path.exists():
                        desired_path.unlink(missing_ok=True)
                    if pdf_path != desired_path:
                        pdf_path.rename(desired_path)
                        pdf_path = desired_path
                except Exception as e:
                    logger.warning("Failed to finalize PDF name %s: %s", desired_path.name, e)

                # Strict 1-page enforcement: remove bullets first, then shrink skills
                try:
                    from .compiler import get_pdf_page_count_from_log
                    MAX_ITER = 10
                    iter_count = 0
                    while True:
                        page_count = get_pdf_page_count_from_log(out_tex_rewritten, RESUMES_DIR)
                        if page_count is None or page_count <= 1:
                            break
                        changed_len = False
                        if remove_one_bullet_for_length_control(out_tex_rewritten, out_tex_rewritten):
                            changed_len = True
                        elif shrink_skills_block_one_step(out_tex_rewritten, out_tex_rewritten):
                            changed_len = True
                        if not changed_len:
                            break
                        pdf_path = compile_latex_to_pdf(out_tex_rewritten, RESUMES_DIR)
                        try:
                            desired_name = f"Lorenzo_Price_{_sanitize_company(p.company)}.pdf"
                            desired_path = RESUMES_DIR / desired_name
                            if desired_path.exists():
                                desired_path.unlink(missing_ok=True)
                            if pdf_path != desired_path:
                                pdf_path.rename(desired_path)
                                pdf_path = desired_path
                        except Exception as _e:
                            logger.warning("Failed to keep final name during enforcement: %s", _e)
                        iter_count += 1
                        if iter_count >= MAX_ITER:
                            break
                except Exception as e:
                    logger.warning("One-page enforcement encountered an error: %s", e)
    except Exception as e:
        logger.warning("Bullet rewrite step skipped due to error: %s", e)

    # Log and mark seen/processed
    append_log_row(today, p, pdf_path)
    try:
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
        fp = f"{_norm_company(p.company)}::{_norm_role(p.role)}"
        mark_processed(p.link, fingerprint=fp)
    except Exception:
        pass

    return pdf_path


def run_daily() -> None:
    ensure_project_dirs()
    init_db()

    sess = requests.Session()
    logger.info("Fetching README from GitHub...")
    try:
        md = fetch_readme_markdown(sess)
    except Exception as e:
        logger.error("Failed to fetch README: %s", e)
        return

    postings = parse_markdown_table(md)
    postings = dedupe_postings(postings)
    logger.info("Found %d postings in table", len(postings))

    new_postings = filter_unseen(postings)
    logger.info("New postings: %d", len(new_postings))
    if not new_postings:
        return

    today = datetime.now()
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

    for p in new_postings:
        # Skip if already processed (by link; optionally fingerprint later)
        fp = f"{_norm_company(p.company)}::{_norm_role(p.role)}"
        if has_processed(link=p.link) or has_processed(fingerprint=fp):
            logger.info("Already processed, skipping: %s | %s", p.company, p.role)
            continue
        logger.info("Processing: %s | %s", p.company, p.role)

        # Scrape job description
        sr = scrape_job_description(p.link)
        if not sr.success or not sr.text:
            logger.warning("Skipping due to scrape failure for %s (status=%s): %s", sr.url, sr.status, sr.error)
            continue

        # Save scraped text for inspection
        try:
            stamped = (
                f"{_sanitize_ascii_filename_part(p.company)}_"
                f"{_sanitize_ascii_filename_part(p.role)}_"
                f"{today.strftime('%Y%m%d')}"
            )
            scrape_txt = SCRAPES_DIR / f"{stamped}.txt"
            scrape_txt.parent.mkdir(parents=True, exist_ok=True)
            scrape_txt.write_text(sr.text, encoding="utf-8")
        except Exception as e:
            logger.warning("Failed to write scraped text for %s | %s: %s", p.company, p.role, e)

        # Generate skills (pass role title to tune categories)
        skills_line = generate_skills_section(sr.text, role_title=p.role)

        # Prepare output tex
        out_tex = RESUMES_DIR / f"{stamped}.tex"
        try:
            replace_skills_section(BASELINE_RESUME_TEX, out_tex, skills_line)
        except Exception as e:
            logger.error("Failed to prepare LaTeX for %s | %s: %s", p.company, p.role, e)
            continue

        # Compile to PDF (first pass)
        try:
            pdf_path = compile_latex_to_pdf(out_tex, RESUMES_DIR)
            # Rename to Lorenzo_Price_{company}.pdf
            def _sanitize_company(name: str) -> str:
                safe = re.sub(r"[^A-Za-z0-9]+", "_", name)
                safe = re.sub(r"_+", "_", safe).strip("_")
                return safe or "Company"

            desired_name = f"Lorenzo_Price_{_sanitize_company(p.company)}.pdf"
            desired_path = RESUMES_DIR / desired_name
            # Overwrite existing pretty-named file to avoid suffix clutter
            try:
                if desired_path.exists():
                    desired_path.unlink(missing_ok=True)
                pdf_path.rename(desired_path)
                pdf_path = desired_path
            except Exception as e:
                logger.warning("Failed to move PDF to %s: %s", desired_path.name, e)
        except Exception as e:
            logger.error("LaTeX compilation failed for %s | %s: %s", p.company, p.role, e)
            continue

        # Optional: rewrite bullets for ATS optimization (skip Education section)
        try:
            from .config import ATS_REWRITE_ENABLED, ATS_REWRITE_MAX_BULLETS
            from .resume_editor import extract_bullets_for_rewrite_with_sections, rewrite_bullets_batched, apply_rewritten_bullets
            if ATS_REWRITE_ENABLED:
                original_bullets, original_sections = extract_bullets_for_rewrite_with_sections(out_tex, ATS_REWRITE_MAX_BULLETS)
                if original_bullets:
                    logger.info("Attempting ATS bullet rewrite (max=%d). Extracted %d bullets.", ATS_REWRITE_MAX_BULLETS, len(original_bullets))
                    rewritten = rewrite_bullets_batched(sr.text, p.role, original_bullets, sections=original_sections)
                    changed = sum(1 for o, r in zip(original_bullets, rewritten) if (o or "").strip() != (r or "").strip())
                    logger.info("ATS rewrite result: %d/%d bullets changed", changed, len(original_bullets))
                    # Write to a new TEX and recompile
                    out_tex_rewritten = out_tex
                    apply_rewritten_bullets(out_tex, out_tex_rewritten, original_bullets, rewritten)
                    pdf_path = compile_latex_to_pdf(out_tex_rewritten, RESUMES_DIR)
                    # Ensure final output uses preferred pretty name, overwriting prior
                    try:
                        # Reuse same sanitizer closure
                        desired_name = f"Lorenzo_Price_{_sanitize_company(p.company)}.pdf"
                        desired_path = RESUMES_DIR / desired_name
                        if desired_path.exists():
                            desired_path.unlink(missing_ok=True)
                        if pdf_path != desired_path:
                            pdf_path.rename(desired_path)
                            pdf_path = desired_path
                    except Exception as e:
                        logger.warning("Failed to finalize PDF name %s: %s", desired_path.name, e)

                    # Strict 1-page enforcement: remove bullets first, then shrink skills
                    try:
                        from .compiler import get_pdf_page_count_from_log
                        from .resume_editor import remove_one_bullet_for_length_control, shrink_skills_block_one_step
                        MAX_ITER = 10
                        iter_count = 0
                        while True:
                            page_count = get_pdf_page_count_from_log(out_tex_rewritten, RESUMES_DIR)
                            if page_count is None or page_count <= 1:
                                break
                            changed = False
                            # Prefer trimming one bullet at a time from dense sections
                            if remove_one_bullet_for_length_control(out_tex_rewritten, out_tex_rewritten):
                                changed = True
                            else:
                                # If no bullets can be removed, shrink the skills block slightly
                                if shrink_skills_block_one_step(out_tex_rewritten, out_tex_rewritten):
                                    changed = True
                            if not changed:
                                break
                            # Recompile after modification
                            pdf_path = compile_latex_to_pdf(out_tex_rewritten, RESUMES_DIR)
                            # Rename to preferred name again
                            try:
                                desired_name = f"Lorenzo_Price_{_sanitize_company(p.company)}.pdf"
                                desired_path = RESUMES_DIR / desired_name
                                if desired_path.exists():
                                    desired_path.unlink(missing_ok=True)
                                if pdf_path != desired_path:
                                    pdf_path.rename(desired_path)
                                    pdf_path = desired_path
                            except Exception as _e:
                                logger.warning("Failed to keep final name during enforcement: %s", _e)
                            iter_count += 1
                            if iter_count >= MAX_ITER:
                                break
                    except Exception as e:
                        logger.warning("One-page enforcement encountered an error: %s", e)
        except Exception as e:
            logger.warning("Bullet rewrite step skipped due to error: %s", e)

        # Log and mark seen/processed
        append_log_row(today, p, pdf_path)
        try:
            mark_processed(p.link, fingerprint=fp)
        except Exception:
            pass

    mark_seen(new_postings)


def run_offseason(season: str) -> None:
    """Run the off-season pipeline for a given season label (e.g., 'Winter 2025')."""
    ensure_project_dirs()
    init_db()

    sess = requests.Session()
    logger.info("Fetching Off-Season README from GitHub for season=%s...", season)
    try:
        md = fetch_offseason_markdown(sess)
    except Exception as e:
        logger.error("Failed to fetch Off-Season README: %s", e)
        return

    postings = parse_offseason_table(md, season)
    postings = dedupe_postings(postings)
    logger.info("Found %d postings for %s", len(postings), season)

    new_postings = filter_unseen(postings)
    logger.info("New postings to process: %d", len(new_postings))
    if not new_postings:
        return

    today = datetime.now()
    for p in new_postings:
        try:
            logger.info("Processing: %s | %s", p.company, p.role)
            process_single_posting(p, today)
        except Exception as e:
            logger.warning("Failed processing %s | %s: %s", p.company, p.role, e)

    mark_seen(new_postings)


def run_vansh(only_today: bool = False) -> None:
    """Run pipeline for Vansh/Ouckah README, deduping against Simplify by (company, role)."""
    ensure_project_dirs()
    init_db()

    sess = requests.Session()
    logger.info("Fetching Vansh README...")
    try:
        vansh_md = fetch_vansh_readme_markdown(sess)
    except Exception as e:
        logger.error("Failed to fetch Vansh README: %s", e)
        return

    # Parse Vansh postings (by Date Posted)
    vansh_postings = parse_vansh_table(vansh_md, only_today=only_today)
    vansh_postings = dedupe_postings(vansh_postings)

    # Also fetch Simplify's daily table to dedupe by company+role
    try:
        simplify_md = fetch_readme_markdown(sess)
        simplify_postings = dedupe_postings(parse_markdown_table(simplify_md))
    except Exception:
        simplify_postings = []

    import re as _re
    def _norm_company(name: str) -> str:
        s = (name or "").lower(); s = _re.sub(r"[^a-z0-9]+", "_", s); s = _re.sub(r"_+", "_", s).strip("_"); return s
    def _norm_role(role: str) -> str:
        s = (role or "").lower(); s = _re.sub(r"\s+", " ", s).strip(); return s

    simplify_keys = {(_norm_company(p.company), _norm_role(p.role)) for p in simplify_postings}
    filtered: list[Posting] = []
    for p in vansh_postings:
        key = (_norm_company(p.company), _norm_role(p.role))
        if key in simplify_keys:
            logger.info("Skipping duplicate present in Simplify: %s | %s", p.company, p.role)
            continue
        filtered.append(p)

    logger.info("Vansh postings: %d, after dedupe vs Simplify: %d", len(vansh_postings), len(filtered))
    if not filtered:
        return

    today = datetime.now()
    for p in filtered:
        try:
            logger.info("Processing (Vansh): %s | %s", p.company, p.role)
            process_single_posting(p, today)
        except Exception as e:
            logger.warning("Failed processing %s | %s: %s", p.company, p.role, e)

    mark_seen(filtered)


def main() -> None:
    configure_logging()

    parser = argparse.ArgumentParser(description="Job resume tailoring pipeline")
    parser.add_argument("--url", type=str, metavar="JOB_URL", help="Process a single job posting URL (e.g. an iCIMS or Workday link)")
    parser.add_argument("--company", type=str, help="Company name when using --url (optional; derived from URL host if not set)")
    parser.add_argument("--role", type=str, help="Job title when using --url (optional; derived from URL path if not set)")
    parser.add_argument("--daily", action="store_true", help="Run the daily pipeline")
    parser.add_argument("--winter2025", action="store_true", help="Run off-season pipeline for Winter 2025")
    parser.add_argument("--offseason-season", dest="offseason_season", type=str, default=None, help="Run off-season pipeline for a given season label (e.g., 'Winter 2025')")
    parser.add_argument("--vansh", action="store_true", help="Run pipeline using the Vansh/Ouckah Summer2026-Internships README with dedupe vs Simplify")
    parser.add_argument("--daily-all", action="store_true", help="Run both Simplify daily and Vansh (today only) in one command")
    parser.add_argument("--clear-db", action="store_true", help="Clear the postings database and exit")
    parser.add_argument("--clear-scrapes", action="store_true", help="Delete all files in data/scrapes and exit")
    parser.add_argument("--clear-resumes", action="store_true", help="Delete all files in resumes and exit")
    parser.add_argument("--reset-all", action="store_true", help="Prompt to delete scrapes, resumes, logs.csv, and postings.db, then exit")
    parser.add_argument("--clear-today", action="store_true", help="Delete today's generated data across DB, logs, scrapes, and resumes, then exit")
    args = parser.parse_args()

    if args.reset_all:
        ensure_project_dirs()
        print("This will permanently delete all generated data:")
        print(f" - Scrapes: {SCRAPES_DIR}")
        print(f" - Resumes: {RESUMES_DIR}")
        print(f" - Logs CSV: {LOG_CSV_PATH}")
        print(f" - Logs Excel: {LOG_XLSX_PATH}")
        print(f" - SQLite DB: {DB_PATH}")
        confirm = input("Type 'yes' to confirm: ").strip().lower()
        if confirm != "yes":
            logger.info("Reset cancelled by user.")
            return
        # Remove directories entirely, then recreate
        try:
            shutil.rmtree(SCRAPES_DIR, ignore_errors=True)
            SCRAPES_DIR.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning("Failed to reset scrapes dir: %s", e)
        try:
            shutil.rmtree(RESUMES_DIR, ignore_errors=True)
            RESUMES_DIR.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning("Failed to reset resumes dir: %s", e)
        # Remove files
        try:
            LOG_CSV_PATH.unlink(missing_ok=True)
        except Exception as e:
            logger.warning("Failed to delete logs.csv: %s", e)
        try:
            LOG_XLSX_PATH.unlink(missing_ok=True)
        except Exception as e:
            logger.warning("Failed to delete logs.xlsx: %s", e)
        try:
            DB_PATH.unlink(missing_ok=True)
        except Exception as e:
            logger.warning("Failed to delete database file: %s", e)
        logger.info("All generated data cleared.")
        return

    if args.clear_db:
        ensure_project_dirs()
        init_db()
        clear_db()
        logger.info("Database cleared: %s", DB_PATH)
        return

    if args.clear_today:
        ensure_project_dirs()
        init_db()
        today_iso = datetime.now().strftime("%Y-%m-%d")
        ymd = datetime.now().strftime("%Y%m%d")
        # DB
        p_del, pr_del = clear_db_for_date(today_iso)
        logger.info("DB rows deleted for %s -> postings=%d, processed=%d", today_iso, p_del, pr_del)
        # Logs
        csv_del, xlsx_del = clear_logs_for_date(today_iso)
        logger.info("Logs rows deleted for %s -> csv=%d, xlsx=%d", today_iso, csv_del, xlsx_del)
        # Files: scrapes/resumes
        removed_scrapes = 0
        removed_resumes = 0
        try:
            for p in SCRAPES_DIR.glob(f"*{ymd}*"):
                try:
                    if p.is_file() or p.is_symlink():
                        p.unlink(missing_ok=True)
                        removed_scrapes += 1
                    elif p.is_dir():
                        shutil.rmtree(p)
                        removed_scrapes += 1
                except Exception as e:
                    logger.warning("Failed removing scrape %s: %s", p, e)
        except Exception as e:
            logger.warning("Error scanning scrapes dir: %s", e)
        try:
            for p in RESUMES_DIR.glob(f"*{ymd}*"):
                try:
                    if p.is_file() or p.is_symlink():
                        p.unlink(missing_ok=True)
                        removed_resumes += 1
                    elif p.is_dir():
                        shutil.rmtree(p)
                        removed_resumes += 1
                except Exception as e:
                    logger.warning("Failed removing resume artifact %s: %s", p, e)
        except Exception as e:
            logger.warning("Error scanning resumes dir: %s", e)
        logger.info("Removed files for %s -> scrapes=%d, resumes=%d", ymd, removed_scrapes, removed_resumes)
        return

    if args.clear_scrapes:
        ensure_project_dirs()
        removed = 0
        for p in SCRAPES_DIR.glob("*"):
            try:
                if p.is_file() or p.is_symlink():
                    p.unlink(missing_ok=True)
                elif p.is_dir():
                    shutil.rmtree(p)
                removed += 1
            except Exception as e:
                logger.warning("Failed to remove %s: %s", p, e)
        logger.info("Cleared scrapes directory (%d items removed): %s", removed, SCRAPES_DIR)
        return

    if args.clear_resumes:
        ensure_project_dirs()
        removed = 0
        for p in RESUMES_DIR.glob("*"):
            try:
                if p.is_file() or p.is_symlink():
                    p.unlink(missing_ok=True)
                elif p.is_dir():
                    shutil.rmtree(p)
                removed += 1
            except Exception as e:
                logger.warning("Failed to remove %s: %s", p, e)
        logger.info("Cleared resumes directory (%d items removed): %s", removed, RESUMES_DIR)
        return

    if args.url:
        ensure_project_dirs()
        init_db()
        try:
            p = _posting_from_url(args.url, company=args.company, role=args.role)
        except ValueError as e:
            logger.error("%s", e)
            return
        logger.info("Processing single URL: %s | %s", p.company, p.role)
        process_single_posting(p, datetime.now())
    elif args.daily:
        run_daily()
    elif args.winter2025 or (args.offseason_season and args.offseason_season.strip()):
        season = args.offseason_season.strip() if args.offseason_season else "Winter 2025"
        run_offseason(season)
    elif args.vansh:
        run_vansh()
    elif args.daily_all:
        run_daily()
        run_vansh(only_today=True)
    else:
        logger.info("No action specified. Use --daily to run the pipeline, or --url <JOB_URL> for a single job.")

    if args.reset_all:
        # This branch will not be reached due to earlier returns for other flags,
        # but keep for clarity if logic is reorganized in the future.
        pass


if __name__ == "__main__":
    main()
