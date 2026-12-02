"""Browser tools for nixclaw-agent, backed by a Playwright server (no MCP)."""

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Optional, TypeVar
from urllib.parse import quote

from .. import prompts
from ..types import ToolResult
from .browser_client import manager
from .paths import get_attachments_dir as _get_attachments_dir
from .registry import get_current_browser_scope

LOG = logging.getLogger(__name__)

CAPTCHA_PATTERNS = [
    "captcha",
    "unusual traffic",
    "prove you're human",
    "verify you are human",
    "human verification",
    "bots use duckduckgo too",
    "select all squares containing",
]

# Broader block-marker set used by _classify_result in web_search.
# Covers multilingual (German) and engine-specific block-page phrasing.
BLOCK_MARKERS = [
    # English (superset of CAPTCHA_PATTERNS)
    "captcha",
    "unusual traffic",
    "prove you're human",
    "verify you are human",
    "human verification",
    "bots use duckduckgo too",
    "select all squares containing",
    # German
    "herausforderung",
    "noch ein letzter schritt",
    # Generic block-challenge phrases
    "verification required",
    "checking your browser",
    "unexpected error. please try again",
    "if this persists, please email us",
    "automated verification failed",
]

# Errors that indicate the websocket/browser died and a reconnect may help.
RETRIABLE_MARKERS = (
    "has been closed",
    "browser has been closed",
    "target closed",
    "target page, context or browser",
    "disconnected",
    "connection refused",
    "connect econnrefused",
    "websocket error",
)

# Site-level permanent errors that should not trigger retry.
SITE_ERROR_MARKERS = (
    "err_ssl",
    "err_http2_protocol_error",
    "err_connection_reset",
    "err_connection_refused",
    "err_cert",
    "err_name_not_resolved",
)

# One lock per browser scope (= one page): serializes tool calls against the
# same page. Chat turns use the channel scope, each cronjob/subagent run its
# own ephemeral scope (types.Context.browser_scope), so background runs never
# touch the page a chat turn is using.
_locks_guard = asyncio.Lock()
_lock_map: dict[str, asyncio.Lock] = {}

T = TypeVar("T")


async def _get_lock(scope: str) -> asyncio.Lock:
    async with _locks_guard:
        if scope not in _lock_map:
            _lock_map[scope] = asyncio.Lock()
        return _lock_map[scope]


def _current_scope(channel_id: str) -> str:
    """Browser scope of the running turn; the channel (chat) scope if no turn Context is set."""
    return get_current_browser_scope() or channel_id


def _is_captcha_page(content: str) -> bool:
    if not content:
        return False
    content_lower = content.lower()
    return any(pattern in content_lower for pattern in CAPTCHA_PATTERNS)


# ---------------------------------------------------------------------------
# Search engine registry and block detection
# ---------------------------------------------------------------------------

SEARCH_CHAIN_DEADLINE_SECONDS = 38.0
SEARCH_PER_ENGINE_DEADLINE_SECONDS = 12.0
SEARCH_NAVIGATE_TIMEOUT_MS = 10000


@dataclass(frozen=True)
class SearchEngine:
    name: str
    search_url: str
    homepage: str = ""
    extra_markers: tuple[str, ...] = ()


ENGINES: dict[str, SearchEngine] = {
    "duckduckgo": SearchEngine(
        name="duckduckgo",
        search_url="https://html.duckduckgo.com/html/?q={q}",
    ),
    "startpage": SearchEngine(
        name="startpage",
        search_url="https://www.startpage.com/sp/search?query={q}",
    ),
    "bing": SearchEngine(
        name="bing",
        search_url="https://www.bing.com/search?q={q}&form=QBLH",
        homepage="https://www.bing.com/",
    ),
    "ecosia": SearchEngine(
        name="ecosia",
        search_url="https://www.ecosia.org/search?q={q}",
    ),
    "mojeek": SearchEngine(
        name="mojeek",
        search_url="https://www.mojeek.com/search?q={q}",
        extra_markers=("altcha",),
    ),
    "yahoo": SearchEngine(
        name="yahoo",
        search_url="https://search.yahoo.com/search?p={q}",
    ),
}

