from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Optional

import requests

from .config import (
    BASELINE_RESUME_TEX,
    OPENAI_API_KEY,
    OPENAI_MODEL,
    OPENROUTER_API_KEY,
    OPENROUTER_MODEL,
    OPENROUTER_FREE_MODELS,
    USE_OPENROUTER,
    OPENROUTER_HTTP_TIMEOUT_SEC,
    USE_OLLAMA,
    OLLAMA_HOST,
    OLLAMA_MODEL,
    OLLAMA_HTTP_TIMEOUT_SEC,
    OLLAMA_MAX_RETRIES,
    OLLAMA_RETRY_BACKOFF_SEC,
    SKILLS_MAX_CHARS_PER_LINE,
    SKILLS_MAX_ITEMS_PER_CATEGORY,
    ATS_DEFAULT_CATEGORIES,
    ATS_SYSTEM_PROMPT_TEMPLATE,
    ATS_USER_PROMPT_TEMPLATE,
    ATS_KEEP_DEFAULT_LABELS,
    ATS_REWRITE_ENABLED,
    ATS_REWRITE_MAX_BULLETS,
    ATS_REWRITE_SYSTEM_PROMPT,
    ATS_REWRITE_USER_PROMPT,
    ATS_REWRITE_MODEL,
    ATS_REWRITE_AGGRESSIVENESS,
    get_logger,
)

logger: logging.Logger = get_logger(__name__)

LATEX_START = "% START_SKILLS"
LATEX_END = "% END_SKILLS"


def generate_skills_section(job_description: str, role_title: Optional[str] = None) -> str:
    """Generate a LaTeX skills section content using structured four-line format.

    We aim to fill four subsections: Programming, Web Development, Machine Learning & Data, Cloud & DevOps.
    Returns a LaTeX block to slot into the Technical Skills section body.
    """
    structured: dict[str, list[str]] | None = None
    # Prefer OpenRouter if enabled
    if USE_OPENROUTER and OPENROUTER_API_KEY:
        try:
            structured = generate_structured_with_openrouter(job_description, role_title=role_title)
        except Exception as e:
            logger.warning("OpenRouter generation failed, falling back: %s", e)

    # Next, prefer Ollama if enabled
    if structured is None and USE_OLLAMA:
        try:
            structured = generate_structured_with_ollama(job_description, role_title=role_title)
        except Exception as e:
            logger.warning("Ollama generation failed, falling back: %s", e)

    # Fallback to OpenAI if available
    if structured is None and OPENAI_API_KEY:
        try:
            structured = generate_structured_with_openai(job_description, role_title=role_title)
        except Exception as e:
            logger.warning("OpenAI generation failed, using heuristic fallback: %s", e)

    # Baseline fallback items from the LaTeX template
    baseline = parse_baseline_skills(BASELINE_RESUME_TEX)

    if structured is None:
        structured = heuristic_structured_skills(job_description)

    # Ensure no empty categories and remove any "Not Applicable" by falling back to baseline
    structured = enforce_focus_and_fallback(structured, baseline)

    # Optionally retitle section labels based on their contents for better alignment
    structured = adjust_labels_to_content(structured)

    return build_skills_block(structured)


def _select_categories_for_role(role_title: Optional[str]) -> list[str]:
    """Return best-fit categories given a role title; fall back to defaults."""
    if not role_title:
        return ATS_DEFAULT_CATEGORIES
    rt = role_title.lower()
    if any(k in rt for k in ["frontend", "front-end", "ui", "ux", "web engineer", "react", "javascript"]):
        return ["Programming", "Frontend & Web", "APIs & Services", "Cloud & DevOps"]
    if any(k in rt for k in ["data engineer", "data engineering", "etl", "spark", "hadoop"]):
        return ["Programming", "Data Engineering", "Warehousing & BI", "Cloud & DevOps"]
    if any(k in rt for k in ["ml ", "machine learning", "ai ", "ml engineer", "mlops"]):
        return ["Programming", "Machine Learning", "Data Science", "Cloud & MLOps"]
    if any(k in rt for k in ["backend", "back-end", "platform", "infrastructure", "distributed"]):
        return ["Programming", "Backend & Systems", "Databases & Caching", "Cloud & DevOps"]
    if any(k in rt for k in ["devops", "sre", "site reliability", "platform ops"]):
        return ["Programming", "CI/CD & Automation", "Observability & Security", "Cloud & Infra"]
    return ATS_DEFAULT_CATEGORIES


def _build_ats_prompts(job_description: str, role_title: Optional[str]) -> tuple[str, str]:
    """Construct ATS-optimized system and user prompts from templates."""
    selected_categories = _select_categories_for_role(role_title)
    categories_str = ", ".join(selected_categories)
    system_prompt = ATS_SYSTEM_PROMPT_TEMPLATE.format(
        categories=categories_str,
        max_items=SKILLS_MAX_ITEMS_PER_CATEGORY,
    )
    user_prompt = ATS_USER_PROMPT_TEMPLATE.format(
        categories=categories_str,
        max_items=SKILLS_MAX_ITEMS_PER_CATEGORY,
        job_description=job_description[:6000],
    )
    return system_prompt, user_prompt


def _diagnose_ollama_error(e: Exception, url: str) -> str:
    """Provide a user-friendly diagnosis of an Ollama connection error."""
    if isinstance(e, requests.exceptions.ConnectionError):
        host = OLLAMA_HOST or "http://localhost:11434"
        return f"Ollama connection failed. Is the Ollama server running at {host} and is the OLLAMA_HOST env var correct?"
    if isinstance(e, requests.exceptions.HTTPError) and e.response is not None:
        if e.response.status_code == 404:
            return f"Ollama API endpoint not found at {url}. Is your Ollama version up to date and OLLAMA_HOST correct? This app requires a version with /api/chat or /api/generate."
        return f"Ollama returned an HTTP error {e.response.status_code} from {url}. Check server logs."
    return str(e)


def _ollama_cli_generate(prompt: str, temperature: float = 0.0) -> str:
    """Fallback to Ollama CLI when HTTP endpoints are unavailable.

    Uses: echo PROMPT | ollama run OLLAMA_MODEL
    Returns raw text output.
    """
    import subprocess
    import shutil as _shutil

    if not _shutil.which("ollama"):
        raise RuntimeError("Ollama CLI not found in PATH for CLI fallback")
    # Compose a simple prompt. Temperature not directly supported via CLI run; rely on default.
    try:
        proc = subprocess.run(
            ["ollama", "run", OLLAMA_MODEL],
            input=prompt.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        out = proc.stdout.decode("utf-8", errors="ignore").strip()
        if not out:
            raise RuntimeError(proc.stderr.decode("utf-8", errors="ignore").strip() or "Empty output from ollama run")
        return out
    except subprocess.CalledProcessError as e:
        err = e.stderr.decode("utf-8", errors="ignore").strip()
        raise RuntimeError(f"Ollama CLI failed: {err or e}")


def generate_structured_with_ollama(job_description: str, role_title: Optional[str] = None) -> dict[str, list[str]]:
    """Call Ollama to produce structured JSON for four skill categories with retries."""
    import json
    import time

    chat_url = f"{OLLAMA_HOST.rstrip('/')}/api/chat"
    gen_url = f"{OLLAMA_HOST.rstrip('/')}/api/generate"
    system_prompt, user_prompt = _build_ats_prompts(job_description, role_title)
    chat_payload = {
        "model": OLLAMA_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "stream": False,
        "options": {"temperature": 0.1},
    }
    gen_payload = {
        "model": OLLAMA_MODEL,
        "prompt": f"{system_prompt}\n\n{user_prompt}",
        "stream": False,
        "options": {"temperature": 0.1},
    }

    last_error: Exception | None = None
    for attempt in range(1, OLLAMA_MAX_RETRIES + 1):
        try:
            # Prefer chat endpoint; fall back to generate on 404/shape mismatch
            resp = requests.post(chat_url, json=chat_payload, timeout=OLLAMA_HTTP_TIMEOUT_SEC)
            if resp.status_code == 404:
                raise requests.HTTPError("404 on /api/chat", response=resp)
            resp.raise_for_status()
            data = resp.json()
            content = ((data.get("message", {}) or {}).get("content") or "").strip()
            if not content:
                # Fall back to /api/generate
                raise RuntimeError("Empty chat content; falling back to /api/generate")
            json_text = extract_json_block(content)
            obj = json.loads(json_text)
            return normalize_structured(obj)
        except Exception as e:
            last_error = e
            # Try generate endpoint once per attempt upon chat failure
            try:
                gen_resp = requests.post(gen_url, json=gen_payload, timeout=OLLAMA_HTTP_TIMEOUT_SEC)
                gen_resp.raise_for_status()
                gen_data = gen_resp.json()
                content = str(gen_data.get("response", "")).strip()
                if not content:
                    raise RuntimeError("Empty response from Ollama /api/generate")
                json_text = extract_json_block(content)
                obj = json.loads(json_text)
                return normalize_structured(obj)
            except Exception as e2:
                last_error = e2
                if attempt < OLLAMA_MAX_RETRIES:
                    time.sleep(OLLAMA_RETRY_BACKOFF_SEC * attempt)
                continue
    # CLI fallback: combine prompts and parse JSON
    try:
        combined = f"{system_prompt}\n\n{user_prompt}"
        raw = _ollama_cli_generate(combined, temperature=0.1)
        json_text = extract_json_block(raw)
        obj = json.loads(json_text)
        return normalize_structured(obj)
    except Exception as e3:
        diag_url = chat_url if "404" not in str(last_error) else gen_url
        raise RuntimeError(f"Ollama structured generation failed after retries and CLI fallback: {_diagnose_ollama_error(last_error, diag_url)} | CLI: {e3}")


def generate_structured_with_openrouter(job_description: str, role_title: Optional[str] = None) -> dict[str, list[str]]:
    """Call OpenRouter (DeepSeek) using OpenAI-compatible client; retry alternate slug on failure."""
    import json
    from openai import OpenAI

    client = OpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=OPENROUTER_API_KEY,
        default_headers={
            "HTTP-Referer": "https://github.com/lorenzoprice/j-word-applier",
            "X-Title": "J word Applier",
        },
    )

    system_prompt, user_prompt = _build_ats_prompts(job_description, role_title)

    def call_model(model_slug: str) -> dict[str, list[str]]:
        resp = client.chat.completions.create(
            model=model_slug,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.1,
            max_tokens=400,
            response_format={"type": "json_object"},
            timeout=OPENROUTER_HTTP_TIMEOUT_SEC,
        )
        text = (resp.choices[0].message.content or "").strip()
        json_text = extract_json_block(text)
        obj = json.loads(json_text)
        return normalize_structured(obj)

    try:
        return call_model(OPENROUTER_MODEL)
    except Exception as e:
        # Retry only among explicitly configured free models
        candidates = []
        # Put current model first if present, then the rest in order
        if OPENROUTER_MODEL in OPENROUTER_FREE_MODELS:
            candidates = [OPENROUTER_MODEL] + [m for m in OPENROUTER_FREE_MODELS if m != OPENROUTER_MODEL]
        else:
            candidates = list(OPENROUTER_FREE_MODELS)
        last_err = e
        for slug in candidates:
            try:
                return call_model(slug)
            except Exception as err:
                last_err = err
                continue
        raise last_err


