"""The `wirecheck` command line.

Exit codes: 0 no findings at or above --fail-on, 1 findings at or above --fail-on,
2 usage, configuration or internal error. `wirecheck hook ...` always exits 0.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
from dataclasses import replace
from pathlib import Path

from . import __version__
from .model import Severity

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_ERROR = 2
FAIL_ON_CHOICES = ("error", "warning", "info", "never")


class UsageError(Exception):
    pass


def _err(msg: str) -> None:
    print(f"wirecheck: {msg}", file=sys.stderr)


def _root(arg: str | None) -> Path:
    from .hooks import find_repo_root

    p = Path(arg or ".").expanduser()
    if not p.is_dir():
        raise UsageError(f"--root is not a directory: {p}")
    return find_repo_root(p)


def _load_config(root: Path, *, staged: bool = False, warn_unknown: bool = True):
    from .config import load_config

    try:
        return load_config(root, staged=staged, _warn_unknown=warn_unknown)
    except SystemExit as exc:  # load_config reports bad TOML this way
        raise UsageError(str(exc).removeprefix("wirecheck: ")) from exc


def _settings_from_base(root: Path, base: str | None):
    from .config import config_before

    try:
        cfg, changed = config_before(root, base)
    except SystemExit as exc:
        raise UsageError(str(exc).removeprefix("wirecheck: ")) from exc
    if changed:
        print("wirecheck: this change edits wirecheck's own settings; the ones from before are used", file=sys.stderr)
    return cfg


def _use_color(args: argparse.Namespace, stream) -> bool:
    if args.color is not None:
        return args.color
    if os.environ.get("NO_COLOR"):
        return False
    return bool(getattr(stream, "isatty", lambda: False)())


def failed(result, fail_on: str) -> bool:
    if fail_on == "never":
        return False
    threshold = Severity(fail_on)
    return any(Severity(str(f.severity)).rank >= threshold.rank for f in result.findings)


def positive_int(text: str) -> int:
    """argparse type for sizes and budgets: a whole number of at least 1."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a whole number, got {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {value}")
    return value


def resolve_rule(token: str) -> str:
    """Rule id for a rule id or name (case-insensitive); UsageError if unknown."""
    from .config import ALL_RULES

    key = token.strip()
    if key.upper() in ALL_RULES:
        return key.upper()
    by_name = {name.lower(): rule_id for rule_id, name in ALL_RULES.items()}
    rule_id = by_name.get(key.lower())
    if rule_id is None:
        known = ", ".join(sorted(ALL_RULES)) or "none"
        raise UsageError(f"unknown rule {token!r}; known rules: {known}")
    return rule_id


def _rule_set(values: list[str] | None, option: str) -> set[str]:
    """Rule ids from repeated, comma-separated `--select` or `--ignore` values."""
    rules: set[str] = set()
    for value in values or []:
        tokens = [token.strip() for token in value.split(",")]
        if any(not token for token in tokens):
            raise UsageError(f"{option}: expected rule ids or names, got {value!r}")
        rules.update(resolve_rule(token) for token in tokens)
    return rules


def _rule_keys(rules: set[str]) -> set[str]:
    """Rule ids and their names, since project settings accept either."""
    from .config import ALL_RULES

    return rules | {ALL_RULES[rule] for rule in rules if rule in ALL_RULES}


# ------------------------------------------------------------------ commands
def _read_report(arg: str | None) -> str | None:
    """The agent's report from a file, or stdin for `-`."""
    if arg is None:
        return None
    if arg == "-":
        return sys.stdin.buffer.read().decode("utf-8", "replace")
    try:
        return Path(arg).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise UsageError(f"--report: cannot read {arg}: {exc}") from exc


