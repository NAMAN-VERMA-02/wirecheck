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
import shlex
import sys
import tomllib
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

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
    "rest_framework_simplejwt": {"djangorestframework-simplejwt"},
    "oauth2_provider": {"django-oauth-toolkit"},
    "rest_framework_swagger": {"django-rest-swagger"},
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
_REQ_EDITABLE_RE = re.compile(r"^(?:--editable(?:\s+|=)|-e\s*)(.+)$")
_REQ_URL_PREFIXES = ("git+", "hg+", "svn+", "bzr+", "http:", "https:", "file:")


def normalise(dist: str) -> str:
    return re.sub(r"[-_.]+", "-", dist).lower().strip()


def _version_file_to_modules(raw: str) -> set[str]:
    """Convert a generated version-file path such as `app/_version.py` to module name(s)."""
    text = raw.strip().replace("\\", "/")
    if not text or text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return set()
    norm = posixpath.normpath(text)
    path = PurePosixPath(norm)
    if norm in ("", ".") or path.is_absolute() or ".." in path.parts or path.suffix != ".py":
        return set()
    parts = list(path.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    if not parts:
        return set()
    out: set[str] = set()
    if all(part.isidentifier() for part in parts):
        out.add(".".join(parts))
    if parts[0] == "src" and len(parts) > 1 and all(part.isidentifier() for part in parts[1:]):
        out.add(".".join(parts[1:]))
    return out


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

    return _tox_dependencies(lines)


def _tox_toml_items(name: str, text: str) -> tuple[list[str], list[str]]:
    """Read only literal dependencies, ignoring tox replacement objects."""
    try:
        config = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return [], []
    if name == "pyproject.toml":
        tool = config.get("tool")
        if not isinstance(tool, dict) or not isinstance(tool.get("tox"), dict):
            return [], []
        config = tool["tox"]
    envs = config.get("env", {})
    tables = [config.get("env_run_base")]
    if isinstance(envs, dict):
        tables.extend(envs.values())
    lines = []
    for table in tables:
        if isinstance(table, dict) and isinstance(table.get("deps"), list):
            lines.extend(dep.strip() for dep in table["deps"] if isinstance(dep, str))
    return _tox_dependencies(lines)


def _tox_dependencies(lines: list[str]) -> tuple[list[str], list[str]]:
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
        return _setuptools_requirement_files(text) + _tox_toml_items(name, text)[1]
    if name == "tox.toml":
        return _tox_toml_items(name, text)[1]
    if name == "tox.ini":
        return _tox_items(text)[1]
    if name == "noxfile.py":
        return _nox_install_items(text)[1]
    return _requirement_includes(text)


def _names_from_requirements(lines: list[str]) -> set[str]:
    out: set[str] = set()
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue

        if not line.startswith(("-", "git+", "http:", "https:", "file:")):
            m = _REQ_NAME_RE.match(line)
            if m:
                out.add(normalise(m.group(1)))
            continue

        m = re.search(r"[#&]egg=([A-Za-z0-9._-]+)", raw)
        if m:
            out.add(normalise(m.group(1)))
            continue

        if m := re.search(r"#(?:\S*&)?subdirectory=([^&\s;]+)", raw):
            folder = m.group(1).rstrip("/").rsplit("/", 1)[-1]
            if folder != "src":
                out.add(normalise(folder))
        url = re.sub(r"^(?:-e|--editable)[\s=]+", "", line)
        url = re.split(r"\s;|;\s", url, maxsplit=1)[0].strip()  # an environment marker
        if url.startswith(("git+", "https://", "http://")):
            is_git = url.startswith("git+")
            try:
                parsed = urlsplit(url.removeprefix("git+"))
                url_path = parsed.path
                if is_git:
                    # Revisions may contain slashes, e.g. @feature/test.
                    url_path = url_path.rsplit("@", 1)[0]

                parts = [part for part in url_path.split("/") if part]
                is_archive = (
                    parsed.hostname in {"github.com", "www.github.com"} and len(parts) >= 4 and parts[2] == "archive"
                )

                if is_git or is_archive:
                    if is_archive:
                        parts = parts[:2]
                    if len(parts) >= 2:
                        repo = parts[-1].removesuffix(".git")
                        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", repo):
                            out.add(normalise(repo))
            except ValueError:
                # Invalid URLs cannot establish a dependency name.
                pass
            continue

        if line.startswith(("-", "file:")):
            continue

        m = _REQ_NAME_RE.match(line)
        if m:
            out.add(normalise(m.group(1)))
    return out


def _local_req_paths(lines: list[str]) -> list[str]:
    """Return local folder path targets from requirement lines (including `-e` / `--editable`)."""
    out: list[str] = []
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        editable = _REQ_EDITABLE_RE.match(line)
        if editable:
            target = editable.group(1).strip()
        elif line.startswith("-"):
            continue
        else:
            target = line
        target = target.split(";", 1)[0].strip()
        if len(target) >= 2 and target[0] == target[-1] and target[0] in ("'", '"'):
            target = target[1:-1].strip()
        if not target or target.startswith(_REQ_URL_PREFIXES):
            continue
        target = re.sub(r"\[[^\]]*\]$", "", target).strip()
        if not target:
            continue
        if not editable:
            looks_like_path = target.startswith((".", "/", "\\")) or "/" in target or "\\" in target
            if not looks_like_path or any(ch in target for ch in ("<", ">", "=", "!", "~", "@")):
                continue
        out.append(target.replace("\\", "/"))
    return out


def _local_dir_dist_name(
    pyproject: str | None, setup_cfg: str | None, folder_name: str, setup_py: str | None = None
) -> str:
    """Distribution name from a local folder's `pyproject.toml`, `setup.cfg` or `setup.py`, else its folder name."""
    if pyproject is not None:
        with contextlib.suppress(tomllib.TOMLDecodeError):
            data = tomllib.loads(pyproject)
            project = data.get("project")
            if isinstance(project, dict) and isinstance(project.get("name"), str) and project["name"].strip():
                return normalise(project["name"])
            poetry = data.get("tool", {}).get("poetry") if isinstance(data.get("tool"), dict) else None
            if isinstance(poetry, dict) and isinstance(poetry.get("name"), str) and poetry["name"].strip():
                return normalise(poetry["name"])
    if setup_cfg is not None:
        config = configparser.ConfigParser(interpolation=None)
        with contextlib.suppress(configparser.Error):
            config.read_string(setup_cfg)
            name = config.get("metadata", "name", fallback="").strip()
            if name:
                return normalise(name)
    if setup_py is not None and (m := re.search(r"\bname\s*=\s*['\"]([A-Za-z0-9._-]+)['\"]", setup_py)):
        return normalise(m.group(1))
    return normalise(folder_name)


def _read_contained_text(path: Path, boundary: Path) -> str | None:
    """Read *path* only when its resolved location stays inside *boundary*."""
    with contextlib.suppress(OSError):
        resolved = path.resolve()
        if resolved.is_relative_to(boundary) and resolved.is_file():
            return decode_text(resolved.read_bytes())
    return None


def _local_declared_fs(req_files: list[tuple[Path, str]], boundary: Path) -> set[str]:
    """Resolve local folder dependencies from requirements files without reading outside *boundary*."""
    root_resolved = boundary.resolve()
    names: set[str] = set()
    for req_path, text in req_files:
        for target in _local_req_paths(text.splitlines()):
            with contextlib.suppress(OSError):
                candidate = (req_path.parent / target).resolve()
                if candidate == root_resolved or not candidate.is_relative_to(root_resolved) or not candidate.is_dir():
                    continue
                pyproject = _read_contained_text(candidate / "pyproject.toml", root_resolved)
                setup_cfg = _read_contained_text(candidate / "setup.cfg", root_resolved)
                setup_py = _read_contained_text(candidate / "setup.py", root_resolved)
                names.add(_local_dir_dist_name(pyproject, setup_cfg, candidate.name, setup_py))
    return names


def _local_declared_staged(req_files: list[tuple[str, str]], tree: StagedTree) -> set[str]:
    """Resolve local folder dependencies from a git index snapshot without leaving the repo."""
    names: set[str] = set()
    targets: list[PurePosixPath] = []
    to_read: list[str] = []
    for rel, text in req_files:
        base = PurePosixPath(rel).parent
        for target in _local_req_paths(text.splitlines()):
            if re.match(r"^[A-Za-z]:", target) or target.startswith("/"):
                continue
            norm = posixpath.normpath((base / target).as_posix())
            dir_path = PurePosixPath(norm)
            if norm in ("", ".") or dir_path.is_absolute() or ".." in dir_path.parts:
                continue
            prefix = f"{norm}/"
            if not any(blob.startswith(prefix) for blob in tree.blobs):
                continue
            targets.append(dir_path)
            for manifest in (f"{norm}/pyproject.toml", f"{norm}/setup.cfg", f"{norm}/setup.py"):
                if manifest in tree.blobs:
                    to_read.append(manifest)
    loaded = tree.read(set(to_read)) if to_read else {}
    for dir_path in targets:
        norm = dir_path.as_posix()
        pyproject = loaded.get(f"{norm}/pyproject.toml")
        setup_cfg = loaded.get(f"{norm}/setup.cfg")
        setup_py = loaded.get(f"{norm}/setup.py")
        names.add(_local_dir_dist_name(pyproject, setup_cfg, dir_path.name, setup_py))
    return names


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


def _dev_groups(data: dict) -> set[str]:
    """The PEP 735 `dev` group and the groups it includes. Empty when the runtime dependencies are not in this file."""
    project, groups = data.get("project"), data.get("dependency-groups")
    if not isinstance(project, dict) or not isinstance(groups, dict):
        return set()
    dynamic = project.get("dynamic")
    if isinstance(dynamic, list) and "dependencies" in dynamic:
        return set()
    found: set[str] = set()
    pending = ["dev"]
    while pending:
        name = pending.pop()
        if name in found or not isinstance(entries := groups.get(name), list):
            continue
        found.add(name)
        pending += [
            e["include-group"] for e in entries if isinstance(e, dict) and isinstance(e.get("include-group"), str)
        ]
    return found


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


_INSTALL_PATH = re.compile(r"Dockerfile[^/]*|Makefile|\.github/workflows/[^/]+\.yml")
_INSTALL_SPEC = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[\w.,-]+\])?"
    r"(?:(?:===|==|!=|~=|<=?|>=?)[\w.*+-]+(?:,(?:===|==|!=|~=|<=?|>=?)[\w.*+-]+)*)?"
)
# Only skip the following word for known value options. Stop on unknown options.
_INSTALL_VALUE_FLAGS = _PIP_VALUE_FLAGS.union(
    ("-r", "--requirement", "-C", "--config-settings", "--only-binary", "--no-binary", "--upgrade-strategy"),
    ("--prefix", "--root", "--src", "--cache-dir"),
    ("--python", "--platform", "--python-version", "--implementation", "--abi"),
    ("--index", "--default-index", "--trusted-host", "--proxy", "--cert", "--client-cert", "--keyring-provider"),
    ("--retries", "--timeout", "--report", "--log"),
)
_INSTALL_SWITCHES = frozenset().union(
    ("--no-cache-dir", "--no-cache", "--no-index", "--no-input", "--quiet", "--verbose"),
    ("--upgrade", "--pre", "--force-reinstall", "--reinstall", "--ignore-installed", "--prefer-binary"),
    ("--user", "--system", "--break-system-packages", "--no-deps", "--no-build-isolation", "--require-hashes"),
    ("--disable-pip-version-check", "--no-compile", "--no-warn-script-location"),
)