def generate_structured_with_openai(job_description: str, role_title: Optional[str] = None) -> dict[str, list[str]]:
    import json
    from openai import OpenAI

    client = OpenAI()
    system_prompt, user_prompt = _build_ats_prompts(job_description, role_title)
    resp = client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.1,
        max_tokens=400,
        response_format={"type": "json_object"},
    )
    text = (resp.choices[0].message.content or "").strip()
    json_text = extract_json_block(text)
    obj = json.loads(json_text)
    return normalize_structured(obj)


def sanitize_to_latex_list(text: str) -> str:
    text = text.strip()
    if text.lower().startswith("\\skills"):
        m = re.search(r"\\skills\{(.*)\}", text)
        text = m.group(1) if m else text
    items = [escape_latex(item.strip()) for item in text.split(",") if item.strip()]
    return ", ".join(items)


def escape_latex(s: str) -> str:
    replacements = {
        "\\": r"\textbackslash{}",
        "&": r"\&",
        "%": r"\%",
        "$": r"\$",
        "#": r"\#",
        "_": r"\_",
        "{": r"\{",
        "}": r"\}",
        "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}",
    }
    for k, v in replacements.items():
        s = s.replace(k, v)
    return s


def heuristic_extract_skills(text: str) -> str:
    keywords = [
        "Python",
        "C++",
        "C",
        "Java",
        "JavaScript",
        "TypeScript",
        "React",
        "SQL",
        "PostgreSQL",
        "MongoDB",
        "Docker",
        "Kubernetes",
        "AWS",
        "GCP",
        "Azure",
        "TensorFlow",
        "PyTorch",
        "Pandas",
        "NumPy",
        "Data Structures",
        "Algorithms",
        "Distributed Systems",
        "REST",
        "GraphQL",
        "Linux",
        "Git",
    ]
    found = []
    low = text.lower()
    for k in keywords:
        if k.lower() in low:
            found.append(k)
    if not found:
        found = ["Python", "Data Structures", "Git"]
    return ", ".join(found)


def heuristic_structured_skills(text: str) -> dict[str, list[str]]:
    base = heuristic_extract_skills(text).split(",")
    base = [b.strip() for b in base if b.strip()]
    programming = [x for x in base if x in {"Python", "C", "C++", "Java", "JavaScript", "TypeScript", "SQL"}]
    web = [x for x in base if x in {"React", "Node.js", "Django", "Flask", "Express.js", "HTML", "CSS", "REST", "GraphQL"}]
    ml = [x for x in base if x in {"TensorFlow", "PyTorch", "scikit-learn", "pandas", "NumPy", "Matplotlib"}]
    cloud = [x for x in base if x in {"AWS", "GCP", "Azure", "Docker", "Kubernetes", "Git", "Linux"}]
    return {
        "Programming": programming or ["Python", "Java", "C/C++"],
        "Web Development": web or ["React", "Node.js", "HTML/CSS"],
        "Machine Learning & Data": ml or ["scikit-learn", "pandas", "NumPy"],
        "Cloud & DevOps": cloud or ["AWS", "Docker", "Git"],
    }


def parse_baseline_skills(tex_path: Path) -> dict[str, list[str]]:
    """Parse the baseline LaTeX to extract default skills per category.

    Returns mapping for the four expected categories.
    """
    try:
        content = tex_path.read_text(encoding="utf-8")
    except Exception:
        # Fallback to hardcoded defaults identical to heuristic fallback
        return {
            "Programming": ["Python", "Java", "C/C++", "JavaScript", "SQL"],
            "Web Development": ["React", "Node.js", "Django", "Flask", "Express.js", "HTML/CSS"],
            "Machine Learning & Data": ["TensorFlow", "PyTorch", "scikit-learn", "pandas", "NumPy", "Matplotlib"],
            "Cloud & DevOps": ["AWS", "Google Cloud", "Docker", "Git"],
        }

    def extract_items(label: str) -> list[str]:
        pattern = rf"\\textbf\{{{re.escape(label)}\}}\{{: ([^}}]+)\}}"
        m = re.search(pattern, content)
        if not m:
            return []
        raw = m.group(1)
        return [it.strip() for it in raw.split(",") if it.strip()]

    return {
        "Programming": extract_items("Programming"),
        "Web Development": extract_items("Web Development"),
        "Machine Learning & Data": extract_items("Machine Learning \\& Data") or extract_items("Machine Learning & Data"),
        "Cloud & DevOps": extract_items("Cloud \\& DevOps") or extract_items("Cloud & DevOps"),
    }


def normalize_structured(obj: dict) -> dict[str, list[str]]:
    """Normalize model JSON.

    Accepts either:
    - An object with the four default keys, or
    - { "sections": [ { "label": str, "items": list[str] }, ... ] }

    Returns a dict with default keys and optional '_labels' overrides for display.
    """
    expected_keys = [
        "Programming",
        "Web Development",
        "Machine Learning & Data",
        "Cloud & DevOps",
    ]

    def clean_items(items: list) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        # Very basic items to exclude from output regardless of source
        banned = {
            "windows", "windows os", "microsoft windows", "macos", "mac os", "linux os",
            "visual studio", "vs code", "vscode", "excel", "microsoft excel", "word",
            "microsoft word", "powerpoint", "microsoft powerpoint", "outlook", "slack",
            "jira", "confluence", "github desktop"
        }
        for it in items or []:
            if not isinstance(it, str):
                continue
            s = it.strip()
            if not s:
                continue
            if s.lower() in {"n/a", "na", "not applicable", "none", "no"}:
                continue
            if s.lower() in banned:
                continue
            words = s.split()
            s = " ".join(words[:3])
            low = s.lower()
            if low in seen:
                continue
            seen.add(low)
            cleaned.append(s)
        return cleaned[: max(1, SKILLS_MAX_ITEMS_PER_CATEGORY)]

    result: dict[str, list[str]] = {"_labels": {}}

    # Case A: sections array under known keys or top-level list
    sections_list = None
    if isinstance(obj, list):
        sections_list = obj
    else:
        # Try common keys with different casings
        for k in ("sections", "Sections", "skills_sections"):
            maybe = obj.get(k) if isinstance(obj, dict) else None
            if isinstance(maybe, list) and maybe:
                sections_list = maybe
                break

    if isinstance(sections_list, list) and sections_list:
        sections = sections_list[:4]
        # Fill by order onto expected keys; respect provided labels as overrides
        for idx, key in enumerate(expected_keys):
            if idx < len(sections) and isinstance(sections[idx], dict):
                label = sections[idx].get("label") if isinstance(sections[idx].get("label"), str) else None
                items = sections[idx].get("items") if isinstance(sections[idx].get("items"), list) else []
                result[key] = clean_items(items)
                if label and label.strip() and label.strip() != key:
                    result["_labels"][key] = label.strip()
            else:
                result[key] = []
        return result

    # Case B: object with keys
    labels = obj.get("labels") or obj.get("_labels") or {}
    if not isinstance(labels, dict):
        labels = {}
    for key in expected_keys:
        items = obj.get(key) or obj.get(key.lower()) or obj.get(key.replace(" & ", " and "))
        if not isinstance(items, list):
            items = []
        result[key] = clean_items(items)
        override = labels.get(key)
        if isinstance(override, str) and override.strip():
            result["_labels"][key] = override.strip()

    return result


def extract_json_block(text: str) -> str:
    """Extract the first JSON object from a text that may contain extra commentary."""
    import json

    text = text.strip()
    if text.startswith("{"):
        return text
    # Find first '{' and attempt to parse a balanced object
    start = text.find("{")
    if start == -1:
        raise ValueError("No JSON object found in response")
    # Simple brace matching
    depth = 0
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    raise ValueError("Unbalanced JSON braces in response")


