"""Jupyter notebooks: reading the cells, and WC101 and WC103 with cell and line."""

import json
import sys

import pytest

from helpers_repo import Repo, findings_for
from wirecheck import cli, hooks, notebook, report

BASE = {
    "pyproject.toml": '[project]\nname = "app"\n',
    "app/__init__.py": "",
    "app/store.py": "def save(x):\n    return x\n",
}
BAD = "from app.store import svae"
GOOD = "from app.store import save"


def code(source, **extra):
    if isinstance(source, str):
        source = source.splitlines(keepends=True)
    return {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source, **extra}


def text(source):
    return {"cell_type": "markdown", "metadata": {}, "source": source}


def nb(*cells, language="python", indent=1):
    meta = {"language_info": {"name": language}} if language else {}
    return json.dumps({"cells": cells, "metadata": meta, "nbformat": 4, "nbformat_minor": 5}, indent=indent) + "\n"


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path).write(BASE).commit()


def wc101(repo, **kwargs):
    return findings_for(repo.check(**kwargs), "WC101")


def test_wc101_names_the_cell_and_the_line(repo):
    source = nb(text("# Title"), code("x = 1\n"), code(f"import app\n{BAD}\nsvae(1)\n"))
    repo.write({"demo.ipynb": source})
    result = repo.check()
    (f,) = result.findings  # and no other rule reads the notebook
    assert (f.rule, f.path, f.cell, f.cell_line) == ("WC101", "demo.ipynb", 3, 2)
    assert BAD in source.splitlines()[f.line - 1]
    assert "`save`" in f.hint
    assert result.files_checked == ["demo.ipynb"]


@pytest.mark.parametrize(
    "cell",
    [
        GOOD,
        f"try:\n    {BAD}\nexcept ImportError:\n    pass",
        f"{BAD}  # wirecheck: ignore[WC101]",
        f"# wirecheck: ignore-file[WC101]\n{BAD}",
        f"%matplotlib inline\n# wirecheck: ignore-file\n{BAD}",
        "from .store import svae",
        "import numpy as np",
        f"%%bash\n{BAD}",
        f"\n%%script python\n{BAD}",
        f"%%capture\n%%bash\n{BAD}",
        f"%%writefile app/new.py\nx = 1\n{BAD}",
        f"!git clone https://example.invalid/app.git\n{BAD}",
        f"%%bash\ncd /tmp && git clone https://example.invalid/app.git\n{BAD}",
        f"print 'Python 2'\n{BAD}",
        f"text = '''\n{BAD}\n'''",
    ],
)
def test_wc101_near_misses_stay_silent(repo, cell):
    repo.write({"demo.ipynb": nb(code(cell))})
    assert repo.rules() == []


def test_a_module_the_notebook_writes_or_clones_may_be_imported_in_another_cell(repo):
    repo.write(
        {
            "a.ipynb": nb(code("%%writefile app/new.py\nx = 1"), code("from app.new import x")),
            "b.ipynb": nb(code("!git clone https://example.invalid/x"), code("from app.new import x")),
            "c.ipynb": nb(code("# git clone https://example.invalid/x"), code("from app.new import x")),
        }
    )
    assert [f.path for f in wc101(repo)] == ["c.ipynb"]


@pytest.mark.parametrize(
    "before",
    [
        "%matplotlib inline",
        "%%time",
        "\n%%capture out",
        "!pip install 'x",
        "!echo it's $(ls",
        "!pip install a \\\n  b \\\n  c",
        "files = !ls -la",
        "here = %pwd",
        "save?",
        "?save",
        "if True:\n    !ls\n    %cd ..",
        "x = (7\n  % 3)\n%time x",
        'x = """\n%d\n!ls\n""" % 3\n!ls',
        "await save(1)",
        "%load_ext a\n%load_ext b\n!c\n!d",
        "x = '\\d'",
        "x = 'a\x0cb\u2028c'",
    ],
)
def test_wc101_after_ipython_syntax(repo, before):
    repo.write({"demo.ipynb": nb(code(f"{before}\n{BAD}"))})
    (f,) = wc101(repo)
    assert (f.cell, f.cell_line) == (1, before.count("\n") + 2)


