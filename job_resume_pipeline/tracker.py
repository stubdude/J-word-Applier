from __future__ import annotations

import logging
import sqlite3
import csv
from datetime import datetime
from pathlib import Path
from typing import Iterable

from typing import Final

from .config import DB_PATH, LOG_CSV_PATH, LOG_XLSX_PATH, Posting, get_logger
from openpyxl import Workbook, load_workbook

logger: logging.Logger = get_logger(__name__)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS postings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT NOT NULL,
    role TEXT NOT NULL,
    link TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    UNIQUE(company, role, link)
);
CREATE TABLE IF NOT EXISTS processed (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    link TEXT NOT NULL UNIQUE,
    fingerprint TEXT,
    processed_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_processed_fingerprint ON processed(fingerprint);
"""


def init_db(db_path: Path = DB_PATH) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.commit()


def clear_db(db_path: Path = DB_PATH) -> None:
    """Remove all rows from postings table, preserving schema."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        try:
            conn.execute("DELETE FROM postings")
            conn.commit()
        except sqlite3.Error as e:
            logger.error("Failed to clear postings table: %s", e)
            raise


def has_seen(posting: Posting, db_path: Path = DB_PATH) -> bool:
    with sqlite3.connect(db_path) as conn:
        cur = conn.execute(
            "SELECT 1 FROM postings WHERE company=? AND role=? AND link=? LIMIT 1",
            (posting.company, posting.role, posting.link),
        )
        return cur.fetchone() is not None


def mark_seen(postings: Iterable[Posting], db_path: Path = DB_PATH) -> None:
    now = datetime.utcnow().isoformat()
    with sqlite3.connect(db_path) as conn:
        for p in postings:
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO postings(company, role, link, first_seen_at) VALUES (?,?,?,?)",
                    (p.company, p.role, p.link, now),
                )
            except sqlite3.Error as e:
                logger.error("Failed to insert posting %s | %s", p, e)
        conn.commit()


def filter_unseen(postings: Iterable[Posting], db_path: Path = DB_PATH) -> list[Posting]:
    unseen: list[Posting] = []
    with sqlite3.connect(db_path) as conn:
        for p in postings:
            cur = conn.execute(
                "SELECT 1 FROM postings WHERE company=? AND role=? AND link=? LIMIT 1",
                (p.company, p.role, p.link),
            )
            if cur.fetchone() is None:
                unseen.append(p)
    return unseen


def has_processed(link: str | None = None, fingerprint: str | None = None, db_path: Path = DB_PATH) -> bool:
    """Return True if either the link or fingerprint was processed before."""
    if not link and not fingerprint:
        return False
    with sqlite3.connect(db_path) as conn:
        if link:
            cur = conn.execute("SELECT 1 FROM processed WHERE link=? LIMIT 1", (link,))
            if cur.fetchone() is not None:
                return True
        if fingerprint:
            cur = conn.execute("SELECT 1 FROM processed WHERE fingerprint=? LIMIT 1", (fingerprint,))
            if cur.fetchone() is not None:
                return True
    return False


def mark_processed(link: str, fingerprint: str | None = None, db_path: Path = DB_PATH) -> None:
    """Record that this posting has been fully processed to avoid redoing it in the future."""
    now = datetime.utcnow().isoformat()
    with sqlite3.connect(db_path) as conn:
        try:
            conn.execute(
                "INSERT OR IGNORE INTO processed(link, fingerprint, processed_at) VALUES (?,?,?)",
                (link, fingerprint, now),
            )
            conn.commit()
        except sqlite3.Error as e:
            logger.error("Failed to insert processed record for %s: %s", link, e)