def _install_specs(command: str) -> list[str]:
    """Read only a direct install, never commands embedded in other shell code."""
    match = re.match(r"(?:uv\s+)?pip\s+install\s+", command)
    if not match:
        return []
    # Keep spaced workflow expressions and Make substitutions from becoming separate arguments.
    args = re.sub(r"\$\{\{[^}]*\}\}|\$\{[^}]*\}|\$\([^()]*\)", "$", command[match.end() :])
    lexer = shlex.shlex(args, posix=True, punctuation_chars=";&|")
    lexer.whitespace_split = True
    lexer.escape = ""  # A Windows path must not turn into a package name.
    try:
        tokens = list(lexer)
    except ValueError:  # Unclosed quote.
        return []
    specs = []
    skip_value = False
    for i, token in enumerate(tokens):
        if re.match(r"[;&|@]|[0-9]*[<>]", token) or "`" in token or "$(" in token:
            break
        if token == "--dry-run" and not skip_value:
            return []
        if skip_value:
            skip_value = False
        elif token in _INSTALL_VALUE_FLAGS:
            skip_value = True
        elif token.startswith("-"):
            if token in _INSTALL_SWITCHES or "=" in token or re.fullmatch(r"-(?:[UqvI]+|[rceiftC].+)", token):
                continue
            break  # An unknown option may consume the following word.
        elif _INSTALL_SPEC.fullmatch(token) and not token.lower().endswith(
            (".whl", ".zip", ".tar", ".tgz", ".tar.gz", ".tar.bz2", ".tar.xz")
        ):
            if i + 1 < len(tokens) and tokens[i + 1] == "@":
                break  # A direct path or URL reference.
            specs.append(token)
    return specs