def test_a_cell_that_does_not_parse_is_skipped_alone(repo):
    cells = [code("x = 1 \\"), code("def f(:"), code("x = (1"), code("'''"), code([]), code(BAD)]
    repo.write({"demo.ipynb": nb(*cells)})
    (f,) = repo.check().findings
    assert (f.cell, f.cell_line) == (6, 1)


# WC103 ---------------------------------------------------------------------------------
IMPORT = "from app import store"
MISSING = "store.svae(1)"


@pytest.mark.parametrize(
    "cells",
    [
        [IMPORT, MISSING],
        [MISSING, IMPORT],  # cells can run in any order
        [IMPORT, IMPORT, MISSING],  # the same thing twice
        ["import app.store as store", "import numpy as np\nother = store.save(1)", MISSING],
        [IMPORT, "%matplotlib inline\n!ls", MISSING],
        [IMPORT, "data.store = 1\nf(store=2)", MISSING],  # neither binds the name
        [IMPORT, "def show(store):\n    return store.x", MISSING],  # another `store`, only in there
        [IMPORT, "[store.x for store in stores]", MISSING],
        [IMPORT, "store?", "?store", "store.save?", MISSING],
        [IMPORT, "!ls store\n%timeit store.save(1)", MISSING],
        [IMPORT, "%%bash\nls store", MISSING],
        [IMPORT, "get_ipython().run_line_magic('matplotlib', 'inline')", MISSING],
        ["import importlib", IMPORT, "importlib.reload(store)", MISSING],
    ],
)
def test_wc103_reads_names_from_the_whole_notebook(repo, cells):
    repo.write({"demo.ipynb": nb(*map(code, cells))})
    (f,) = repo.check().findings
    assert (f.rule, f.cell, f.cell_line) == ("WC103", cells.index(MISSING) + 1, 1)
    assert "`save`" in f.hint


@pytest.mark.parametrize(
    "cells",
    [
        [IMPORT, "store.save(1)"],
        [IMPORT, MISSING, "store = open('x')"],
        [IMPORT, "import store", MISSING],
        [IMPORT, "from .other import store", MISSING],
        [IMPORT, f"def show(store):\n    {MISSING}"],
        [IMPORT, f"for store in stores:\n    {MISSING}"],
        [IMPORT, f"with connect() as store:\n    {MISSING}"],
        [IMPORT, f"[{MISSING} for store in stores]"],
        [IMPORT, "class store:\n    pass", MISSING],
        [IMPORT, f"try:\n    f()\nexcept OSError as store:\n    {MISSING}"],
        [IMPORT, "match x:\n    case {**store}:\n        pass", MISSING],
        [IMPORT, "match x:\n    case [*store]:\n        pass", MISSING],
        [f"try:\n    {IMPORT}\nexcept ImportError:\n    store = None", MISSING],
        [IMPORT, "from numpy import *", MISSING],
        [IMPORT, "%run setup.py", MISSING],
        [IMPORT, "store = !ls", MISSING],
        [IMPORT, "%%capture store\nx = 1", MISSING],
        [IMPORT, "%%bash --out store\nls", MISSING],
        [IMPORT, "print 'Python 2'\nstore = 1", MISSING],
        [IMPORT, "%time store = connect()", MISSING],
        [IMPORT, "%load setup.py", MISSING],
        [IMPORT, "%store -r", MISSING],
        [IMPORT, "%store -r store", MISSING],
        [IMPORT, "get_ipython().run_line_magic('run', 'setup.py')", MISSING],
        [IMPORT, "exec(open('setup.py').read())", MISSING],
        [IMPORT, "globals()['store'] = connect()", MISSING],
        [IMPORT, "def connect():\n    global store\n    store = 1", MISSING],
        [IMPORT, "def f():\n    from other import store\n    return store.zip"],
        [IMPORT, "del store", MISSING],
        [IMPORT, "if (store := connect()):\n    pass", MISSING],
        [IMPORT, "store.svae = store.save", MISSING],
        [IMPORT, "setattr(store, 'svae', store.save)", MISSING],
        [IMPORT, f"if hasattr(store, 'svae'):\n    {MISSING}"],
        [IMPORT, "ok = hasattr(store, 'svae')", f"if ok:\n    {MISSING}"],
        [IMPORT, f"try:\n    {MISSING}\nexcept AttributeError:\n    pass"],
        [IMPORT, f"{MISSING}  # wirecheck: ignore[WC103]"],
        ["store = connect()", MISSING],
    ],
)
def test_wc103_stays_silent_when_the_name_may_mean_something_else(repo, cells):
    repo.write({"demo.ipynb": nb(*map(code, cells))})
    assert findings_for(repo.check(), "WC103") == []


