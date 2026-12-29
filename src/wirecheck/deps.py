"""Which third-party import names does this project legitimately have?

Agents often import packages that do not exist (the "slopsquatting" risk) or that
exist but are not declared as dependencies. We combine three sources of truth:
the standard library, what the project declares, and what is installed.
"""

from __future__ import annotations

import ast
import configparser
import contextlib
import importlib.metadata
import importlib.util
import json
import os
import posixpath
import re
import sys
import tomllib
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path, PurePosixPath

from .gitdiff import StagedTree, _git, decode_text, read_blobs

# Top-level standard library modules that newer Python versions added. `sys.stdlib_module_names` only knows
# those of the Python that runs wirecheck, and the project may target a newer one.
# Each one: (the version it came with, the package on PyPI that gives it to older versions).
_NEWER_STDLIB = {
    "graphlib": ((3, 9), "graphlib_backport"),
    "zoneinfo": ((3, 9), "backports.zoneinfo"),
    "tomllib": ((3, 11), "tomli"),
    "annotationlib": ((3, 14), ""),
    "compression": ((3, 14), ""),
    "profiling": ((3, 15), ""),
}

# import name -> distribution names that provide it (only where they differ).
IMPORT_ALIASES: dict[str, set[str]] = {
    "yaml": {"pyyaml"},
    "graphlib": {"graphlib-backport"},
    "PIL": {"pillow"},
    "playhouse": {"peewee"},
    "grpc_tools": {"grpcio-tools"},
    "grpc_status": {"grpcio-status"},
    "skbio": {"scikit-bio"},
    "sksurv": {"scikit-survival"},
    "piptools": {"pip-tools"},
    "odf": {"odfpy"},
    "past": {"future"},
    "osgeo": {"gdal"},
    "pwn": {"pwntools"},
    "shapefile": {"pyshp"},
    "whisper": {"openai-whisper"},
    "talib": {"ta-lib"},
    "airflow": {"apache-airflow", "apache-airflow-core"},
    "win32file": {"pywin32"},
    "win32event": {"pywin32"},
    "win32process": {"pywin32"},
    "win32service": {"pywin32"},
    "cv2": {
        "opencv-python",
        "opencv-python-headless",
        "opencv-contrib-python",
        "opencv-contrib-python-headless",
    },
    "sklearn": {"scikit-learn"},
    "skimage": {"scikit-image"},
    "bs4": {"beautifulsoup4"},
    "dateutil": {"python-dateutil"},
    "dotenv": {"python-dotenv"},
    "jwt": {"pyjwt"},
    "Crypto": {"pycryptodome", "pycryptodomex"},
    "OpenSSL": {"pyopenssl"},
    "attr": {"attrs"},
    "magic": {"python-magic"},
    "serial": {"pyserial"},
    "usb": {"pyusb"},
    "docx": {"python-docx"},
    "pptx": {"python-pptx"},
    "fitz": {"pymupdf"},
    "MySQLdb": {"mysqlclient"},
    "psycopg2": {"psycopg2-binary", "psycopg2"},
    "zmq": {"pyzmq"},
    "git": {"gitpython"},
    "jose": {"python-jose"},
    "multipart": {"python-multipart"},
    "slugify": {"python-slugify"},
    "telegram": {"python-telegram-bot"},
    "websocket": {"websocket-client"},
    "win32api": {"pywin32"},
    "win32con": {"pywin32"},
    "win32gui": {"pywin32"},
    "win32com": {"pywin32"},
    "pythoncom": {"pywin32"},
    "pywintypes": {"pywin32"},
    "gi": {"pygobject"},
    "ruamel": {"ruamel-yaml"},
    "pkg_resources": {"setuptools"},
    "_pytest": {"pytest"},
    "faiss": {"faiss-cpu", "faiss-gpu"},
    "google": {"protobuf", "google-api-python-client", "google-cloud-storage", "google-genai", "google-auth"},
    "sentence_transformers": {"sentence-transformers"},
    "huggingface_hub": {"huggingface-hub"},
    "Levenshtein": {"python-levenshtein", "levenshtein"},
    "mpl_toolkits": {"matplotlib"},
    "pydantic_settings": {"pydantic-settings"},
    "grpc": {"grpcio"},
    "nacl": {"pynacl"},
    "markdown_it": {"markdown-it-py"},
    "tree_sitter": {"tree-sitter"},
    "socks": {"pysocks"},
    "rest_framework": {"djangorestframework"},
    "django_filters": {"django-filter"},
    "corsheaders": {"django-cors-headers"},
    "debug_toolbar": {"django-debug-toolbar"},
    "environ": {"django-environ"},
    "storages": {"django-storages"},
    "allauth": {"django-allauth"},
    "crispy_forms": {"django-crispy-forms"},
    "github": {"pygithub"},
    "Bio": {"biopython"},
    "OpenGL": {"pyopengl"},
    "dns": {"dnspython"},
    "ldap": {"python-ldap"},
    "kafka": {"kafka-python"},
    "googleapiclient": {"google-api-python-client"},
    "speech_recognition": {"speechrecognition"},
    "lark": {"lark-parser", "lark"},
    "pythonjsonlogger": {"python-json-logger"},
    "jsonschema_specifications": {"jsonschema"},
    "homeassistant": {"homeassistant"},
    "azure": {"azure-core", "azure-identity", "azure-storage-blob"},
    "bson": {"pymongo"},
    "gridfs": {"pymongo"},
    "Cryptodome": {"pycryptodomex"},
    "imblearn": {"imbalanced-learn"},
    "skopt": {"scikit-optimize"},
    "community": {"python-louvain"},
    "pywt": {"pywavelets"},
    "pylab": {"matplotlib"},
    "pyximport": {"cython"},
    "pynvml": {"nvidia-ml-py"},
    "cpuinfo": {"py-cpuinfo"},
    "wx": {"wxpython"},
    "AppKit": {"pyobjc", "pyobjc-framework-cocoa"},
    "board": {"adafruit-blinka"},
    "bluetooth": {"pybluez"},
    "memcache": {"python-memcached"},
    "telebot": {"pytelegrambotapi"},
}