def build_skills_block(structured: dict[str, list[str]]) -> str:
    """Build LaTeX with per-line char cap including label and colon.

    Accepts optional label overrides under key '_labels'.
    """
    expected_order = [
        ("Programming", "Programming"),
        ("Web Development", "Web Development"),
        ("Machine Learning & Data", "Machine Learning \\& Data"),
        ("Cloud & DevOps", "Cloud \\& DevOps"),
    ]

    label_overrides = structured.get("_labels") if isinstance(structured, dict) else None
    if not isinstance(label_overrides, dict):
        label_overrides = {}

    def visible_length(label_text: str, items_text: str) -> int:
        # Compute visible length approximating LaTeX as plain characters of label + ': ' + items
        # We count backslash sequences as characters; this keeps us conservative.
        return len(label_text) + 2 + len(items_text)

    def join_and_truncate(label_plain: str, items: list[str]) -> tuple[str, str]:
        # Escape items and label for LaTeX
        escaped_items = [escape_latex(it) for it in items][: max(1, SKILLS_MAX_ITEMS_PER_CATEGORY)]
        label_latex = escape_latex(label_plain)
        # Join and drop from end until under char cap
        joined = ", ".join(escaped_items)
        while escaped_items and visible_length(label_latex, joined) > SKILLS_MAX_CHARS_PER_LINE:
            escaped_items.pop()
            joined = ", ".join(escaped_items)
        # If we dropped all due to long label, keep the first item only (already popped to 0)
        if not escaped_items:
            joined = ""
        return label_latex, joined

    # Enforce a strict rule: no skill may appear more than once across the whole section
    seen_global: set[str] = set()

    def normalize_skill_token(token: str) -> str:
        t = (token or "").strip().lower()
        # Collapse multiple spaces and normalize simple punctuation spacing
        t = " ".join(t.split())
        return t

    # Produce a deduplicated view per category while preserving original order
    deduped: dict[str, list[str]] = {}
    for key in [k for k, _ in expected_order]:
        unique_items: list[str] = []
        for it in structured.get(key, []) or []:
            norm = normalize_skill_token(str(it))
            if not norm or norm in seen_global:
                continue
            seen_global.add(norm)
            unique_items.append(str(it))
        deduped[key] = unique_items

    lines: list[str] = []
    for key, default_label in expected_order:
        items = deduped.get(key, [])
        if ATS_KEEP_DEFAULT_LABELS:
            label_plain = default_label.replace(" \\& ", " & ")
        else:
            label_plain = label_overrides.get(key) or default_label.replace(" \\& ", " & ")
        label_latex, items_latex = join_and_truncate(label_plain, items)
        # If items became empty (due to extreme truncation), fall back to first item only without exceeding cap
        if not items_latex and items:
            first = escape_latex(items[0])
            if visible_length(label_latex, first) <= SKILLS_MAX_CHARS_PER_LINE:
                items_latex = first
            else:
                # As a last resort, drop to the first word of the first item
                first_word = escape_latex(items[0].split()[0])
                items_latex = first_word

        lines.append(f"   \\textbf{{{label_latex}}}: {items_latex} \\\\")

    # Replace trailing \\ on last line with newline only
    if lines:
        lines[-1] = lines[-1].rstrip(' \\"')

    body = (
        "  \\small{\\item{\n" +
        "\n".join(lines) +
        "\n  }}\n"
    )
    return f"% START_SKILLS\n{body}% END_SKILLS"


def _extract_skills_text(skills_line: str) -> str:
    """Return just the comma-separated skills without surrounding command if present."""
    m = re.search(r"\\skills\{(.*)\}", skills_line.strip())
    if m:
        return m.group(1).strip()
    return sanitize_to_latex_list(skills_line)


def replace_skills_section(tex_input: Path, tex_output: Path, skills_line: str) -> None:
    content = tex_input.read_text(encoding="utf-8")

    # Strategy 1: Replace between explicit markers if present using a callable to preserve backslashes
    marker_pattern = re.compile(rf"{re.escape(LATEX_START)}[\s\S]*?{re.escape(LATEX_END)}", re.MULTILINE)
    replacement_block = f"{LATEX_START}\n{skills_line}\n{LATEX_END}"
    new_content, n = marker_pattern.subn(lambda m: replacement_block, content)
    if n > 0:
        tex_output.write_text(new_content, encoding="utf-8")
        return

    # Strategy 2: Replace Technical Skills itemize block body (section may be "Technical Skills" or "Technical Skills \& Interests")
    tech_pattern = re.compile(
        r"(\\section\{Technical Skills(?:\s*\\&\s*Interests)?\}[\s\S]*?\\begin\{itemize\}(?:\[[^\]]*\])?\s*)([\s\S]*?)(\s*\\end\{itemize\})",
        re.MULTILINE,
    )
    # If caller provided our structured block, extract its body
    if LATEX_START in skills_line and LATEX_END in skills_line:
        body_match = re.search(rf"{re.escape(LATEX_START)}\n([\s\S]*?)\n{re.escape(LATEX_END)}", skills_line)
        new_body = body_match.group(1) if body_match else skills_line
    else:
        skills_text = _extract_skills_text(skills_line)
        new_body = (
            "  \\small{\\item{\n"
            f"   \\textbf{{Tailored Skills}}{{: {skills_text}}}\n"
            "  }}\n"
        )

    def repl(m: re.Match) -> str:
        return f"{m.group(1)}{new_body}{m.group(3)}"

    new_content, n = tech_pattern.subn(repl, content, count=1)
    if n == 0:
        raise ValueError("Could not find skills section to replace. Ensure markers or a Technical Skills section exist.")

    tex_output.write_text(new_content, encoding="utf-8")

def extract_bullets_for_rewrite(tex_path: Path, max_bullets: int) -> list[str]:
    """Extract bullets to feed the rewriter from non-Education, non-Accomplishments sections.

    We purposely skip Education and Accomplishments to avoid altering degrees/honors content.
    Lightweight parse: find \resumeItem{...} lines within Experience, Projects, Leadership, etc.
    """
    try:
        content = tex_path.read_text(encoding="utf-8")
    except Exception:
        return []
    import re as _re
    bullets: list[str] = []
    # Remove Education and Accomplishments blocks to avoid rewriting them
    content_wo = _re.sub(r"\\section\{Education\}[\s\S]*?(?=\\section\{|\\end\{document\})", "", content, count=1)
    content_wo = _re.sub(r"\\section\{Accomplishments\}[\s\S]*?(?=\\section\{|\\end\{document\})", "", content_wo, count=1)
    for m in _re.finditer(r"\\resumeItem\{([^}]+)\}", content_wo):
        text = m.group(1).strip()
        if text:
            bullets.append(text)
        if len(bullets) >= max_bullets:
            break
    return bullets


def extract_bullets_for_rewrite_with_sections(tex_path: Path, max_bullets: int) -> tuple[list[str], list[str]]:
    """Extract bullets plus their section names for richer rewrite prompts.

    Returns (bullets, sections) of equal length. Sections are one of
    "Experience", "Projects", "Leadership". Education/Accomplishments are skipped.
    """
    try:
        content = tex_path.read_text(encoding="utf-8")
    except Exception:
        return [], []
    import re as _re
    sections_allowed = {"Experience", "Projects", "Leadership"}
    out_bullets: list[str] = []
    out_sections: list[str] = []
    # Iterate sections
    it = list(_re.finditer(r"\\section\{([^}]+)\}", content))
    for i, m in enumerate(it):
        name = m.group(1)
        if name not in sections_allowed:
            continue
        start = m.end()
        end = it[i + 1].start() if i + 1 < len(it) else len(content)
        body = content[start:end]
        for bm in _re.finditer(r"\\resumeItem\{([^}]+)\}", body):
            text = bm.group(1).strip()
            if text:
                out_bullets.append(text)
                out_sections.append(name)
            if len(out_bullets) >= max_bullets:
                return out_bullets, out_sections
    return out_bullets, out_sections


def rewrite_bullets_with_openrouter(job_description: str, role_title: Optional[str], bullets: list[str]) -> list[str]:
    """Use OpenRouter to rewrite bullets safely (one-by-one), preserving meaning and context.

    For each bullet:
    - Ask the model to rephrase wording only (no new tools, no new domains, preserve numbers/entities).
    - Validate the candidate; if it violates constraints, keep the original.
    Returns a list with the same length as input.
    """
    from openai import OpenAI
    import json

    if not bullets:
        return bullets

    client = OpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=OPENROUTER_API_KEY,
        default_headers={
            "HTTP-Referer": "https://github.com/lorenzoprice/j-word-applier",
            "X-Title": "J word Applier",
        },
    )

    system_prompt = (
        "You rewrite ONE resume bullet to optimize wording for ATS while preserving truth. "
        "Constraints: keep the original meaning, company/domain context, entities, and all numeric values (do not invent or change numbers). "
        "Do NOT add technologies, tools, or domains not present in the original bullet. "
        "You may tighten phrasing and swap to common ATS synonyms only when semantically equivalent (e.g., 'improved' -> 'optimized'). "
        'Output requirements: Return a SINGLE JSON object only, with EXACT shape {"bullet": string}. '
        "The FIRST character of your entire output must be '{' and the LAST must be '}'. "
        "No markdown, no code fences, no commentary, no trailing commas."
    )

    def call_one(slug: str, original_bullet: str) -> str | None:
        user_prompt = (
            f"Role: {(role_title or '').strip()}\n"
            "Job Description (truncated):\n" + job_description[:2000] + "\n\n"
            "Original bullet (reword only; do not change domain/tools/entities/numbers):\n"
            + original_bullet
        )
        resp = client.chat.completions.create(
            model=slug,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.0,
            max_tokens=200,
            response_format={"type": "json_object"},
            timeout=OPENROUTER_HTTP_TIMEOUT_SEC,
        )
        text = (resp.choices[0].message.content or "").strip()
        try:
            data = json.loads(extract_json_block(text))
            cand = str(data.get("bullet", "") or "").strip()
            return cand or None
        except Exception:
            return None

    candidates = []
    if ATS_REWRITE_MODEL:
        candidates.append(ATS_REWRITE_MODEL)
    # Enforce free-only candidates: user-specified rewrite model first (if set), then the ordered free list
    for m in OPENROUTER_FREE_MODELS:
        if m not in candidates:
            candidates.append(m)

    rewritten_all: list[str] = []
    for original_bullet in bullets:
        candidate_text: str | None = None
        last_err: Exception | None = None
        for slug in candidates:
            try:
                candidate_text = call_one(slug, original_bullet)
                if candidate_text:
                    break
            except Exception as e:
                last_err = e
                continue

        if not candidate_text:
            if last_err:
                logger.warning("Single-bullet rewrite failed; keeping original: %s", last_err)
            rewritten_all.append(original_bullet)
            continue

        # Validate and sanitize
        if not validate_rewritten_bullet(original_bullet, candidate_text):
            rewritten_all.append(original_bullet)
        else:
            rewritten_all.append(candidate_text)

    return rewritten_all


