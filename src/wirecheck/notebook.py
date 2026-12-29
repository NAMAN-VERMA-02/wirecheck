"""Jupyter notebooks: their code cells as one Python module, with the way back to cell and line.

The cells are joined into one source, so the parser and the rules see an ordinary module. Every line of it
remembers its cell, its line in that cell, and the line of the `.ipynb` file it stands on. Whatever is not plain
Python (magics, shell commands, cells in another language, cells that do not parse) becomes blank lines.
"""

from __future__ import annotations

import ast
import bisect
import difflib
import json
import re
import warnings
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from .model import Module
from .pyparse import parse_module

# Cell magics that run the rest of the cell as Python in the notebook itself. After any other one, such as
# `%%bash` or `%%writefile`, the cell is not code of this notebook.
_PYTHON_CELL_MAGICS = {"capture", "prun", "time", "timeit"}
_CELL_MAGIC_RE = re.compile(r"%%(\w*)")
_MAGIC_RE = re.compile(r"(\s*)(?:[%!?].*|\S.*\?\s*)")  # `%cd x`, `!ls`, `?obj`, `obj?`
_MAGIC_VALUE_RE = re.compile(r"([^=]+=\s*)[%!].*")  # `files = !ls`
# The notebook writes a module or fetches another project, so its imports may find code that is not in this one.
_BRINGS_CODE_RE = re.compile(r"^[ \t]*%%(?:writefile|file)\b.*\.py\b|^[^#\n]*\bgit\s+clone\b", re.M)
# These can bind names that no line of the notebook shows.
_BRINGS_NAMES_RE = re.compile(
    r"^\s*%(?:run|pylab|load|loadpy|macro|recall|rep|rerun)\b|^\s*%store\s+-r\s*$|"
    r"\brun_line_magic\(\s*['\"](?:run|pylab|store)\b|\bmagic\(\s*['\"]%?(?:run|pylab|store)\b",
    re.M,
)
# Lines without Python that bind nothing: `!ls`, `obj?`, `%timeit f()`; and cells in another language, whose first
# line may still name a variable for the output.
_BINDS_NOTHING_RE = re.compile(r"\s*(?:[!?].*|%timeit\b.*|[^=]*\?\s*)")
_OTHER_LANGUAGE_RE = re.compile(
    r"%%(?:!|(?:bash|sh|script|html|HTML|javascript|js|latex|markdown|svg|SVG|perl|ruby)\b)"
)
_WORD_RE = re.compile(r"[^\W\d]\w*")
_ROW_RE = re.compile(r"[^\n]*\n|[^\n]+")
_SPACE_RE = re.compile(r"[ \t\n\r]*")
_decode = json.JSONDecoder().raw_decode


@dataclass(frozen=True)
class CodeLine:
    cell: int  # position among all cells, from 1, as editors count them
    line: int  # line in the cell, from 1
    file_line: int  # line in the .ipynb file; a `source` that is one string has the same for all its lines
    text: str


@dataclass
class Notebook:
    module: Module  # its line numbers count the joined code: line n is `lines[n - 1]`
    lines: list[CodeLine]
    new_lines: set[int] = field(default_factory=set)  # line numbers of the joined code that the change added
    unsure_names: set[str] = field(default_factory=set)  # may stand for different things, depending on the cell order
    any_name_unsure: bool = False  # `import *`, `%run` or `exec()` may bind every name

    def is_sure(self, name: str) -> bool:
        """Whether an imported name can only mean that import, in whatever order the cells run."""
        return not self.any_name_unsure and name not in self.unsure_names


# --------------------------------------------------------------------- JSON
def _skip_space(text: str, pos: int) -> int:
    return _SPACE_RE.match(text, pos).end()


def _members(text: str, pos: int) -> Iterator[tuple[Any, Any, int]]:
    """(key, value, position of the value) for the object or array at `pos` in valid JSON."""
    is_object = text[pos] == "{"
    pos = _skip_space(text, pos + 1)
    while text[pos] not in "]}":
        key = None
        if is_object:
            key, pos = _decode(text, pos)
            pos = _skip_space(text, _skip_space(text, pos) + 1)  # the colon
        value, end = _decode(text, pos)
        yield key, value, pos
        pos = _skip_space(text, end)
        if text[pos] == ",":
            pos = _skip_space(text, pos + 1)


def _is_python(data: dict) -> bool:
    """The kernel's language; a notebook that does not say is taken for Python."""
    meta = data.get("metadata")
    for key, name in (("language_info", "name"), ("kernelspec", "language")):
        info = meta.get(key) if isinstance(meta, dict) else None
        language = info.get(name) if isinstance(info, dict) else None
        if isinstance(language, str) and language:
            return language.lower() in ("python", "ipython")
    return True