def _parse_outputs(values: list[str] | None, default_format: str) -> list[tuple[str, str, bool]]:
    """`--output` values as (format, path, to_stdout) triples, in the order given.

    A plain path keeps the old meaning: the report in `--format` written to
    that file. `FORMAT=PATH` picks the format for that one output, and
    `FORMAT=-` writes it to standard output, so one check can feed several
    consumers (the GitHub Action needs SARIF, annotations, the log and a
    markdown summary from a single run). A path whose prefix before `=` is
    not a known format stays a plain path, as before.
    """
    from .report import FORMATS

    outputs: list[tuple[str, str, bool]] = []
    seen_files: set[str] = set()
    for value in values or []:
        fmt, sep, path = value.partition("=")
        typed = bool(sep) and fmt in FORMATS
        if not typed:
            fmt, path = default_format, value
        if not path:
            raise UsageError(f"--output: missing file in {value!r}; use FORMAT=FILE or a plain FILE")
        # Only a typed `FORMAT=-` means standard output; a plain `-` still
        # names a file called `-`, as it always has.
        to_stdout = typed and path == "-"
        if not to_stdout:
            key = os.path.normpath(path)
            if key in seen_files:
                raise UsageError(f"--output: {path} is given more than once")
            seen_files.add(key)
        outputs.append((fmt, path, to_stdout))
    return outputs


def cmd_check(args: argparse.Namespace) -> int:
    from . import engine, report

    outputs = _parse_outputs(args.output, args.format)
    root = _root(args.root)
    paths = [Path(p).as_posix() for p in args.paths] or None
    if paths is not None and args.root is None:
        root_path = root.resolve()
        cwd = Path.cwd().resolve()

        for i, arg in enumerate(args.paths):
            requested = Path(arg)
            if requested.is_absolute():
                continue

            current_path = Path(os.path.normpath(cwd / requested))
            root_fallback = Path(os.path.normpath(root_path / requested))
            selected_path = current_path if current_path.exists() else root_fallback

            if selected_path.is_relative_to(root_path):
                paths[i] = selected_path.relative_to(root_path).as_posix()
    if args.staged and args.base:
        raise UsageError("--staged and --base cannot be used together")
    if args.files and (args.staged or args.paths or args.base):
        raise UsageError("--files cannot be combined with --staged, --base or path filters")
    if args.transcript and not Path(args.transcript).is_file():
        raise UsageError(f"--transcript: no such file: {args.transcript}")
    try:
        cfg = (
            _settings_from_base(root, args.base) if args.settings_from_base else _load_config(root, staged=args.staged)
        )
        fail_on = args.fail_on or str(cfg.fail_on)
        select = _rule_set(args.select, "--select")
        ignore = _rule_set(args.ignore, "--ignore")
        if select or ignore:
            known = _rule_keys(select)
            cfg = replace(
                cfg,
                enable=cfg.enable | known,
                disable=(cfg.disable - known) | _rule_keys(ignore),
            )
        selected = select - ignore if args.select is not None else None
        result = engine.run_check(
            root,
            args.base,
            staged=args.staged,
            paths=paths,
            files=args.files or None,
            rules=selected,
            config=cfg,
            use_cache=not args.no_cache,
            report=_read_report(args.report),
            report_path=args.report if args.report != "-" else None,
            transcript=args.transcript,
            include_contracts=False,
        )
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    except Exception as exc:
        if type(exc).__name__ == "GitError":
            raise UsageError(str(exc)) from exc
        raise
    if outputs:
        rendered = [
            (
                path,
                to_stdout,
                report.render(result, fmt, color=fmt == "text" and to_stdout and _use_color(args, sys.stdout)),
            )
            for fmt, path, to_stdout in outputs
        ]
        for path, to_stdout, text in rendered:
            if to_stdout:
                continue
            out = Path(path)
            try:
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(text, encoding="utf-8")
            except OSError as exc:
                raise UsageError(f"--output: cannot write {out}: {exc}") from exc
        stdout_texts = [text for _path, to_stdout, text in rendered if to_stdout]
        for text in stdout_texts:
            sys.stdout.write(text)
        if not stdout_texts:
            print(report.summary_line(result), file=sys.stderr)
    else:
        text = report.render(result, args.format, color=args.format == "text" and _use_color(args, sys.stdout))
        if not (args.quiet and args.format == "text" and not result.findings):
            sys.stdout.write(text)
    return EXIT_FINDINGS if failed(result, fail_on) else EXIT_OK


def cmd_demo(args: argparse.Namespace) -> int:
    from . import demo, gitdiff

    try:
        sys.stdout.write(demo.run(color=_use_color(args, sys.stdout)))
    except (ValueError, gitdiff.GitError) as exc:
        raise UsageError(str(exc)) from exc
    return EXIT_OK


