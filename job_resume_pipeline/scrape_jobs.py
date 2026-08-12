from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

from .config import PLAYWRIGHT_DEFAULT_TIMEOUT_MS, get_logger

logger: logging.Logger = get_logger(__name__)


@dataclass
class ScrapeResult:
    url: str
    success: bool
    text: str | None
    error: str | None
    status: int | None = None


async def _scrape_one(url: str, timeout_ms: int = PLAYWRIGHT_DEFAULT_TIMEOUT_MS) -> ScrapeResult:
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context()
            page = await context.new_page()
            page.set_default_timeout(timeout_ms)
            resp = await page.goto(url)
            status = resp.status if resp else None
            # Give the page a chance to settle
            try:
                await page.wait_for_load_state("domcontentloaded")
                await page.wait_for_load_state("networkidle")
            except Exception:
                pass

            # Try dismissing common cookie banners (best-effort)
            async def try_dismiss_cookies() -> None:
                selectors = [
                    "#onetrust-accept-btn-handler",
                    "button#onetrust-accept-btn-handler",
                    "button:has-text(\"Accept\")",
                    "button:has-text(\"I Accept\")",
                    "button:has-text(\"Agree\")",
                    "button:has-text(\"OK\")",
                    "[aria-label*=Accept]",
                ]
                for sel in selectors:
                    try:
                        loc = page.locator(sel).first
                        if await loc().is_visible(timeout=1000):
                            await loc().click(timeout=1500)
                            break
                    except Exception:
                        continue

            await try_dismiss_cookies()

            parsed = urlparse(url)
            host = (parsed.netloc or "").lower()

            async def extract_by_selectors(selectors: list[str]) -> str:
                for sel in selectors:
                    try:
                        loc = page.locator(sel).first
                        await loc().wait_for(state="visible", timeout=2000)
                        txt = await loc().inner_text()
                        if txt and txt.strip():
                            return txt
                    except Exception:
                        continue
                return ""

            text = ""
            # Domain-specific strategies
            if "workday" in host:
                text = await extract_by_selectors([
                    "div[data-automation-id=jobPostingDescription]",
                    "div[data-automation-id=richTextArea]",
                    "div[role=main] article",
                    "main article",
                    "main",
                ])
            elif "icims.com" in host:
                text = await extract_by_selectors([
                    "div.iCIMS_JobContent",
                    "div.iCIMS_InfoMsg",
                    "div.iCIMS_JobDescription",
                    "#job-content",
                    "main",
                ])

            # Generic fallbacks
            if not text or not text.strip():
                # Try body innerText first
                try:
                    text = await page.evaluate("document.body ? document.body.innerText : ''")
                except Exception:
                    text = ""

            if not text or not text.strip():
                # Try extracting visible text from main/content containers
                try:
                    text = await page.evaluate(
                        '''(() => { const sel = ['main','article','div[id*="content"]','div[class*="content"]','div[role="main"]']; for (const s of sel){ const el=document.querySelector(s); if(el){ return el.innerText || ''; } } return document.body ? document.body.innerText : ''; })()'''
                    )
                except Exception:
                    text = ""
            await browser.close()
            if text and text.strip():
                return ScrapeResult(url=url, success=True, text=text, error=None, status=status)
            return ScrapeResult(url=url, success=False, text=None, error=f"Empty page text (status={status})", status=status)
    except PlaywrightTimeoutError as e:
        return ScrapeResult(url=url, success=False, text=None, error=f"Timeout after {timeout_ms}ms: {e}", status=None)
    except Exception as e:
        return ScrapeResult(url=url, success=False, text=None, error=f"{type(e).__name__}: {e}", status=None)


def scrape_job_description(url: str) -> ScrapeResult:
    """Synchronous wrapper for async Playwright scraping."""
    try:
        return asyncio.run(_scrape_one(url))
    except RuntimeError:
        # If already in an event loop (e.g., Jupyter), create nested loop
        return asyncio.get_event_loop().run_until_complete(_scrape_one(url))