def rewrite_bullets_batched_with_openrouter(job_description: str, role_title: Optional[str], bullets: list[str], sections: Optional[list[str]] = None) -> list[str]:
    """Rewrite multiple bullets in a single LLM call to reduce API requests.

    Input: list of original bullets. Output: list of rewritten bullets of same length.
    Falls back to original text on invalid or missing entries.
    """
    from openai import OpenAI
    import json

    if not bullets:
        return bullets

    client = OpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=OPENROUTER_API_KEY,
        default_headers={
            "HTTP-Referer": "https://github.com/lorenzoprice/j-word-applier",
            "X-Title": "J word Applier",
        },
    )

    # Rewrite behavior tuned by aggressiveness
    from .config import ATS_REWRITE_AGGRESSIVENESS
    if ATS_REWRITE_AGGRESSIVENESS >= 2:
        system_prompt = (
            "You rewrite resume bullets assertively to maximize ATS alignment while remaining truthful. "
            "Preserve all numbers and entities. You MAY introduce relevant role-specific keywords that appear in the job description when they accurately describe the same work. "
            "Restructure for clarity (action → impact → tools), tighten wording, and emphasize outcomes with metrics. "
            "If you cannot make a substantive improvement aligned to the job description (beyond synonyms), return the original bullet verbatim. "
            'Output requirements: Return a SINGLE JSON object only, with EXACT shape {"bullets": [string, ...]} matching input order. '
            "The FIRST character of your entire output must be '{' and the LAST must be '}'. No markdown, code fences, or commentary. No trailing commas."
        )
    elif ATS_REWRITE_AGGRESSIVENESS >= 1:
        system_prompt = (
            "You rewrite resume bullets to optimize wording for ATS while preserving truth. "
            "Preserve all numbers and entities. Prefer job-description keywords when semantically equivalent to the original wording. "
            "If there is no meaningful change (only synonyms), return the original bullet verbatim. "
            'Output requirements: Return a SINGLE JSON object only, with EXACT shape {"bullets": [string, ...]} matching input order. '
            "The FIRST character of your entire output must be '{' and the LAST must be '}'. No markdown, code fences, or commentary. No trailing commas."
        )
    else:
        system_prompt = (
            "You lightly rewrite resume bullets for clarity while preserving truth. "
            "Preserve all numbers and entities. Avoid adding new technologies. "
            "Return the original bullet verbatim if no substantive improvement exists. "
            'Output requirements: Return a SINGLE JSON object only, with EXACT shape {"bullets": [string, ...]} matching input order. '
            "The FIRST character of your entire output must be '{' and the LAST must be '}'. No markdown, code fences, or commentary. No trailing commas."
        )

    # Build a numbered input block to avoid cross-mapping
    numbered = []
    for idx, b in enumerate(bullets):
        sec = (sections[idx] if sections and idx < len(sections) else "").strip()
        prefix = f"[{sec}] " if sec else ""
        numbered.append(f"{idx+1}. " + prefix + b)

    # Extract JD themes for guidance
    import re as _re
    jd_low = job_description.lower()
    themes: list[str] = []
    theme_checks = [
        ("management", any(k in jd_low for k in ["management", "manager", "leadership", "lead", "stakeholder", "scrum", "agile", "kanban", "sprint"])) ,
        ("design", any(k in jd_low for k in ["design", "architecture", "ux", "ui", "system design", "api design"])),
        ("testing", any(k in jd_low for k in ["test", "qa", "quality", "unit test", "integration test", "e2e"])) ,
        ("security", any(k in jd_low for k in ["security", "iam", "oauth", "https", "encryption"])) ,
        ("performance", any(k in jd_low for k in ["performance", "latency", "throughput", "optimiz"])) ,
        ("cloud", any(k in jd_low for k in ["aws", "gcp", "azure", "cloud"])) ,
        ("data", any(k in jd_low for k in ["data", "etl", "warehouse", "analytics"])) ,
    ]
    for name, cond in theme_checks:
        if cond:
            themes.append(name)
    user_prompt = (
        f"Role: {(role_title or '').strip()}\n"
        "Job Description (truncated):\n" + job_description[:2000] + "\n\n"
        "Guidance: Use the section tag per bullet to shape content.\n"
        "- [Leadership]: highlight team coordination, sprint planning, scrum/kanban where relevant; emphasize stakeholder impact.\n"
        "- [Projects]: emphasize thoughtful design/architecture decisions, trade-offs, and outcomes tied to JD themes.\n"
        "- [Experience]: emphasize scale, reliability, performance and tools aligned to the JD.\n"
        f"Relevant JD themes: {', '.join(themes) if themes else 'general software'}\n\n"
        "Rewrite the following bullets for ATS using action → tools/methods → measurable impact.\n"
        "You may incorporate JD keywords if they are accurate to the original work. Always preserve numbers.\n"
        "Return a SINGLE JSON object only. The FIRST character must be '{' and the LAST must be '}'. No extra text.\n\n" + "\n".join(numbered)
    )

    # Helper to decide if an error is retryable (e.g., upstream rate limit or transient)
    def _is_retryable_error(err: Exception) -> bool:
        msg = str(err).lower()
        # Prefer explicit status code checks if available
        for attr in ("status_code", "http_status", "code", "status"):
            try:
                val = getattr(err, attr)
                if isinstance(val, int) and val in {429, 500, 502, 503, 504}:
                    return True
            except Exception:
                pass
        # Fallback to substring heuristics from provider messages
        retry_tokens = [
            "429", "rate limit", "rate-limit", "temporarily rate-limited",
            "upstream error", "server error", "unavailable", "timeout"
        ]
        return any(tok in msg for tok in retry_tokens)

    # Treat JSON/formatting issues as retryable across models
    def _is_format_error(err: Exception) -> bool:
        msg = str(err).lower()
        if isinstance(err, ValueError):
            return True
        return any(tok in msg for tok in ["json", "invalid", "unbalanced", "no json object"]) 

    # Build candidate model list: ATS_REWRITE_MODEL first if present in free list, then the rest
    candidates: list[str] = []
    if ATS_REWRITE_MODEL and ATS_REWRITE_MODEL in OPENROUTER_FREE_MODELS:
        candidates.append(ATS_REWRITE_MODEL)
    for m in OPENROUTER_FREE_MODELS:
        if m not in candidates:
            candidates.append(m)
    # As a final fallback, include OPENROUTER_MODEL only if it's in the free list and not already present
    if OPENROUTER_MODEL in OPENROUTER_FREE_MODELS and OPENROUTER_MODEL not in candidates:
        candidates.append(OPENROUTER_MODEL)

    last_err: Exception | None = None
    arr: list | None = None

    for slug in candidates or [OPENROUTER_MODEL]:
        try:
            resp = client.chat.completions.create(
                model=slug,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.0,
                max_tokens=800,
                response_format={"type": "json_object"},
            timeout=OPENROUTER_HTTP_TIMEOUT_SEC,
            )
            text = (resp.choices[0].message.content or "").strip()
            data = json.loads(extract_json_block(text))
            maybe_arr = data.get("bullets", [])
            if not isinstance(maybe_arr, list):
                raise ValueError("'bullets' is not a list")
            arr = maybe_arr
            break
        except Exception as e:
            last_err = e
            # Iterate to the next model on retryable or format/JSON errors
            if _is_retryable_error(e) or _is_format_error(e):
                try:
                    logger.info("Retrying batched rewrite with next model due to error on %s: %s", slug, e)
                except Exception:
                    pass
                continue
            else:
                # Non-retryable: stop trying further models
                break

    if arr is None:
        # Try a safer per-bullet fallback using the single-bullet pathway
        try:
            fallback = rewrite_bullets_with_openrouter(job_description, role_title, bullets)
            # If fallback returns the same list unchanged, log once
            if fallback == bullets:
                logger.warning("Batched rewrite failed; single-bullet fallback produced no changes: %s", last_err)
            else:
                logger.info("Batched rewrite failed; applied single-bullet fallback successfully")
            return fallback
        except Exception as e:
            logger.warning("Batched rewrite failed and fallback errored; returning originals: %s | fallback: %s", last_err, e)
            return bullets

    # Normalize length to match input
    rewritten: list[str] = []
    for idx, original_bullet in enumerate(bullets):
        cand = str(arr[idx]).strip() if idx < len(arr) else ""
        # Strip any echoed section tag from model output
        import re as _re
        cand = _re.sub(r"^\[(Experience|Projects|Leadership)\]\s*", "", cand)
        if not cand or not validate_rewritten_bullet_with_context(original_bullet, cand, job_description):
            rewritten.append(original_bullet)
        else:
            rewritten.append(cand)
    return rewritten