@pytest.mark.parametrize("folder", ["notebooks", "my-notebooks"])  # the second is no package name
def test_wc103_silent_for_a_file_next_to_the_notebook(repo, folder):
    repo.write({"helper.py": "def other():\n    pass\n", f"{folder}/helper.py": "def nice():\n    pass\n"}).commit()
    repo.write({f"{folder}/demo.ipynb": nb(code("import helper\nhelper.nice()\nhelper.nope()"))})
    (f,) = repo.check().findings
    assert (f.rule, f.cell_line) == ("WC103", 3)


@pytest.mark.parametrize(
    ("cells", "count"),
    [
        (["import app.store", "app.store.svae(1)"], 1),
        (["import app.store", "app.store.save(1)"], 0),
        (["import app.store", "app.store.svae(1)", "app = connect()"], 0),
        (["import app.store", "%run setup.py", "app.store.svae(1)"], 0),
    ],
)
def test_wc103_after_a_dotted_import(repo, cells, count):
    repo.write({"demo.ipynb": nb(*map(code, cells))})
    found = findings_for(repo.check(), "WC103")
    assert [(f.cell, f.message) for f in found] == [(2, "`app.store.svae`: module `app.store` has no `svae`")] * count


def test_wc103_silent_for_a_class_named_like_its_file(repo):
    net = "class Net:\n    def make():\n        pass\n"
    repo.write({"app/__init__.py": "from .Net import Net\n", "app/Net.py": net}).commit()
    repo.write({"demo.ipynb": nb(code("from app import Net\nNet.make()"))})
    assert repo.rules() == []


def test_wc103_reports_only_added_lines(repo):
    repo.write({"demo.ipynb": nb(code(IMPORT), code(MISSING))}).commit()
    repo.write({"demo.ipynb": nb(code(IMPORT), code(MISSING), code("store.laod()"))})
    (f,) = findings_for(repo.check(), "WC103")
    assert f.cell == 3 and "`laod`" in f.message


# Only what the change added ----------------------------------------------------------
def test_only_added_lines_are_reported(repo):
    repo.write({"demo.ipynb": nb(code(BAD))}).commit()
    # The old last line gets "\n" and a comma, and the outputs change: for git its JSON line is new.
    repo.write({"demo.ipynb": nb(text("new"), code(f"{BAD}\nx = 1", execution_count=3))})
    assert repo.rules() == []
    repo.write({"demo.ipynb": nb(code(BAD), code("from app.store import laod"))})
    (f,) = wc101(repo)
    assert (f.cell, f.cell_line) == (2, 1) and "`laod`" in f.message


@pytest.mark.parametrize("indent", [1, None])
def test_source_as_one_string(repo, indent):
    repo.write({"demo.ipynb": nb(code([]) | {"source": f"{BAD}\n"}, indent=indent)}).commit()
    source = nb(code([]) | {"source": f"{BAD}\nx = 1\n\nfrom app.store import laod\n"}, indent=indent)
    repo.write({"demo.ipynb": source})
    (f,) = wc101(repo)
    assert (f.cell, f.cell_line) == (1, 4) and "`laod`" in f.message
    assert "laod" in source.splitlines()[f.line - 1]


