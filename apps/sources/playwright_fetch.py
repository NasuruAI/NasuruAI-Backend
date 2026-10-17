"""Playwright-based fetching for JavaScript-heavy sites (WAF bypass, make-it-in-germany.com, etc.).

This fetcher uses Playwright with stealth mode to bypass WAF challenges like Radware
that block simple HTTP clients. It's used for specific hosts that are known to
require JavaScript rendering.
"""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)


async def _playwright_fetch(
    url: str,
    *,
    etag: str = "",
    last_modified: str = "",
) -> tuple:
    """Fetch URL using Playwright with stealth mode.

    Returns (status, headers, text, final_url) like netguard.get()
    """
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        async with asyncio.timeout(60):
            # Launch browser with stealth settings
            browser = await p.chromium.launch(
                headless=True,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--disable-dev-shm-usage",
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-gpu",
                    "--no-first-run",
                    "--no-zygote",
                    "--disable-extensions",
                    "--disable-default-apps",
                    "--disable-popup-blocking",
                    "--disable-translate",
                    "--disable-background-timer-throttling",
                    "--disable-backgrounding-occluded-windows",
                    "--disable-renderer-backgrounding",
                    "--disable-field-trial-config",
                    "--disable-back-forward-cache",
                    "--disable-ipc-flooding-protection",
                ],
            )

            try:
                # Create context with realistic viewport and user agent.
                # Conditional validators, when we have them, let the server
                # answer an unchanged page with 304 instead of the whole document.
                request_headers = {
                    "Accept": "text/html,application/json,text/csv;q=0.9,*/*;q=0.5",
                    "Accept-Language": "en-GB,en;q=0.9,de;q=0.8",
                    "Accept-Encoding": "gzip, deflate, br",
                }
                if etag:
                    request_headers["If-None-Match"] = etag
                if last_modified:
                    request_headers["If-Modified-Since"] = last_modified
                context = await browser.new_context(
                    viewport={"width": 1366, "height": 768},
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                    ),
                    locale="en-GB",
                    timezone_id="Europe/Berlin",
                    permissions=[],
                    extra_http_headers=request_headers,
                    ignore_https_errors=True,
                )

                # Add stealth scripts
                await context.add_init_script("""
                    // Override navigator.webdriver
                    Object.defineProperty(navigator, 'webdriver', {
                        get: () => undefined
                    });

                    // Mock plugins
                    Object.defineProperty(navigator, 'plugins', {
                        get: () => [1, 2, 3, 4, 5]
                    });

                    // Mock languages
                    Object.defineProperty(navigator, 'languages', {
                        get: () => ['en-GB', 'en', 'de']
                    });

                    // Mock chrome object
                    window.chrome = {
                        runtime: {}
                    };

                    // Mock permissions
                    const originalQuery = window.navigator.permissions.query;
                    window.navigator.permissions.query = (parameters) => (
                        parameters.name === 'notifications' ?
                            Promise.resolve({ state: Notification.permission }) :
                            originalQuery(parameters)
                    );
                """)

                page = await context.new_page()

                # Set longer timeout for WAF challenges
                page.set_default_timeout(60000)
                page.set_default_navigation_timeout(60000)

                try:
                    response = await page.goto(
                        url,
                        wait_until="networkidle",
                        timeout=60000,
                    )

                    # Wait for potential WAF challenges to resolve
                    await page.wait_for_load_state("networkidle", timeout=30000)

                    # Check for challenge pages
                    content = await page.content()

                    # Check for common challenge indicators
                    challenge_indicators = [
                        "verifying your browser",
                        "checking your browser",
                        "radware",
                        "cloudflare",
                        "challenge",
                        "captcha",
                        "access denied",
                    ]

                    content_lower = content.lower()
                    for indicator in challenge_indicators:
                        if indicator in content_lower:
                            logger.warning("Possible challenge page detected: %s", indicator)
                            # Wait a bit more and retry
                            await asyncio.sleep(5)
                            content = await page.content()
                            break

                    # Get final URL after redirects
                    final_url = page.url

                    # Carry the real status and validators through, so an
                    # error/challenge page isn't stored as if it were the
                    # document and a 304 can short-circuit (fetch.py).
                    status = response.status if response is not None else 200
                    resp_headers = response.headers if response is not None else {}
                    return (
                        status,
                        {
                            "content-type": resp_headers.get("content-type", "text/html"),
                            "etag": resp_headers.get("etag", ""),
                            "last-modified": resp_headers.get("last-modified", ""),
                        },
                        content,
                        final_url,
                    )
                finally:
                    await context.close()
                    await browser.close()
            except Exception as e:
                logger.error("Playwright launch failed for %s: %s", url, e)
                raise


def playwright_fetch(
    url: str,
    *,
    etag: str = "",
    last_modified: str = "",
) -> tuple:
    """Synchronous wrapper for Playwright fetch.

    Returns (status, headers, text, final_url) like netguard.get()
    """
    try:
        return asyncio.run(_playwright_fetch(url, etag=etag, last_modified=last_modified))
    except Exception as e:
        raise Exception(f"Playwright fetch failed: {e}") from e


def fetch_with_playwright_fallback(
    url: str,
    *,
    etag: str = "",
    last_modified: str = "",
) -> tuple:
    """Try regular fetch first, fall back to Playwright if challenge detected."""
    from apps.core import netguard

    # First try regular fetch
    try:
        status, headers, text, final_url = netguard.get(
            url,
            headers={"User-Agent": "NasuruAI-freshness/1.0 (+https://nasuru.com/ai/trust; data@nasuru.com)"},
            timeout=30,
        )

        # Check if we got a challenge page
        challenge_indicators = [
            "verifying your browser",
            "checking your browser",
            "radware",
            "cloudflare challenge",
            "checking your browser before accessing",
            "please wait",
        ]

        if text and any(indicator in text.lower() for indicator in challenge_indicators):
            logger.warning("Challenge page detected for %s, falling back to Playwright", url)
            return playwright_fetch(url, etag=etag, last_modified=last_modified)

        return (status, headers, text, final_url)
    except Exception as e:
        logger.warning("Regular fetch failed for %s, trying Playwright: %s", url, e)
        return playwright_fetch(url, etag=etag, last_modified=last_modified)