def read_cells(text: str) -> list[list[CodeLine]]:
    """The code cells of a notebook, or nothing when the file is not a Python notebook (nbformat 4)."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return []
    if not isinstance(data, dict) or not isinstance(data.get("cells"), list) or not _is_python(data):
        return []
    # `json` does not tell positions, so walk down to the source strings once more.
    newlines = [m.start() for m in re.finditer("\n", text)]
    cells_at = {key: pos for key, _, pos in _members(text, _skip_space(text, 0))}["cells"]
    out = []
    for number, (_, cell, cell_at) in enumerate(_members(text, cells_at), 1):
        if not isinstance(cell, dict) or cell.get("cell_type") != "code":
            continue
        source = cell.get("source")
        source_at = {key: pos for key, _, pos in _members(text, cell_at)}.get("source", 0)
        if isinstance(source, str):
            parts = [(source, source_at)]
        elif isinstance(source, list) and all(isinstance(s, str) for s in source):
            parts = [(value, pos) for _, value, pos in _members(text, source_at)]
        else:
            continue
        rows: list[tuple[str, int]] = []
        unfinished = False  # the last row goes on in the next string
        for value, pos in parts:
            file_line = bisect.bisect_left(newlines, pos) + 1
            for piece in _ROW_RE.findall(value.replace("\r\n", "\n").replace("\r", "\n")):
                if unfinished:
                    rows[-1] = (rows[-1][0] + piece, rows[-1][1])
                else:
                    rows.append((piece, file_line))
                unfinished = not piece.endswith("\n")
        out.append([CodeLine(number, i, at, piece.rstrip("\n")) for i, (piece, at) in enumerate(rows, 1)])
    return out


# ------------------------------------------------------------------- Python
def _plain_python(cell: list[CodeLine]) -> list[str]:
    """The lines of a cell without IPython syntax. All are blank when the cell is not Python."""
    lines = [row.text for row in cell]
    blank = [""] * len(lines)
    for text in filter(str.strip, lines):
        magic = _CELL_MAGIC_RE.match(text)
        if magic is None:
            break
        if magic[1] not in _PYTHON_CELL_MAGICS:
            return blank
    while True:
        try:
            ast.parse("\n".join(lines))
            return lines
        except SyntaxError as exc:
            at = (exc.lineno or 0) - 1
        except (ValueError, RecursionError, MemoryError):
            return blank
        # Only a line that Python rejects can be a magic: `% name` may also go on with an expression.
        if not 0 <= at < len(lines):
            return blank
        goes_on = lines[at].endswith("\\")
        if value := _MAGIC_VALUE_RE.fullmatch(lines[at]):
            lines[at] = value[1] + "None"
        elif magic := _MAGIC_RE.fullmatch(lines[at]):
            lines[at] = magic[1] and magic[1] + "pass"  # an indented one may be all that its block holds
        else:
            return blank
        while goes_on and at + 1 < len(lines):
            at += 1
            goes_on = lines[at].endswith("\\")
            lines[at] = ""


def _added(old: list[CodeLine], new: list[CodeLine]) -> set[int]:
    """Line numbers of the code in `new` that `old` does not have.

    Git's added lines are lines of JSON, and those also change when the code does not: the last line of a cell gets
    a comma when another one follows, and a `source` that is one string changes as a whole. With a filter such as
    nbstripout, git does not even count the lines of the file on disk.
    """
    matcher = difflib.SequenceMatcher(None, [row.text for row in old], [row.text for row in new])
    return {
        n + 1
        for tag, _, _, start, end in matcher.get_opcodes()
        if tag in ("insert", "replace")
        for n in range(start, end)
    }


def _unread(cell: list[CodeLine], plain: list[str]) -> Iterator[str]:
    """The text of a cell that Python does not read, as far as it may bind a name."""
    other_language = False
    for row, line in zip(cell, plain, strict=True):
        if row.text == line or other_language or _BINDS_NOTHING_RE.fullmatch(row.text):
            continue
        yield row.text
        other_language = _OTHER_LANGUAGE_RE.match(row.text) is not None


def _unsure_names(source: str, unread: list[str]) -> tuple[set[str], bool]:
    """Imported names that may stand for something else, and whether every name may.

    The parser knows assignments, parameters and local variables. This adds what matters when cells run in any order:
    different imports under one name, and text that Python does not read.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return set(), True
    # `%%capture out` binds a name, and so may a cell that does not parse.
    unsure = {word for text in unread for word in _WORD_RE.findall(text)}
    any_name = any(_BRINGS_NAMES_RE.search(text) for text in (*unread, source))
    imports: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[0]
                imports.setdefault(name, set()).add(alias.name if alias.asname else name)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                full = f"{'.' * node.level}{node.module or ''}.{alias.name}"
                imports.setdefault(alias.asname or alias.name, set()).add(full)
        elif isinstance(node, ast.Global):
            unsure.update(node.names)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("exec", "globals"):
            any_name = True
    unsure |= {name for name, targets in imports.items() if len(targets) > 1}
    return unsure, any_name or "*" in imports


def load(text: str, path: str, base_text: str | None = None) -> Notebook | None:
    """The notebook as a module, or None when nothing in it can be judged. No `base_text`: all of it is new."""
    cells = read_cells(text)
    lines = [row for cell in cells for row in cell]
    if not lines or _BRINGS_CODE_RE.search("\n".join(row.text for row in lines)):
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # invalid escape sequences and the like in the analysed code
        plain = [_plain_python(cell) for cell in cells]
    source = "\n".join(line for code in plain for line in code)
    module = parse_module(source, path, f"<{path}>")
    # A notebook has no package, so what a relative import finds depends on how it is run.
    module.imports = [imp for imp in module.imports if not imp.level]
    old = [row for cell in read_cells(base_text or "") for row in cell]
    unread = [text for cell, code in zip(cells, plain, strict=True) for text in _unread(cell, code)]
    return Notebook(module, lines, _added(old, lines), *_unsure_names(source, unread))
