from __future__ import annotations

import csv
import json
from datetime import datetime, date
from pathlib import Path
from typing import Any, Dict, List, Optional

from flask import Flask, jsonify, render_template, request, send_from_directory, abort, Response, stream_with_context

from .config import ensure_project_dirs, RESUMES_DIR, LOG_CSV_PATH, DATA_DIR, get_logger, Posting
from .fetch_postings import fetch_readme_markdown, parse_markdown_table
from .fetch_postings import fetch_offseason_markdown, parse_offseason_table
from .fetch_postings import fetch_vansh_readme_markdown, parse_vansh_table
import requests
import subprocess
import shlex


logger = get_logger(__name__)


app = Flask(
    __name__,
    template_folder=str((Path(__file__).resolve().parent / "templates")),
    static_folder=str((Path(__file__).resolve().parent / "static")),
)


STATUS_FILE: Path = DATA_DIR / "status.json"

# Simple global run registry to prevent duplicate runs and allow cancellation
from threading import Lock
_run_lock = Lock()
_current_run: dict[str, any] = {"proc": None, "kind": None}


def _upgrade_logs_csv_if_needed() -> None:
    """Ensure logs.csv header includes a 'location' column and fix misaligned rows.

    Prior versions wrote 5 columns without 'location'. After adding location, some
    runs appended 6-column rows under the old 5-column header which breaks parsing.
    This function normalizes the file to a 6-column schema.
    """
    try:
        if not LOG_CSV_PATH.exists() or LOG_CSV_PATH.stat().st_size == 0:
            return
        # Peek header
        with LOG_CSV_PATH.open("r", newline="", encoding="utf-8") as f:
            reader = csv.reader(f)
            rows = list(reader)
        if not rows:
            return
        header = rows[0]
        # If already upgraded, nothing to do
        if any(h.strip().lower() == "location" for h in header):
            return
        # Build new rows with location column inserted at index 3
        new_header = ["date", "company", "role", "location", "application_link", "resume_pdf_path"]
        new_rows: list[list[str]] = [new_header]
        for r in rows[1:]:
            # Handle 5-col legacy rows
            if len(r) == 5:
                date_v, company_v, role_v, app_v, pdf_v = r
                new_rows.append([date_v, company_v, role_v, "", app_v, pdf_v])
            elif len(r) >= 6:
                # Already has location included; keep first six columns
                new_rows.append([r[0], r[1], r[2], r[3], r[4], r[5]])
            else:
                # Malformed; pad conservatively
                padded = (r + [""] * 6)[:6]
                new_rows.append(padded)
        # Write back atomically
        tmp = LOG_CSV_PATH.with_suffix(LOG_CSV_PATH.suffix + ".tmpupgrade")
        with tmp.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerows(new_rows)
        tmp.replace(LOG_CSV_PATH)
    except Exception as e:
        logger.warning("Failed to upgrade logs.csv schema: %s", e)


