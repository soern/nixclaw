"""Tests for file_edit, paged file_read, atomic file_write with shrink guard, and backup pruning.

Covers plan section 5.1 (tests/test_file_edit.py).
"""

import re
import shutil
from pathlib import Path

import pytest

from src.nixclaw_agent import config as config_module
from src.nixclaw_agent import prompts
from src.nixclaw_agent.config import config
from src.nixclaw_agent.tools.files import (
    file_edit,
    file_grep,
    file_list,
    file_read,
    file_search,
    file_write,
)

CH = "+000000"


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    """Isolated data dir for every test in this module."""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    ch_dir = data_dir / CH
    ch_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config_module.config.paths, "data_dir", data_dir)
    yield
    # Restore is handled by monkeypatch automatically


def ctx() -> Path:
    return config_module.config.paths.data_dir / CH


def write_file(name: str, content: str) -> Path:
    p = ctx() / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    return p


def strip_header(s: str) -> str:
    """Remove the [path: lines X-Y of Z] header and resume hint from file_read output."""
    if s.startswith("["):
        s = s.split("\n", 1)[1]
    # Remove trailing resume hint line
    if "\n...[truncated" in s:
        s = s[: s.index("\n...[truncated")]
    return s


# ---------------------------------------------------------------------------
# file_edit
# ---------------------------------------------------------------------------

class TestFileEdit:
    def test_happy_path_unique_match(self):
        write_file("a.txt", "line1\nline2\nline3\n")
        r = file_edit("a.txt", "line2", "LINE-TWO", CH)
        assert r.success is True
        assert "Edited a.txt" in r.output
        assert "1 occurrence" in r.output
        assert (ctx() / "a.txt").read_text() == "line1\nLINE-TWO\nline3\n"

    def test_no_match_returns_error_mentioning_file_read(self):
        write_file("a.txt", "hello\nworld\n")
        r = file_edit("a.txt", "HELLO", "x", CH)
        assert r.success is False
        assert "file_read" in r.error
        assert "not found" in r.error.lower()

    def test_whitespace_mismatch_gives_hint(self):
        # File has two spaces; old_text has one → whitespace-insensitive match exists
        write_file("a.txt", "hello  world\n")
        r = file_edit("a.txt", "hello world", "X", CH)
        assert r.success is False
        assert "not found" in r.error.lower()
        assert "whitespace-insensitive" in r.error

    def test_two_matches_requires_replace_all(self):
        write_file("a.txt", "foo\nbar\nfoo\n")
        r = file_edit("a.txt", "foo", "X", CH)
        assert r.success is False
        assert "occurs 2 times" in r.error
        assert "replace_all" in r.error

    def test_replace_all_replaces_every_occurrence(self):
        write_file("a.txt", "foo\nbar\nfoo\n")
        r = file_edit("a.txt", "foo", "X", CH, replace_all=True)
        assert r.success is True
        assert "2 occurrence" in r.output
        assert (ctx() / "a.txt").read_text() == "X\nbar\nX\n"

    def test_empty_new_text_deletes_snippet(self):
        write_file("a.txt", "before\nremove me\nafter\n")
        r = file_edit("a.txt", "remove me\n", "", CH)
        assert r.success is True
        assert "remove me" not in (ctx() / "a.txt").read_text()
        assert (ctx() / "a.txt").read_text() == "before\nafter\n"

    def test_file_not_found(self):
        r = file_edit("missing.txt", "x", "y", CH)
        assert r.success is False
        assert "File not found" in r.error

    def test_directory_path_rejected(self):
        (ctx() / "somedir").mkdir(parents=True, exist_ok=True)
        r = file_edit("somedir", "x", "y", CH)
        assert r.success is False
        assert "Not a file" in r.error

    def test_path_traversal_rejected(self):
        write_file("a.txt", "secret\n")
        r = file_edit("../../etc/passwd", "root", "evil", CH)
        assert r.success is False
        assert "Only files within the context directory" in r.error

    def test_sibling_prefix_channel_id_rejected(self):
        r = file_edit("evil.txt", "x", "y", "../data_escaped")
        assert r.success is False

    def test_multiline_old_text_with_tabs(self):
        content = "a\n\tb\tc\nd\n"
        write_file("a.txt", content)
        r = file_edit("a.txt", "\tb\tc\n", "\tNEW\n", CH)
        assert r.success is True
        assert (ctx() / "a.txt").read_text() == "a\n\tNEW\nd\n"

    def test_non_utf8_file_rejected(self):
        p = ctx() / "binary.bin"
        p.write_bytes(b"\xff\xfe\x00\x01\x02binary")
        r = file_edit("binary.bin", "x", "y", CH)
        assert r.success is False
        assert "Not a UTF-8" in r.error
        assert p.read_bytes() == b"\xff\xfe\x00\x01\x02binary"

    def test_crlf_file_lf_old_text_fails_with_line_ending_hint(self):
        p = ctx() / "crlf.txt"
        p.write_bytes(b"line1\r\nline2\r\nline3\r\n")
        # old_text ends with a bare LF; the file uses CRLF, so no byte-for-byte match
        r = file_edit("crlf.txt", "line2\n", "X\n", CH)
        assert r.success is False
        assert "CRLF" in r.error
        assert "line endings" in r.error

    def test_crlf_file_crlf_old_text_succeeds(self):
        p = ctx() / "crlf.txt"
        p.write_bytes(b"line1\r\nline2\r\nline3\r\n")
        r = file_edit("crlf.txt", "line2\r\n", "X\r\n", CH)
        assert r.success is True
        assert p.read_bytes() == b"line1\r\nX\r\nline3\r\n"

    def test_old_text_same_as_new_text_rejected(self):
        write_file("a.txt", "hello\n")
        r = file_edit("a.txt", "hello", "hello", CH)
        assert r.success is False
        assert "identical" in r.error.lower()

    def test_empty_old_text_rejected(self):
        write_file("a.txt", "hello\n")
        r = file_edit("a.txt", "", "x", CH)
        assert r.success is False
        assert "must not be empty" in r.error


