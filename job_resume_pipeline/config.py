from __future__ import annotations

import os
import logging
from pathlib import Path
from dataclasses import dataclass

# Load .env file if it exists
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # dotenv not installed, environment variables must be set manually


# Project directories
BASE_DIR: Path = Path(__file__).resolve().parent
DATA_DIR: Path = BASE_DIR / "data"
RESUMES_DIR: Path = BASE_DIR / "resumes"
TEMPLATES_DIR: Path = DATA_DIR
SCRAPES_DIR: Path = DATA_DIR / "scrapes"

# Data files
DB_PATH: Path = DATA_DIR / "postings.db"
LOG_CSV_PATH: Path = DATA_DIR / "logs.csv"
LOG_XLSX_PATH: Path = DATA_DIR / "logs.xlsx"
BASELINE_RESUME_TEX: Path = DATA_DIR / "baseline_resume.tex"

# External services - GitHub
GITHUB_OWNER: str = os.getenv("GITHUB_OWNER", "SimplifyJobs")
GITHUB_REPO: str = os.getenv("GITHUB_REPO", "Summer2026-Internships")
GITHUB_README_PATH: str = os.getenv("GITHUB_README_PATH", "README.md")
# Off-season README path (e.g., README-Off-Season.md)
GITHUB_OFFSEASON_README_PATH: str = os.getenv("GITHUB_OFFSEASON_README_PATH", "README-Off-Season.md")
# Comma-separated list of branches/refs to try in order
GITHUB_REPO_REFS: list[str] = [ref.strip() for ref in os.getenv("GITHUB_REPO_REFS", "dev,main,master").split(",") if ref.strip()]
GITHUB_TOKEN: str | None = os.getenv("GITHUB_TOKEN")
GITHUB_HTTP_TIMEOUT: int = int(os.getenv("GITHUB_HTTP_TIMEOUT", "30"))
GITHUB_MAX_RETRIES: int = int(os.getenv("GITHUB_MAX_RETRIES", "3"))

# AI - OpenAI
OPENAI_API_KEY: str | None = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL: str = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

# AI - OpenRouter (free models only)
OPENROUTER_API_KEY: str | None = os.getenv("OPENROUTER_API_KEY")
# Comma-separated preferred free models (order = priority)
def _parse_free_models(raw: str | None, default: str) -> list[str]:
    raw = (raw or default).strip().strip('"').strip("'")
    return [m.strip() for m in raw.split(",") if m.strip()]


OPENROUTER_FREE_MODELS: list[str] = _parse_free_models(
    os.getenv("OPENROUTER_FREE_MODELS"),
    "stepfun/step-3.5-flash:free",
)
# Default model: first free candidate unless explicitly overridden via env
OPENROUTER_MODEL: str = os.getenv("OPENROUTER_MODEL", OPENROUTER_FREE_MODELS[0] if OPENROUTER_FREE_MODELS else "deepseek/deepseek-chat-v3-0324:free")
USE_OPENROUTER: bool = os.getenv("USE_OPENROUTER", "1").lower() in {"1","true","yes"}
OPENROUTER_HTTP_TIMEOUT_SEC: int = int(os.getenv("OPENROUTER_HTTP_TIMEOUT_SEC", "120"))

# AI - Ollama (local)
USE_OLLAMA: bool = os.getenv("USE_OLLAMA", "0").lower() in {"1", "true", "yes"}
OLLAMA_HOST: str = os.getenv("OLLAMA_HOST", "http://localhost:11434")
OLLAMA_MODEL: str = os.getenv("OLLAMA_MODEL", "qwen3:8b")
# Ollama HTTP behavior
OLLAMA_HTTP_TIMEOUT_SEC: int = int(os.getenv("OLLAMA_HTTP_TIMEOUT_SEC", "180"))
OLLAMA_MAX_RETRIES: int = int(os.getenv("OLLAMA_MAX_RETRIES", "3"))
OLLAMA_RETRY_BACKOFF_SEC: float = float(os.getenv("OLLAMA_RETRY_BACKOFF_SEC", "1.5"))

# Scraper
PLAYWRIGHT_DEFAULT_TIMEOUT_MS: int = int(os.getenv("PLAYWRIGHT_DEFAULT_TIMEOUT_MS", "25000"))

# LaTeX
PDFLATEX_BINARY: str = os.getenv("PDFLATEX_BINARY", "pdflatex")

# Skills formatting
# Maximum total characters for each skills line, including the subsection label and colon
SKILLS_MAX_CHARS_PER_LINE: int = int(os.getenv("SKILLS_MAX_CHARS_PER_LINE", "100"))
# Keep skills focused: hard cap items per category before length-based trimming
SKILLS_MAX_ITEMS_PER_CATEGORY: int = int(os.getenv("SKILLS_MAX_ITEMS_PER_CATEGORY", "6"))


# ATS prompt templates
# Default four categories used when extracting skills for the resume
ATS_DEFAULT_CATEGORIES: list[str] = [
    "Programming",
    "Web Development",
    "Machine Learning & Data",
    "Cloud & DevOps",
]