def test_two_findings_on_one_json_line(repo):
    ignored = "import app.nope  # wirecheck: ignore"
    repo.write({"demo.ipynb": nb(code([]) | {"source": f"{BAD}\n{ignored}\n{BAD}"})})
    found = wc101(repo)
    assert [f.cell_line for f in found] == [1, 3] and len({f.line for f in found}) == 1


def test_filter_that_strips_outputs(repo):
    """With nbstripout, git counts the lines of the stripped file, not of the one on disk."""
    strip = repo.root / ".git" / "strip.py"
    strip.write_text(
        "import json, sys\n"
        "d = json.load(sys.stdin)\n"
        "for c in d['cells']: c['outputs'] = []\n"
        "print(json.dumps(d, indent=1))\n"
    )
    repo.git("config", "filter.strip.clean", f'"{sys.executable}" "{strip.as_posix()}"'.replace("\\", "/"))
    repo.write({".gitattributes": "*.ipynb filter=strip\n", "demo.ipynb": nb(code("x = 1"))}).commit()
    plot = [{"output_type": "stream", "name": "stdout", "text": [f"{i}\n" for i in range(50)]}]
    source = nb(code("x = 1", outputs=plot), code(BAD))
    repo.write({"demo.ipynb": source})
    (f,) = wc101(repo)
    assert f.cell == 2 and BAD in source.splitlines()[f.line - 1]


def test_staged_reads_the_index(repo):
    repo.write({"demo.ipynb": nb(code("x = 1"))}).commit()
    repo.write({"demo.ipynb": nb(code("x = 1"), code(BAD))})
    assert wc101(repo, staged=True) == []
    repo.git("add", "-A")
    repo.write({"demo.ipynb": nb(code("x = 1"))})
    assert [f.cell for f in wc101(repo, staged=True)] == [2]


def test_renamed_and_deleted_notebooks(repo):
    cells = [code(f"x = {i}") for i in range(20)]
    repo.write({"a.ipynb": nb(code(BAD), *cells), "b.ipynb": nb(code(GOOD))}).commit()
    (repo.root / "a.ipynb").rename(repo.root / "c.ipynb")
    repo.delete("b.ipynb")
    repo.git("add", "-A")
    assert repo.rules() == []


def test_module_turned_into_a_notebook_counts_as_deleted(repo):
    body = "".join(f'"line {i}": {i},\n' for i in range(50))
    repo.write({"app/tool.py": f"x = {{\n{body}}}\n", "app/main.py": "import app.tool\n\nprint(app.tool)\n"}).commit()
    (repo.root / "app/tool.py").rename(repo.root / "app/tool.ipynb")
    repo.git("add", "-A")
    assert repo.git("diff", "--cached", "-M", "--name-status").startswith("R")
    assert "WC203" in repo.rules()


def test_files_paths_and_no_git(repo, tmp_path_factory):
    repo.write({"demo.ipynb": nb(code(BAD)), "other.ipynb": nb(code(BAD))})
    assert [f.path for f in wc101(repo, files=["demo.ipynb"])] == ["demo.ipynb"]
    assert [f.path for f in wc101(repo, paths=["demo.ipynb"])] == ["demo.ipynb"]
    plain = Repo(tmp_path_factory.mktemp("plain") / "p").write({**BASE, "demo.ipynb": nb(code(BAD))})
    assert len(wc101(plain)) == 1


def test_checkpoints_and_test_data_are_left_out(repo):
    bad = nb(code(BAD))
    repo.write({".ipynb_checkpoints/demo.ipynb": bad, "n/.ipynb_checkpoints/a.ipynb": bad, "tests/data/a.ipynb": bad})
    assert repo.rules() == []


# Reading the file ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "source",
    [
        "",
        "not json",
        "[]",
        "null",
        "[" * 100_000,
        '{"cells": 3}',
        '{"cells": [1, null, {}, {"cell_type": "code"}, {"cell_type": "code", "source": [1]}]}',
        '{"nbformat": 3, "worksheets": []}',
        nb(code(BAD), language="R"),
        nb(code("x = '\ud800'"), code("\0")),
    ],
)
def test_odd_files_stay_silent(repo, source):
    repo.write({"demo.ipynb": source})
    assert repo.rules() == []