def cmd_context(args: argparse.Namespace) -> int:
    from .repomap import build_context

    root = _root(args.root)
    _load_config(root, warn_unknown=False)
    sys.stdout.write(build_context(root, args.task, budget_tokens=args.budget, changed=args.changed or None))
    return EXIT_OK


def cmd_map(args: argparse.Namespace) -> int:
    from .engine import _missing_paths
    from .repomap import load_contracts, render_map

    root = _root(args.root)
    if args.focus:
        missing = _missing_paths(root.resolve(), args.focus, set())
        if missing:
            raise UsageError("--focus: no such path: " + ", ".join(missing))
    _load_config(root, warn_unknown=False)
    index, _conv, _cfg = load_contracts(root)
    sys.stdout.write(render_map(index, args.task or "", budget_tokens=args.budget, focus=args.focus or None))
    return EXIT_OK


def _co_change_rules(root: Path, limit: int = 20) -> list:
    try:
        from . import history
    except ImportError:
        return []
    try:
        hist = history.mine_history(root)
    except Exception:  # noqa: BLE001 - history is optional context
        return []
    rules = [r for rs in hist.rules.values() for r in rs if r.support >= 3 and r.confidence >= 0.8]
    rules.sort(key=lambda r: (-r.confidence, -r.support, r.antecedent, r.consequent))
    return rules[:limit]


def render_contracts(root: Path, fmt: str = "text") -> str:
    from .conventions import render_markdown
    from .repomap import load_contracts

    _index, conv, cfg = load_contracts(root)
    rules = _co_change_rules(root)
    if fmt == "json":
        data = conv.to_dict()
        data["co_change"] = [
            {
                "antecedent": r.antecedent,
                "consequent": r.consequent,
                "support": r.support,
                "confidence": round(r.confidence, 3),
            }
            for r in rules
        ]
        return json.dumps(data, indent=2) + "\n"
    if fmt == "markdown":
        text = render_markdown(conv, cfg.min_support, cfg.min_confidence)
        if rules:
            text += "\n## Files that change together\n"
            for r in rules:
                text += f"- `{r.antecedent}` -> `{r.consequent}` ({r.confidence:.0%} of {r.support} commits)\n"
        return text
    lines = ["Conventions (value, confidence of support, status):"]
    for c in conv.items.values():
        mark = "enforced" if c.trusted(cfg.min_support, cfg.min_confidence) else "observed"
        lines.append(f"  {c.key:<26} {c.value:<16} {c.confidence:>5.0%} of {c.support:<5} {mark}")
    lines.append("")
    lines.append("Registration hubs:")
    if conv.hubs:
        for h in conv.hubs.values():
            lines.append(f"  {h.package_dir + '/':<30} -> {h.hub_path} ({len(h.registered)}/{len(h.siblings)})")
    else:
        lines.append("  (none found)")
    lines.append("")
    lines.append("Co-change rules (A -> B: when A changes, B usually changes too):")
    if rules:
        for r in rules:
            lines.append(f"  {r.antecedent} -> {r.consequent} ({r.confidence:.0%} of {r.support} commits)")
    else:
        lines.append("  (none found)")
    return "\n".join(lines) + "\n"


def cmd_contracts(args: argparse.Namespace) -> int:
    root = _root(args.root)
    _load_config(root, warn_unknown=False)
    sys.stdout.write(render_contracts(root, args.format))
    return EXIT_OK


def _typescript_skip_note() -> str:
    """The one place a missing optional extra is mentioned, per the design.

    ``wirecheck check`` stays silent on TypeScript and JavaScript files when
    the extra is absent; ``wirecheck explain`` says they were skipped.
    """
    from .tsparse import parser_available

    if parser_available():
        return ""
    return "TypeScript and JavaScript files were skipped: install wirecheck[typescript] to parse them."


# The pages in docs/rules/ are not part of the installed package, so the command links to them.
_RULE_PAGES = "https://github.com/NAMAN-VERMA-02/wirecheck/blob/main/docs/rules"
_RULES_WITHOUT_PAGE = frozenset({"WC601", "WC602"})