# ---------------------------------------------------------------------------
# file_read paging
# ---------------------------------------------------------------------------

class TestFileReadPaging:
    def test_no_args_small_file_returns_bare_content(self):
        write_file("small.txt", "hello\nworld\n")
        r = file_read("small.txt", CH)
        assert r.success is True
        assert r.output == "hello\nworld\n"

    def test_offset_and_limit_combined(self):
        lines = "\n".join(f"line{i}" for i in range(1, 11)) + "\n"
        write_file("ten.txt", lines)
        r = file_read("ten.txt", CH, offset=3, limit=2)
        assert r.success is True
        assert "[ten.txt: lines 3-4 of 10]" in r.output
        assert "line3" in r.output
        assert "line4" in r.output
        assert "line1" not in r.output
        assert "line5" not in r.output

    def test_offset_past_eof(self):
        write_file("small.txt", "a\nb\n")
        r = file_read("small.txt", CH, offset=99)
        assert r.success is True
        assert "past the end" in r.output
        assert "2 lines total" in r.output

    def test_offset_zero_rejected(self):
        write_file("small.txt", "a\n")
        r = file_read("small.txt", CH, offset=0)
        assert r.success is False
        assert "offset must be >= 1" in r.error

    def test_offset_negative_rejected(self):
        write_file("small.txt", "a\n")
        r = file_read("small.txt", CH, offset=-1)
        assert r.success is False

    def test_limit_zero_rejected(self):
        write_file("small.txt", "a\n")
        r = file_read("small.txt", CH, limit=0)
        assert r.success is False

    def test_large_file_truncates_with_resume_hint(self):
        lines = [f"line{i:04d}content" for i in range(1, 5001)]
        write_file("big.txt", "\n".join(lines) + "\n")
        r = file_read("big.txt", CH)
        assert r.success is True
        assert len(r.output) <= 7000
        assert "truncated at line" in r.output
        assert "continue with file_read" in r.output
        assert "offset=" in r.output

    def test_following_resume_hint_reconstructs_file(self):
        """Regression test: following resume hints reconstructs the entire file."""
        lines = [f"line{i:04d}content" for i in range(1, 5001)]
        original = "\n".join(lines) + "\n"
        write_file("big.txt", original)

        collected = ""
        offset = 1
        for _ in range(20):  # safety: ~14 pages needed for a 50 KB file at 6000 chars/page
            r = file_read("big.txt", CH, offset=offset)
            assert r.success is True
            collected += strip_header(r.output)
            m = re.search(r"offset=(\d+)", r.output)
            if not m:
                break  # no more truncation
            offset = int(m.group(1))

        assert collected.rstrip("\n") == original.rstrip("\n"), (
            f"Reconstructed {len(collected)} chars, expected {len(original)}"
        )