# Module-level health memory (process-global; shared across channels -
# acceptable for v1, cooldown is the primary protection).
_engine_blocked_until: dict[str, float] = {}
_last_working_engine: Optional[str] = None


def _in_cooldown(name: str, now: float) -> bool:
    until = _engine_blocked_until.get(name)
    return until is not None and now < until


def _mark_engine_blocked(name: str, cooldown_minutes: int) -> None:
    if cooldown_minutes > 0:
        _engine_blocked_until[name] = time.monotonic() + cooldown_minutes * 60.0


def _mark_engine_working(name: str) -> None:
    global _last_working_engine
    _last_working_engine = name


def _ordered_engine_names(engines: list[str], prefer_last_working: bool) -> list[str]:
    names = list(engines)
    if prefer_last_working and _last_working_engine is not None and _last_working_engine in names:
        names = [_last_working_engine] + [n for n in names if n != _last_working_engine]
    return names


def _classify_result(
    inner_text: str, status: Optional[int], engine: SearchEngine, min_result_chars: int
) -> Optional[str]:
    """Return a human-readable block reason, or None if the result looks usable.

    Checks in order:
    1. HTTP status >= 400
    2. Block-marker match (global BLOCK_MARKERS + engine extra_markers)
    3. Length guard: visible text below min_result_chars
    """
    if status is not None and status >= 400:
        return f"HTTP {status}"
    text = (inner_text or "").lower()
    for marker in BLOCK_MARKERS:
        if marker in text:
            return f"block-marker: {marker!r}"
    for marker in engine.extra_markers:
        if marker in text:
            return f"block-marker: {marker!r}"
    if len(inner_text or "") < min_result_chars:
        return f"results too short ({len(inner_text or '')} < {min_result_chars} chars)"
    return None


async def _search_engine(
    channel_id: str, scope: str, engine: SearchEngine, url: str
) -> tuple[Optional[int], str, str]:
    """Navigate to the engine's homepage (if needed) then the search URL.

    Returns (status, aria_snapshot, inner_text).
    """
    if engine.homepage and not manager.is_primed(scope, engine.name):
        await manager.navigate(channel_id, engine.homepage, scope=scope)
        manager.mark_primed(scope, engine.name)
    return await manager.navigate_for_search(
        channel_id, url, scope=scope, timeout_ms=SEARCH_NAVIGATE_TIMEOUT_MS
    )


def _is_site_level_error(error_message: str) -> bool:
    """Check if an error is a permanent site-level issue (SSL, protocol, cert, DNS)."""
    if not error_message:
        return False
    message_lower = error_message.lower()
    return any(marker in message_lower for marker in SITE_ERROR_MARKERS)


def _format_site_error(original_error: str) -> str:
    """Format a site-level error with guidance."""
    return (
        f"{original_error}\n\n"
        "This is a site-level problem (SSL/protocol/connection). "
        "Retrying the same URL will not help - try a different site."
    )


async def _run(op: Callable[[], Awaitable[T]], channel_id: str, scope: str) -> T:
    """Run a browser operation with one reconnect-and-retry on connection loss.

    On a retriable error, close only the failing scope's context first
    (cheap, doesn't disturb other scopes' in-flight browsing) and only
    fall back to a full `manager.reset()` (closes every scope) if that
    wasn't enough to restore a live connection - i.e. the websocket itself
    is gone, not just this scope's page.
    """
    for attempt in range(2):
        try:
            return await op()
        except Exception as e:
            message = str(e).lower()
            if attempt == 0 and any(marker in message for marker in RETRIABLE_MARKERS):
                LOG.warning(f"Browser operation failed ({e}); reconnecting and retrying once")
                await manager.close_scope(channel_id, scope)
                if not manager.is_connected():
                    await manager.reset()
                continue
            raise
    raise RuntimeError("unreachable")