def test_a_notebook_without_a_language_is_python(repo):
    repo.write({"demo.ipynb": nb(code(BAD), language=None)})
    assert len(wc101(repo)) == 1


def test_cells_keep_the_line_of_the_file():
    source = '\n{ "metadata": {}, "cells" : [\n {"source": ["a\\r\\n", "b",\n "c\\n",\n "\\n", "d"], "cell_type": "code"}]\n}'
    ((*rows,),) = notebook.read_cells(source)
    assert [(r.cell, r.line, r.file_line, r.text) for r in rows] == [
        (1, 1, 3, "a"),
        (1, 2, 3, "bc"),
        (1, 3, 5, ""),
        (1, 4, 5, "d"),
    ]


# What people and agents see --------------------------------------------------------------
@pytest.mark.parametrize("fmt", report.FORMATS)
def test_every_format_shows_cell_and_line(repo, fmt):
    repo.write({"demo.ipynb": nb(code("x = 1"), code(BAD))})
    out = report.render(repo.check(), fmt)
    if fmt == "json":
        (found,) = json.loads(out)["findings"]
        assert (found["cell"], found["cell_line"]) == (2, 1)
    else:
        assert "cell 2, line 1: `svae`" in out


def test_json_of_a_python_file_has_no_cell(repo):
    repo.write({"app/api.py": f"{BAD}\n\nsvae(1)\n"})
    (f,) = wc101(repo)
    assert "cell" not in f.to_dict() and f.located_message == f.message


def test_moving_a_cell_keeps_the_gitlab_fingerprint(repo):
    prints = []
    for cells in ([code(BAD)], [text("new"), code(BAD)]):
        repo.write({"demo.ipynb": nb(*cells)})
        prints.append(json.loads(report.render(repo.check(), "gitlab"))[0]["fingerprint"])
    assert prints[0] == prints[1]


def test_claude_hook_after_notebook_edit(repo):
    repo.write({"demo.ipynb": nb(code(BAD))})
    payload = {
        "cwd": str(repo.root),
        "session_id": "s",
        "tool_name": "NotebookEdit",
        "tool_input": {"notebook_path": str(repo.root / "demo.ipynb"), "new_source": BAD},
    }
    out = hooks.claude_post_tool(payload)
    assert out["decision"] == "block" and "cell 1, line 1" in out["reason"]


def test_command_line(repo, monkeypatch, capsys):
    repo.write({"demo.ipynb": nb(code(BAD))})
    monkeypatch.chdir(repo.root)
    assert cli.main(["check"]) == 1
    assert "cell 1, line 1" in capsys.readouterr().out


# WC203: names and modules that the change removes ------------------------------------
STORE = BASE["app/store.py"]
TWO = STORE + "\n\ndef load():\n    return 1\n"


def wc203(repo, **kwargs):
    return [(f.path, f.cell, f.cell_line) for f in findings_for(repo.check(**kwargs), "WC203")]


@pytest.fixture
def two(repo):
    """`app.store` with `save` and `load`; the tests remove `load`."""
    return repo.write({"app/store.py": TWO}).commit()


def test_wc203_old_notebook_imports_a_removed_name(two):
    two.write({"old/a.ipynb": nb(text("# Title"), code("x = 1\nfrom app.store import save, load\nload()"))}).commit()
    two.write({"app/store.py": STORE})
    (f,) = findings_for(two.check(), "WC203")
    assert (f.path, f.cell, f.cell_line, f.severity.value) == ("old/a.ipynb", 2, 2, "warning")
    assert f.message == "uses `app.store.load`, which this change removes"


@pytest.mark.parametrize(
    ("line", "count"),
    [("import app.store", 1), ("from app import store", 1), ("from app.store import load", 1), ("import app", 0)],
)
def test_wc203_old_notebook_imports_a_deleted_module(two, line, count):
    two.write({"a.ipynb": nb(code(line))}).commit()
    two.delete("app/store.py")
    assert wc203(two) == [("a.ipynb", 1, 1)] * count