def _install_names(path: str, text: str) -> set[str]:
    specs = []
    lines = re.sub(r"\\\r?\n", " ", text).splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if path.startswith("Dockerfile"):
            run = re.match(r"(?i)\s*RUN\s+", line)
            if run:
                specs.extend(_install_specs(line[run.end() :]))
        elif path == "Makefile":
            if line.startswith("\t"):
                specs.extend(_install_specs(line.strip().lstrip("@+-").lstrip()))
        elif run := re.match(r"\s*(?:-\s*)?run:\s+", line):
            command = _strip_yaml_comment(line[run.end() :])
            if command in {"|", "|-", "|+", ">", ">-", ">+"}:
                indent = line.index("run:")
                block = []
                while i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > indent):
                    block.append(lines[i].strip())
                    i += 1
                command = (" " if command.startswith(">") else "\n").join(block).strip()
            elif len(command) >= 2 and command[0] in "\"'" and command[-1] == command[0]:
                command = command[1:-1].strip()
            for step in command.splitlines():
                if "<<" in step:
                    break  # A here-document can contain examples rather than commands.
                specs.extend(_install_specs(step))
    return _names_from_requirements(specs)


def _install_names_fs(root: Path) -> set[str]:
    boundary = root.resolve()
    names: set[str] = set()
    for pattern in ("Dockerfile*", "Makefile", ".github/workflows/*.yml"):
        for path in root.glob(pattern):
            rel = path.relative_to(root).as_posix()
            if _INSTALL_PATH.fullmatch(rel) and (text := _read_contained_text(path, boundary)):
                names |= _install_names(rel, text)
    return names