async def close_browser_scope(channel_id: str, scope: str) -> None:
    """Close a (background run's) browser scope and forget its lock."""
    await manager.close_scope(channel_id, scope)
    async with _locks_guard:
        _lock_map.pop(scope, None)


async def web_search(query: str, channel_id: str) -> ToolResult:
    """Search the web using a configurable engine fallback chain; return results as text."""
    if not query or not query.strip():
        return ToolResult(
            name="web_search",
            success=False,
            output=None,
            error="Search query cannot be empty",
        )

    query_clean = query.strip()
    from ..config import config
    search_cfg = config.search

    scope = _current_scope(channel_id)
    base_order = _ordered_engine_names(search_cfg.engines, search_cfg.prefer_last_working)

    # Skip engines in cooldown; if all are in cooldown, try all anyway.
    now = time.monotonic()
    candidates = [n for n in base_order if not _in_cooldown(n, now)]
    if not candidates:
        candidates = list(base_order)

    deadline = SEARCH_CHAIN_DEADLINE_SECONDS
    chain_start = time.monotonic()
    tried: list[str] = []
    untried: list[str] = []
    last_reason: Optional[str] = None

    async with await _get_lock(scope):
        for name in candidates:
            engine = ENGINES.get(name)
            if engine is None:
                continue  # validated at config load; skip defensively

            remaining = deadline - (time.monotonic() - chain_start)
            if remaining <= 0:
                break
            per_engine = min(SEARCH_PER_ENGINE_DEADLINE_SECONDS, remaining)
            tried.append(name)
            url = engine.search_url.format(q=quote(query_clean))

            try:
                status, snapshot, inner_text = await asyncio.wait_for(
                    _run(
                        lambda: _search_engine(channel_id, scope, engine, url),
                        channel_id, scope,
                    ),
                    timeout=per_engine,
                )
            except asyncio.TimeoutError:
                last_reason = f"{name}: timed out after {per_engine:.0f}s"
                LOG.warning(f"web_search: engine '{name}' timed out ({per_engine:.0f}s)")
                _mark_engine_blocked(name, search_cfg.engine_cooldown_minutes)
                continue
            except Exception as e:
                last_reason = f"{name}: {e}"
                if _is_site_level_error(str(e)):
                    LOG.warning(f"web_search: engine '{name}' site-level error: {e}")
                else:
                    LOG.warning(f"web_search: engine '{name}' failed: {e}")
                _mark_engine_blocked(name, search_cfg.engine_cooldown_minutes)
                continue

            reason = _classify_result(inner_text, status, engine, search_cfg.min_result_chars)
            if reason is None:
                _mark_engine_working(name)
                LOG.info(f"web_search: query='{query_clean}' served by '{name}'")
                return ToolResult(name="web_search", success=True, output=snapshot, error=None)
            else:
                last_reason = f"{name}: {reason}"
                LOG.warning(f"web_search: engine '{name}' blocked ({reason}); trying next")
                _mark_engine_blocked(name, search_cfg.engine_cooldown_minutes)

    # All engines exhausted
    untried = [n for n in candidates if n not in tried]
    error_parts = ["Search failed: no search engine returned usable results."]
    if tried:
        error_parts.append(f"Engines tried: {', '.join(tried)}.")
    if untried:
        error_parts.append(f"Engines left untried (time budget exceeded): {', '.join(untried)}.")
    if last_reason:
        error_parts.append(f"Last failure: {last_reason}.")
    error_parts.append(
        "All configured engines are blocked or timed out (likely CAPTCHA or block page). "
        "Either solve the captcha on the current page "
        "(browser_screenshot -> analyze_image -> browser_interact) "
        "or navigate directly to a relevant website with browser_navigate."
    )
    return ToolResult(
        name="web_search", success=False, output=None, error="\n".join(error_parts),
    )


