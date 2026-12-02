"""Tests for SearchConfig validation and the engine registry/config drift guard.

Covers defaults, partial override, and clear errors for invalid inputs, plus a
test-only drift check that the engine registry (browse.ENGINES) and the config
whitelist (config.VALID_SEARCH_ENGINES) never diverge.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from nixclaw_agent.config import SearchConfig, VALID_SEARCH_ENGINES
from nixclaw_agent.tools.browse import ENGINES


class TestSearchConfigDefaults:
    def test_defaults(self):
        cfg = SearchConfig()
        assert cfg.engines == ["duckduckgo", "startpage", "bing", "ecosia"]
        assert cfg.engine_cooldown_minutes == 15
        assert cfg.prefer_last_working is True
        assert cfg.min_result_chars == 800

    def test_partial_override_only_engines(self):
        """Only `engines` provided; the rest keep their defaults."""
        cfg = SearchConfig.from_dict({"engines": ["startpage", "bing"]})
        assert cfg.engines == ["startpage", "bing"]
        assert cfg.engine_cooldown_minutes == 15
        assert cfg.prefer_last_working is True
        assert cfg.min_result_chars == 800

    def test_from_dict_none_returns_defaults(self):
        cfg = SearchConfig.from_dict(None)
        assert cfg.engines == ["duckduckgo", "startpage", "bing", "ecosia"]
        assert cfg.engine_cooldown_minutes == 15
        assert cfg.prefer_last_working is True
        assert cfg.min_result_chars == 800

    def test_full_override(self):
        cfg = SearchConfig.from_dict({
            "engines": ["mojeek", "yahoo"],
            "engine_cooldown_minutes": 30,
            "prefer_last_working": False,
            "min_result_chars": 500,
        })
        assert cfg.engines == ["mojeek", "yahoo"]
        assert cfg.engine_cooldown_minutes == 30
        assert cfg.prefer_last_working is False
        assert cfg.min_result_chars == 500


class TestSearchConfigValidation:
    def test_unknown_engine_name_raises(self):
        with pytest.raises(ValueError) as excinfo:
            SearchConfig(engines=["duckduckgo", "notanengine"])
        assert "notanengine" in str(excinfo.value)
        assert "valid" in str(excinfo.value)

    def test_empty_engines_list_raises(self):
        with pytest.raises(ValueError) as excinfo:
            SearchConfig(engines=[])
        assert "engines" in str(excinfo.value)

    def test_non_list_engines_raises(self):
        with pytest.raises(ValueError) as excinfo:
            SearchConfig(engines="duckduckgo")
        assert "engines" in str(excinfo.value)

    def test_engines_with_non_string_entry_raises(self):
        with pytest.raises(ValueError) as excinfo:
            SearchConfig(engines=[123, "startpage"])
        assert "engines" in str(excinfo.value)

    def test_negative_cooldown_raises(self):
        with pytest.raises(ValueError) as excinfo:
            SearchConfig(engine_cooldown_minutes=-1)
        assert "engine_cooldown_minutes" in str(excinfo.value)

    def test_bool_cooldown_raises(self):
        """bool is a subclass of int; a boolean must not pass as a cooldown."""
        with pytest.raises(ValueError) as excinfo:
            SearchConfig(engine_cooldown_minutes=True)
        assert "engine_cooldown_minutes" in str(excinfo.value)

    def test_negative_min_result_chars_raises(self):
        with pytest.raises(ValueError) as excinfo:
            SearchConfig(min_result_chars=-5)
        assert "min_result_chars" in str(excinfo.value)

    def test_bool_min_result_chars_raises(self):
        with pytest.raises(ValueError) as excinfo:
            SearchConfig(min_result_chars=False)
        assert "min_result_chars" in str(excinfo.value)

    def test_non_bool_prefer_last_working_raises(self):
        with pytest.raises(ValueError) as excinfo:
            SearchConfig(prefer_last_working="yes")
        assert "prefer_last_working" in str(excinfo.value)

    def test_valid_full_config_does_not_raise(self):
        cfg = SearchConfig(
            engines=["bing"],
            engine_cooldown_minutes=0,
            prefer_last_working=False,
            min_result_chars=0,
        )
        assert cfg.engines == ["bing"]
        assert cfg.engine_cooldown_minutes == 0
        assert cfg.prefer_last_working is False
        assert cfg.min_result_chars == 0


class TestEngineRegistryConfigDrift:
    """Test-only drift guard: the engine registry in browse.py and the config
    whitelist in config.py must agree. This deliberately imports both modules
    in the test (not in production code)."""

    def test_registry_keys_match_valid_engines(self):
        assert set(ENGINES.keys()) == VALID_SEARCH_ENGINES

    def test_valid_engines_nonempty(self):
        assert len(VALID_SEARCH_ENGINES) > 0

    def test_all_valid_engines_have_a_search_url(self):
        for name in VALID_SEARCH_ENGINES:
            engine = ENGINES[name]
            assert engine.name == name
            assert "{q}" in engine.search_url, f"{name} search_url missing {{q}} placeholder"