def cmd_explain(args: argparse.Namespace) -> int:
    from .report import rule_docs, rule_names

    names = rule_names()
    if not args.rule or args.list_rules:
        from .config import DEFAULT_OFF, DEFAULT_SEVERITY

        width = max(map(len, names.values()), default=4)
        print(f"{'ID':5} {'Name':{width}}  Default severity  Enabled by default")
        for rid, name in sorted(names.items()):
            enabled = "no" if rid in DEFAULT_OFF else "yes"
            print(f"{rid:5} {name:{width}}  {DEFAULT_SEVERITY[rid]:16}  {enabled}")
        note = _typescript_skip_note()
        if note:
            print()
            print(note)
        return EXIT_OK

    docs = rule_docs()
    by_name = {v: k for k, v in names.items()}
    rids = []
    for rule in args.rule:  # resolve them all first, so a typo prints nothing but the error
        key = rule.strip()
        rid = key.upper()
        if rid not in names and rid not in docs:
            rid = by_name.get(key.lower(), rid)
        if rid not in names and rid not in docs:
            known = ", ".join(sorted(names)) or "none"
            raise UsageError(f"unknown rule {rule!r}; known rules: {known}")
        rids.append(rid)
    for i, rid in enumerate(rids):
        if i:
            print()
        title = f"{rid} {names.get(rid, '')}".strip()
        print(title)
        print("-" * len(title))
        print(docs.get(rid, "No detailed explanation is available for this rule yet."))
        if rid in names and rid not in _RULES_WITHOUT_PAGE:
            print(f"{_RULE_PAGES}/{rid}.md")
    note = _typescript_skip_note()
    if note:
        print()
        print(note)
    return EXIT_OK


def cmd_trust(args: argparse.Namespace) -> int:
    from . import trust

    root = trust.log_root()
    if not root.is_dir():
        raise UsageError(f"no Claude Code logs in {root}; use Claude Code for a while, then come back")
    print("wirecheck: reading your Claude Code logs, on this machine only ...", file=sys.stderr)
    stops, sessions, skipped = trust.read_logs(root, args.days)
    waiting = trust.waiting_here(root, _root(None))
    if args.format == "json":
        sys.stdout.write(trust.render_json(stops, sessions, len(waiting), skipped=skipped))
        return EXIT_OK
    try:
        "█✓".encode(sys.stdout.encoding or "ascii")
        fill = "█"
    except UnicodeEncodeError:
        fill = "#"
    sys.stdout.write(trust.render(stops, sessions, waiting, color=_use_color(args, sys.stdout), fill=fill))
    if skipped:
        print(f"  Not counted: {skipped} log{'s' if skipped != 1 else ''} that could not be read.")
    return EXIT_OK


def cmd_trend(args: argparse.Namespace) -> int:
    from . import trend, trust

    root = trust.log_root()
    if not root.is_dir():
        raise UsageError(f"no Claude Code logs in {root}; use Claude Code for a while, then come back")
    print("wirecheck: reading your Claude Code logs, on this machine only ...", file=sys.stderr)
    days, read, skipped = trend.read_logs(root, args.days)
    sys.stdout.write(trend.render(days, read, skipped, color=_use_color(args, sys.stdout)))
    return EXIT_OK


def cmd_statusline(args: argparse.Namespace | None = None) -> int:
    from . import trust

    try:  # a status line must never break the bar it lives in
        data = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace") or "{}")
        line = trust.status_line(data if isinstance(data, dict) else {}, color="NO_COLOR" not in os.environ)
        sys.stdout.buffer.write((line + "\n").encode("utf-8") if line else b"")
    except Exception:  # noqa: BLE001
        if os.environ.get("WIRECHECK_DEBUG"):
            raise
    return EXIT_OK


def cmd_install(args: argparse.Namespace) -> int:
    from .hooks import install_claude, install_cursor, install_gemini, install_git, install_statusline

    root = _root(args.root)
    try:
        if args.target == "claude":
            res = install_claude(root)
        elif args.target == "gemini":
            res = install_gemini(root)
        elif args.target == "cursor":
            res = install_cursor(root)
        elif args.target == "statusline":
            res = install_statusline()
        else:
            res = install_git(root, force=args.force)
    except (ValueError, FileExistsError) as exc:
        raise UsageError(str(exc)) from exc
    return _print_result(res)