_MANIFEST_PATTERNS = (
    "pyproject.toml",
    "hatch.toml",
    "pixi.toml",
    "setup.cfg",
    "setup.py",
    "Pipfile",
    "tox.ini",
    "tox.toml",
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
    return _manifest_files_with_reqs(root, boundary)[0]


def _manifest_files_with_reqs(
    root: Path, boundary: Path | None = None
) -> tuple[dict[str, str], list[tuple[Path, str]]]:
    texts: dict[str, str] = {}
    req_files: list[tuple[Path, str]] = []
    root_resolved = (boundary if boundary is not None else root).resolve()
    pending: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    for pattern in _MANIFEST_PATTERNS:
        for path in root.glob(pattern):
            with contextlib.suppress(OSError):
                rel = path.relative_to(root).as_posix()
                if (boundary is None or root == boundary) and _INSTALL_PATH.fullmatch(rel):
                    continue  # Dockerfile.requirements.txt is a command file, not requirements.
                text = decode_text(path.read_bytes())
                texts[rel] = text
                resolved = path.resolve()
                if rel.endswith((".txt", ".in", ".lock")):
                    req_files.append((resolved, text))
                if (
                    rel.endswith((".txt", ".in", ".lock"))
                    or rel in ("pyproject.toml", "tox.ini", "tox.toml", "noxfile.py")
                ) and resolved not in seen:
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
                if candidate.name not in _NOT_REQUIREMENTS:
                    req_files.append((candidate, inc_text))
                pending.append((candidate, inc_text))
    return texts, req_files


_SETUP_PY_KEYS = ("install_requires", "setup_requires", "tests_require", "extras_require")


def _setup_py_requirements(text: str) -> list[str]:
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
            pending += [k.value for k in node.keywords if k.arg in _SETUP_PY_KEYS]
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
    files, req_files = _manifest_files_with_reqs(root)
    return _parse_manifests(files) | _local_declared_fs(req_files, root) | _install_names_fs(root)


#: Manifests that a `-r` line can name but that are never a requirements file.
_NOT_REQUIREMENTS = frozenset(
    {"setup.py", "setup.cfg", "pyproject.toml", "Pipfile", "tox.ini", "tox.toml", "noxfile.py", "manifest.json"}
)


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


def _parse_manifests(files: dict[str, str], *, dev: bool = True) -> set[str]:
    """Every declared distribution; with `dev=False`, without what only the `dev` dependency group declares."""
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
            left_out = set() if dev else _dev_groups(data)
            for name, group in dependency_groups.items():
                if name not in left_out:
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
        pdm = tool.get("pdm", {}).get("dev-dependencies", {})
        for group in pdm.values():
            names |= _walk_dep_tables(group)
        uv = tool.get("uv", {}).get("dev-dependencies", [])
        names |= _walk_dep_tables(uv)
        hatch = tool.get("hatch", {})
        if isinstance(hatch, dict):
            hatch_envs = hatch.get("envs")
        build = data.get("build-system", {}).get("requires", [])
        names |= _walk_dep_tables(build)
        names |= _pixi_dependencies(tool.get("pixi", {}))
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
    for name in ("tox.ini", "tox.toml", "pyproject.toml"):
        if name not in files:
            continue
        tox_specs, tox_includes = _tox_items(files[name]) if name == "tox.ini" else _tox_toml_items(name, files[name])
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
        if _INSTALL_PATH.fullmatch(str(path)):
            found[f"{rev}:{path}"] = (".", str(path))
            continue
        for pattern in _MANIFEST_PATTERNS:
            if path.match(pattern):
                parent = path.parents[pattern.count("/")]
                found[f"{rev}:{path}"] = (str(parent), path.relative_to(parent).as_posix())
                break
    blobs = read_blobs(root, found)
    installed: set[str] = set()
    for spec, (parent, name) in found.items():
        if (data := blobs.get(spec)) is not None:
            if parent == "." and _INSTALL_PATH.fullmatch(name):
                installed |= _install_names(name, decode_text(data))
            else:
                groups.setdefault(parent, {})[name] = decode_text(data)
    return installed.union(*(_parse_manifests(files) for files in groups.values()))


@dataclass
class DependencyOracle:
    root: Path
    project_packages: set[str]
    extra_known: set[str] = field(default_factory=set)
    _external_cache: dict[str, bool] = field(default_factory=dict, repr=False)
    manifest_dirs: list[str] = field(default_factory=list)  # repo-relative dirs with manifests (monorepos)

    staged_tree: StagedTree | None = None

    @cached_property
    def _manifest_bundle(self) -> tuple[list[dict[str, str]], set[str]]:
        dirs = {".", *self.manifest_dirs}
        if self.staged_tree is None:
            manifest_list: list[dict[str, str]] = []
            req_files: list[tuple[Path, str]] = []
            for d in sorted(dirs):
                files, reqs = _manifest_files_with_reqs(self.root / d, boundary=self.root)
                manifest_list.append(files)
                req_files.extend(reqs)
            return manifest_list, _local_declared_fs(req_files, self.root) | _install_names_fs(self.root)
        # Match relative to each package root, including nested requirements/ files.
        selected: dict[str, tuple[str, str]] = {}
        for rel in self.staged_tree.blobs:
            if _INSTALL_PATH.fullmatch(rel):
                selected[rel] = (".", rel)
                continue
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
        staged_reqs: list[tuple[str, str]] = []
        pending: list[tuple[str, str, str]] = []
        visited: set[tuple[str, str]] = set()
        installed: set[str] = set()
        for rel, text in loaded.items():
            if _INSTALL_PATH.fullmatch(rel):
                installed |= _install_names(rel, text)
                continue
            parent, name = selected[rel]
            groups.setdefault(parent, {})[name] = text
            if name.endswith((".txt", ".in", ".lock")):
                staged_reqs.append((rel, text))
            if name.endswith((".txt", ".in", ".lock")) or name in (
                "pyproject.toml",
                "tox.ini",
                "tox.toml",
                "noxfile.py",
            ):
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
                    if PurePosixPath(inc_rel).name not in _NOT_REQUIREMENTS:
                        staged_reqs.append((inc_rel, loaded[inc_rel]))
                    pending.append((parent, inc_rel, loaded[inc_rel]))
        return list(groups.values()), _local_declared_staged(staged_reqs, self.staged_tree) | installed

    @cached_property
    def _manifests(self) -> list[dict[str, str]]:
        return self._manifest_bundle[0]

    @cached_property
    def declared(self) -> set[str]:
        manifests, local = self._manifest_bundle
        names = set(local)
        for files in manifests:
            with contextlib.suppress(ValueError):
                names |= _parse_manifests(files)
        return names

    @cached_property
    def not_dev(self) -> set[str]:
        """What is still declared without the `dev` dependency groups."""
        manifests, local = self._manifest_bundle
        return set(local).union(*(_parse_manifests(files, dev=False) for files in manifests))

    @cached_property
    def own_distributions(self) -> set[str]:
        """Names this repository itself publishes (`[project] name`, Poetry `name`)."""
        out: set[str] = set()
        for files in self._manifests:
            with contextlib.suppress(ValueError):
                data = tomllib.loads(files.get("pyproject.toml", ""))
                tool = data.get("tool")
                poetry = tool.get("poetry") if isinstance(tool, dict) else None
                for table in (data.get("project"), poetry):
                    name = table.get("name") if isinstance(table, dict) else None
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

    @cached_property
    def generated_version_modules(self) -> set[str]:
        """Module names generated at build time (Hatch VCS, setuptools-scm, PDM)."""
        names: set[str] = set()
        for files in self._manifests:
            with contextlib.suppress(tomllib.TOMLDecodeError):
                tool = tomllib.loads(files.get("pyproject.toml", "")).get("tool")
                if not isinstance(tool, dict):
                    continue
                raw_paths: list[object] = []
                hatch_vcs = tool.get("hatch")
                for key in ("build", "hooks", "vcs"):
                    hatch_vcs = hatch_vcs.get(key) if isinstance(hatch_vcs, dict) else None
                if isinstance(hatch_vcs, dict):
                    raw_paths.append(hatch_vcs.get("version-file"))
                for key in ("setuptools_scm", "setuptools-scm"):
                    scm = tool.get(key)
                    if isinstance(scm, dict):
                        raw_paths.extend((scm.get("write_to"), scm.get("version_file")))
                pdm = tool.get("pdm")
                pdm_ver = pdm.get("version") if isinstance(pdm, dict) else None
                if isinstance(pdm_ver, dict):
                    raw_paths.append(pdm_ver.get("write_to"))
                for raw in raw_paths:
                    if isinstance(raw, str):
                        names |= _version_file_to_modules(raw)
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
            if isinstance(data.get("tool"), dict) and "poetry" in data["tool"]:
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

    def is_declared(self, top: str, declared: set[str] | None = None) -> bool:
        """Whether some manifest declares `top`, or one of the names in `declared` when given."""
        declared = self.declared if declared is None else declared
        if not declared:
            return False
        n = normalise(top)
        candidates = {n} | {normalise(a) for a in IMPORT_ALIASES.get(top, set())}
        candidates |= {f"python-{n}", f"py{n}", f"{n}-python", f"django-{n}"}
        if candidates & declared or any(d.startswith(n + "-") or (len(n) >= 4 and d.startswith(n)) for d in declared):
            return True  # `mem0` from `mem0ai`, `requests_oauthlib` from `requests-oauthlib`
        # Fall back to installed distribution metadata (slow, so only when needed).
        return bool({normalise(d) for d in self.installed_map.get(top, [])} & declared)

    def classify(self, top: str) -> str:
        """Return one of: stdlib, project, known, declared, dev-only, installed-undeclared, unknown."""
        if self.is_stdlib(top):
            return "stdlib"
        if top in self.project_packages:
            return "project"
        if top in self.extra_known:
            return "known"

        if self.is_declared(top):
            # Only an exact name counts as dev-only: `django-redis` in `dev` says nothing about `redis`.
            names = {normalise(a) for a in {top, *IMPORT_ALIASES.get(top, ())}}
            if names & (self.declared - self.not_dev) and not self.is_declared(top, self.not_dev):
                return "dev-only"
            return "declared"
        if self.is_installed(top):
            return "installed-undeclared"
        return "unknown"