# ---------------------------------------------------------------------------
# file_write: atomicity, shrink guard, backup
# ---------------------------------------------------------------------------

class TestFileWrite:
    def test_new_file_no_backup(self):
        r = file_write("new.txt", "hello", CH)
        assert r.success is True
        assert (ctx() / "new.txt").read_text() == "hello"
        backups_dir = ctx() / ".backups"
        if backups_dir.exists():
            assert not list(backups_dir.rglob("*.bak"))

    def test_empty_content_new_file(self):
        r = file_write("empty.txt", "", CH)
        assert r.success is True
        assert (ctx() / "empty.txt").read_text() == ""

    def test_shrink_guard_refuses_large_shrink(self):
        big_content = "x" * 4000
        write_file("big.txt", big_content)
        r = file_write("big.txt", "y" * 100, CH)
        assert r.success is False
        assert "file_edit" in r.error
        assert "allow_shrink" in r.error
        assert (ctx() / "big.txt").read_text() == big_content

    def test_shrink_guard_allows_with_allow_shrink(self):
        big_content = "x" * 4000
        write_file("big.txt", big_content)
        r = file_write("big.txt", "y" * 100, CH, allow_shrink=True)
        assert r.success is True
        assert (ctx() / "big.txt").read_text() == "y" * 100

    def test_shrink_guard_tiny_file_allowed(self):
        write_file("small.txt", "x" * 100)
        r = file_write("small.txt", "y", CH)
        assert r.success is True
        assert (ctx() / "small.txt").read_text() == "y"

    def test_shrink_guard_ratio_zero_disables_guard(self):
        orig = config_module.config.files
        config_module.config.files = config_module.FilesConfig(shrink_guard_ratio=0.0)
        try:
            write_file("big.txt", "x" * 4000)
            r = file_write("big.txt", "y" * 100, CH)
            assert r.success is True
            assert (ctx() / "big.txt").read_text() == "y" * 100
        finally:
            config_module.config.files = orig

    def test_backup_created_with_correct_content(self):
        original = "original content\n"
        write_file("a.txt", original)
        r = file_write("a.txt", "new content\n", CH)
        assert r.success is True
        baks = list((ctx() / ".backups").rglob("a.txt.*.bak"))
        assert len(baks) == 1
        assert baks[0].read_text() == original

    def test_backup_disabled_creates_no_backup(self):
        orig = config_module.config.files
        config_module.config.files = config_module.FilesConfig(backup_enabled=False)
        try:
            write_file("a.txt", "original\n")
            r = file_write("a.txt", "new\n", CH)
            assert r.success is True
            backups_dir = ctx() / ".backups"
            if backups_dir.exists():
                assert not list(backups_dir.rglob("a.txt.*.bak"))
        finally:
            config_module.config.files = orig

    def test_backup_pruning_keeps_newest_3(self):
        write_file("a.txt", "v0\n")
        for i in range(1, 6):
            file_write("a.txt", f"v{i}\n", CH)
        baks = list((ctx() / ".backups").rglob("a.txt.*.bak"))
        assert len(baks) == 3, f"Expected 3 backups, got {len(baks)}: {[b.name for b in baks]}"
        # Each write backs up the PREVIOUS content: after 5 writes the 5
        # backups hold v0..v4; pruning keeps the newest 3 (v2, v3, v4).
        contents = sorted(b.read_text() for b in baks)
        assert contents == ["v2\n", "v3\n", "v4\n"]

    def test_atomicity_os_replace_failure_preserves_original(self, monkeypatch):
        original = "original content\n"
        write_file("a.txt", original)

        import os
        real_replace = os.replace

        def failing_replace(src, dst):
            raise OSError("simulated failure")

        monkeypatch.setattr(os, "replace", failing_replace)
        r = file_write("a.txt", "new content\n", CH)
        assert r.success is False
        assert (ctx() / "a.txt").read_text() == original
        tmp_files = list(ctx().glob(".tmp_*"))
        assert tmp_files == [], f"Stray tmp files: {tmp_files}"


