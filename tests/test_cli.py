"""Tests for cli.py — argparse wiring, env-var default, exit codes.

Does not hit Bluetooth. Run with:  uv run pytest tests/test_cli.py -v

Verifies:
- $LUCKJINGLE_PRINTER is used when no `mac` arg is given.
- Explicit `mac` arg overrides the env var.
- Missing mac returns EXIT_BAD_ARG.
- The `print` alias (regression-tested after the earlier crash fix) has the
  same args as `print-text`.
- Each print subcommand has the expected --mode/--force flags.
"""
from __future__ import annotations

import pytest

from luckjingle import protocol
from luckjingle.cli import build_parser, main, matches_printer_name, EXIT_BAD_ARG


# ---------------------------------------------------------------------------
# Env-var default for `mac`
# ---------------------------------------------------------------------------

def test_mac_falls_back_to_env_var(monkeypatch):
    monkeypatch.setenv(protocol.DEFAULT_MAC_ENV, "AA:BB:CC:DD:EE:FF")
    args = build_parser().parse_args(["info"])
    assert args.mac == "AA:BB:CC:DD:EE:FF"


def test_explicit_mac_arg_overrides_env_var(monkeypatch):
    monkeypatch.setenv(protocol.DEFAULT_MAC_ENV, "AA:BB:CC:DD:EE:FF")
    args = build_parser().parse_args(["info", "11:22:33:44:55:66"])
    assert args.mac == "11:22:33:44:55:66"


def test_mac_is_none_when_no_arg_and_no_env_var(monkeypatch):
    monkeypatch.delenv(protocol.DEFAULT_MAC_ENV, raising=False)
    args = build_parser().parse_args(["info"])
    assert args.mac is None


def test_main_returns_bad_arg_when_mac_missing(monkeypatch, capsys):
    monkeypatch.delenv(protocol.DEFAULT_MAC_ENV, raising=False)
    rc = main(["info"])
    assert rc == EXIT_BAD_ARG
    captured = capsys.readouterr()
    assert protocol.DEFAULT_MAC_ENV in captured.err
    # Compare against the lowercased message; "printer mac" both sides.
    assert "printer mac" in captured.err.lower()


def test_main_does_not_require_mac_for_scan(monkeypatch):
    """scan has no mac positional; env-var-or-not, it must not error."""
    monkeypatch.delenv(protocol.DEFAULT_MAC_ENV, raising=False)

    called = {"yes": False}

    async def fake_scan(args):
        called["yes"] = True
        return 0

    # Patch the handler on the parsed args by intercepting asyncio.run.
    import asyncio

    def fake_run(coro):
        # coro is a coroutine from args.handler(args); we don't actually
        # want to await it — we want to assert main() got past the mac check.
        coro.close()
        called["yes"] = True
        return 0

    monkeypatch.setattr(asyncio, "run", fake_run)
    rc = main(["scan", "--duration", "0.01"])
    assert rc == 0
    assert called["yes"]


# ---------------------------------------------------------------------------
# Print alias regression (was crashing per code review)
# ---------------------------------------------------------------------------

def test_print_alias_has_same_args_as_print_text():
    """Earlier bug: `print` subparser omitted --font-size/--bold/--align,
    so cmd_print_text crashed with AttributeError. Verify the fix."""
    a_print = build_parser().parse_args(
        ["print", "AA:BB:CC:DD:EE:FF", "hello",
         "--font-size", "48", "--bold", "--align", "center"])
    a_pt = build_parser().parse_args(
        ["print-text", "AA:BB:CC:DD:EE:FF", "hello",
         "--font-size", "48", "--bold", "--align", "center"])
    assert a_print.font_size == 48
    assert a_print.bold is True
    assert a_print.align == "center"
    # Same handler — `print` really is an alias.
    assert a_print.handler is a_pt.handler


def test_print_alias_has_mode_and_force_flags():
    a = build_parser().parse_args(["print", "AA:BB:CC:DD:EE:FF", "x", "--mode", "tattoo"])
    assert a.mode == "tattoo"
    assert a.force is False


# ---------------------------------------------------------------------------
# Every print subcommand has the common print flags
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "print-text", "print", "print-image", "print-pdf", "print-odt",
    "print-qr", "print-barcode", "print-grid",
])
def test_print_subcommands_have_mode_and_force(cmd):
    args = build_parser().parse_args([cmd, "AA:BB:CC:DD:EE:FF"] + _min_args(cmd))
    assert hasattr(args, "mode")
    assert hasattr(args, "force")
    assert args.mode == "normal"