# System prompt optimized for ATS keyword coverage and strict JSON output
ATS_SYSTEM_PROMPT_TEMPLATE: str = (
    "You are an assistant that optimizes technical resume skills for Applicant Tracking Systems (ATS). "
    "Output STRICT JSON only: no explanations, no code fences, no markdown, no extra keys. "
    "Use the following four skill sections by default: {categories}. "
    "If one section is irrelevant, you MAY replace exactly one with a better-fitting section, keeping the total at four. "
    "Rules: items are short technical skill tokens (1-3 words); prefer exact job keywords verbatim where possible; "
    "use canonical technology names and widely-recognized acronyms; exclude soft skills, responsibilities, sentences, and company names "
    "unless the name is itself a technology (e.g., GitHub, Kubernetes). No duplicates. No 'Not Applicable'. No empty arrays. "
    "Maximum {max_items} items per section. Use plain ASCII punctuation. "
    "Return either (a) an object with those labels as keys and arrays of items as values (optionally include '_labels' with any label overrides), "
    "or (b) {{\"sections\": [{{\"label\": string, \"items\": string[]}}]}}"
)

# User prompt template with job description injection
ATS_USER_PROMPT_TEMPLATE: str = (
    "From the job description below, return STRICT JSON with four sections of concise technical skills aligned for ATS keyword matching. "
    "Use these labels: {categories}. If one label is not applicable for this role, replace exactly one with a more suitable industry-common label. "
    "Items must be 1-3 word technologies or hard skills found in or strongly implied by the job description; prefer exact terms verbatim for ATS (e.g., 'PostgreSQL' not 'SQL database'). "
    "Do not include responsibilities, sentences, proficiency levels, or soft skills. Cap each section to {max_items} items. Do not include any commentary.\n\n"
    "Job Description:\n{job_description}\n"
)

# Rendering behavior: when true, keep the default labels in the LaTeX output
# even if the model suggests domain-specific label substitutions.
ATS_KEEP_DEFAULT_LABELS: bool = os.getenv("ATS_KEEP_DEFAULT_LABELS", "0").lower() in {"1", "true", "yes"}

# Rewriting controls
ATS_REWRITE_ENABLED: bool = os.getenv("ATS_REWRITE_ENABLED", "1").lower() in {"1", "true", "yes"}
ATS_REWRITE_MAX_BULLETS: int = int(os.getenv("ATS_REWRITE_MAX_BULLETS", "8"))
ATS_REWRITE_MODEL: str = os.getenv("ATS_REWRITE_MODEL", OPENROUTER_MODEL)

# Aggressiveness: 0=conservative (minimal edits), 1=balanced, 2=assertive
ATS_REWRITE_AGGRESSIVENESS: int = int(os.getenv("ATS_REWRITE_AGGRESSIVENESS", "1"))

# ATS rewrite prompt templates (escape braces for str.format)
ATS_REWRITE_SYSTEM_PROMPT: str = (
    "You rewrite resume bullet points to maximize ATS keyword alignment while remaining truthful. "
    "Rules: Keep each bullet concise (max {max_words} words), action-led, and quantifiable when possible. "
    "Prefer exact keywords from the job description verbatim when they reflect the candidate's experience. "
    "Do NOT invent technologies or achievements; derive from the original bullet only. "
    "Output STRICT JSON only with one key: {{\"bullets\" : [ string, ... ]}} matching the input order."
)

ATS_REWRITE_USER_PROMPT: str = (
    "Rewrite the following resume bullets for the role '{role_title}' using the job description. "
    "Maintain truthfulness and scope; map original meaning to stronger, ATS-optimized phrasing. "
    "Avoid LaTeX syntax and special characters; no markdown.\n\n"
    "Job Description (truncated):\n{job_description}\n\n"
    "Original Bullets (JSON array):\n{bullets_json}\n"
)


def ensure_project_dirs() -> None:
    """Create required directories if they do not exist."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RESUMES_DIR.mkdir(parents=True, exist_ok=True)
    SCRAPES_DIR.mkdir(parents=True, exist_ok=True)


def configure_logging() -> None:
    """Configure basic logging for the pipeline."""
    level = os.getenv("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    # Reduce noisy HTTP client logs
    logging.getLogger("httpx").setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


# Alternate source: Vansh/Ouckah board
GITHUB_VANSH_OWNER: str = os.getenv("GITHUB_VANSH_OWNER", "vanshb03")
GITHUB_VANSH_REPO: str = os.getenv("GITHUB_VANSH_REPO", "Summer2026-Internships")
GITHUB_VANSH_README_PATH: str = os.getenv("GITHUB_VANSH_README_PATH", "README.md")
GITHUB_VANSH_REPO_REFS: list[str] = [ref.strip() for ref in os.getenv("GITHUB_VANSH_REPO_REFS", "dev,main,master").split(",") if ref.strip()]


@dataclass(frozen=True)
class Posting:
    company: str
    role: str
    location: str | None
    link: str
    raw_row: dict | None = None