async def browser_navigate(url: str = "", channel_id: str = "") -> ToolResult:
    """Navigate to a URL and return a text snapshot of the page.

    With an empty url, returns a snapshot of the current page without navigating.
    Pages that render content via JavaScript may show only navigation/empty content in the snapshot;
    use browser_evaluate to extract dynamic content (e.g. `document.querySelector('.results').innerText`).
    """
    if url and not url.startswith(("http://", "https://", "file://")):
        url = "https://" + url

    scope = _current_scope(channel_id)
    async with await _get_lock(scope):
        try:
            if url:
                content = await _run(lambda: manager.navigate(channel_id, url, scope=scope), channel_id, scope)
            else:
                content = await _run(lambda: manager.snapshot(channel_id, scope=scope), channel_id, scope)
            if _is_captcha_page(content):
                LOG.warning(f"CAPTCHA detected in response from {url or 'current page'}")
                return ToolResult(
                    name="browser_navigate",
                    success=True,
                    output=prompts.current().text("captcha-guidance") + "\n\n" + content,
                    error=None,
                )
            return ToolResult(name="browser_navigate", success=True, output=content, error=None)
        except Exception as e:
            error_str = str(e)
            if _is_site_level_error(error_str):
                error_str = _format_site_error(error_str)
            return ToolResult(name="browser_navigate", success=False, output=None, error=error_str)


async def browser_interact(action: str, target: str = "", value: str = "", channel_id: str = "") -> ToolResult:
    """Interact with the current page: click, type, press a key, or go back.

    Returns the updated page snapshot on success.
    """
    scope = _current_scope(channel_id)
    async with await _get_lock(scope):
        try:
            content = await _run(lambda: manager.interact(channel_id, action, target, value, scope=scope), channel_id, scope)
            return ToolResult(name="browser_interact", success=True, output=content, error=None)
        except Exception as e:
            return ToolResult(name="browser_interact", success=False, output=None, error=str(e))


async def browser_screenshot(url: str = "", filename: str = "", channel_id: str = "") -> ToolResult:
    """Screenshot the current page (or a URL) and save as PNG to attachments.

    On success the output's first line is the bare filename, followed by
    the URL and title of the captured page so the model can tell whether
    it screenshotted the page it expected.
    """
    scope = _current_scope(channel_id)
    async with await _get_lock(scope):
        try:
            image_data = await _run(lambda: manager.screenshot_bytes(channel_id, url, scope=scope), channel_id, scope)
            if not image_data:
                return ToolResult(name="browser_screenshot", success=False, output=None, error="Empty screenshot data")

            if not filename:
                timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
                random_suffix = ''.join(random.choices('abcdefghijklmnopqrstuvwxyz0123456789', k=4))
                filename = f"screenshot_{timestamp}_{random_suffix}.png"

            attachments_dir = _get_attachments_dir(channel_id)
            attachments_dir.mkdir(parents=True, exist_ok=True)
            filepath = (attachments_dir / filename).resolve()
            if filepath.parent != attachments_dir:
                return ToolResult(
                    name="browser_screenshot",
                    success=False,
                    output=None,
                    error="Invalid filename: must be a plain filename without directory parts",
                )
            filepath.write_bytes(image_data)
            filename = filepath.name
            page_url, page_title = await manager.page_info(channel_id, scope=scope)

            return ToolResult(
                name="browser_screenshot",
                success=True,
                output=f"{filename}\nURL: {page_url}\nTitle: {page_title}",
                error=None,
            )
        except Exception as e:
            return ToolResult(name="browser_screenshot", success=False, output=None, error=str(e))


async def browser_evaluate(script: str, channel_id: str) -> ToolResult:
    """Run JavaScript inside the current page (document/window scope only)."""
    if not script or not script.strip():
        return ToolResult(
            name="browser_evaluate",
            success=False,
            output=None,
            error="Script cannot be empty",
        )

    scope = _current_scope(channel_id)
    async with await _get_lock(scope):
        try:
            result = await _run(lambda: manager.evaluate(channel_id, script, scope=scope), channel_id, scope)
            return ToolResult(name="browser_evaluate", success=True, output=result, error=None)
        except Exception as e:
            return ToolResult(name="browser_evaluate", success=False, output=None, error=str(e))