def _min_args(cmd):
    if cmd in ("print-text", "print"):
        return ["x"]
    if cmd == "print-image":
        return ["some.png"]
    if cmd == "print-pdf":
        return ["some.pdf"]
    if cmd == "print-odt":
        return ["some.odt"]
    if cmd == "print-qr":
        return ["data"]
    if cmd == "print-barcode":
        return ["code128", "data"]
    if cmd == "print-grid":
        return []
    raise ValueError(cmd)


# ---------------------------------------------------------------------------
# Settings subcommands take int args
# ---------------------------------------------------------------------------

def test_set_density_takes_int():
    args = build_parser().parse_args(["set-density", "AA:BB:CC:DD:EE:FF", "2"])
    assert args.level == 2


def test_set_shuttime_takes_int():
    args = build_parser().parse_args(["set-shuttime", "AA:BB:CC:DD:EE:FF", "30"])
    assert args.minutes == 30


# ---------------------------------------------------------------------------
# Print mode presets are exactly the documented set
# ---------------------------------------------------------------------------

def test_mode_choices_match_enum():
    args = build_parser().parse_args(
        ["print-text", "AA:BB:CC:DD:EE:FF", "x", "--mode", "water-transfer"])
    assert args.mode == "water-transfer"


def test_unknown_mode_is_rejected(capsys):
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            ["print-text", "AA:BB:CC:DD:EE:FF", "x", "--mode", "bogus"])


# ---------------------------------------------------------------------------
# print-text / print : stdin via "-"
# ---------------------------------------------------------------------------

def test_resolve_text_arg_returns_literal_when_not_dash():
    from luckjingle.cli import _resolve_text_arg
    assert _resolve_text_arg("hello") == "hello"
    assert _resolve_text_arg("multi\nline\nstring") == "multi\nline\nstring"


def test_resolve_text_arg_reads_stdin_on_dash(monkeypatch):
    import io
    from luckjingle.cli import _resolve_text_arg
    monkeypatch.setattr("sys.stdin", io.StringIO("piped content\nsecond line"))
    assert _resolve_text_arg("-") == "piped content\nsecond line"


def test_resolve_text_arg_empty_stdin_returns_empty(monkeypatch):
    import io
    from luckjingle.cli import _resolve_text_arg
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert _resolve_text_arg("-") == ""


def test_print_text_dash_arg_rejects_empty_stdin(monkeypatch, capsys):
    """`print MAC -` with empty stdin should exit EXIT_BAD_ARG, not crash."""
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    monkeypatch.setenv(protocol.DEFAULT_MAC_ENV, "AA:BB:CC:DD:EE:FF")

    # Short-circuit the BLE step by patching Printer to a no-op stub.
    import luckjingle.cli as cli_mod

    class _StubPrinter:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def print_text(self, *a, **kw): return None
    monkeypatch.setattr(cli_mod, "Printer", _StubPrinter)

    rc = main(["print", "-", ])
    assert rc == EXIT_BAD_ARG
    err = capsys.readouterr().err
    assert "no text to print" in err.lower()


def test_print_text_dash_arg_passes_stdin_to_printer(monkeypatch, capsys):
    """`echo foo | print MAC -` should reach Printer.print_text with the piped body."""
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO("from stdin"))
    monkeypatch.setenv(protocol.DEFAULT_MAC_ENV, "AA:BB:CC:DD:EE:FF")

    captured: dict = {}

    import luckjingle.cli as cli_mod

    class _CapturingPrinter:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def print_text(self, text, **kw):
            captured["text"] = text
            return None
    monkeypatch.setattr(cli_mod, "Printer", _CapturingPrinter)

    rc = main(["print", "-"])
    assert rc == 0
    assert captured.get("text") == "from stdin"


# ---------------------------------------------------------------------------
# --help hygiene: every argument of every subcommand carries help text
# ---------------------------------------------------------------------------

def test_every_argument_has_help_text():
    import argparse
    parser = build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    for name, sp in sub.choices.items():
        for action in sp._actions:
            assert action.help, f"'{name}' argument '{action.dest}' has no help text"