def append_log_row(
    date: datetime,
    posting: Posting,
    resume_pdf_path: Path,
    csv_path: Path = LOG_CSV_PATH,
) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "date": date.strftime("%Y-%m-%d"),
        "company": posting.company,
        "role": posting.role,
        "location": posting.location or "",
        "application_link": posting.link,
        "resume_pdf_path": str(resume_pdf_path),
    }
    fieldnames: Final[list[str]] = [
        "date",
        "company",
        "role",
        "location",
        "application_link",
        "resume_pdf_path",
    ]
    try:
        file_exists = csv_path.exists() and csv_path.stat().st_size > 0
        with csv_path.open("a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            if not file_exists:
                writer.writeheader()
            writer.writerow(row)
    except Exception as e:
        logger.error("Failed to append CSV log: %s", e)

    # Also write to Excel workbook
    try:
        append_excel_row(date, posting, resume_pdf_path, LOG_XLSX_PATH)
    except Exception as e:
        logger.error("Failed to append Excel log: %s", e)


def append_excel_row(
    date: datetime,
    posting: Posting,
    resume_pdf_path: Path,
    xlsx_path: Path = LOG_XLSX_PATH,
) -> None:
    xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    headers: list[str] = [
        "date",
        "company",
        "role",
        "location",
        "application_link",
        "resume_pdf_path",
    ]
    try:
        if xlsx_path.exists():
            wb = load_workbook(xlsx_path)
            ws = wb.active
        else:
            wb = Workbook()
            ws = wb.active
            ws.title = "Logs"
            ws.append(headers)
        row_values = [
            date.strftime("%Y-%m-%d"),
            posting.company,
            posting.role,
            posting.location or "",
            posting.link,
            str(resume_pdf_path),
        ]
        # Insert new row below header so newest entries are at the top
        ws.insert_rows(idx=2)
        for col_idx, value in enumerate(row_values, start=1):
            ws.cell(row=2, column=col_idx, value=value)
        wb.save(xlsx_path)
    except Exception as e:
        logger.error("Failed to write Excel log: %s", e)


def clear_db_for_date(date_iso: str, db_path: Path = DB_PATH) -> tuple[int, int]:
    """Delete rows from DB for a specific ISO date (YYYY-MM-DD).

    Removes:
    - postings where first_seen_at starts with date_iso
    - processed where processed_at starts with date_iso

    Returns a tuple: (postings_deleted, processed_deleted)
    """
    postings_deleted = 0
    processed_deleted = 0
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        try:
            cur1 = conn.execute("DELETE FROM postings WHERE first_seen_at LIKE ?", (f"{date_iso}%",))
            postings_deleted = cur1.rowcount if cur1.rowcount is not None else 0
        except sqlite3.Error as e:
            logger.error("Failed to delete postings for %s: %s", date_iso, e)
        try:
            cur2 = conn.execute("DELETE FROM processed WHERE processed_at LIKE ?", (f"{date_iso}%",))
            processed_deleted = cur2.rowcount if cur2.rowcount is not None else 0
        except sqlite3.Error as e:
            logger.error("Failed to delete processed for %s: %s", date_iso, e)
        conn.commit()
    return postings_deleted, processed_deleted


def clear_csv_for_date(date_iso: str, csv_path: Path = LOG_CSV_PATH) -> int:
    """Remove rows from CSV log where 'date' equals date_iso. Returns number of rows removed."""
    try:
        if not csv_path.exists() or csv_path.stat().st_size == 0:
            return 0
        removed = 0
        with csv_path.open("r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            rows = [r for r in reader]
            fieldnames = reader.fieldnames or [
                "date",
                "company",
                "role",
                "application_link",
                "resume_pdf_path",
            ]
        kept = []
        for r in rows:
            if (r.get("date") or "").strip() == date_iso:
                removed += 1
            else:
                kept.append(r)
        with csv_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for r in kept:
                writer.writerow(r)
        return removed
    except Exception as e:
        logger.error("Failed to filter CSV log for %s: %s", date_iso, e)
        return 0


def clear_excel_for_date(date_iso: str, xlsx_path: Path = LOG_XLSX_PATH) -> int:
    """Remove rows from Excel log where first column 'date' equals date_iso. Returns number of rows removed."""
    try:
        if not xlsx_path.exists():
            return 0
        wb = load_workbook(xlsx_path)
        ws = wb.active
        removed = 0
        # Assume header row at 1; data starts at row 2
        row = 2
        max_row_safety = 100000  # guard
        while row <= ws.max_row and row < max_row_safety:
            cell_val = str(ws.cell(row=row, column=1).value or "").strip()
            if cell_val == date_iso:
                ws.delete_rows(idx=row, amount=1)
                removed += 1
                # Do not increment row; next row shifts up
            else:
                row += 1
        wb.save(xlsx_path)
        return removed
    except Exception as e:
        logger.error("Failed to filter Excel log for %s: %s", date_iso, e)
        return 0


def clear_logs_for_date(date_iso: str) -> tuple[int, int]:
    """Clear both CSV and Excel logs for a date. Returns (csv_rows_removed, xlsx_rows_removed)."""
    csv_removed = clear_csv_for_date(date_iso, LOG_CSV_PATH)
    xlsx_removed = clear_excel_for_date(date_iso, LOG_XLSX_PATH)
    return csv_removed, xlsx_removed