_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_REQ_INCLUDE_RE = re.compile(r"^(?:--requirement(?:\s+|=)|-r\s*)(.+)$")


def normalise(dist: str) -> str:
    return re.sub(r"[-_.]+", "-", dist).lower().strip()


def _requirement_includes(text: str) -> list[str]:
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        m = _REQ_INCLUDE_RE.match(line)
        if not m:
            continue
        target = m.group(1).strip()
        if len(target) >= 2 and target[0] == target[-1] and target[0] in ("'", '"'):
            target = target[1:-1].strip()
        if target and not target.startswith(("http://", "https://", "file:", "git+")):
            out.append(target)
    return out


def _setuptools_requirement_files(pyproject: str) -> list[str]:
    """Files behind `dependencies = {file = [...]}` in `[tool.setuptools.dynamic]`, and its optional dependencies."""
    try:
        table = tomllib.loads(pyproject).get("tool", {})
    except tomllib.TOMLDecodeError:
        return []
    for key in ("setuptools", "dynamic"):
        table = table.get(key) if isinstance(table, dict) else None
    if not isinstance(table, dict):
        return []
    optional = table.get("optional-dependencies")
    out: list[str] = []
    for source in [table.get("dependencies"), *(optional.values() if isinstance(optional, dict) else ())]:
        files = source.get("file") if isinstance(source, dict) else None
        files = [files] if isinstance(files, str) else files
        out += [f for f in files if isinstance(f, str) and f] if isinstance(files, list) else []
    return out


_TOX_FACTOR_RE = re.compile(r"^[A-Za-z0-9_.,!{}-]+\s*:(?!//)\s*(.+)$")
_TOX_SUBST_RE = re.compile(r"^\{\[([^\]]+)\]([^}]+)\}$")
_PIP_VALUE_FLAGS = frozenset(
    {
        "-e",
        "--editable",
        "-c",
        "--constraint",
        "-f",
        "--find-links",
        "-i",
        "--index-url",
        "--extra-index-url",
        "-t",
        "--target",
    }
)


def _tox_items(text: str) -> tuple[list[str], list[str]]:
    """Return `(requirement_specs, included_req_files)` from `deps` in `tox.ini`."""
    config = configparser.ConfigParser(interpolation=None)
    try:
        config.read_string(text)
    except configparser.Error:
        return [], []

    def raw_lines(section: str, option: str, seen: set[tuple[str, str]]) -> list[str]:
        key = (section, option)
        if key in seen or not config.has_option(section, option):
            return []
        seen = seen | {key}
        out: list[str] = []
        for raw in config.get(section, option).splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            sub = _TOX_SUBST_RE.match(line)
            if sub:
                out.extend(raw_lines(sub.group(1).strip(), sub.group(2).strip(), seen))
                continue
            out.append(line)
        return out

    lines: list[str] = []
    for section in config.sections():
        if section == "testenv" or section.startswith("testenv:"):
            lines.extend(raw_lines(section, "deps", set()))

    specs: list[str] = []
    includes: list[str] = []
    for line in lines:
        m_fac = _TOX_FACTOR_RE.match(line)
        if m_fac:
            line = m_fac.group(1).strip()
        m_inc = _REQ_INCLUDE_RE.match(line)
        if m_inc:
            target = m_inc.group(1).strip()
            if len(target) >= 2 and target[0] == target[-1] and target[0] in ("'", '"'):
                target = target[1:-1].strip()
            for prefix in ("{toxinidir}/", "{toxinidir}\\", "{tox_root}/", "{tox_root}\\"):
                if target.startswith(prefix):
                    target = target[len(prefix) :]
                    break
            if target and not target.startswith(("http://", "https://", "file:", "git+", "{")):
                includes.append(target)
            continue
        specs.append(line)
    return specs, includes