# ---------------------------------------------------------------------------
# .backups hidden from file_list / file_search / file_grep
# ---------------------------------------------------------------------------

class TestBackupsHidden:
    @pytest.fixture(autouse=True)
    def setup(self):
        backups_dir = ctx() / ".backups"
        backups_dir.mkdir(parents=True, exist_ok=True)
        (backups_dir / "a.txt.20240101-000000.bak").write_text("backup content\n")
        write_file("visible.txt", "visible content\n")

    def test_file_list_hides_backups(self):
        r = file_list(".", CH)
        assert r.success is True
        assert ".backups" not in r.output
        assert "visible.txt" in r.output

    def test_file_search_hides_backups(self):
        r = file_search("*.bak", ".", CH)
        assert r.success is True
        assert ".backups" not in r.output

    def test_file_grep_hides_backups(self):
        r = file_grep("backup content", ".", CH)
        assert r.success is True
        assert ".backups" not in r.output


# ---------------------------------------------------------------------------
# Config reload for files section
# ---------------------------------------------------------------------------

class TestFilesConfigReload:
    @pytest.fixture
    def reload_env(self, tmp_path, monkeypatch):
        yaml_path = tmp_path / "agent.yaml"
        default = tmp_path / "default"
        custom = tmp_path / "custom"
        shutil.copytree(prompts.DEFAULT_DIR, default)
        custom.mkdir()
        monkeypatch.setattr(config_module, "CONFIG_PATH", yaml_path)
        monkeypatch.setattr(prompts, "DEFAULT_DIR", default)
        monkeypatch.setattr(prompts, "CUSTOM_DIR", custom)
        # Save original files config to restore after
        monkeypatch.setattr(config, "files", config.files)
        monkeypatch.setattr(config, "auth", config_module.AuthConfig(
            privileged_numbers=[CH],
        ))
        yaml_path.write_text(f"auth:\n  privileged_numbers: [{CH!r}]\n")
        prompts.set_current(prompts.load_prompts(default, custom))
        return yaml_path

    def test_files_section_hot_applied(self, reload_env):
        from conftest import build_mock_agent_loop
        yaml_path = reload_env
        old = config.files.read_max_chars
        yaml_path.write_text(
            f"auth:\n  privileged_numbers: [{CH!r}]\n"
            f"files:\n  read_max_chars: {old + 500}\n"
        )
        agent = build_mock_agent_loop()
        result = agent.reload("test")
        assert result.ok, result.errors
        assert "files" in result.applied
        assert config.files.read_max_chars == old + 500

    def test_invalid_shrink_guard_ratio_rejected(self, reload_env):
        from conftest import build_mock_agent_loop
        yaml_path = reload_env
        yaml_path.write_text(
            f"auth:\n  privileged_numbers: [{CH!r}]\n"
            f"files:\n  shrink_guard_ratio: 1.5\n"
        )
        agent = build_mock_agent_loop()
        result = agent.reload("test")
        assert not result.ok
        assert any("shrink_guard_ratio" in e for e in result.errors)


# ---------------------------------------------------------------------------
# Follow-up fixes: single-line over budget, no trailing newline, UTF-8 byte
# counts, symlink rejection, .backups restore read
# ---------------------------------------------------------------------------