def _read_logs() -> List[Dict[str, str]]:
    ensure_project_dirs()
    _upgrade_logs_csv_if_needed()
    rows: List[Dict[str, str]] = []
    try:
        if LOG_CSV_PATH.exists() and LOG_CSV_PATH.stat().st_size > 0:
            with LOG_CSV_PATH.open("r", newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for r in reader:
                    # Normalize keys expected by UI
                    rows.append({
                        "date": (r.get("date") or "").strip(),
                        "company": (r.get("company") or "").strip(),
                        "role": (r.get("role") or "").strip(),
                        "location": (r.get("location") or "").strip(),
                        "application_link": (r.get("application_link") or "").strip(),
                        "resume_pdf_path": (r.get("resume_pdf_path") or "").strip(),
                    })
    except Exception as e:
        logger.warning("Failed reading logs.csv: %s", e)
    return rows


def _load_status() -> Dict[str, Dict[str, Any]]:
    try:
        if STATUS_FILE.exists() and STATUS_FILE.stat().st_size > 0:
            with STATUS_FILE.open("r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data  # key: application_link
    except Exception as e:
        logger.warning("Failed to load status.json: %s", e)
    return {}


def _atomic_write_json(path: Path, data: Any) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp_path.replace(path)


def _save_status(status: Dict[str, Dict[str, Any]]) -> None:
    try:
        STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(STATUS_FILE, status)
    except Exception as e:
        logger.warning("Failed to save status.json: %s", e)


def _is_today(iso_date: str) -> bool:
    try:
        d = datetime.strptime(iso_date, "%Y-%m-%d").date()
        return d == date.today()
    except Exception:
        return False


def _build_pdf_entry(path_str: str) -> Dict[str, Optional[str]]:
    if not path_str:
        return {"url": None, "filename": None}
    try:
        p = Path(path_str)
        if p.exists() and p.is_file():
            # Only serve files under RESUMES_DIR
            try:
                rel = p.resolve().relative_to(RESUMES_DIR.resolve())
                return {"url": f"/resumes/{rel.name}", "filename": rel.name}
            except Exception:
                # Outside resumes dir; do not expose path
                return {"url": None, "filename": p.name}
        return {"url": None, "filename": Path(path_str).name}
    except Exception:
        return {"url": None, "filename": None}


@app.route("/")
def index() -> Any:
    return render_template("index.html")


@app.route("/healthz")
def healthz() -> Any:
    return {"ok": True}


@app.route("/api/applications", methods=["GET"])
def list_applications() -> Any:
    rows = _read_logs()
    status_map = _load_status()

    # Best-effort: map application links to locations from today's README table
    link_to_location: Dict[str, Optional[str]] = {}
    try:
        md = fetch_readme_markdown(requests.Session())
        todays_postings = parse_markdown_table(md)
        for p in todays_postings:
            if p.link:
                link_to_location[p.link] = p.location
    except Exception:
        pass
    # Also try Vansh/Ouckah README for additional coverage
    try:
        vm = fetch_vansh_readme_markdown(requests.Session())
        vansh_postings = parse_vansh_table(vm, only_today=True)
        for p in vansh_postings:
            if p.link and p.link not in link_to_location:
                link_to_location[p.link] = p.location
    except Exception:
        pass

    # latest first by date
    def parse_dt(s: str) -> Any:
        try:
            return datetime.strptime(s, "%Y-%m-%d")
        except Exception:
            return datetime.min

    rows.sort(key=lambda r: parse_dt(r.get("date", "1970-01-01")), reverse=True)

    out: List[Dict[str, Any]] = []
    for r in rows:
        link = r.get("application_link") or ""
        stat = status_map.get(link) or {}
        # Skip deleted entries
        if bool(stat.get("deleted", False)):
            continue
        pdf = _build_pdf_entry(r.get("resume_pdf_path") or "")
        out.append({
            "date": r.get("date"),
            "company": r.get("company"),
            "role": r.get("role"),
            "application_link": link,
            # Prefer explicit location captured in logs, then saved status, then backfill map
            "location": (r.get("location") or None) or stat.get("location") or link_to_location.get(link),
            "resume_pdf": pdf,  # { url, filename }
            "status": {
                "applied": bool(stat.get("applied", False)),
                "status": stat.get("status", "Not Applied"),
                "notes": stat.get("notes", ""),
                "updated_at": stat.get("updated_at"),
            },
            "is_today": _is_today(r.get("date") or ""),
        })
    return jsonify({"items": out})


@app.route("/api/status", methods=["POST"])
def update_status() -> Any:
    payload = request.get_json(silent=True) or {}
    link = (payload.get("application_link") or "").strip()
    if not link:
        return jsonify({"error": "application_link is required"}), 400
    status_value = (payload.get("status") or "").strip() or None
    applied = bool(payload.get("applied", False))
    notes = (payload.get("notes") or "").strip()

    status_map = _load_status()
    now_iso = datetime.now().isoformat(timespec="seconds")
    entry = status_map.get(link) or {}
    entry.update({
        "applied": applied,
        "status": status_value or ("Applied" if applied else "Not Applied"),
        "notes": notes,
        "updated_at": now_iso,
    })
    status_map[link] = entry
    _save_status(status_map)
    return jsonify({"ok": True, "status": entry})


@app.route("/resumes/<path:filename>")
def serve_resume(filename: str) -> Any:
    # Only allow files directly under RESUMES_DIR
    safe_name = Path(filename).name
    target = RESUMES_DIR / safe_name
    if not target.exists() or not target.is_file():
        abort(404)
    return send_from_directory(str(RESUMES_DIR), safe_name)


@app.route("/api/delete", methods=["POST"])
def delete_application() -> Any:
    payload = request.get_json(silent=True) or {}
    link = (payload.get("application_link") or "").strip()
    if not link:
        return jsonify({"error": "application_link is required"}), 400
    delete_files = bool(payload.get("delete_files", False))

    status_map = _load_status()
    entry = status_map.get(link) or {}
    entry.update({"deleted": True, "updated_at": datetime.now().isoformat(timespec="seconds")})
    status_map[link] = entry
    _save_status(status_map)

    # Optionally delete files if a matching row exists
    if delete_files:
        try:
            for r in _read_logs():
                if (r.get("application_link") or "").strip() == link:
                    p = Path(r.get("resume_pdf_path") or "")
                    if p.exists() and p.is_file():
                        try:
                            p.unlink(missing_ok=True)
                        except Exception:
                            pass
                    tex = p.with_suffix('.tex')
                    if tex.exists() and tex.is_file():
                        try:
                            tex.unlink(missing_ok=True)
                        except Exception:
                            pass
                    break
        except Exception:
            pass

    return jsonify({"ok": True})


@app.route("/daily")
def daily_page() -> Any:
    return render_template("daily.html")


@app.route("/api/companies", methods=["GET"])
def list_companies() -> Any:
    # Parse the current README to list today's postings and their companies
    try:
        md = fetch_readme_markdown(requests.Session())
        postings = parse_markdown_table(md)
        # Aggregate roles per company
        agg: dict[str, dict[str, Any]] = {}
        for p in postings:
            entry = agg.setdefault(p.company, {"company": p.company, "count": 0, "roles": []})
            entry["count"] = int(entry.get("count", 0)) + 1
            entry_roles = entry.get("roles", [])
            # Avoid duplicates of identical role titles
            if p.role not in entry_roles:
                entry_roles.append(p.role)
        items = sorted(agg.values(), key=lambda x: x["company"].lower())
        return jsonify({"items": items})
    except Exception as e:
        logger.warning("Failed to list companies: %s", e)
        return jsonify({"items": []})


@app.route("/api/run-daily", methods=["GET", "POST"])
def run_daily_api() -> Any:
    # Optional filter: accept array of companies to include
    companies: list[str] = []
    if request.method == "POST":
        payload = request.get_json(silent=True) or {}
        companies = payload.get("companies") or []
    else:
        qp = (request.args.get("companies") or "").strip()
        if qp:
            companies = [c for c in qp.split(",") if c]

    # For now, we simply run the daily pipeline; filtering can be layered in later
    # We'll run `python -m job_resume_pipeline.main --daily`
    python_exe = "python"
    args = [python_exe, "-m", "job_resume_pipeline.main", "--daily"]

    def generate():
        # Enforce single run at a time
        with _run_lock:
            if _current_run.get("proc") is not None and _current_run["proc"].poll() is None:
                yield "event: error\n" + "data: A run is already in progress.\n\n"
                yield "event: end\n" + "data: Busy\n\n"
                return
            try:
                proc = subprocess.Popen(
                    args,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
                _current_run["proc"] = proc
                _current_run["kind"] = "daily"
            except Exception as e:
                yield "event: error\n" + f"data: {str(e)}\n\n"
                return

        yield "event: start\n" + f"data: Running: {' '.join(args)}\n\n"
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                yield "data: " + line.rstrip().replace("\r", "") + "\n\n"
            code = proc.wait()
            yield "event: end\n" + f"data: Exit code {code}\n\n"
        except Exception as e:
            yield "event: error\n" + f"data: {str(e)}\n\n"
        finally:
            with _run_lock:
                _current_run["proc"] = None
                _current_run["kind"] = None

    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    }
    return Response(stream_with_context(generate()), mimetype="text/event-stream", headers=headers)


@app.route("/api/vansh-companies", methods=["GET"]) 
def list_vansh_companies() -> Any:
    # Parse the Vansh README to list today's postings and their companies
    try:
        md = fetch_vansh_readme_markdown(requests.Session())
        postings = parse_vansh_table(md, only_today=True)
        agg: dict[str, dict[str, Any]] = {}
        for p in postings:
            entry = agg.setdefault(p.company, {"company": p.company, "count": 0, "roles": []})
            entry["count"] = int(entry.get("count", 0)) + 1
            entry_roles = entry.get("roles", [])
            if p.role not in entry_roles:
                entry_roles.append(p.role)
        items = sorted(agg.values(), key=lambda x: x["company"].lower())
        return jsonify({"items": items})
    except Exception as e:
        logger.warning("Failed to list vansh companies: %s", e)
        return jsonify({"items": []})


@app.route("/api/run-daily-all", methods=["GET"]) 
def run_daily_all_api() -> Any:
    # Combined daily: Simplify daily + Vansh today-only
    python_exe = "python"
    args = [python_exe, "-m", "job_resume_pipeline.main", "--daily-all"]

    def generate():
        # Enforce single run at a time
        with _run_lock:
            if _current_run.get("proc") is not None and _current_run["proc"].poll() is None:
                yield "event: error\n" + "data: A run is already in progress.\n\n"
                yield "event: end\n" + "data: Busy\n\n"
                return
            try:
                proc = subprocess.Popen(
                    args,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
                _current_run["proc"] = proc
                _current_run["kind"] = "daily-all"
            except Exception as e:
                yield "event: error\n" + f"data: {str(e)}\n\n"
                return

        yield "event: start\n" + f"data: Running: {' '.join(args)}\n\n"
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                yield "data: " + line.rstrip().replace("\r", "") + "\n\n"
            code = proc.wait()
            yield "event: end\n" + f"data: Exit code {code}\n\n"
        except Exception as e:
            yield "event: error\n" + f"data: {str(e)}\n\n"
        finally:
            with _run_lock:
                _current_run["proc"] = None
                _current_run["kind"] = None

    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    }
    return Response(stream_with_context(generate()), mimetype="text/event-stream", headers=headers)


@app.route("/api/cancel-run", methods=["POST"]) 
def cancel_run() -> Any:
    with _run_lock:
        proc = _current_run.get("proc")
        if proc is None or proc.poll() is not None:
            _current_run["proc"] = None
            _current_run["kind"] = None
            return jsonify({"ok": True, "message": "No active run"})
        try:
            proc.terminate()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        _current_run["proc"] = None
        _current_run["kind"] = None
    return jsonify({"ok": True})


# New endpoint to add a single job manually
@app.route("/api/add-job", methods=["POST"])
def add_job() -> Any:
    payload = request.get_json(silent=True) or {}
    company = (payload.get("company") or "").strip()
    role = (payload.get("role") or "").strip()
    link = (payload.get("application_link") or "").strip()
    if not company or not role or not link:
        return jsonify({"error": "company, role, and application_link are required"}), 400
    posting = Posting(company=company, role=role, location=None, link=link)

    # Run the single-posting pipeline inline
    try:
        from .main import process_single_posting
        pdf_path = process_single_posting(posting, datetime.now())
        if not pdf_path:
            return jsonify({"error": "Failed to generate resume"}), 500
        return jsonify({"ok": True, "resume_pdf": {"url": f"/resumes/{Path(pdf_path).name}", "filename": Path(pdf_path).name}})
    except Exception as e:
        logger.warning("Failed to add job: %s", e)
        return jsonify({"error": str(e)}), 500


# Off-Season runner page
@app.route("/offseason")
def offseason_page() -> Any:
    return render_template("offseason.html")


@app.route("/api/offseason-companies", methods=["GET"])
def list_offseason_companies() -> Any:
    # Parse Off-Season README to list postings for a given season
    season = (request.args.get("season") or "Winter 2025").strip()
    try:
        md = fetch_offseason_markdown(requests.Session())
        postings = parse_offseason_table(md, season)
        agg: dict[str, dict[str, Any]] = {}
        for p in postings:
            entry = agg.setdefault(p.company, {"company": p.company, "count": 0, "roles": []})
            entry["count"] = int(entry.get("count", 0)) + 1
            roles = entry.get("roles", [])
            if p.role not in roles:
                roles.append(p.role)
        items = sorted(agg.values(), key=lambda x: x["company"].lower())
        return jsonify({"items": items, "season": season})
    except Exception as e:
        logger.warning("Failed to list off-season companies: %s", e)
        return jsonify({"items": [], "season": season})


@app.route("/api/run-offseason", methods=["GET"])
def run_offseason_api() -> Any:
    # Accept season and optional companies list via query params for SSE
    season = (request.args.get("season") or "Winter 2025").strip()
    qp = (request.args.get("companies") or "").strip()
    companies = [c for c in qp.split(",") if c]

    python_exe = "python"
    args = [python_exe, "-m", "job_resume_pipeline.main", "--offseason-season", season]
    # Filtering by companies not yet wired to backend; print selection for now

    def generate():
        yield "event: start\n" + f"data: Running: {' '.join(args)}\n\n"
        if companies:
            yield "data: Selected companies: " + ", ".join(companies) + "\n\n"
        try:
            proc = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                yield "data: " + line.rstrip().replace("\r", "") + "\n\n"
            code = proc.wait()
            yield "event: end\n" + f"data: Exit code {code}\n\n"
        except Exception as e:
            yield "event: error\n" + f"data: {str(e)}\n\n"

    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    }
    return Response(stream_with_context(generate()), mimetype="text/event-stream", headers=headers)


def main() -> None:
    ensure_project_dirs()
    # Create empty status.json if not present
    if not STATUS_FILE.exists():
        _save_status({})
    app.run(host="127.0.0.1", port=5000, debug=True)


if __name__ == "__main__":
    main()


