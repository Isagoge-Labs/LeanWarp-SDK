"""A Lake manifest's dependency identity, which each LeanWarp release records.

Kept apart from the rest of the project reader: Cloud's release pipeline keys
its Docker acceptance by this module's exact source.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .errors import ProjectError

# Package fields that record how a dependency was requested rather than which
# sources were locked: they never change the dependency's identity.
_PROVENANCE_FIELDS = frozenset({"inputRev", "inherited"})


def dependency_fingerprint(raw: bytes) -> str:
    """Versioned dependency identity of a Lake manifest, independent of the root project.

    Every Lake release's manifest is accepted, whatever its format version or
    root-level fields: only `packages` names dependencies. Each package keeps
    every field except request provenance (`inputRev`, `inherited`), so an
    unknown field still distinguishes dependencies. Git dependencies must be
    pinned to commits; path dependencies are identified by their directory.
    """

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value: dict[str, Any] = {}
        for key, item in pairs:
            if key in value:
                raise ProjectError("lake-manifest.json repeats a field")
            value[key] = item
        return value

    try:
        manifest = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, UnicodeError) as error:
        raise ProjectError("lake-manifest.json is not valid JSON") from error
    if (
        not isinstance(manifest, dict)
        or not isinstance(manifest.get("version"), str)
        or not manifest["version"]
        or not isinstance(manifest.get("packages"), list)
    ):
        raise ProjectError("lake-manifest.json is not a Lake manifest")
    packages = []
    names: set[str] = set()
    for package in manifest["packages"]:
        if (
            not isinstance(package, dict)
            or not isinstance(package.get("name"), str)
            or not package["name"]
            or package["name"] in names
        ):
            raise ProjectError("lake-manifest.json must list uniquely named dependencies")
        if package.get("type") == "git":
            if (
                not isinstance(package.get("url"), str)
                or not package["url"]
                or not isinstance(package.get("rev"), str)
                or re.fullmatch(r"[0-9a-f]{40}", package["rev"]) is None
            ):
                raise ProjectError("lake-manifest.json must pin Git dependencies to commits")
        elif package.get("type") == "path":
            if not isinstance(package.get("dir"), str) or not package["dir"]:
                raise ProjectError("lake-manifest.json must give path dependencies a directory")
        else:
            raise ProjectError("lake-manifest.json lists a dependency that is neither Git nor path")
        names.add(package["name"])
        packages.append({k: v for k, v in package.items() if k not in _PROVENANCE_FIELDS})
    canonical = json.dumps(
        {
            "schema": "leanwarp.dependencies.v1",
            "packages": sorted(packages, key=lambda p: p["name"]),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode()
    return hashlib.sha256(canonical).hexdigest()