def rewrite_bullets_batched_with_openai(job_description: str, role_title: Optional[str], bullets: list[str], sections: Optional[list[str]] = None) -> list[str]:
    """Batched bullet rewrite using OpenAI (json_object) with strict validation.

    Mirrors OpenRouter batched behavior but uses `OPENAI_MODEL` on the OpenAI API.
    """
    from openai import OpenAI
    import json

    if not bullets:
        return bullets

    from .config import OPENAI_MODEL

    client = OpenAI()

    # Rewrite behavior tuned by aggressiveness (reuse exact prompts)
    from .config import ATS_REWRITE_AGGRESSIVENESS
    if ATS_REWRITE_AGGRESSIVENESS >= 2:
        system_prompt = (
            "You rewrite resume bullets assertively to maximize ATS alignment while remaining truthful. "
            "Preserve all numbers and entities. You MAY introduce relevant role-specific keywords that appear in the job description when they accurately describe the same work. "
            "Restructure for clarity (action → impact → tools), tighten wording, and emphasize outcomes with metrics. "
            "If you cannot make a substantive improvement aligned to the job description (beyond synonyms), return the original bullet verbatim. "
            'Output requirements: Return a SINGLE JSON object only, with EXACT shape {"bullets": [string, ...]} matching input order. '
            "The FIRST character of your entire output must be '{' and the LAST must be '}'. No markdown, code fences, or commentary. No trailing commas."
        )
    elif ATS_REWRITE_AGGRESSIVENESS >= 1:
        system_prompt = (
            "You rewrite resume bullets to optimize wording for ATS while preserving truth. "
            "Preserve all numbers and entities. Prefer job-description keywords when semantically equivalent to the original wording. "
            "If there is no meaningful change (only synonyms), return the original bullet verbatim. "
            'Output requirements: Return a SINGLE JSON object only, with EXACT shape {"bullets": [string, ...]} matching input order. '
            "The FIRST character of your entire output must be '{' and the LAST must be '}'. No markdown, code fences, or commentary. No trailing commas."
        )
    else:
        system_prompt = (
            "You lightly rewrite resume bullets for clarity while preserving truth. "
            "Preserve all numbers and entities. Avoid adding new technologies. "
            "Return the original bullet verbatim if no substantive improvement exists. "
            'Output requirements: Return a SINGLE JSON object only, with EXACT shape {"bullets": [string, ...]} matching input order. '
            "The FIRST character of your entire output must be '{' and the LAST must be '}'. No markdown, code fences, or commentary. No trailing commas."
        )

    # Build numbered input to avoid cross-mapping
    numbered = []
    for idx, b in enumerate(bullets):
        sec = (sections[idx] if sections and idx < len(sections) else "").strip()
        prefix = f"[{sec}] " if sec else ""
        numbered.append(f"{idx+1}. " + prefix + b)

    # Extract JD themes for guidance (reuse same logic)
    import re as _re
    jd_low = job_description.lower()
    themes: list[str] = []
    theme_checks = [
        ("management", any(k in jd_low for k in ["management", "manager", "leadership", "lead", "stakeholder", "scrum", "agile", "kanban", "sprint"])) ,
        ("design", any(k in jd_low for k in ["design", "architecture", "ux", "ui", "system design", "api design"])),
        ("testing", any(k in jd_low for k in ["test", "qa", "quality", "unit test", "integration test", "e2e"])) ,
        ("security", any(k in jd_low for k in ["security", "iam", "oauth", "https", "encryption"])) ,
        ("performance", any(k in jd_low for k in ["performance", "latency", "throughput", "optimiz"])) ,
        ("cloud", any(k in jd_low for k in ["aws", "gcp", "azure", "cloud"])) ,
        ("data", any(k in jd_low for k in ["data", "etl", "warehouse", "analytics"])) ,
    ]
    for name, cond in theme_checks:
        if cond:
            themes.append(name)
    user_prompt = (
        f"Role: {(role_title or '').strip()}\n"
        "Job Description (truncated):\n" + job_description[:2000] + "\n\n"
        "Guidance: Use the section tag per bullet to shape content.\n"
        "- [Leadership]: highlight team coordination, sprint planning, scrum/kanban where relevant; emphasize stakeholder impact.\n"
        "- [Projects]: emphasize thoughtful design/architecture decisions, trade-offs, and outcomes tied to JD themes.\n"
        "- [Experience]: emphasize scale, reliability, performance and tools aligned to the JD.\n"
        f"Relevant JD themes: {', '.join(themes) if themes else 'general software'}\n\n"
        "Rewrite the following bullets for ATS using action → tools/methods → measurable impact.\n"
        "You may incorporate JD keywords if they are accurate to the original work. Always preserve numbers.\n"
        "Return a SINGLE JSON object only. The FIRST character must be '{' and the LAST must be '}'. No extra text.\n\n" + "\n".join(numbered)
    )

    resp = client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.0,
        max_tokens=800,
        response_format={"type": "json_object"},
    )
    text = (resp.choices[0].message.content or "").strip()
    data = json.loads(extract_json_block(text))
    maybe_arr = data.get("bullets", [])
    if not isinstance(maybe_arr, list):
        raise ValueError("'bullets' is not a list")

    # Normalize length to match input with validation
    rewritten: list[str] = []
    for idx, original_bullet in enumerate(bullets):
        cand = str(maybe_arr[idx]).strip() if idx < len(maybe_arr) else ""
        cand = _re.sub(r"^\[(Experience|Projects|Leadership)\]\s*", "", cand)
        if not cand or not validate_rewritten_bullet_with_context(original_bullet, cand, job_description):
            rewritten.append(original_bullet)
        else:
            rewritten.append(cand)
    return rewritten


def rewrite_bullets_with_openai(job_description: str, role_title: Optional[str], bullets: list[str]) -> list[str]:
    """Per-bullet OpenAI rewrite fallback mirroring the OpenRouter single-bullet path."""
    from openai import OpenAI
    import json
    from .config import OPENAI_MODEL

    if not bullets:
        return bullets

    client = OpenAI()

    system_prompt = (
        "You rewrite ONE resume bullet to optimize wording for ATS while preserving truth. "
        "Constraints: keep the original meaning, company/domain context, entities, and all numeric values (do not invent or change numbers). "
        "Do NOT add technologies, tools, or domains not present in the original bullet. "
        "You may tighten phrasing and swap to common ATS synonyms only when semantically equivalent (e.g., 'improved' -> 'optimized'). "
        'Output requirements: Return a SINGLE JSON object only, with EXACT shape {"bullet": string}. '
        "The FIRST character of your entire output must be '{' and the LAST must be '}'. "
        "No markdown, no code fences, no commentary, no trailing commas."
    )

    def call_one(original_bullet: str) -> str | None:
        user_prompt = (
            f"Role: {(role_title or '').strip()}\n"
            "Job Description (truncated):\n" + job_description[:2000] + "\n\n"
            "Original bullet (reword only; do not change domain/tools/entities/numbers):\n"
            + original_bullet
        )
        resp = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.0,
            max_tokens=200,
            response_format={"type": "json_object"},
        )
        text = (resp.choices[0].message.content or "").strip()
        try:
            data = json.loads(extract_json_block(text))
            cand = str(data.get("bullet", "")).strip()
            return cand or None
        except Exception:
            return None

    rewritten_all: list[str] = []
    for original_bullet in bullets:
        cand = call_one(original_bullet)
        if not cand or not validate_rewritten_bullet(original_bullet, cand):
            rewritten_all.append(original_bullet)
        else:
            rewritten_all.append(cand)
    return rewritten_all