# ---------------------------------------------------------------------------
# scan: friendly-name matching (PROTOCOL.md §4)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "DP_D1_BC3B",     # verified hardware
    "LJ-D1",          # hyphen variant per PROTOCOL.md §4
    "GT-01",          # hyphen variant per PROTOCOL.md §4
    "LuckJingle-X",
    "AiYin-2",
    "lj_old",
])
def test_matches_printer_name_documented_prefixes(name):
    assert matches_printer_name(name)


@pytest.mark.parametrize("name", ["iPhone", "JBL Flip", "MX Master 3", ""])
def test_matches_printer_name_rejects_unrelated_devices(name):
    assert not matches_printer_name(name)


# ---------------------------------------------------------------------------
# completions subcommand
# ---------------------------------------------------------------------------

def test_completions_subcommand_exists():
    args = build_parser().parse_args(["completions"])
    assert args.shell is None  # auto-detect by default
    args = build_parser().parse_args(["completions", "--shell", "bash"])
    assert args.shell == "bash"


def test_completions_unknown_shell_rejected():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["completions", "--shell", "fish"])


def test_completions_bash_prints_complete_F(capsys):
    rc = main(["completions", "--shell", "bash"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "complete -F _luckjingle_print" in out
    assert "_init_completion" in out or "COMP_WORDS" in out  # bash idiom
    assert "print-odt" in out


def test_completions_bash_registers_canonical_command_names(capsys):
    """Regression: after the uv migration, the console-script entry is
    `luckjingle-print` (hyphen), not the legacy `luckjingle_print.py` /
    `luckjingle_print` forms. The completion script MUST register against
    the actual installed binary names or Tab completion silently does nothing.
    """
    rc = main(["completions", "--shell", "bash"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "complete -F _luckjingle_print luckjingle-print" in out
    assert "complete -F _luckjingle_print ljprint" in out
    # No reference to the deleted entry-point script.
    assert "luckjingle_print.py" not in out


def test_completions_zsh_prints_compdef(capsys):
    rc = main(["completions", "--shell", "zsh"])
    assert rc == 0
    out = capsys.readouterr().out
    assert out.startswith("#compdef ")
    assert "_describe" in out  # zsh idiom
    assert "print-odt" in out


def test_completions_zsh_registers_canonical_command_names(capsys):
    """Same regression as the bash case: `#compdef` line must list the
    actual installed binary names."""
    rc = main(["completions", "--shell", "zsh"])
    assert rc == 0
    out = capsys.readouterr().out
    first_line = out.splitlines()[0]
    assert "luckjingle-print" in first_line
    assert "ljprint" in first_line


def test_completions_uses_shell_env_when_no_flag(capsys, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/zsh")
    rc = main(["completions"])
    assert rc == 0
    out = capsys.readouterr().out
    assert out.startswith("#compdef ")


def test_completions_errors_when_shell_undetectable(capsys, monkeypatch):
    monkeypatch.delenv("SHELL", raising=False)
    rc = main(["completions"])
    assert rc == EXIT_BAD_ARG
    err = capsys.readouterr().err
    assert "shell" in err.lower()


@pytest.mark.parametrize("cmd,fname", [
    ("print-image", "photo.png"),
    ("print-pdf", "doc.pdf"),
    ("print-odt", "note.odt"),
])
def test_completions_bash_suggests_files_for_all_file_commands(tmp_path, cmd, fname):
    """Bash completion suggests filenames after print-image/print-pdf/print-odt
    at pos 0 (with or without $LUCKJINGLE_PRINTER) and at pos 1 after a MAC."""
    import shutil
    import subprocess
    from pathlib import Path

    if not shutil.which("bash"):
        pytest.skip("bash not installed")
    (tmp_path / fname).write_text("x")
    stem = fname.split(".")[0]
    script = Path(__file__).resolve().parent.parent / "src/luckjingle/completions/luckjingle_print.bash"

    for env_setup in ("export LUCKJINGLE_PRINTER=AA:BB:CC:DD:EE:FF", "unset LUCKJINGLE_PRINTER"):
        res_pos0 = subprocess.run(
            [
                "bash", "-c",
                f'source "{script}"; {env_setup}; '
                f'COMP_WORDS=(ljprint {cmd} {stem}); COMP_CWORD=2; _luckjingle_print; '
                'printf "%s\\n" "${COMPREPLY[@]}"',
            ],
            cwd=tmp_path, capture_output=True, text=True, check=True,
        )
        assert fname in res_pos0.stdout.splitlines()

    res_pos1 = subprocess.run(
        [
            "bash", "-c",
            f'source "{script}"; unset LUCKJINGLE_PRINTER; '
            f'COMP_WORDS=(ljprint {cmd} AA:BB:CC:DD:EE:FF {stem}); COMP_CWORD=3; _luckjingle_print; '
            'printf "%s\\n" "${COMPREPLY[@]}"',
        ],
        cwd=tmp_path, capture_output=True, text=True, check=True,
    )
    assert fname in res_pos1.stdout.splitlines()


def test_completions_zsh_suggests_files_for_all_file_commands(capsys):
    rc = main(["completions", "--shell", "zsh"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "_luckjingle_file_or_mac" in out
    assert ':image file or MAC: _luckjingle_file_or_mac "image file"' in out
    assert ':pdf file or MAC: _luckjingle_file_or_mac "pdf file"' in out
    assert ':odt file or MAC: _luckjingle_file_or_mac "odt file"' in out
    assert "${addr//:/\\\\:}" in out


def test_main_returns_bad_arg_on_value_error(monkeypatch, capsys):
    monkeypatch.setenv(protocol.DEFAULT_MAC_ENV, "AA:BB:CC:DD:EE:FF")
    rc = main(["raw", "not-valid-hex"])
    assert rc == EXIT_BAD_ARG
    assert "error:" in capsys.readouterr().err.lower()


@pytest.mark.parametrize("bad", ["0", "-1", "nan", "inf"])
def test_watch_and_scan_reject_non_positive_timing(bad):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["watch", "AA:BB:CC:DD:EE:FF", "--interval", bad])
    with pytest.raises(SystemExit):
        build_parser().parse_args(["scan", "--duration", bad])


def test_main_reports_filename_for_manual_file_not_found(monkeypatch, capsys):
    import luckjingle.cli as cli_mod
    from luckjingle import rendering

    monkeypatch.setenv(protocol.DEFAULT_MAC_ENV, "AA:BB:CC:DD:EE:FF")

    class _StubPrinter:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def print_pdf(self, path, **kw):
            rendering.pdf_pages_to_images(path)

    monkeypatch.setattr(cli_mod, "Printer", _StubPrinter)
    rc = main(["print-pdf", "/nonexistent/missing.pdf"])
    assert rc == EXIT_BAD_ARG
    err = capsys.readouterr().err
    assert "missing.pdf" in err
    assert "None" not in err


def test_completions_bash_preserves_spaces_and_handles_verbose_flag(tmp_path):
    import shutil
    import subprocess
    from pathlib import Path

    if not shutil.which("bash"):
        pytest.skip("bash not installed")
    (tmp_path / "my file.odt").write_text("x")
    script = Path(__file__).resolve().parent.parent / "src/luckjingle/completions/luckjingle_print.bash"

    res = subprocess.run(
        [
            "bash", "-c",
            f'cur=KEEP; source "{script}"; '
            'COMP_WORDS=(ljprint -v print-odt "my "); COMP_CWORD=3; _luckjingle_print; '
            'printf "CUR=%s\\n" "$cur"; printf "%s\\n" "${COMPREPLY[@]}"',
        ],
        cwd=tmp_path, capture_output=True, text=True, check=True,
    )
    lines = res.stdout.splitlines()
    assert "CUR=KEEP" in lines
    assert "my file.odt" in lines


def test_completions_zsh_source_does_not_error():
    import shutil
    import subprocess
    from pathlib import Path

    if not shutil.which("zsh"):
        pytest.skip("zsh not installed")
    script = Path(__file__).resolve().parent.parent / "src/luckjingle/completions/_luckjingle_print"
    res = subprocess.run(
        ["zsh", "-f", "-c", f'autoload -Uz compinit; compinit -D; source "{script}"'],
        capture_output=True, text=True, check=True,
    )
    assert res.stderr == ""


def test_completions_only_suggest_supported_barcodes():
    import barcode

    for shell in ("bash", "zsh"):
        from importlib import resources
        fname = "luckjingle_print.bash" if shell == "bash" else "_luckjingle_print"
        text = (resources.files("luckjingle") / "completions" / fname).read_text()
        assert "code93" not in text
    for btype in ("code128", "code39", "ean13", "ean8", "ean14", "isbn", "isbn13", "issn", "jan", "upc", "upca", "gs1"):
        assert barcode.get_barcode_class(btype) is not None
