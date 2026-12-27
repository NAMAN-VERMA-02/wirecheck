from pathlib import Path

from wirecheck.cli import build_parser

ROOT = Path(__file__).resolve().parents[1]


def load_hooks():
    hooks = []
    current = None
    for raw in (ROOT / ".pre-commit-hooks.yaml").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("- "):
            current = {}
            hooks.append(current)
            line = line[2:].strip()
        key, _, value = line.partition(":")
        current[key.strip()] = value.strip()
    return hooks


def test_manifest_declares_one_python_hook():
    hooks = load_hooks()
    assert len(hooks) == 1
    hook = hooks[0]
    assert hook["id"] == "wirecheck"
    assert hook["name"] == "wirecheck"
    assert hook["language"] == "python"
    assert hook["description"]


def test_hook_checks_the_whole_staged_change_once():
    hook = load_hooks()[0]
    assert hook["entry"] == "wirecheck check --staged"
    assert hook["pass_filenames"] == "false"
    assert hook["always_run"] == "true"
    assert hook["require_serial"] == "true"


def test_hook_entry_is_a_valid_cli_invocation():
    hook = load_hooks()[0]
    argv = hook["entry"].split()
    assert argv[0] == "wirecheck"
    args = build_parser().parse_args(argv[1:])
    assert args.command == "check"
    assert args.staged is True
    assert args.paths == []