class TestFileReadSingleLineOversized:
    def test_single_line_exceeds_budget_is_bounded(self):
        orig = config_module.config.files
        config_module.config.files = config_module.FilesConfig(read_max_chars=1000)
        try:
            line = "x" * 5000  # one line, no trailing newline, far over budget
            write_file("minified.txt", line)
            r = file_read("minified.txt", CH)
            assert r.success is True
            # Line is cut at the budget: 1000 consecutive 'x' present, the
            # full 5000-char line is not.
            assert "x" * 1000 in r.output
            assert "x" * 1001 not in r.output
            # Output is bounded: header + 1000 chars + note overhead.
            assert len(r.output) <= 1300, f"Output too long: {len(r.output)}"
            # The cut note is present and explains the situation.
            assert "was cut to 1000 of its 5000 chars" in r.output
            assert "cannot be paged" in r.output
            assert "file_grep" in r.output
            assert "file_edit" in r.output
        finally:
            config_module.config.files = orig

    def test_single_line_cut_remaining_lines_page_normally(self):
        orig = config_module.config.files
        config_module.config.files = config_module.FilesConfig(read_max_chars=1000)
        try:
            content = "x" * 3000 + "\nend\n"  # line 1 oversized, line 2 normal
            write_file("f.txt", content)
            r = file_read("f.txt", CH)
            assert r.success is True
            assert "was cut" in r.output
            # Subsequent lines still page via a resume hint pointing past the cut line.
            assert "offset=2" in r.output
            r2 = file_read("f.txt", CH, offset=2)
            assert r2.success is True
            assert "end" in r2.output
        finally:
            config_module.config.files = orig


class TestFileReadNoTrailingNewline:
    def test_total_lines_and_paging(self):
        write_file("nonl.txt", "a\nb\nc")  # 3 lines, no trailing newline
        # Back-compat: whole file, no paging requested -> bare content, no header.
        r = file_read("nonl.txt", CH)
        assert r.success is True
        assert r.output == "a\nb\nc"
        # Paging reports the correct total (3 lines incl. the unterminated last line).
        r2 = file_read("nonl.txt", CH, offset=2, limit=1)
        assert r2.success is True
        assert "[nonl.txt: lines 2-2 of 3]" in r2.output
        assert "b" in r2.output
        # The unterminated final line is still readable.
        r3 = file_read("nonl.txt", CH, offset=3, limit=1)
        assert r3.success is True
        assert "[nonl.txt: lines 3-3 of 3]" in r3.output
        assert "c" in r3.output


class TestByteCounts:
    def test_file_write_reports_utf8_bytes(self):
        # "héllo wörld" = 11 chars but 13 UTF-8 bytes (é and ö are 2 bytes each).
        r = file_write("mb.txt", "héllo wörld", CH)
        assert r.success is True
        assert "13 bytes" in r.output

    def test_file_edit_reports_utf8_bytes(self):
        write_file("mb.txt", "héllo")  # 5 chars, 6 UTF-8 bytes
        r = file_edit("mb.txt", "héllo", "über", CH)  # "über" = 4 chars, 5 bytes
        assert r.success is True
        assert "5 bytes" in r.output


class TestFileEditSymlink:
    def test_symlink_pointing_outside_rejected(self, tmp_path):
        outside = tmp_path / "outside.txt"
        outside.write_text("secret\n")
        link = ctx() / "link.txt"
        import os
        os.symlink(str(outside), str(link))
        r = file_edit("link.txt", "secret", "evil", CH)
        assert r.success is False
        assert "Only files within the context directory" in r.error
        # The external target must remain untouched.
        assert outside.read_text() == "secret\n"


class TestBackupsRestoreRead:
    @pytest.fixture(autouse=True)
    def setup(self):
        backups_dir = ctx() / ".backups"
        backups_dir.mkdir(parents=True, exist_ok=True)
        (backups_dir / "a.txt.20240101-000000.bak").write_text("backup content\n")

    def test_file_read_backups_path_still_works(self):
        # Restore use case: file_read can still access .backups/ directly,
        # even though it is hidden from file_list/file_search/file_grep.
        r = file_read(".backups/a.txt.20240101-000000.bak", CH)
        assert r.success is True
        assert "backup content" in r.output


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
