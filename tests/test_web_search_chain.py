"""Tests for the web_search engine fallback chain (web_search robustness fix).

Offline: patches manager.navigate / manager.navigate_for_search, never touches the
network. See doc/PLAN-websearch-robustness.md §5.
"""

import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from nixclaw_agent.config import SearchConfig
from nixclaw_agent.tools import browse

# Measured block-page fixtures (see plan §1/§2):
# - Bing serves its block page at HTTP 200 in German, ~700-800 chars.
# - Mojeek serves a 187-char block page matching NO known marker (only the
#   length guard catches it).

# 833 chars, > min_result_chars (800), contains ONLY the German markers.
# If the German markers were removed from BLOCK_MARKERS, this page would be
# classified as a success (len 833 > 800) -> the regression test fails.
GERMAN_BLOCK_TEXT = (
    "Noch ein letzter Schritt\n"
    "Lösen Sie die folgende Herausforderung, um fortzufahren. Wir haben festgestellt, "
    "dass Ihr Verhalten nicht wie das eines normalen Browsers wirkt, und wir möchten "
    "sicherstellen, dass Sie kein Bot sind. Klicken Sie auf das Bild und folgen Sie den "
    "Anweisungen, um die Sicherheitsprüfung abzuschließen. Danach werden Sie automatisch "
    "zu Ihren Suchergebnissen weitergeleitet. Vielen Dank für Ihr Verständnis und Ihre "
    "Mithilfe, damit die Suche für alle Nutzer sicher und zuverlässig bleibt. Bitte "
    "achten Sie darauf, dass kein Popup-Blocker oder eine ähnliche Erweiterung die "
    "Überprüfung stört, da andernfalls die Herausforderung nicht abgeschlossen werden "
    "kann und Sie erneut um Ihre Mithilfe gebeten würden. Wir entschuldigen uns für "
    "die Unannehmlichkeiten und freuen uns, wenn Sie uns erneut die Gelegenheit geben."
)

# 187 chars, below min_result_chars (800), contains NO known marker.
MOJEEK_BLOCK_TEXT = (
    "Mojeek - Search the web. Results are loaded via a security gate. Your "
    "connection is being checked. Please hold while this page confirms your "
    "session and then refreshes to display the resu"
)

GOOD_RESULTS_TEXT = "Search result item one. " * 60  # ~1200 chars, clean

URL_MARKERS = {
    "duckduckgo": "duckduckgo.com",
    "startpage": "startpage.com",
    "bing": "bing.com",
    "ecosia": "ecosia.org",
    "mojeek": "mojeek.com",
    "yahoo": "yahoo.com",
}


def _url_for(engine, query):
    return browse.ENGINES[engine].search_url.format(q=quote(query))


def _install_search_config(monkeypatch, **kwargs):
    """Install a SearchConfig on the config singleton used by web_search."""
    import nixclaw_agent.config as cfg_mod
    cfg = SearchConfig(**kwargs)
    monkeypatch.setattr(cfg_mod.config, "search", cfg)
    return cfg


@pytest.fixture(autouse=True)
def _reset_search_state():
    """Reset module-level web_search health memory so it cannot leak between
    tests or across test files."""
    browse._last_working_engine = None
    browse._engine_blocked_until.clear()
    browse.manager._primed.clear()
    yield
    browse._last_working_engine = None
    browse._engine_blocked_until.clear()
    browse.manager._primed.clear()


def _make_search_mock(monkeypatch, responses):
    """responses: dict engine->(status, snapshot, inner_text) or callable(url)->tuple.
    Returns the AsyncMock used for navigate_for_search."""
    async def side_effect(channel_id, url, scope=None, timeout_ms=10000):
        for engine, marker in URL_MARKERS.items():
            if marker in url:
                val = responses[engine]
                if callable(val):
                    val = val(url)
                return val
        return (200, "unexpected", "unexpected")

    mock = AsyncMock(side_effect=side_effect)
    monkeypatch.setattr(browse.manager, "navigate_for_search", mock)
    return mock


