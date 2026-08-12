# Job Resume Pipeline

A modular Python pipeline to fetch internship postings, scrape descriptions, tailor a LaTeX resume skills section using AI, compile to PDF, and log applications.

## Project layout

```
job_resume_pipeline/
  main.py            CLI entry point — orchestrates the full pipeline
  app.py             Flask tracker UI (routes + JSON API)
  config.py          all env-var configuration and ATS prompt templates
  fetch_postings.py  pulls posting tables from the GitHub job boards
  scrape_jobs.py     Playwright scraper for job description text
  resume_editor.py   AI skills generation + bullet rewriting
  compiler.py        LaTeX → PDF via pdflatex
  tracker.py         SQLite dedupe + CSV/XLSX application logs
  templates/         Jinja templates for the UI
  static/            UI assets
  data/              gitignored — baseline_resume.tex, postings.db, logs, scrapes
  resumes/           gitignored — generated PDFs and .tex output
```

## Quickstart

- Python 3.11+
- An AI backend — OpenRouter (default), Ollama (local), or OpenAI. See [Configuration](#configuration).
- `pdflatex` on your PATH (see [LaTeX](#latex-pdflatex))
- A baseline resume at `job_resume_pipeline/data/baseline_resume.tex` (see [Baseline resume](#baseline-resume))
- Install Playwright browsers: `python -m playwright install` (after installing deps)

### Install

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install
cp .env.example .env   # then fill in your API key
```

### Configuration

Config is read from environment variables. On startup `config.py` calls `load_dotenv()`, so
the simplest route is to copy `.env.example` to `.env` and edit it — every supported variable
is listed there with its default. Real shell `export`s also work and take precedence.

`.env` is gitignored. Never commit it.

### Baseline resume

The pipeline tailors **your** resume, so it needs a source document you supply at:

```
job_resume_pipeline/data/baseline_resume.tex
```

It must be a LaTeX resume containing a Technical Skills section that the editor can replace.
`data/` and `resumes/` are gitignored — they hold personal data and generated output, so they
are not part of this repo. Everything under them is created on first run except the baseline
resume itself.

### LaTeX (pdflatex)

On macOS (recommended):
```bash
# Install MacTeX Basic (~80–100 MB) via Homebrew
brew install --cask basictex
# Ensure tlmgr works, then install latex binaries
sudo tlmgr update --self
sudo tlmgr install latex-bin xetex hyperref geometry fancyhdr titlesec marvosym enumitem tabularx
# Add TeX binaries to PATH for current shell
export PATH="/Library/TeX/texbin:$PATH"
```

Alternatives:
- Full MacTeX (large): `brew install --cask mactex`
- TeX Live (Linux): install `texlive-latex-base` and required packages via your distro
- Verify: `pdflatex --version`

### GitHub access (recommended)

Anonymous GitHub requests can be rate limited. Set a token for reliability:
```bash
export GITHUB_TOKEN=ghp_your_token_here
# optional tuning
export GITHUB_HTTP_TIMEOUT=30
export GITHUB_MAX_RETRIES=3
# branch/README overrides (defaults shown)
export GITHUB_OWNER=SimplifyJobs
export GITHUB_REPO=Summer2026-Internships
export GITHUB_REPO_REFS="dev,main,master"
export GITHUB_README_PATH=README.md
export GITHUB_OFFSEASON_README_PATH=README-Off-Season.md
```

### OpenRouter (default backend, free models only)

1) Create an account and get an API key: `https://openrouter.ai/`
2) Set env vars:
```bash
export USE_OPENROUTER=1          # default: 1
export OPENROUTER_API_KEY=sk-or-...
# Optional: model (defaults to the first entry in OPENROUTER_FREE_MODELS)
export OPENROUTER_MODEL=stepfun/step-3.5-flash:free
export OPENROUTER_HTTP_TIMEOUT_SEC=120
```

### Local AI with Ollama

1) Install Ollama: see `https://ollama.com/download`
2) Start Ollama server (usually auto on macOS): `ollama serve`
3) Pull model: `ollama pull qwen3:8b`
4) Set environment:
```bash
export USE_OLLAMA=1
export OLLAMA_MODEL=qwen3:8b
# optional if using non-default host/port
# export OLLAMA_HOST=http://localhost:11434
```

### OpenAI (fallback)

```bash
export OPENAI_API_KEY=sk-...
# optional
export OPENAI_MODEL=gpt-4o-mini
```

### Run daily

```bash
python -m job_resume_pipeline.main --daily
```

### Single posting by URL

Process one job posting directly, bypassing the board scrapers. Company and role are derived
from the URL when not given.

```bash
python -m job_resume_pipeline.main --url "https://boards.greenhouse.io/acme/jobs/12345"

# override the derived values
python -m job_resume_pipeline.main --url "https://..." --company "Acme" --role "Backend Intern"
```

### Off-season internships (Winter 2025)

Source: Off-season listings are parsed from SimplifyJobs' off-season README. See `README-Off-Season.md` on the SimplifyJobs repo.

CLI:

```bash
# Default to Winter 2025
python -m job_resume_pipeline.main --winter2025

# Or specify a season label explicitly (e.g., Winter 2025)
python -m job_resume_pipeline.main --offseason-season "Winter 2025"
```

Web app:
- Launch the app (see section below), then open the Off-Season Runner link in the header.
- Pick the season (default: Winter 2025) and click Run All or select specific companies.