def _nox_install_items(text: str) -> tuple[list[str], list[str]]:
    """Return `(requirement_specs, included_req_files)` from `session.install(...)` calls in `noxfile.py`."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return [], []
    assigned: dict[str, list[ast.expr]] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigned.setdefault(target.id, []).append(node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            assigned.setdefault(node.target.id, []).append(node.value)

    def expand(expr: ast.expr, seen: set[str]) -> list[str]:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return [expr.value]
        if isinstance(expr, (ast.List, ast.Tuple)):
            out: list[str] = []
            for elt in expr.elts:
                out.extend(expand(elt, seen))
            return out
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            return expand(expr.left, seen) + expand(expr.right, seen)
        if isinstance(expr, ast.Starred):
            return expand(expr.value, seen)
        if isinstance(expr, ast.Name) and expr.id not in seen:
            seen = seen | {expr.id}
            out = []
            for val in assigned.get(expr.id, ()):
                out.extend(expand(val, seen))
            return out
        return []

    specs: list[str] = []
    includes: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "install"):
            continue
        args: list[str] = []
        for arg in node.args:
            args.extend(expand(arg, set()))
        skip_next = False
        expect_req_file = False
        for raw in args:
            s = raw.strip()
            if not s:
                continue
            if expect_req_file:
                expect_req_file = False
                if not s.startswith(("http://", "https://", "file:", "git+")):
                    includes.append(s)
                continue
            if skip_next:
                skip_next = False
                m = re.search(r"#egg=([A-Za-z0-9._-]+)", s)
                if m:
                    specs.append(m.group(1))
                continue
            if s in ("-r", "--requirement"):
                expect_req_file = True
                continue
            if s.startswith(("-r", "--requirement=")):
                target = s[2:].strip() if s.startswith("-r") else s.split("=", 1)[1].strip()
                if target and not target.startswith(("http://", "https://", "file:", "git+")):
                    includes.append(target)
                continue
            if s in _PIP_VALUE_FLAGS:
                skip_next = True
                continue
            if s.startswith("-") or s.startswith((".", "/", "\\")):
                continue
            if ("/" in s or "\\" in s) and "@" not in s and "#egg=" not in s:
                continue
            specs.append(s)
    return specs, includes


def _included_files(path: str, text: str) -> list[str]:
    """Requirements files that a manifest points to, relative to its directory."""
    name = PurePosixPath(path).name
    if name == "pyproject.toml":
        return _setuptools_requirement_files(text)
    if name == "tox.ini":
        return _tox_items(text)[1]
    if name == "noxfile.py":
        return _nox_install_items(text)[1]
    return _requirement_includes(text)


def _names_from_requirements(lines: list[str]) -> set[str]:
    out: set[str] = set()
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith(("-", "git+", "http:", "https:", "file:")):
            # `-e git+...#egg=name` style
            m = re.search(r"#egg=([A-Za-z0-9._-]+)", raw)
            if m:
                out.add(normalise(m.group(1)))
            continue
        m = _REQ_NAME_RE.match(line)
        if m:
            out.add(normalise(m.group(1)))
    return out


def _walk_dep_tables(obj: object) -> set[str]:
    """Collect requirement strings from nested pyproject structures."""
    out: set[str] = set()
    if isinstance(obj, str):
        out |= _names_from_requirements([obj])
    elif isinstance(obj, list):
        for item in obj:
            out |= _walk_dep_tables(item)
    elif isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(value, (str, dict)) and not isinstance(value, list) and key not in ("include-group",):
                # poetry style: {name = "^1.0"} -> the key is the distribution
                out.add(normalise(key))
            out |= _walk_dep_tables(value) if isinstance(value, list) else set()
    return out


def _walk_dependency_group(
    name: str,
    groups: dict,
    seen: set[str] | None = None,
) -> set[str]:
    """Collect dependencies from a PEP 735 group and its included groups."""
    if seen is None:
        seen = set()

    if name in seen:
        return set()

    seen.add(name)
    entries = groups.get(name, [])

    if not isinstance(entries, list):
        return set()

    names: set[str] = set()

    for entry in entries:
        if isinstance(entry, dict) and "include-group" in entry:
            included = entry["include-group"]
            if isinstance(included, str):
                names |= _walk_dependency_group(included, groups, seen)
        else:
            names |= _walk_dep_tables(entry)

    return names


def _pyproject_dev_distributions(files: dict[str, str]) -> set[str]:
    """Collect dependencies from the PEP 735 dev dependency group."""
    if "pyproject.toml" not in files:
        return set()

    try:
        data = tomllib.loads(files["pyproject.toml"])
    except (tomllib.TOMLDecodeError, OSError):
        return set()

    groups = data.get("dependency-groups", {})
    if not isinstance(groups, dict):
        return set()

    return _walk_dependency_group("dev", groups)


def _hatch_env_dependencies(envs: object) -> set[str]:
    """Collect declared requirements, not environment names or script/config fields."""
    names: set[str] = set()
    if not isinstance(envs, dict):
        return names
    for env in envs.values():
        if not isinstance(env, dict):
            continue
        for key in ("dependencies", "extra-dependencies"):
            requirements = env.get(key)
            if isinstance(requirements, list):
                names |= _names_from_requirements([req for req in requirements if isinstance(req, str)])
    return names


def _is_conda_manifest(path: str) -> bool:
    name = PurePosixPath(path).name
    return name.endswith((".yml", ".yaml")) and name.startswith(("environment", "conda"))


def _strip_yaml_comment(line: str) -> str:
    """Drop an unquoted `# ...` comment from a single YAML line."""
    quote = ""
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i].strip()
    return line.strip()


def _conda_spec(item: str) -> str | None:
    """Turn one conda or pip dependency entry into a requirement string."""
    entry = item.strip()
    if len(entry) >= 2 and entry[0] == entry[-1] and entry[0] in ("'", '"'):
        entry = entry[1:-1].strip()
    # Conda may qualify a package with its channel, as in
    # ``conda-forge::polars=1.0``; only the package name matters.
    entry = entry.split("::", 1)[-1].strip()
    if not entry or ":" in entry:
        return None
    return entry.split("=", 1)[0]


def _flow_items(text: str) -> list[str]:
    """Split a YAML flow sequence body (without outer brackets) on unquoted commas."""
    items: list[str] = []
    buf: list[str] = []
    quote = ""
    for ch in text:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == ",":
            items.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        items.append("".join(buf).strip())
    return [item for item in items if item]


def _conda_dependencies(text: str) -> set[str]:
    """Read package names from a conda environment YAML file without a YAML parser."""
    specs: list[str] = []
    in_deps = False
    flow_depth = 0
    flow_buf: list[str] = []

    def consume_flow(chunk: str) -> None:
        nonlocal flow_depth
        quote = ""
        for i, ch in enumerate(chunk):
            if quote:
                if ch == quote:
                    quote = ""
            elif ch in ("'", '"'):
                quote = ch
            elif ch == "[":
                flow_depth += 1
            elif ch == "]":
                flow_depth -= 1
                if flow_depth == 0:
                    flow_buf.append(chunk[:i])
                    for item in _flow_items(" ".join(flow_buf)):
                        spec = _conda_spec(item)
                        if spec:
                            specs.append(spec)
                    flow_buf.clear()
                    return
        flow_buf.append(chunk)

    for raw in text.splitlines():
        stripped = _strip_yaml_comment(raw)
        if not stripped:
            continue
        if flow_depth > 0:
            consume_flow(stripped)
            continue
        if not raw[:1].isspace() and not stripped.startswith("-"):  # list items need no indentation
            if stripped.startswith("dependencies:"):
                rest = stripped[len("dependencies:") :].strip()
                if rest.startswith("["):
                    in_deps = False
                    flow_depth = 1
                    consume_flow(rest[1:])
                else:
                    in_deps = not rest
            else:
                in_deps = False
            continue
        if not in_deps:
            continue
        item = (
            stripped[1:].strip()
            if stripped.startswith("-") and (len(stripped) == 1 or stripped[1].isspace())
            else stripped
        )
        if item.startswith("pip:"):
            rest = item[len("pip:") :].strip()
            if rest.startswith("["):
                flow_depth = 1
                consume_flow(rest[1:])
            continue
        spec = _conda_spec(item)
        if spec:
            specs.append(spec)
    return _names_from_requirements(specs)


_MANIFEST_PATTERNS = (
    "pyproject.toml",
    "hatch.toml",
    "pixi.toml",
    "setup.cfg",
    "setup.py",
    "Pipfile",
    "tox.ini",
    "noxfile.py",
    "environment*.yml",
    "environment*.yaml",
    "conda*.yml",
    "conda*.yaml",
    "*requirements*.txt",
    "*requirements*.in",
    "requirements*.lock",
    "requirements/*.txt",
    "requirements/*.in",
    "custom_components/*/manifest.json",
    "manifest.json",
)


def _manifest_files(root: Path, boundary: Path | None = None) -> dict[str, str]:
    texts: dict[str, str] = {}
    root_resolved = (boundary if boundary is not None else root).resolve()
    pending: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    for pattern in _MANIFEST_PATTERNS:
        for path in root.glob(pattern):
            with contextlib.suppress(OSError):
                rel = path.relative_to(root).as_posix()
                text = decode_text(path.read_bytes())
                texts[rel] = text
                if rel.endswith((".txt", ".in", ".lock")) or rel in ("pyproject.toml", "tox.ini", "noxfile.py"):
                    resolved = path.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        pending.append((resolved, text))
    while pending:
        current, text = pending.pop()
        for inc in _included_files(current.name, text):
            candidate = (current.parent / inc).resolve()
            try:
                inc_rel = candidate.relative_to(root_resolved).as_posix()
            except ValueError:
                continue  # outside repository
            if candidate in seen or not candidate.is_file():
                continue
            seen.add(candidate)
            with contextlib.suppress(OSError):
                inc_text = decode_text(candidate.read_bytes())
                texts.setdefault(inc_rel, inc_text)
                pending.append((candidate, inc_text))
    return texts


_SETUP_PY_KEYS = ("install_requires", "setup_requires", "tests_require", "extras_require")


def _setup_py_requirements(
    text: str,
    keys: tuple[str, ...] = _SETUP_PY_KEYS,
) -> list[str]:
    """Requirement strings passed to `setup()`, following names assigned in the same file."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []  # Python 2, for example; the strings written in the call are still read
    assigned: dict[str, list[ast.expr]] = {}
    pending: list[ast.expr | None] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigned.setdefault(target.id, []).append(node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            assigned.setdefault(node.target.id, []).append(node.value)
        elif isinstance(node, ast.Call):
            pending += [k.value for k in node.keywords if k.arg in keys]
    found: list[str] = []
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found += node.value.splitlines()
        elif isinstance(node, (ast.List, ast.Tuple)):
            pending += node.elts
        elif isinstance(node, ast.Dict):
            pending += node.values
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            pending += [node.left, node.right]
        elif isinstance(node, ast.Starred):
            pending.append(node.value)
        elif isinstance(node, ast.Name):
            pending += assigned.pop(node.id, [])  # once, so a name may refer to itself
    return found


def _lowest_python(spec: object) -> tuple[int, int] | None:
    """The lower limit of a `requires-python` value such as `>=3.9,<4`, or None when it has none."""
    if not isinstance(spec, str):
        return None
    limits = [
        (int(found[1]), int(found[2] or 0))
        for clause in spec.split(",")
        if (found := re.match(r"\s*(?:>=?|~=|===?)\s*(\d+)(?:\.(\d+))?", clause))
    ]
    return max(limits, default=None)


# The tables of a Pixi manifest that name a dependency, and the ones that hold further tables.
_PIXI_DEPENDENCY_TABLES = (
    "dependencies",
    "pypi-dependencies",
    "host-dependencies",
    "build-dependencies",
    "run-dependencies",
)
_PIXI_GROUPS = ("feature", "target", "package")


def _pixi_dependencies(table: object) -> set[str]:
    """Names from a Pixi dependency table, including the ones nested in `feature`, `target` and `package`."""
    names: set[str] = set()
    if not isinstance(table, dict):
        return names
    for key in _PIXI_DEPENDENCY_TABLES:
        deps = table.get(key)
        if isinstance(deps, dict):
            names |= {normalise(name) for name in deps}
    for key in _PIXI_GROUPS:
        group = table.get(key)
        if not isinstance(group, dict):
            continue
        if key == "package":  # `[package.run-dependencies]`
            names |= _pixi_dependencies(group)
        else:
            for entry in group.values():
                names |= _pixi_dependencies(entry)
    return names


def declared_distributions(root: Path) -> set[str]:
    return _parse_manifests(_manifest_files(root))


#: Manifests that a `-r` line can name but that are never a requirements file.
_NOT_REQUIREMENTS = frozenset(
    {"setup.py", "setup.cfg", "pyproject.toml", "Pipfile", "tox.ini", "noxfile.py", "manifest.json"}
)


def _runtime_distributions(files: dict[str, str]) -> set[str]:
    """Collect dependencies declared for runtime use across supported manifests."""
    names: set[str] = set()

    # Requirements files commonly used for runtime dependencies.
    runtime_files = {
        path
        for path in files
        if PurePosixPath(path).name in {"requirements.txt", "requirements.in"}
        or PurePosixPath(path).as_posix() in {"requirements/base.txt", "requirements/prod.txt"}
    }

    # Runtime dependencies declared through setup.py.
    if "setup.py" in files:
        names |= _names_from_requirements(_setup_py_requirements(files["setup.py"], keys=("install_requires",)))

    # Runtime dependencies declared through setup.cfg.
    if "setup.cfg" in files:
        with contextlib.suppress(configparser.Error):
            config = configparser.ConfigParser()
            config.read_string(files["setup.cfg"])

            if config.has_option("options", "install_requires"):
                names |= _names_from_requirements(config.get("options", "install_requires").splitlines())

            if config.has_section("options.extras_require"):
                for _, value in config.items("options.extras_require"):
                    names |= _names_from_requirements(value.splitlines())

    # Runtime dependencies declared in Pipfile [packages].
    if "Pipfile" in files:
        with contextlib.suppress(tomllib.TOMLDecodeError):
            pipfile = tomllib.loads(files["Pipfile"])
            packages = pipfile.get("packages", {})
            if isinstance(packages, dict):
                names |= {normalise(name) for name in packages}

    # Runtime dependencies declared in pyproject.toml.
    if "pyproject.toml" in files:
        with contextlib.suppress(tomllib.TOMLDecodeError):
            data = tomllib.loads(files["pyproject.toml"])

            project = data.get("project", {})
            if isinstance(project, dict):
                names |= _walk_dep_tables(project.get("dependencies", []))

                optional = project.get("optional-dependencies", {})
                if isinstance(optional, dict):
                    for group in optional.values():
                        names |= _walk_dep_tables(group)

            groups = data.get("dependency-groups", {})
            if isinstance(groups, dict):
                # Groups included by dev are also development-only.
                dev_groups: set[str] = set()
                pending = ["dev"]

                while pending:
                    group_name = pending.pop()
                    if group_name in dev_groups:
                        continue

                    dev_groups.add(group_name)
                    group = groups.get(group_name, [])

                    if isinstance(group, list):
                        for item in group:
                            if isinstance(item, dict):
                                included = item.get("include-group")
                                if isinstance(included, str):
                                    pending.append(included)

                for group_name in groups:
                    if group_name not in dev_groups:
                        names |= _walk_dependency_group(group_name, groups)

            tool = data.get("tool", {})
            if isinstance(tool, dict):
                poetry = tool.get("poetry", {})
                if isinstance(poetry, dict):
                    dependencies = poetry.get("dependencies", {})
                    if isinstance(dependencies, dict):
                        names |= {normalise(name) for name in dependencies}

                    extras = poetry.get("extras", {})
                    if isinstance(extras, dict):
                        for group in extras.values():
                            names |= _walk_dep_tables(group)

                    poetry_groups = poetry.get("group", {})
                    if isinstance(poetry_groups, dict):
                        for group_name, group in poetry_groups.items():
                            if group_name != "dev" and isinstance(group, dict):
                                dependencies = group.get("dependencies", {})
                                if isinstance(dependencies, dict):
                                    names |= {normalise(name) for name in dependencies}

            # Dynamic setuptools dependencies, including referenced files.
            for path in _setuptools_requirement_files(files["pyproject.toml"]):
                runtime_files.add(path)

    # Follow -r includes from runtime requirement files.
    pending = list(runtime_files)
    visited: set[str] = set()

    while pending:
        path = pending.pop()
        if path in visited or path not in files:
            continue
        visited.add(path)
        names |= _names_from_requirements(files[path].splitlines())

        base = PurePosixPath(path).parent
        for include in _requirement_includes(files[path]):
            included = PurePosixPath(posixpath.normpath((base / include).as_posix()))
            if not included.is_absolute() and ".." not in included.parts:
                pending.append(included.as_posix())

    return names


def _requirement_includes_in(files: dict[str, str]) -> set[str]:
    """Paths a manifest in *files* points to with `-r`, whatever their name."""
    reached: set[str] = set()
    for path, text in files.items():
        base = PurePosixPath(path).parent
        for inc in _included_files(path, text):
            inc_path = PurePosixPath(posixpath.normpath((base / inc).as_posix()))
            if inc_path.is_absolute() or ".." in inc_path.parts:
                continue  # outside the repository
            reached.add(inc_path.as_posix())
    return reached


def _parse_manifests(files: dict[str, str]) -> set[str]:
    names: set[str] = set()
    hatch_envs: object = None
    dynamic_files: list[str] = []  # requirements files whatever their extension
    if "pyproject.toml" in files:
        try:
            data = tomllib.loads(files["pyproject.toml"])
        except (tomllib.TOMLDecodeError, OSError):
            data = {}
        dynamic_files.extend(_setuptools_requirement_files(files["pyproject.toml"]))
        project = data.get("project", {})
        if isinstance(project, dict):
            names |= _walk_dep_tables(project.get("dependencies", []))

            optional_dependencies = project.get("optional-dependencies", {})
            if isinstance(optional_dependencies, dict):
                for group in optional_dependencies.values():
                    names |= _walk_dep_tables(group)

        dependency_groups = data.get("dependency-groups", {})
        if isinstance(dependency_groups, dict):
            for group in dependency_groups.values():
                names |= _walk_dep_tables(group)

        tool = data.get("tool", {})
        if not isinstance(tool, dict):
            tool = {}

        poetry = tool.get("poetry", {})
        if isinstance(poetry, dict):
            for key in ("dependencies", "dev-dependencies"):
                dependencies = poetry.get(key, {})
                if isinstance(dependencies, dict):
                    names |= {normalise(k) for k in dependencies}

            poetry_groups = poetry.get("group", {})
            if isinstance(poetry_groups, dict):
                for group in poetry_groups.values():
                    if isinstance(group, dict):
                        dependencies = group.get("dependencies", {})
                        if isinstance(dependencies, dict):
                            names |= {normalise(k) for k in dependencies}
        pdm = data.get("tool", {}).get("pdm", {}).get("dev-dependencies", {})
        for group in pdm.values():
            names |= _walk_dep_tables(group)
        uv = data.get("tool", {}).get("uv", {}).get("dev-dependencies", [])
        names |= _walk_dep_tables(uv)
        hatch = data.get("tool", {}).get("hatch", {})
        if isinstance(hatch, dict):
            hatch_envs = hatch.get("envs")
        build = data.get("build-system", {}).get("requires", [])
        names |= _walk_dep_tables(build)
        names |= _pixi_dependencies(data.get("tool", {}).get("pixi", {}))
    if "pixi.toml" in files:
        with contextlib.suppress(tomllib.TOMLDecodeError, OSError):
            names |= _pixi_dependencies(tomllib.loads(files["pixi.toml"]))
    if "hatch.toml" in files:
        try:
            # Hatch shallow-merges its standalone configuration over tool.hatch.
            # A standalone envs table (including an empty one) replaces the embedded table.
            hatch_envs = tomllib.loads(files["hatch.toml"]).get("envs", hatch_envs)
        except (tomllib.TOMLDecodeError, OSError):
            hatch_envs = None  # cannot trust potentially superseded embedded declarations
    names |= _hatch_env_dependencies(hatch_envs)
    if "tox.ini" in files:
        tox_specs, tox_includes = _tox_items(files["tox.ini"])
        names |= _names_from_requirements(tox_specs)
        dynamic_files.extend(tox_includes)
    if "noxfile.py" in files:
        nox_specs, nox_includes = _nox_install_items(files["noxfile.py"])
        names |= _names_from_requirements(nox_specs)
        dynamic_files.extend(nox_includes)
    dynamic = tuple(posixpath.normpath(f) for f in dynamic_files)
    reached = _requirement_includes_in(files)
    for path, text in files.items():
        # The path may start at the repository root, above this manifest's directory.
        if path.endswith((".txt", ".in", ".lock")) or f"/{path}".endswith(tuple(f"/{f}" for f in dynamic)):
            names |= _names_from_requirements(text.splitlines())
        elif path in reached and PurePosixPath(path).name not in _NOT_REQUIREMENTS:
            # pip reads every file reached with `-r`, whatever its name.
            names |= _names_from_requirements(text.splitlines())
    if "setup.cfg" in files:
        config = configparser.ConfigParser(interpolation=None)
        with contextlib.suppress(configparser.Error):
            config.read_string(files["setup.cfg"])
            for key in ("install_requires", "tests_require"):
                requirements = config.get("options", key, fallback="")
                names |= _names_from_requirements(requirements.splitlines())
            if "options.extras_require" in config:
                for requirements in config["options.extras_require"].values():
                    names |= _names_from_requirements(requirements.splitlines())
    if "setup.py" in files:
        text = files["setup.py"]
        names |= _names_from_requirements(_setup_py_requirements(text))
        for m in re.finditer(rf"(?:{'|'.join(_SETUP_PY_KEYS)})\s*=", text):
            chunk = text[m.end() : m.end() + 3000]
            names |= _names_from_requirements(re.findall(r"['\"]([^'\"]+)['\"]", chunk))
    if "Pipfile" in files:
        try:
            data = tomllib.loads(files["Pipfile"])
            for key in ("packages", "dev-packages"):
                names |= {normalise(k) for k in data.get(key, {})}
        except (tomllib.TOMLDecodeError, OSError):
            pass
    for path, text in files.items():
        if _is_conda_manifest(path):
            names |= _conda_dependencies(text)
    # Home Assistant integrations declare libraries in custom_components/*/manifest.json.
    for path, text in files.items():
        if not path.endswith("manifest.json"):
            continue
        try:
            data = json.loads(text)
        except (OSError, ValueError):
            continue
        reqs = data.get("requirements") if isinstance(data, dict) else None
        if isinstance(reqs, list):
            names |= _names_from_requirements([r for r in reqs if isinstance(r, str)])
    return names


def declared_at(root: Path, rev: str) -> set[str]:
    """Distributions that any manifest in the repository declared at a commit."""
    groups: dict[str, dict[str, str]] = {}
    found: dict[str, tuple[str, str]] = {}
    for raw in filter(None, _git(root, "ls-tree", "-r", "-z", "--name-only", rev).split(b"\0")):
        path = PurePosixPath(raw.decode("utf-8", "surrogateescape"))
        for pattern in _MANIFEST_PATTERNS:
            if path.match(pattern):
                parent = path.parents[pattern.count("/")]
                found[f"{rev}:{path}"] = (str(parent), path.relative_to(parent).as_posix())
                break
    blobs = read_blobs(root, found)
    for spec, (parent, name) in found.items():
        if (data := blobs.get(spec)) is not None:
            groups.setdefault(parent, {})[name] = decode_text(data)
    return set().union(*(_parse_manifests(files) for files in groups.values()))


@dataclass
class DependencyOracle:
    root: Path
    project_packages: set[str]
    extra_known: set[str] = field(default_factory=set)
    _external_cache: dict[str, bool] = field(default_factory=dict, repr=False)
    manifest_dirs: list[str] = field(default_factory=list)  # repo-relative dirs with manifests (monorepos)

    staged_tree: StagedTree | None = None

    @cached_property
    def _manifests(self) -> list[dict[str, str]]:
        dirs = {".", *self.manifest_dirs}
        if self.staged_tree is None:
            return [_manifest_files(self.root / d, boundary=self.root) for d in sorted(dirs)]
        # Match relative to each package root, including nested requirements/ files.
        selected: dict[str, tuple[str, str]] = {}
        for rel in self.staged_tree.blobs:
            if not rel.endswith(
                (
                    ".toml",
                    ".cfg",
                    ".txt",
                    ".in",
                    ".lock",
                    ".json",
                    ".yml",
                    ".yaml",
                    "setup.py",
                    "Pipfile",
                    "tox.ini",
                    "noxfile.py",
                )
            ):
                continue
            path = PurePosixPath(rel)
            for pattern in _MANIFEST_PATTERNS:
                if path.match(pattern):
                    parent = str(path.parents[pattern.count("/")])
                    if parent in dirs:
                        selected[rel] = (parent, path.relative_to(parent).as_posix())
                        break
        loaded = self.staged_tree.read(selected)
        groups: dict[str, dict[str, str]] = {}
        pending: list[tuple[str, str, str]] = []
        visited: set[tuple[str, str]] = set()
        for rel, text in loaded.items():
            parent, name = selected[rel]
            groups.setdefault(parent, {})[name] = text
            if name.endswith((".txt", ".in", ".lock")) or name in ("pyproject.toml", "tox.ini", "noxfile.py"):
                visited.add((parent, rel))
                pending.append((parent, rel, text))
        while pending:
            parent, rel, text = pending.pop()
            base = PurePosixPath(rel).parent
            to_read: list[str] = []
            for inc in _included_files(rel, text):
                inc_path = PurePosixPath(posixpath.normpath((base / inc).as_posix()))
                if inc_path.is_absolute() or ".." in inc_path.parts:
                    continue  # outside repository
                inc_rel = inc_path.as_posix()
                if (parent, inc_rel) in visited or inc_rel not in self.staged_tree.blobs:
                    continue
                visited.add((parent, inc_rel))
                if inc_rel not in loaded:
                    to_read.append(inc_rel)
            if to_read:
                loaded.update(self.staged_tree.read(to_read))
            for inc in _included_files(rel, text):
                inc_path = PurePosixPath(posixpath.normpath((base / inc).as_posix()))
                if inc_path.is_absolute() or ".." in inc_path.parts:
                    continue
                inc_rel = inc_path.as_posix()
                if inc_rel in loaded and inc_rel not in groups.get(parent, {}):
                    groups.setdefault(parent, {})[inc_rel] = loaded[inc_rel]
                    pending.append((parent, inc_rel, loaded[inc_rel]))
        return list(groups.values())

    @cached_property
    def declared(self) -> set[str]:
        names = set()
        for files in self._manifests:
            with contextlib.suppress(ValueError):
                names |= _parse_manifests(files)
        return names

    @cached_property
    def dev_only(self) -> set[str]:
        """Dependencies declared only for development, not runtime or optional extras."""
        dev_names: set[str] = set()
        non_dev_names: set[str] = set()

        for files in self._manifests:
            with contextlib.suppress(ValueError):
                dev_names |= _pyproject_dev_distributions(files)

            non_dev_names |= _runtime_distributions(files)

        return dev_names - non_dev_names

    @cached_property
    def own_distributions(self) -> set[str]:
        """Names this repository itself publishes (`[project] name`, Poetry `name`)."""
        out: set[str] = set()
        for files in self._manifests:
            with contextlib.suppress(ValueError):
                data = tomllib.loads(files.get("pyproject.toml", ""))
                for name in (data.get("project", {}).get("name"), data.get("tool", {}).get("poetry", {}).get("name")):
                    if isinstance(name, str):
                        out.add(normalise(name))
        return out

    @cached_property
    def maturin_modules(self) -> set[str]:
        """Explicit native module names whose exports Python source cannot describe."""
        names: set[str] = set()
        for files in self._manifests:
            with contextlib.suppress(tomllib.TOMLDecodeError):
                tool = tomllib.loads(files.get("pyproject.toml", "")).get("tool")
                maturin = tool.get("maturin") if isinstance(tool, dict) else None
                name = maturin.get("module-name") if isinstance(maturin, dict) else None
                if isinstance(name, str) and all(part.isidentifier() for part in name.split(".")):
                    names.add(name)
        return names

    def min_python(self, path: str) -> tuple[int, int] | None:
        """The oldest Python that the project of the file at `path` says it runs on."""
        for folder in PurePosixPath(path).parents:
            rel = (folder / "pyproject.toml").as_posix()
            try:
                if self.staged_tree is not None:
                    text = self.staged_tree.read([rel]).get(rel)
                else:
                    text = (self.root / rel).read_text(encoding="utf-8-sig")
                if text is None:
                    continue
                data = tomllib.loads(text)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                return None
            if isinstance(data.get("project"), dict):
                return _lowest_python(data["project"].get("requires-python"))
            if "poetry" in data.get("tool", {}):
                return None  # its own project, which states the version elsewhere
        return None

    @cached_property
    def installed_map(self) -> dict[str, list[str]]:
        try:
            return {k: list(v) for k, v in importlib.metadata.packages_distributions().items()}
        except Exception:  # pragma: no cover - defensive
            return {}

    def is_stdlib(self, top: str) -> bool:
        return (
            top in sys.stdlib_module_names
            or top in sys.builtin_module_names
            or top in _NEWER_STDLIB
            or top == "__future__"
        )

    @cached_property
    def _venv_modules(self) -> set[str]:
        """Top-level modules in the project's virtual environment: wirecheck often runs from another one."""
        names: set[str] = set()
        for venv in {os.environ.get("VIRTUAL_ENV") or self.root / ".venv", self.root / ".venv", self.root / "venv"}:
            for site in (*Path(venv).glob("Lib/site-packages"), *Path(venv).glob("lib/python*/site-packages")):
                with contextlib.suppress(OSError):
                    names |= {p.name.split(".")[0] for p in site.iterdir()}
        return names

    def is_installed(self, top: str) -> bool:
        try:
            if importlib.util.find_spec(top) is not None:
                return True
        except (ImportError, ValueError):
            pass
        return top in self.installed_map or top in self._venv_modules

    def is_external(self, top: str) -> bool:
        """True when `top` may name a third-party library: declared, or installed outside this repo.

        Used to stay silent when a project package and a library share a name.
        """
        if top in self._external_cache:
            return self._external_cache[top]
        own = self.own_distributions
        if normalise(top) in own or {normalise(d) for d in self.installed_map.get(top, [])} & own:
            self._external_cache[top] = False
            return False  # this repository's own package, even when installed into site-packages
        result = self.is_declared(top)
        if not result:
            try:
                spec = importlib.util.find_spec(top)
            except (ImportError, ValueError):
                spec = None
            origin = (spec.origin or (list(spec.submodule_search_locations or []) or [""])[0]) if spec else ""
            if origin and origin not in ("built-in", "frozen"):
                try:
                    Path(origin).resolve().relative_to(self.root.resolve())
                except ValueError:
                    result = True  # installed, and not from this repository
        self._external_cache[top] = result
        return result

    def declares_namespace_part(self, dotted: str) -> bool:
        """True when a declared distribution such as ``poetry-core`` may provide ``poetry.core...``.

        Namespace packages let a project (``poetry``) and a library (``poetry.core``) share a top name.
        """
        parts = dotted.split(".")
        for k in range(2, len(parts) + 1):
            n = normalise(".".join(parts[:k]))
            if n in self.declared and n not in self.own_distributions:
                return True
        return False

    def is_declared(self, top: str) -> bool:
        if not self.declared:
            return False
        n = normalise(top)
        candidates = {n} | {normalise(a) for a in IMPORT_ALIASES.get(top, set())}
        candidates |= {f"python-{n}", f"py{n}", f"{n}-python", f"django-{n}"}
        if candidates & self.declared or any(
            d.startswith(n + "-") or (len(n) >= 4 and d.startswith(n)) for d in self.declared
        ):
            return True  # `mem0` from `mem0ai`, `requests_oauthlib` from `requests-oauthlib`
        # Fall back to installed distribution metadata (slow, so only when needed).
        return bool({normalise(d) for d in self.installed_map.get(top, [])} & self.declared)

    def classify(self, top: str) -> str:
        """Return the dependency classification for an imported package."""
        if self.is_stdlib(top):
            return "stdlib"
        if top in self.project_packages:
            return "project"
        if top in self.extra_known:
            return "known"

        n = normalise(top)
        candidates = {n} | {normalise(a) for a in IMPORT_ALIASES.get(top, set())}
        candidates |= {f"python-{n}", f"py{n}", f"{n}-python", f"django-{n}"}

        dev_only = self.dev_only
        if candidates & dev_only:
            return "dev-only"

        if self.is_declared(top):
            return "declared"
        if self.is_installed(top):
            return "installed-undeclared"
        return "unknown"