@pytest.mark.asyncio
class TestWebSearchChain:
    async def test_german_bing_block_page_advances_chain(self, monkeypatch):
        """REGRESSION: the original bug. Bing block page at HTTP 200 with German
        text must be classified as blocked and the chain must advance to the next
        engine. Fails if the German markers are removed from BLOCK_MARKERS."""
        assert len(GERMAN_BLOCK_TEXT) > 800  # guards the fixture itself
        responses = {
            "duckduckgo": (403, "blocked", "blocked"),
            "startpage": (200, "Unexpected error. Please try again.", "Unexpected error. Please try again."),
            "bing": (200, "Page: Bing\n" + GERMAN_BLOCK_TEXT, GERMAN_BLOCK_TEXT),
            "ecosia": (200, "Page: Ecosia\n" + GOOD_RESULTS_TEXT, GOOD_RESULTS_TEXT),
        }
        mock = _make_search_mock(monkeypatch, responses)
        monkeypatch.setattr(browse.manager, "navigate", AsyncMock(return_value="primed"))
        _install_search_config(monkeypatch)

        result = await browse.web_search("fairphone 7 release", channel_id="ch_german")

        assert result.success, f"expected success, got error: {result.error}"
        assert "Ecosia" in result.output
        assert "Herausforderung" not in result.output
        # All four engines were tried in order; ecosia served the result.
        called = [c.args[1] for c in mock.await_args_list]
        assert called == [
            _url_for("duckduckgo", "fairphone 7 release"),
            _url_for("startpage", "fairphone 7 release"),
            _url_for("bing", "fairphone 7 release"),
            _url_for("ecosia", "fairphone 7 release"),
        ]

    async def test_mojeek_short_page_caught_by_length_guard(self, monkeypatch):
        """A 187-char page with NO known marker must be caught by the length
        guard (min_result_chars), not markers."""
        assert len(MOJEEK_BLOCK_TEXT) < 800
        assert not any(m in MOJEEK_BLOCK_TEXT.lower() for m in browse.BLOCK_MARKERS)
        assert "altcha" not in MOJEEK_BLOCK_TEXT.lower()

        # Direct unit test of the classifier.
        engine = browse.ENGINES["mojeek"]
        reason = browse._classify_result(MOJEEK_BLOCK_TEXT, 200, engine, 800)
        assert reason is not None
        assert "too short" in reason

        # Full chain: single engine, blocked by length guard.
        responses = {"mojeek": (200, "Page: Mojeek\n" + MOJEEK_BLOCK_TEXT, MOJEEK_BLOCK_TEXT)}
        _make_search_mock(monkeypatch, responses)
        _install_search_config(monkeypatch, engines=["mojeek"])

        result = await browse.web_search("test", channel_id="ch_mojeek")
        assert not result.success
        assert "too short" in result.error

    async def test_http_status_ge_400_is_blocked(self, monkeypatch):
        # Direct unit test: status >= 400 always blocks, even with long clean text.
        engine = browse.ENGINES["startpage"]
        reason = browse._classify_result(GOOD_RESULTS_TEXT, 403, engine, 800)
        assert reason == "HTTP 403"

        # Full chain: first engine returns 403, second succeeds.
        responses = {
            "duckduckgo": (403, "long clean", GOOD_RESULTS_TEXT),
            "startpage": (200, "Page: Startpage\n" + GOOD_RESULTS_TEXT, GOOD_RESULTS_TEXT),
        }
        _make_search_mock(monkeypatch, responses)
        _install_search_config(monkeypatch)

        result = await browse.web_search("test", channel_id="ch_403")
        assert result.success
        assert browse._last_working_engine == "startpage"

    async def test_genuine_results_record_last_working(self, monkeypatch):
        responses = {
            "duckduckgo": (200, "Page: DDG\n" + GOOD_RESULTS_TEXT, GOOD_RESULTS_TEXT),
        }
        mock = _make_search_mock(monkeypatch, responses)
        _install_search_config(monkeypatch)

        result = await browse.web_search("test", channel_id="ch_genuine")
        assert result.success
        assert browse._last_working_engine == "duckduckgo"
        # Only the first engine was tried.
        assert len(mock.await_args_list) == 1

    async def test_all_engines_blocked_returns_failure_naming_tried(self, monkeypatch):
        block = {
            "duckduckgo": (403, "blocked", "blocked"),
            "startpage": (200, "captcha detected", "captcha detected"),
            "bing": (200, "Page: Bing\n" + GERMAN_BLOCK_TEXT, GERMAN_BLOCK_TEXT),
            "ecosia": (200, "short", "short"),
        }
        mock = _make_search_mock(monkeypatch, block)
        monkeypatch.setattr(browse.manager, "navigate", AsyncMock(return_value="primed"))
        _install_search_config(monkeypatch)

        result = await browse.web_search("test", channel_id="ch_all_blocked")
        assert not result.success
        assert result.output is None
        assert "Engines tried:" in result.error
        for engine in ("duckduckgo", "startpage", "bing", "ecosia"):
            assert engine in result.error
        # Every engine was actually attempted.
        assert len(mock.await_args_list) == 4
        # No path returned a success on a block page.
        assert not any(c.args[1] for c in mock.await_args_list if "success" in str(c.args[1]))

    async def test_cooldown_skips_then_retries_after_expiry(self, monkeypatch):
        engines = ["duckduckgo", "startpage", "bing"]
        responses = {
            "duckduckgo": (200, "blocked", "captcha detected"),
            "startpage": (200, "Page: Startpage\n" + GOOD_RESULTS_TEXT, GOOD_RESULTS_TEXT),
            "bing": (200, "Page: Bing\n" + GOOD_RESULTS_TEXT, GOOD_RESULTS_TEXT),
        }
        mock = _make_search_mock(monkeypatch, responses)
        _install_search_config(monkeypatch, engines=engines, engine_cooldown_minutes=15)

        # Call A: duckduckgo blocked (recorded in cooldown), startpage succeeds.
        r1 = await browse.web_search("q1", channel_id="ch_cooldown")
        assert r1.success
        assert browse._last_working_engine == "startpage"
        assert "duckduckgo" in browse._engine_blocked_until
        until = browse._engine_blocked_until["duckduckgo"]
        assert until > time.monotonic()

        # Call B: duckduckgo is in cooldown -> skipped; startpage (last working) first.
        mock.reset_mock()
        r2 = await browse.web_search("q2", channel_id="ch_cooldown")
        assert r2.success
        urls_b = [c.args[1] for c in mock.await_args_list]
        assert _url_for("startpage", "q2") in urls_b
        assert _url_for("duckduckgo", "q2") not in urls_b, "duckduckgo should be in cooldown"

        # Call C: cooldown lapsed -> duckduckgo is retried (now it succeeds).
        browse._engine_blocked_until["duckduckgo"] = time.monotonic() - 1
        mock.reset_mock()
        # prefer_last_working=False so duckduckgo is tried in its original order first.
        _install_search_config(monkeypatch, engines=engines, engine_cooldown_minutes=15, prefer_last_working=False)
        r3 = await browse.web_search("q3", channel_id="ch_cooldown")
        assert r3.success
        urls_c = [c.args[1] for c in mock.await_args_list]
        assert _url_for("duckduckgo", "q3") in urls_c, "duckduckgo should be retried after cooldown lapses"

    async def test_all_engines_in_cooldown_still_fail_loudly(self, monkeypatch):
        engines = ["duckduckgo", "startpage"]
        block = {
            "duckduckgo": (200, "blocked", "captcha detected"),
            "startpage": (403, "blocked", "blocked"),
        }
        mock = _make_search_mock(monkeypatch, block)
        _install_search_config(monkeypatch, engines=engines, engine_cooldown_minutes=15)

        # Park both engines in cooldown manually.
        future = time.monotonic() + 99999
        browse._engine_blocked_until["duckduckgo"] = future
        browse._engine_blocked_until["startpage"] = future

        result = await browse.web_search("test", channel_id="ch_all_cooldown")
        # A mass block must not make web_search refuse to try.
        assert len(mock.await_args_list) == 2, "both engines should still be tried"
        # ...and a block page must never produce a bogus success.
        assert not result.success
        assert "Engines tried:" in result.error

    async def test_homepage_priming_once_per_scope(self, monkeypatch):
        """Bing is primed once per scope; close_browser_scope and manager.reset
        clear the priming so a fresh context re-primes."""
        responses = {
            "bing": (200, "Page: Bing\n" + GOOD_RESULTS_TEXT, GOOD_RESULTS_TEXT),
        }
        _make_search_mock(monkeypatch, responses)
        home = AsyncMock(return_value="primed")
        monkeypatch.setattr(browse.manager, "navigate", home)
        _install_search_config(monkeypatch, engines=["bing"])

        ch = "ch_prime"
        await browse.web_search("a", channel_id=ch)
        assert home.await_count == 1  # primed on first search
        await browse.web_search("b", channel_id=ch)
        assert home.await_count == 1  # NOT re-primed for the same scope

        # A different scope primes independently.
        await browse.web_search("a", channel_id="ch_prime_2")
        assert home.await_count == 2

        # close_browser_scope clears priming for that scope -> re-prime.
        await browse.close_browser_scope(ch, ch)
        assert browse.manager.is_primed(ch, "bing") is False
        await browse.web_search("c", channel_id=ch)
        assert home.await_count == 3

    async def test_manager_reset_clears_priming(self, monkeypatch):
        browse.manager.mark_primed("ch_reset", "bing")
        assert browse.manager.is_primed("ch_reset", "bing") is True
        await browse.manager.reset()
        assert browse.manager.is_primed("ch_reset", "bing") is False


class TestPreferLastWorking:
    def test_prefer_last_working_reorders_without_dropping(self):
        engines = ["duckduckgo", "startpage", "bing", "ecosia"]
        # last_working in the middle
        browse._last_working_engine = "bing"
        reordered = browse._ordered_engine_names(engines, prefer_last_working=True)
        assert reordered[0] == "bing"
        assert sorted(reordered) == sorted(engines)
        assert len(reordered) == len(engines)
        assert len(set(reordered)) == len(reordered), "no duplicates allowed"

        # last_working = None -> identity
        browse._last_working_engine = None
        assert browse._ordered_engine_names(engines, prefer_last_working=True) == engines

        # last_working not in the list -> identity
        browse._last_working_engine = "yahoo"
        assert browse._ordered_engine_names(engines, prefer_last_working=True) == engines

        # prefer_last_working=False -> identity regardless
        browse._last_working_engine = "startpage"
        assert browse._ordered_engine_names(engines, prefer_last_working=False) == engines