def rewrite_bullets_batched_with_ollama(job_description: str, role_title: Optional[str], bullets: list[str], sections: Optional[list[str]] = None) -> list[str]:
    """Batched bullet rewrite using local Ollama chat API (free, private)."""
    import json
    import time

    if not bullets:
        return bullets

    # Prompts mirror cloud paths for consistency
    from .config import ATS_REWRITE_AGGRESSIVENESS
    if ATS_REWRITE_AGGRESSIVENESS >= 2:
        system_prompt = (
            "You rewrite resume bullets assertively to maximize ATS alignment while remaining truthful. "
            "Preserve all numbers and entities. You MAY introduce relevant role-specific keywords that appear in the job description when they accurately describe the same work. "
            "Restructure for clarity (action → impact → tools), tighten wording, and emphasize outcomes with metrics. "
            "If you cannot make a substantive improvement aligned to the job description (beyond synonyms), return the original bullet verbatim. "
            'Output requirements: Return a SINGLE JSON object only, with EXACT shape {"bullets": [string, ...]} matching input order. '
            "The FIRST character of your entire output must be '{' and the LAST must be '}'. No markdown, code fences, or commentary. No trailing commas."
        )
    elif ATS_REWRITE_AGGRESSIVENESS >= 1:
        system_prompt = (
            "You rewrite resume bullets to optimize wording for ATS while preserving truth. "
            "Preserve all numbers and entities. Prefer job-description keywords when semantically equivalent to the original wording. "
            "If there is no meaningful change (only synonyms), return the original bullet verbatim. "
            'Output requirements: Return a SINGLE JSON object only, with EXACT shape {"bullets": [string, ...]} matching input order. '
            "The FIRST character of your entire output must be '{' and the LAST must be '}'. No markdown, code fences, or commentary. No trailing commas."
        )
    else:
        system_prompt = (
            "You lightly rewrite resume bullets for clarity while preserving truth. "
            "Preserve all numbers and entities. Avoid adding new technologies. "
            "Return the original bullet verbatim if no substantive improvement exists. "
            'Output requirements: Return a SINGLE JSON object only, with EXACT shape {"bullets": [string, ...]} matching input order. '
            "The FIRST character of your entire output must be '{' and the LAST must be '}'. No markdown, code fences, or commentary. No trailing commas."
        )

    numbered: list[str] = []
    for idx, b in enumerate(bullets):
        sec = (sections[idx] if sections and idx < len(sections) else "").strip()
        prefix = f"[{sec}] " if sec else ""
        numbered.append(f"{idx+1}. " + prefix + b)

    import re as _re
    jd_low = job_description.lower()
    themes: list[str] = []
    theme_checks = [
        ("management", any(k in jd_low for k in ["management", "manager", "leadership", "lead", "stakeholder", "scrum", "agile", "kanban", "sprint"])) ,
        ("design", any(k in jd_low for k in ["design", "architecture", "ux", "ui", "system design", "api design"])),
        ("testing", any(k in jd_low for k in ["test", "qa", "quality", "unit test", "integration test", "e2e"])) ,
        ("security", any(k in jd_low for k in ["security", "iam", "oauth", "https", "encryption"])) ,
        ("performance", any(k in jd_low for k in ["performance", "latency", "throughput", "optimiz"])) ,
        ("cloud", any(k in jd_low for k in ["aws", "gcp", "azure", "cloud"])) ,
        ("data", any(k in jd_low for k in ["data", "etl", "warehouse", "analytics"])) ,
    ]
    for name, cond in theme_checks:
        if cond:
            themes.append(name)
    user_prompt = (
        f"Role: {(role_title or '').strip()}\n"
        "Job Description (truncated):\n" + job_description[:2000] + "\n\n"
        "Guidance: Use the section tag per bullet to shape content.\n"
        "- [Leadership]: highlight team coordination, sprint planning, scrum/kanban where relevant; emphasize stakeholder impact.\n"
        "- [Projects]: emphasize thoughtful design/architecture decisions, trade-offs, and outcomes tied to JD themes.\n"
        "- [Experience]: emphasize scale, reliability, performance and tools aligned to the JD.\n"
        f"Relevant JD themes: {', '.join(themes) if themes else 'general software'}\n\n"
        "Rewrite the following bullets for ATS using action → tools/methods → measurable impact.\n"
        "You may incorporate JD keywords if they are accurate to the original work. Always preserve numbers.\n"
        "Return a SINGLE JSON object only. The FIRST character must be '{' and the LAST must be '}'. No extra text.\n\n" + "\n".join(numbered)
    )

    chat_url = f"{OLLAMA_HOST.rstrip('/')}/api/chat"
    gen_url = f"{OLLAMA_HOST.rstrip('/')}/api/generate"
    chat_payload = {
        "model": OLLAMA_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "stream": False,
        "options": {"temperature": 0.0},
    }
    gen_payload = {
        "model": OLLAMA_MODEL,
        "prompt": f"{system_prompt}\n\n{user_prompt}",
        "stream": False,
        "options": {"temperature": 0.0},
    }

    last_error: Exception | None = None
    for attempt in range(1, OLLAMA_MAX_RETRIES + 1):
        try:
            resp = requests.post(chat_url, json=chat_payload, timeout=OLLAMA_HTTP_TIMEOUT_SEC)
            if resp.status_code == 404:
                raise requests.HTTPError("404 on /api/chat", response=resp)
            resp.raise_for_status()
            data = resp.json()
            content = ((data.get("message", {}) or {}).get("content") or "").strip()
            if not content:
                raise RuntimeError("Empty chat content; falling back to /api/generate")
            obj = json.loads(extract_json_block(content))
            maybe_arr = obj.get("bullets", [])
            if not isinstance(maybe_arr, list):
                raise ValueError("'bullets' is not a list")
            out: list[str] = []
            for idx, original_bullet in enumerate(bullets):
                cand = str(maybe_arr[idx]).strip() if idx < len(maybe_arr) else ""
                cand = _re.sub(r"^\[(Experience|Projects|Leadership)\]\s*", "", cand)
                if not cand or not validate_rewritten_bullet_with_context(original_bullet, cand, job_description):
                    out.append(original_bullet)
                else:
                    out.append(cand)
            return out
        except Exception as e:
            last_error = e
            # Try generate endpoint on failure
            try:
                gen_resp = requests.post(gen_url, json=gen_payload, timeout=OLLAMA_HTTP_TIMEOUT_SEC)
                gen_resp.raise_for_status()
                gen_data = gen_resp.json()
                content = str(gen_data.get("response", "")).strip()
                if not content:
                    raise RuntimeError("Empty response from Ollama /api/generate")
                obj = json.loads(extract_json_block(content))
                maybe_arr = obj.get("bullets", [])
                if not isinstance(maybe_arr, list):
                    raise ValueError("'bullets' is not a list")
                out: list[str] = []
                for idx, original_bullet in enumerate(bullets):
                    cand = str(maybe_arr[idx]).strip() if idx < len(maybe_arr) else ""
                    cand = _re.sub(r"^\[(Experience|Projects|Leadership)\]\s*", "", cand)
                    if not cand or not validate_rewritten_bullet_with_context(original_bullet, cand, job_description):
                        out.append(original_bullet)
                    else:
                        out.append(cand)
                return out
            except Exception as e2:
                last_error = e2
                if attempt < OLLAMA_MAX_RETRIES:
                    time.sleep(OLLAMA_RETRY_BACKOFF_SEC * attempt)
                continue
    # CLI fallback: try a combined prompt
    try:
        combined = f"{system_prompt}\n\n{user_prompt}"
        raw = _ollama_cli_generate(combined, temperature=0.0)
        obj = json.loads(extract_json_block(raw))
        maybe_arr = obj.get("bullets", [])
        if not isinstance(maybe_arr, list):
            raise ValueError("'bullets' is not a list")
        import re as _re
        out: list[str] = []
        for idx, original_bullet in enumerate(bullets):
            cand = str(maybe_arr[idx]).strip() if idx < len(maybe_arr) else ""
            cand = _re.sub(r"^\[(Experience|Projects|Leadership)\]\s*", "", cand)
            if not cand or not validate_rewritten_bullet_with_context(original_bullet, cand, job_description):
                out.append(original_bullet)
            else:
                out.append(cand)
        return out
    except Exception as e3:
        diag_url = chat_url if "404" not in str(last_error) else gen_url
        raise RuntimeError(f"Ollama batched rewrite failed after retries and CLI fallback: {_diagnose_ollama_error(last_error, diag_url)} | CLI: {e3}")


def rewrite_bullets_with_ollama(job_description: str, role_title: Optional[str], bullets: list[str]) -> list[str]:
    """Per-bullet rewrite via local Ollama."""
    import json
    import time

    if not bullets:
        return bullets

    system_prompt = (
        "You rewrite ONE resume bullet to optimize wording for ATS while preserving truth. "
        "Constraints: keep the original meaning, company/domain context, entities, and all numeric values (do not invent or change numbers). "
        "Do NOT add technologies, tools, or domains not present in the original bullet. "
        "You may tighten phrasing and swap to common ATS synonyms only when semantically equivalent. "
        'Output requirements: Return a SINGLE JSON object only, with EXACT shape {"bullet": string}. '
        "The FIRST character of your entire output must be '{' and the LAST must be '}'. "
        "No markdown, no code fences, no commentary, no trailing commas."
    )

    url = f"{OLLAMA_HOST.rstrip('/')}/api/chat"

    def call_one(original_bullet: str) -> str | None:
        user_prompt = (
            f"Role: {(role_title or '').strip()}\n"
            "Job Description (truncated):\n" + job_description[:2000] + "\n\n"
            "Original bullet (reword only; do not change domain/tools/entities/numbers):\n"
            + original_bullet
        )
        payload = {
            "model": OLLAMA_MODEL,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "stream": False,
            "options": {"temperature": 0.0},
        }
        last_error = None
        for attempt in range(1, OLLAMA_MAX_RETRIES + 1):
            try:
                resp = requests.post(url, json=payload, timeout=OLLAMA_HTTP_TIMEOUT_SEC)
                resp.raise_for_status()
                data = resp.json()
                content = ((data.get("message", {}) or {}).get("content") or "").strip()
                if not content:
                    raise RuntimeError("Empty response from Ollama")
                obj = json.loads(extract_json_block(content))
                cand = str(obj.get("bullet", "")).strip()
                return cand or None
            except Exception as e:
                last_error = e
                if attempt < OLLAMA_MAX_RETRIES:
                    time.sleep(OLLAMA_RETRY_BACKOFF_SEC * attempt)
                continue
        if last_error:
            diag = _diagnose_ollama_error(last_error, url)
            try:
                logger.warning("Ollama single-bullet rewrite failed: %s", diag)
            except Exception:
                pass
        return None

    out: list[str] = []
    for original in bullets:
        cand = call_one(original)
        if not cand or not validate_rewritten_bullet(original, cand):
            out.append(original)
        else:
            out.append(cand)
    return out

def rewrite_bullets_batched(job_description: str, role_title: Optional[str], bullets: list[str], sections: Optional[list[str]] = None) -> list[str]:
    """Provider-agnostic batched rewrite (free-first):
    - Prefer Ollama local if enabled (free, private)
    - Else prefer OpenRouter free endpoints
    - As an optional last resort, use OpenAI if configured
    - Finally, fall back to originals
    """
    from .config import USE_OLLAMA, USE_OPENROUTER, OPENROUTER_API_KEY, OPENAI_API_KEY

    # 1) Ollama local first when enabled
    if USE_OLLAMA:
        try:
            return rewrite_bullets_batched_with_ollama(job_description, role_title, bullets, sections=sections)
        except Exception as e:
            try:
                logger.warning("Ollama batched rewrite failed, attempting single-bullet fallback: %s", e)
            except Exception:
                pass
            try:
                return rewrite_bullets_with_ollama(job_description, role_title, bullets)
            except Exception:
                pass

    # 2) OpenRouter free endpoints if key present
    if USE_OPENROUTER and OPENROUTER_API_KEY:
        try:
            return rewrite_bullets_batched_with_openrouter(job_description, role_title, bullets, sections=sections)
        except Exception as e:
            try:
                logger.warning("OpenRouter batched rewrite failed, attempting single-bullet fallback: %s", e)
            except Exception:
                pass
            try:
                return rewrite_bullets_with_openrouter(job_description, role_title, bullets)
            except Exception:
                pass

    # 3) Optional OpenAI fallback (paid) if configured
    if OPENAI_API_KEY:
        try:
            return rewrite_bullets_batched_with_openai(job_description, role_title, bullets, sections=sections)
        except Exception:
            try:
                return rewrite_bullets_with_openai(job_description, role_title, bullets)
            except Exception:
                pass

    # 4) Originals as a safe default
    return bullets

def validate_rewritten_bullet(original: str, candidate: str) -> bool:
    """Backward-compatible conservative validator (kept for legacy callers)."""
    return validate_rewritten_bullet_with_context(original, candidate, job_description="")