@pytest.mark.parametrize(
    "cells",
    [
        ["from app.store import save"],
        ["from other.store import load"],
        ["# from app.store import load"],
        ["from app.store import load  # wirecheck: ignore[WC203]"],
        ["try:\n    from app.store import load\nexcept ImportError:\n    load = None"],
        ["%%bash\nfrom app.store import load"],
        ["%%writefile app/store.py\ndef load(): ...", "from app.store import load"],
        ["!git clone https://example.invalid/x", "from app.store import load"],
    ],
)
def test_wc203_silent_in_notebooks(two, cells):
    two.write({"a.ipynb": nb(*map(code, cells))}).commit()
    two.write({"app/store.py": STORE})
    assert wc203(two) == []


@pytest.mark.parametrize(
    "line", ["from app.new import load", "from app.new import load as load", "from app.new import *"]
)
def test_wc203_silent_when_the_old_module_still_imports_the_name(two, line):
    two.write({"a.ipynb": nb(code("from app.store import load"))}).commit()
    two.write({"app/new.py": "def load():\n    return 1\n", "app/store.py": f"{line}\n\n{STORE}"})
    assert wc203(two) == []


def test_wc203_silent_for_other_languages_and_broken_notebooks(two):
    two.write(
        {"a.ipynb": nb(code("from app.store import load"), language="julia"), "b.ipynb": "app.store load"}
    ).commit()
    two.write({"app/store.py": STORE})
    assert wc203(two) == []


@pytest.mark.parametrize("folder", ["notebooks", "my-notebooks"])
def test_wc203_silent_for_a_module_next_to_the_notebook(repo, folder):
    helper = "def nice():\n    pass\n"
    cells = nb(code("from helper import nice"))
    repo.write({"helper.py": helper, f"{folder}/helper.py": helper, f"{folder}/a.ipynb": cells}).commit()
    repo.delete("helper.py")
    assert wc203(repo) == []


def test_wc203_silent_for_a_removed_copy_of_a_dependency(repo):
    project = '[project]\nname = "app"\ndependencies = ["six"]\n'
    repo.write({"pyproject.toml": project, "six.py": "PY3 = True\n", "a.ipynb": nb(code("import six"))}).commit()
    repo.delete("six.py")
    assert wc203(repo) == []


def test_wc203_in_a_changed_notebook(two):
    old = code("from app.store import load")
    two.write({"a.ipynb": nb(old)}).commit()
    two.write({"app/store.py": STORE, "a.ipynb": nb(old, code("from app.store import load"))})
    # The old cell breaks through the change. The new one is a wrong import, which WC101 reports.
    assert wc203(two) == [("a.ipynb", 1, 1)]
    assert [f.cell for f in wc101(two)] == [2]


def test_wc203_finds_escaped_names(two):
    two.write({"app/store.py": TWO + "\n\ndef größe():\n    pass\n"})
    two.write({"a.ipynb": nb(code("from app.store import größe"))}).commit()
    assert "größe" not in (two.root / "a.ipynb").read_text(encoding="utf-8")
    two.write({"app/store.py": TWO})
    assert wc203(two) == [("a.ipynb", 1, 1)]


def test_wc203_reads_notebooks_from_the_index(two):
    two.write({"a.ipynb": nb(code("from app.store import load"))}).commit()
    two.write({"app/store.py": STORE}).git("add", "-A")
    two.write({"a.ipynb": nb(code("x = 1"))})
    assert wc203(two, staged=True) == [("a.ipynb", 1, 1)]


def test_other_notebooks_are_read_only_when_a_name_is_removed(two, monkeypatch):
    two.write({"a.ipynb": nb(code("from app.store import load")), "b.ipynb": nb(code("import json"))}).commit()
    read = []
    real = notebook.load
    monkeypatch.setattr(notebook, "load", lambda text, path, base=None: read.append(path) or real(text, path, base))
    two.write({"app/store.py": TWO + "\n\nX = 1\n"})
    assert wc203(two) == [] and read == []
    two.write({"app/store.py": STORE})
    assert wc203(two) == [("a.ipynb", 1, 1)] and read == ["a.ipynb"]