def _print_result(res) -> int:
    print(f"wirecheck: {res.message}")
    if res.backup:
        print(f"wirecheck: previous version saved to {res.backup}")
    return EXIT_OK


def cmd_uninstall(args: argparse.Namespace) -> int:
    from .hooks import uninstall_claude, uninstall_cursor, uninstall_gemini, uninstall_git, uninstall_statusline

    root = _root(args.root)
    try:
        if args.target == "claude":
            res = uninstall_claude(root)
        elif args.target == "gemini":
            res = uninstall_gemini(root)
        elif args.target == "cursor":
            res = uninstall_cursor(root)
        elif args.target == "statusline":
            res = uninstall_statusline()
        else:
            res = uninstall_git(root)
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    return _print_result(res)


def cmd_hook(args: argparse.Namespace) -> int:
    from .hooks import run_hook

    return run_hook(args.kind)


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import main as mcp_main

    return mcp_main()


def _escape_unprintable(stream) -> None:
    """Print `\\u0928` for a letter the stream's encoding lacks, instead of failing.

    A pipe on Windows uses a legacy code page such as cp1252. JSON, SARIF, GitLab and JUnit reports are pure ASCII
    already. An error handler that the user chose (`PYTHONIOENCODING=cp1252:replace`) stays.
    """
    if isinstance(stream, io.TextIOWrapper) and stream.errors in ("strict", "surrogateescape"):  # Windows pipes: either
        stream.reconfigure(errors="backslashreplace")