def validate_rewritten_bullet_with_context(original: str, candidate: str, job_description: str) -> bool:
    """Heuristics to ensure candidate remains truthful while allowing ATS-focused changes.

    Rules (always):
    - Preserve all numeric substrings exactly (percentages, counts, years).
    - Strip obvious hallucinations by length/format sanity checks.

    Additional rules vary by aggressiveness level:
    - Conservative (0): no new capitalized terms or known tech not in original.
    - Balanced (1): allow synonyms, reordering; still block new tech terms.
    - Assertive (2): allow adding keywords if they appear in the job description.
    """
    import re as _re
    orig = original.strip()
    cand = candidate.strip()
    if not orig or not cand:
        return False

    # Preserve numbers
    num_re = _re.compile(r"\b\d+[\d,.]*%?\b")
    orig_nums = num_re.findall(orig)
    cand_nums = num_re.findall(cand)
    if sorted(orig_nums) != sorted(cand_nums):
        return False

    # Token sets
    def tokens(s: str) -> list[str]:
        return _re.findall(r"[A-Za-z0-9+.#-]+", s)
    orig_toks = tokens(orig)
    cand_toks = tokens(cand)

    # Known tech dictionary (reuse heuristic keywords)
    known_tech = {
        "python","c","c++","java","javascript","typescript","react","sql","postgresql","mongodb","docker",
        "kubernetes","aws","gcp","azure","tensorflow","pytorch","pandas","numpy","scikit-learn","linux","git",
        "graphql","rest","node.js","django","flask","express.js","ansible","packer"
    }
    orig_lc = {t.lower() for t in orig_toks}
    from .config import ATS_REWRITE_AGGRESSIVENESS
    # Build allowed tokens from job description for assertive mode
    jd_allowed: set[str] = set()
    if ATS_REWRITE_AGGRESSIVENESS >= 2 and job_description:
        jd_allowed = {tok.lower() for tok in _re.findall(r"[A-Za-z0-9+.#-]+", job_description)}

    for t in cand_toks:
        tl = t.lower()
        # Block new ProperNouns/Tech unless allowed by aggressiveness and present in JD
        if (t[:1].isupper() and len(t) >= 3 and tl not in orig_lc):
            if ATS_REWRITE_AGGRESSIVENESS >= 2 and tl in jd_allowed:
                pass
            else:
                return False
        if tl in known_tech and tl not in orig_lc:
            if ATS_REWRITE_AGGRESSIVENESS >= 2 and tl in jd_allowed:
                pass
            else:
                return False

    # Length ratio constraint
    lower_ratio = 0.4 if ATS_REWRITE_AGGRESSIVENESS >= 2 else 0.5
    upper_ratio = 1.8 if ATS_REWRITE_AGGRESSIVENESS >= 2 else 1.5
    if len(cand_toks) < max(3, int(lower_ratio * len(orig_toks))) or len(cand_toks) > int(upper_ratio * len(orig_toks)):
        return False

    # Semantic delta: require meaningful change; reject pure synonym swaps
    if not _is_meaningful_change(original, candidate, job_description, jd_allowed):
        return False

    return True


def _is_meaningful_change(original: str, candidate: str, job_description: str, jd_allowed: set[str]) -> bool:
    """Return True only if candidate adds substantive content vs synonyms.

    Heuristics:
    - Compute content-word sets after stopword removal; require Jaccard < 0.85 or
      at least one new substantive token that is either a known tech term or appears in JD.
    - Always allow when the candidate introduces new quantified outcomes (e.g., adds an extra % or number),
      while preserving existing numbers (already enforced).
    """
    import re as _re

    def words(s: str) -> list[str]:
        return _re.findall(r"[A-Za-z0-9+.#-]+", s.lower())

    stop = {
        "the","a","an","to","of","and","in","on","for","with","by","from","using","use","used","via",
        "that","which","this","these","those","as","at","into","over","under","across","around","through",
        "throughout","while","where","resulting","resulted","increase","decrease","improve","improved","optimize","optimized",
        "achieve","achieved","reduce","reduced","streamline","streamlined","ensure","ensured","enable","enabled",
        "user","users","customer","customers","system","systems","application","applications","platform","service","services",
        "team","teams","project","projects","environment","cloud","data","analysis","design","designed","develop","developed",
    }

    orig_set = {w for w in words(original) if len(w) >= 3 and w not in stop}
    cand_set = {w for w in words(candidate) if len(w) >= 3 and w not in stop}
    if not orig_set or not cand_set:
        return False

    inter = len(orig_set & cand_set)
    union = len(orig_set | cand_set)
    jacc = inter / union if union else 1.0

    # Count numbers occurrences to detect added measurements
    num_re = _re.compile(r"\b\d+[\d,.]*%?\b")
    extra_numbers = len(num_re.findall(candidate)) > len(num_re.findall(original))

    # New meaningful tokens
    new_tokens = cand_set - orig_set
    new_meaningful = [t for t in new_tokens if (t in jd_allowed or len(t) >= 4)]

    if jacc < 0.85:
        return True
    if extra_numbers:
        return True
    if new_meaningful:
        return True
    return False


def apply_rewritten_bullets(tex_in: Path, tex_out: Path, original: list[str], rewritten: list[str]) -> None:
    """Replace only matching bullets outside Education, 1:1 by original text, preserving sections and order.

    Strategy:
    - Build a queue of rewrites keyed by exact original bullet text.
    - Walk the document (excluding Education), and for each \resumeItem{X} replace only if X exists in the queue.
      This prevents cross-section swaps when bullets have different text.
    - Length is limited to the provided original list; extra bullets are untouched.
    """
    src = tex_in.read_text(encoding="utf-8")
    import re as _re

    # Prepare mapping queue: original -> list of sanitized rewrites (to support duplicates)
    from collections import defaultdict, deque
    queues: dict[str, deque[str]] = defaultdict(deque)
    replaced_target_count = 0
    for o, r in zip(original, rewritten):
        o_key = (o or "").strip()
        if not o_key:
            continue
        sanitized = escape_latex_model_output(r)
        # Only enqueue changed bullets; leave identical ones untouched
        if sanitized != o_key:
            queues[o_key].append(sanitized)
            replaced_target_count += 1
            try:
                logger.info("Planned change: %s -> %s", o_key, sanitized)
            except Exception:
                pass

    if not queues:
        tex_out.write_text(src, encoding="utf-8")
        return

    # Identify allowed sections for rewrite to avoid touching macros or other sections
    section_iter = list(_re.finditer(r"\\section\{([^}]+)\}", src))
    allowed = {"Experience", "Projects", "Leadership"}
    bullet_pattern = _re.compile(r"\\resumeItem\{([^}]+)\}")

    actual_replacements = 0

    def replace_in_segment(segment: str) -> str:
        nonlocal actual_replacements
        out: list[str] = []
        last = 0
        for m in bullet_pattern.finditer(segment):
            out.append(segment[last:m.start()])
            orig_text = m.group(1).strip()
            q = queues.get(orig_text)
            if q and len(q) > 0:
                new_text = q.popleft()
                if new_text != orig_text:
                    out.append(f"\\resumeItem{{{new_text}}}")
                    actual_replacements += 1
                    try:
                        logger.info("Replaced: %s -> %s", orig_text, new_text)
                    except Exception:
                        pass
                else:
                    out.append(m.group(0))
            else:
                out.append(m.group(0))
            last = m.end()
        out.append(segment[last:])
        return "".join(out)

    # Walk the document and only replace inside allowed sections
    cursor = 0
    pieces: list[str] = []
    for i, m in enumerate(section_iter):
        name = m.group(1)
        start = m.end()
        end = section_iter[i + 1].start() if i + 1 < len(section_iter) else len(src)
        # Append content before this section unchanged
        pieces.append(src[cursor:m.start()])
        # Append the section header unchanged
        pieces.append(src[m.start():start])
        body = src[start:end]
        if name in allowed:
            pieces.append(replace_in_segment(body))
        else:
            pieces.append(body)
        cursor = end
    if cursor < len(src):
        pieces.append(src[cursor:])

    new_src = "".join(pieces) if pieces else src
    tex_out.write_text(new_src, encoding="utf-8")

    try:
        logger.info(
            "Applied bullet rewrites: planned=%d, actually_replaced=%d",
            replaced_target_count,
            actual_replacements,
        )
    except Exception:
        pass


def escape_latex_model_output(s: str) -> str:
    """Normalize model text for LaTeX: strip stray escapes and escape only required characters.

    - Remove existing LaTeX escapes like \%, \&, \{, \}, and \textbackslash{} occurrences.
    - Remove any remaining backslashes to avoid artifacts like "\{}".
    - Escape minimal set for LaTeX safety (&, %, $, #, _, {, }, ~, ^). Do NOT escape backslash again.
    """
    s = s.strip()
    # Undo common escapes
    replacements_un = {
        r"\%": "%",
        r"\&": "&",
        r"\$": "$",
        r"\#": "#",
        r"\_": "_",
        r"\{": "{",
        r"\}": "}",
        r"\textbackslash{}": "",
    }
    for k, v in replacements_un.items():
        s = s.replace(k, v)
    # Remove any remaining backslashes and lone "{}" artifacts
    s = s.replace("\\", "").replace("{}", "")
    # Escape minimal required set
    replacements = {
        "&": r"\&",
        "%": r"\%",
        "$": r"\$",
        "#": r"\#",
        "_": r"\_",
        "{": r"\{",
        "}": r"\}",
        "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}",
    }
    for k, v in replacements.items():
        s = s.replace(k, v)
    # Normalize whitespace
    s = " ".join(s.split())
    return s
# Keyword injection removed as per user request


