"""Module resolution facts for a future TypeScript and JavaScript front end.

This module is deliberately not wired into the checks yet. It only answers
where a specifier could point, using plain data supplied by the caller. It
never reads the file system, never runs project code and returns ``None``
whenever the answer cannot be known statically, so a later rule can stay
silent instead of guessing.
"""

from __future__ import annotations

import posixpath
from collections.abc import Iterable, Mapping

SOURCE_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
DECLARATION_SUFFIXES = (".d.ts", ".d.mts", ".d.cts")
ALL_SUFFIXES = SOURCE_SUFFIXES + DECLARATION_SUFFIXES

# A specifier written for the emitted file often names the source instead.
_EMITTED_TO_SOURCE = {
    ".js": (".ts", ".tsx", ".d.ts"),
    ".jsx": (".tsx", ".d.ts"),
    ".mjs": (".mts", ".d.mts"),
    ".cjs": (".cts", ".d.cts"),
}

DEFAULT_CONDITIONS = ("types", "import", "require", "default")


def is_relative(specifier: str) -> bool:
    """True for ``./x``, ``../x``, ``.`` and ``..`` specifiers."""
    return specifier in {".", ".."} or specifier.startswith(("./", "../"))


def _suffix_of(path: str) -> str:
    for suffix in sorted(ALL_SUFFIXES, key=len, reverse=True):
        if path.endswith(suffix):
            return suffix
    return ""


def candidate_paths(specifier: str, importer_path: str) -> list[str]:
    """Repo relative paths a relative specifier may resolve to, best first.

    Bare specifiers return an empty list. They need package or ``tsconfig``
    knowledge that this function does not have, so the caller must treat
    them as unknown rather than missing.
    """
    if not is_relative(specifier):
        return []
    base = posixpath.dirname(importer_path)
    joined = posixpath.normpath(posixpath.join(base, specifier))
    if joined.startswith("../") or joined == "..":
        return []
    suffix = _suffix_of(joined)
    out: list[str] = []
    if suffix:
        out.append(joined)
        stem = joined[: -len(suffix)]
        out.extend(stem + alt for alt in _EMITTED_TO_SOURCE.get(suffix, ()))
    else:
        out.extend(joined + alt for alt in ALL_SUFFIXES)
        out.extend(f"{joined}/index{alt}" for alt in ALL_SUFFIXES)
    seen: set[str] = set()
    return [p for p in out if not (p in seen or seen.add(p))]


def resolve_relative(specifier: str, importer_path: str, files: Iterable[str]) -> str | None:
    """The first candidate present in ``files``, or ``None`` when unknown.

    ``None`` covers both a bare specifier and a relative specifier with no
    matching file. Callers that report a missing module must first check
    :func:`is_relative`, so a bare specifier is never reported as missing.
    """
    known = set(files)
    for candidate in candidate_paths(specifier, importer_path):
        if candidate in known:
            return candidate
    return None


def match_tsconfig_paths(specifier: str, paths: Mapping[str, Iterable[str]], base_url: str = ".") -> list[str]:
    """Candidate paths from ``compilerOptions.paths``, longest prefix first.

    Only the single star form used by TypeScript is supported. A pattern
    without a star must match the whole specifier. Results are repo relative
    candidates and still need extension and index expansion by the caller.
    """
    matches: list[tuple[int, list[str]]] = []
    for pattern, targets in paths.items():
        if pattern.count("*") > 1:
            continue
        if "*" not in pattern:
            if pattern != specifier:
                continue
            star = ""
            prefix_len = len(pattern)
        else:
            prefix, _, suffix = pattern.partition("*")
            if not specifier.startswith(prefix) or not specifier.endswith(suffix):
                continue
            if len(specifier) < len(prefix) + len(suffix):
                continue
            star = specifier[len(prefix) : len(specifier) - len(suffix) if suffix else None]
            prefix_len = len(prefix)
        resolved = []
        for target in targets:
            value = target.replace("*", star, 1) if "*" in target else target
            joined = posixpath.normpath(posixpath.join(base_url, value))
            if not joined.startswith("../") and joined != "..":
                resolved.append(joined)
        if resolved:
            matches.append((prefix_len, resolved))
    matches.sort(key=lambda item: item[0], reverse=True)
    out: list[str] = []
    for _, group in matches:
        out.extend(p for p in group if p not in out)
    return out


def _export_target(value: object, conditions: tuple[str, ...]) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        for item in value:
            found = _export_target(item, conditions)
            if found is not None:
                return found
        return None
    if isinstance(value, Mapping):
        for condition in conditions:
            if condition in value:
                found = _export_target(value[condition], conditions)
                if found is not None:
                    return found
        return None
    return None


def resolve_package_export(
    exports: object, subpath: str = ".", conditions: tuple[str, ...] = DEFAULT_CONDITIONS
) -> str | None:
    """Target for one ``package.json`` exports subpath, or ``None``.

    Supports a plain string, a condition map, exact subpaths and one star
    subpath pattern. Anything else returns ``None`` so the caller stays
    silent instead of treating an unusual map as a missing export.
    """
    if isinstance(exports, str):
        return exports if subpath == "." else None
    if not isinstance(exports, Mapping):
        return None
    if not any(isinstance(key, str) and key.startswith(".") for key in exports):
        return _export_target(exports, conditions) if subpath == "." else None
    if subpath in exports:
        return _export_target(exports[subpath], conditions)
    patterns = [key for key in exports if isinstance(key, str) and key.count("*") == 1 and key.startswith("./")]
    for key in sorted(patterns, key=len, reverse=True):
        prefix, _, suffix = key.partition("*")
        if subpath.startswith(prefix) and subpath.endswith(suffix):
            if len(subpath) < len(prefix) + len(suffix):
                continue
            star = subpath[len(prefix) : len(subpath) - len(suffix) if suffix else None]
            target = _export_target(exports[key], conditions)
            if target is not None:
                return target.replace("*", star, 1) if "*" in target else target
    return None