Config notes:
- You can override the Off-Season README path via `GITHUB_OFFSEASON_README_PATH` (default `README-Off-Season.md`).
- Branch selection for fetching off-season content follows `GITHUB_REPO_REFS` order (`dev,main,master`).

### Vansh/Ouckah Summer 2026 board (date-posted)

The pipeline can also parse the Vansh/Ouckah board, which is formatted by Date Posted instead of Age. Entries found on both boards are deduped by normalized Company + Role so you won't generate duplicates.

CLI:

```bash
python -m job_resume_pipeline.main --vansh
```

Daily combo (Simplify daily + Vansh today-only) in one command:

```bash
python -m job_resume_pipeline.main --daily-all
```

Note: Vansh parsing filters to entries whose "Date Posted" equals today when run via `--daily-all`.

Config (optional overrides):
```bash
export GITHUB_VANSH_OWNER=vanshb03
export GITHUB_VANSH_REPO=Summer2026-Internships
export GITHUB_VANSH_REPO_REFS="dev,main,master"
export GITHUB_VANSH_README_PATH=README.md
```

Artifacts:
- Resumes (PDF/TEX): `job_resume_pipeline/resumes/`
- Scraped job descriptions (TXT): `job_resume_pipeline/data/scrapes/`

### Local Job Application Tracker (UI)

A small Flask web app to browse all generated resumes, open application links and PDFs, and track status.

Run it locally:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m job_resume_pipeline.app
```

Then open `http://127.0.0.1:5000`.

Features:
- All Resumes: shows rows from `job_resume_pipeline/data/logs.csv` with application link and PDF
- Applied: filters to rows marked Applied or with a non-default status
- Today: filters to entries whose `date` equals today
- Update status inline (Applied checkbox, status dropdown, notes) — saved to `job_resume_pipeline/data/status.json`

Notes:
- `status.json` is additive and does not modify historical CSV logs; remove it to clear UI state.
- PDFs are served only from `job_resume_pipeline/resumes/` and only by filename for safety.

### Cleanup commands

Use these to reset state quickly:

```bash
# Clear the SQLite postings database (keeps schema)
python -m job_resume_pipeline.main --clear-db

# Delete all scraped TXT files
python -m job_resume_pipeline.main --clear-scrapes

# Delete all generated resumes (PDF/TEX and aux files)
python -m job_resume_pipeline.main --clear-resumes

# Delete only today's generated data (recommended when table shows Age=0d)
# Removes today's rows from DB and logs, and deletes files stamped with today's YYYYMMDD
python -m job_resume_pipeline.main --clear-today

# Interactive: delete EVERYTHING (scrapes, resumes, logs.csv, postings.db)
python -m job_resume_pipeline.main --reset-all
```

## Notes
- If LaTeX is not installed, the compiler step will fail with a clear error; follow the LaTeX section to install.
- The pipeline uses SQLite at `job_resume_pipeline/data/postings.db` and CSV logs at `job_resume_pipeline/data/logs.csv`.
- Skills generation tries backends in this order, falling through on failure: **OpenRouter** (when `USE_OPENROUTER=1`, the default, and a key is set) → **Ollama** (when `USE_OLLAMA=1`) → **OpenAI** (when `OPENAI_API_KEY` is set) → a heuristic keyword list that needs no AI backend at all.

## ATS-optimized prompts

The skills extractor uses ATS-tuned prompts to maximize keyword alignment:

- Default categories: controlled by `ATS_DEFAULT_CATEGORIES` in `job_resume_pipeline/config.py`.
- System prompt: `ATS_SYSTEM_PROMPT_TEMPLATE` enforces strict JSON and ATS wording.
- User prompt: `ATS_USER_PROMPT_TEMPLATE` injects the job description and caps items per section using `SKILLS_MAX_ITEMS_PER_CATEGORY`.

Role-aware categories:
- The system auto-selects categories based on the posting's role title (e.g., Frontend → `Frontend & Web`, Data Engineering → `Data Engineering`, etc.).
- You can turn on strict label retention to always keep the default labels in the LaTeX output regardless of model-suggested label overrides by setting:
```bash
export ATS_KEEP_DEFAULT_LABELS=1
```

### Bullet rewriting (per-position optimization)

After generating the tailored skills and first PDF, the pipeline can rewrite experience/project bullets to better match the posting. The Education section is never modified.

Env toggles (defaults shown):
```bash
export ATS_REWRITE_ENABLED=1
export ATS_REWRITE_MAX_BULLETS=8
# Model used for rewriting (defaults to OpenRouter model configured earlier)
export ATS_REWRITE_MODEL=stepfun/step-3.5-flash:free

# Ordered list of free models (first available is used)
export OPENROUTER_FREE_MODELS="stepfun/step-3.5-flash:free,deepseek/deepseek-chat-v3-0324:free,qwen/qwen3-coder:free"

# Aggressiveness: 0=conservative (minimal edits), 1=balanced, 2=assertive
export ATS_REWRITE_AGGRESSIVENESS=1
```

Note: the app only calls models listed in `OPENROUTER_FREE_MODELS`, trying them in order. If
one free endpoint is temporarily unavailable it falls through to the next automatically.

To customize without editing code, you can override via environment variables in your own wrapper (advanced) or directly adjust the templates in `config.py`.