def remove_one_bullet_for_length_control(tex_in: Path, tex_out: Path) -> bool:
    """Remove a single \resumeItem from allowed sections to reduce length.

    Strategy:
    - Identify bullets only within Experience, Projects, Leadership.
    - Prefer removing the last bullet from the section with the most bullets.
    - If tie, remove the globally-last bullet among candidates.
    Returns True if a removal was performed.
    """
    try:
        src = tex_in.read_text(encoding="utf-8")
    except Exception:
        return False

    import re as _re
    section_iter = list(_re.finditer(r"\\section\{([^}]+)\}", src))
    allowed = {"Experience", "Projects", "Leadership"}
    bullet_re = _re.compile(r"\\resumeItem\{([^}]+)\}")

    # Collect bullets per section with global positions
    sections: list[tuple[str, int, int]] = []  # (name, start, end)
    for i, m in enumerate(section_iter):
        name = m.group(1)
        start = m.end()
        end = section_iter[i + 1].start() if i + 1 < len(section_iter) else len(src)
        sections.append((name, start, end))

    candidates: list[tuple[str, int, int]] = []  # (section_name, global_start, global_end)
    counts: dict[str, int] = {}
    for name, start, end in sections:
        if name not in allowed:
            continue
        body = src[start:end]
        for bm in bullet_re.finditer(body):
            g_start = start + bm.start()
            g_end = start + bm.end()
            candidates.append((name, g_start, g_end))
            counts[name] = counts.get(name, 0) + 1

    if not candidates:
        return False

    # Choose section with max bullets
    max_count = 0
    max_sections: set[str] = set()
    for k, v in counts.items():
        if v > max_count:
            max_count = v
            max_sections = {k}
        elif v == max_count:
            max_sections.add(k)

    # Among bullets in those sections, remove the last one by position
    target_idx = None
    best_pos = -1
    for idx, (name, g_start, g_end) in enumerate(candidates):
        if name in max_sections and g_end > best_pos:
            best_pos = g_end
            target_idx = idx

    if target_idx is None:
        return False

    _, del_start, del_end = candidates[target_idx]

    # Expand deletion lightly to consume trailing whitespace/newline
    while del_end < len(src) and src[del_end] in " \t":
        del_end += 1
    if del_end < len(src) and src[del_end] == "\n":
        del_end += 1

    new_src = src[:del_start] + src[del_end:]
    try:
        tex_out.write_text(new_src, encoding="utf-8")
        return True
    except Exception:
        return False


def shrink_skills_block_one_step(tex_in: Path, tex_out: Path) -> bool:
    """Shrink the skills block by removing the last item from the longest line.

    Operates only within the explicit markers between LATEX_START and LATEX_END.
    Returns True if a change was made.
    """
    try:
        src = tex_in.read_text(encoding="utf-8")
    except Exception:
        return False

    start_tag = LATEX_START
    end_tag = LATEX_END
    start_idx = src.find(start_tag)
    end_idx = src.find(end_tag)
    if start_idx == -1 or end_idx == -1 or end_idx <= start_idx:
        return False

    body_start = start_idx + len(start_tag)
    body = src[body_start:end_idx]

    import re as _re
    line_re = _re.compile(r"^(\s*\\textbf\{[^}]+\}:\s*)(.*?)(\\\\)\s*$", _re.MULTILINE)

    lines = list(line_re.finditer(body))
    if not lines:
        return False

    # Choose the line with the most comma-separated items
    best = None
    best_count = -1
    for m in lines:
        items_str = m.group(2).strip()
        items = [it.strip() for it in items_str.split(",") if it.strip()]
        if len(items) > best_count and len(items) >= 1:
            best = m
            best_count = len(items)

    if best is None or best_count <= 0:
        return False

    prefix = best.group(1)
    items_str = best.group(2).strip()
    suffix = best.group(3)
    items = [it.strip() for it in items_str.split(",") if it.strip()]
    if not items:
        return False
    # Remove the last item
    items = items[:-1]
    new_items_str = ", ".join(items)

    new_line = prefix + new_items_str + suffix

    # Replace this one occurrence in body
    new_body = body[:best.start()] + new_line + body[best.end():]
    new_src = src[:body_start] + new_body + src[end_idx:]
    try:
        tex_out.write_text(new_src, encoding="utf-8")
        return True
    except Exception:
        return False

def enforce_focus_and_fallback(
    structured: dict[str, list[str]], baseline: dict[str, list[str]]
) -> dict[str, list[str]]:
    """Ensure each category has focused items and never empty; replace bad values and trim.

    - Remove any 'Not Applicable' style values.
    - If a category becomes empty, fill from baseline.
    - Cap to SKILLS_MAX_ITEMS_PER_CATEGORY before char-based trimming in rendering.
    """
    expected_keys = [
        "Programming",
        "Web Development",
        "Machine Learning & Data",
        "Cloud & DevOps",
    ]

    labels = structured.get("_labels") if isinstance(structured, dict) else None
    if not isinstance(labels, dict):
        labels = {}

    cleaned: dict[str, list[str]] = {"_labels": labels}
    for key in expected_keys:
        items = structured.get(key, [])
        good: list[str] = []
        seen: set[str] = set()
        banned = {
            "windows", "windows os", "microsoft windows", "macos", "mac os", "linux os",
            "visual studio", "vs code", "vscode", "excel", "microsoft excel", "word",
            "microsoft word", "powerpoint", "microsoft powerpoint", "outlook", "slack",
            "jira", "confluence", "github desktop"
        }
        for it in items:
            if not isinstance(it, str):
                continue
            s = it.strip()
            if not s:
                continue
            if s.lower() in {"n/a", "na", "not applicable", "none", "no"}:
                continue
            if s.lower() in banned:
                continue
            if s.lower() in seen:
                continue
            seen.add(s.lower())
            good.append(s)
        # Ensure we have at least 4 items by supplementing from baseline (no duplicates)
        base_items = baseline.get(key, [])
        if not good:
            good = list(base_items)
        if len(good) < 5:
            for bi in base_items:
                if bi and bi.strip() and bi.strip().lower() not in {g.lower() for g in good}:
                    good.append(bi.strip())
                if len(good) >= 5:
                    break
        # Cap to max items before downstream char-based trimming
        cleaned[key] = good[: max(4, SKILLS_MAX_ITEMS_PER_CATEGORY)]

    return cleaned


def adjust_labels_to_content(structured: dict[str, list[str]]) -> dict[str, list[str]]:
    """Retitle section labels to better reflect contents.

    Uses simple heuristics to avoid mislabeling (e.g., process/QA items under Cloud & DevOps).
    Only sets label overrides in `_labels` without changing keys or items.
    """
    if not isinstance(structured, dict):
        return structured

    # Prepare label overrides map
    labels = structured.get("_labels") if isinstance(structured.get("_labels"), dict) else {}
    new_labels: dict[str, str] = dict(labels)  # copy

    def lc_items(key: str) -> list[str]:
        arr = structured.get(key, [])
        return [str(x).strip().lower() for x in arr if isinstance(x, str) and x.strip()]

    # Term buckets
    cloud_terms = {
        "aws", "amazon web services", "gcp", "google cloud", "azure", "docker", "kubernetes",
        "terraform", "ansible", "packer", "jenkins", "github actions", "gitlab ci", "ci/cd",
        "prometheus", "grafana", "kibana", "helm", "nginx", "linux", "s3", "ec2", "iam",
        "cloudwatch", "vpc", "eks", "gke", "aks"
    }
    process_terms = {
        "configuration management", "peer review", "code review", "requirements", "requirements tracing",
        "test systems", "testing", "qa", "quality assurance", "sdlc", "agile", "scrum", "kanban",
        "traceability", "defect tracking", "documentation", "process"
    }
    security_terms = {
        "security", "iam", "oauth", "sso", "jwt", "encryption", "tls", "https", "owasp", "siem", "splunk"
    }
    ml_terms = {
        "tensorflow", "pytorch", "scikit-learn", "sklearn", "pandas", "numpy", "matplotlib", "ml",
        "machine learning", "deep learning", "llm", "nlp"
    }
    data_eng_terms = {
        "etl", "elt", "spark", "hadoop", "airflow", "dbt", "kafka", "redshift", "bigquery",
        "snowflake", "data pipeline", "data engineering", "warehouse", "warehousing"
    }
    web_terms = {"react", "next.js", "vue", "angular", "svelte", "html", "css", "tailwind", "node.js", "express", "django", "flask"}
    api_terms = {"rest", "graphql", "grpc", "microservices", "api", "apis"}

    def score(items: list[str], vocab: set[str]) -> int:
        sc = 0
        for it in items:
            for term in vocab:
                if term in it:
                    sc += 1
        return sc

    # Cloud & DevOps → possibly Process/QA or Security
    cloud_items = lc_items("Cloud & DevOps")
    if cloud_items:
        cloud_score = score(cloud_items, cloud_terms)
        proc_score = score(cloud_items, process_terms)
        sec_score = score(cloud_items, security_terms)
        # If mostly process without cloud, relabel
        if proc_score >= 2 and cloud_score == 0:
            new_labels["Cloud & DevOps"] = "Software Process & QA"
        # If security dominates and no cloud infra
        elif sec_score >= 2 and cloud_score <= 1:
            new_labels["Cloud & DevOps"] = "Security & IAM"

    # Web Development → APIs & Services when mostly API/backend, not UI
    web_items = lc_items("Web Development")
    if web_items:
        web_score = score(web_items, web_terms)
        api_score = score(web_items, api_terms)
        if api_score >= 2 and web_score == 0:
            new_labels["Web Development"] = "APIs & Services"

    # Machine Learning & Data → Data Engineering when items are DE-heavy and not ML
    ml_items = lc_items("Machine Learning & Data")
    if ml_items:
        ml_score = score(ml_items, ml_terms)
        de_score = score(ml_items, data_eng_terms)
        if de_score >= 2 and ml_score == 0:
            new_labels["Machine Learning & Data"] = "Data Engineering"

    # Programming: keep default; no retitle to avoid confusion

    out = dict(structured)
    out["_labels"] = new_labels
    return out