# ------------------------------------------------------------------ parser
def build_parser() -> argparse.ArgumentParser:
    from .report import FORMATS

    p = argparse.ArgumentParser(
        prog="wirecheck",
        description="Hold an AI agent's change to the unwritten contracts of a Python repository.",
    )
    p.add_argument("--version", action="version", version=f"wirecheck {__version__}")
    sub = p.add_subparsers(dest="command", metavar="COMMAND")

    def add_root(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--root", help="repository root (default: the git top level of the current directory)")

    d = sub.add_parser("demo", help="watch a broken change get caught, fixed and checked again")
    d.set_defaults(func=cmd_demo, color=None)

    c = sub.add_parser("check", help="check a change against the project's contracts")
    c.add_argument(
        "paths",
        nargs="*",
        help="paths to check (without --root: current directory first, then repository root; current directory wins; with --root: relative to that root)",
    )
    c.add_argument("--base", help="git revision to compare against (default: HEAD; merge base is used)")
    c.add_argument(
        "--settings-from-base",
        action="store_true",
        help="use wirecheck's settings from before the change, so that the change cannot loosen them (for CI)",
    )
    c.add_argument("--staged", action="store_true", help="check staged changes (for pre-commit)")
    c.add_argument("--files", nargs="+", metavar="FILE", help="no git: treat these files as entirely new")
    c.add_argument("--format", choices=FORMATS, default="text")
    c.add_argument("--quiet", "-q", action="store_true", help="print nothing when there are no findings")
    c.add_argument(
        "--output",
        "-o",
        action="append",
        metavar="[FORMAT=]FILE",
        help="write the report to FILE (repeatable; FORMAT= picks the format for that output, "
        "FORMAT=- writes it to standard output, a plain FILE uses --format)",
    )
    c.add_argument("--fail-on", choices=FAIL_ON_CHOICES, help="lowest severity that fails (default: config)")
    c.add_argument(
        "--select",
        action="append",
        metavar="RULES",
        help="only run these rules (ids or names, comma-separated; repeatable), including rules that are off by default",
    )
    c.add_argument(
        "--ignore",
        action="append",
        metavar="RULES",
        help="do not run these rules (ids or names, comma-separated; repeatable)",
    )
    c.add_argument("--no-cache", action="store_true", help="do not read or write the parse cache")
    c.add_argument(
        "--report", metavar="FILE", help="the agent's summary or PR description (`-` for stdin): check its claims"
    )
    c.add_argument("--transcript", metavar="FILE", help="a Claude Code JSONL transcript: check its final report")
    color = c.add_mutually_exclusive_group()
    color.add_argument("--color", dest="color", action="store_true", default=None)
    color.add_argument("--no-color", dest="color", action="store_false")
    add_root(c)
    c.set_defaults(func=cmd_check)

    x = sub.add_parser("context", help="print the contract card for a task")
    x.add_argument("task", help="what the agent is about to do")
    x.add_argument("--budget", type=positive_int, default=2000, help="approximate size in tokens (default 2000)")
    x.add_argument("--changed", nargs="+", metavar="PATH", help="files the task will touch")
    add_root(x)
    x.set_defaults(func=cmd_context)

    m = sub.add_parser("map", help="print a ranked repository map")
    m.add_argument("--budget", type=positive_int, default=1000, help="approximate size in tokens (default 1000)")
    m.add_argument("--focus", nargs="+", metavar="PATH", help="rank around these files")
    m.add_argument("--task", help="rank around the words of a task")
    add_root(m)
    m.set_defaults(func=cmd_map)

    k = sub.add_parser("contracts", help="print the mined conventions, hubs and co-change rules")
    k.add_argument("--format", choices=("text", "json", "markdown"), default="text")
    add_root(k)
    k.set_defaults(func=cmd_contracts)

    e = sub.add_parser("explain", help="list rules or explain some, e.g. `wirecheck explain WC105 WC201`")
    e.add_argument("rule", nargs="*", help="rule IDs or names (omit to list all rules)")
    e.add_argument("--list", dest="list_rules", action="store_true", help="list all rules and their defaults")
    e.set_defaults(func=cmd_explain)

    t = sub.add_parser("trust", help='can you trust "done"? answered from your Claude Code logs (the default command)')
    t.add_argument("--days", type=positive_int, default=30, help="how far back to look (default 30)")
    t.add_argument("--format", choices=("text", "json"), default="text")
    t.set_defaults(func=cmd_trust, color=None)

    g = sub.add_parser("trend", help="has your agent changed? its habits by week and model, from the same logs")
    g.add_argument(
        "--days",
        type=positive_int,
        default=0,
        help="how far back to look (default: all logs; compares the last 7 days with earlier, so small values leave nothing to compare)",
    )
    g.set_defaults(func=cmd_trend, color=None)

    b = sub.add_parser("statusline", help="run as Claude Code's status line (reads its JSON on stdin)")
    b.set_defaults(func=cmd_statusline)

    i = sub.add_parser("install", help="install the Claude Code, Gemini CLI, Cursor or git hooks, or the status line")
    i.add_argument("target", choices=("claude", "gemini", "cursor", "statusline", "git"))
    i.add_argument("--force", action="store_true", help="git: replace an existing pre-commit hook")
    add_root(i)
    i.set_defaults(func=cmd_install)

    u = sub.add_parser("uninstall", help="remove what `install` wrote")
    u.add_argument("target", choices=("claude", "gemini", "cursor", "statusline", "git"))
    add_root(u)
    u.set_defaults(func=cmd_uninstall)

    h = sub.add_parser("hook", help="run as an agent hook (reads the hook JSON on stdin)")
    h.add_argument(
        "kind",
        choices=(
            "claude-stop",
            "claude-post-tool",
            "gemini-after-agent",
            "gemini-after-tool",
            "cursor-stop",
            "cursor-after-file-edit",
        ),
    )
    h.set_defaults(func=cmd_hook)

    s = sub.add_parser("mcp", help="start the MCP server on stdio")
    s.set_defaults(func=cmd_mcp)
    return p


def main(argv: list[str] | None = None) -> int:
    if (sys.argv[1:] if argv is None else argv) == ["statusline"]:
        return cmd_statusline()  # runs on every update of the status bar, so it skips what the parser loads
    _escape_unprintable(sys.stdout)
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse: --help/--version exit 0, usage errors exit 2
        return int(exc.code or 0) if isinstance(exc.code, int) else EXIT_ERROR
    if not getattr(args, "func", None):
        from .trust import log_root

        if not log_root().is_dir():
            parser.print_help(sys.stderr)
            return EXIT_ERROR
        args = parser.parse_args(["trust"])
    try:
        return args.func(args)
    except UsageError as exc:
        _err(str(exc))
        return EXIT_ERROR
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return EXIT_OK
    except Exception as exc:  # noqa: BLE001
        if os.environ.get("WIRECHECK_DEBUG"):
            raise
        _err(f"internal error: {type(exc).__name__}: {exc} (set WIRECHECK_DEBUG=1 for a traceback)")
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
