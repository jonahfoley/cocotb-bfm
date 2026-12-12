"""Stage an incremental multi-version Sphinx build into a ``gh-pages`` checkout.

Maintains the static directory layout on the ``gh-pages`` branch::

    /
    ├── .nojekyll
    ├── index.html          # Redirects to ./stable/ (if present) or ./latest/
    ├── versions.json       # Consumed by Furo's sidebar version switcher
    ├── latest/             # Built from `main`
    ├── stable/             # Copy of the newest non-prerelease `v*` tag
    ├── v0.1.0/             # Frozen snapshot built from tag `v0.1.0`
    └── v0.2.0/             # Frozen snapshot built from tag `v0.2.0`
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path

_SEMVER_RE = re.compile(
    r"^v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?P<rest>.*)$"
)
_PRERELEASE_RE = re.compile(r"(a|alpha|b|beta|rc|dev|pre)", re.IGNORECASE)


def is_prerelease_tag(tag: str) -> bool:
    """Return ``True`` if ``tag`` looks like a pre-release (e.g. ``v0.2.0rc1``)."""
    match = _SEMVER_RE.match(tag)
    if match is None:
        return True
    rest = match.group("rest")
    return bool(rest and _PRERELEASE_RE.search(rest))


def _version_sort_key(tag: str) -> tuple[int, int, int, int, str]:
    """Sort semantic version tags newest-first, putting final releases above RCs."""
    match = _SEMVER_RE.match(tag)
    if match is None:
        return (0, 0, 0, 0, tag)
    major = int(match.group("major"))
    minor = int(match.group("minor"))
    patch = int(match.group("patch"))
    rest = match.group("rest")
    is_final = 1 if not rest else 0
    return (major, minor, patch, is_final, rest)


def _render_redirect_html(target_dir: str) -> str:
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "  <head>\n"
        '    <meta charset="utf-8">\n'
        f'    <meta http-equiv="refresh" content="0; url=./{target_dir}/">\n'
        "    <title>Redirecting to cocotb-bfm documentation...</title>\n"
        "    <script>\n"
        "      window.location.replace(\n"
        f'        "./{target_dir}/" + window.location.search + window.location.hash\n'
        "      );\n"
        "    </script>\n"
        "  </head>\n"
        "  <body>\n"
        f'    <p>Redirecting to <a href="./{target_dir}/">./{target_dir}/</a>...</p>\n'
        "  </body>\n"
        "</html>\n"
    )


def _replace_tree(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)


def stage_version(
    *,
    site_root: Path,
    built_html: Path,
    version: str,
    is_tag: bool = False,
) -> dict[str, object]:
    """Copy ``built_html`` into ``site_root / version`` and refresh manifest files."""
    if not (built_html / "index.html").is_file():
        raise FileNotFoundError(f"Missing index.html in built docs: {built_html}")

    site_root.mkdir(parents=True, exist_ok=True)
    (site_root / ".nojekyll").write_text("", encoding="utf-8")

    _replace_tree(built_html, site_root / version)

    # Discover all version directories currently present on gh-pages.
    tag_dirs: list[str] = []
    for child in site_root.iterdir():
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        if child.name in {"latest", "stable"}:
            continue
        if (child / "index.html").is_file():
            tag_dirs.append(child.name)

    tag_dirs.sort(key=_version_sort_key, reverse=True)
    stable_tags = [t for t in tag_dirs if not is_prerelease_tag(t)]
    newest_stable = stable_tags[0] if stable_tags else None

    # Only update /stable/ when releasing the newest non-prerelease tag.
    if is_tag and not is_prerelease_tag(version) and version == newest_stable:
        stable_dir = site_root / "stable"
        _replace_tree(built_html, stable_dir)
        old_attr = f'data-current-version="{version}"'
        new_attr = 'data-current-version="stable"'
        for html_file in stable_dir.rglob("*.html"):
            content = html_file.read_text(encoding="utf-8")
            if old_attr in content:
                html_file.write_text(
                    content.replace(old_attr, new_attr),
                    encoding="utf-8",
                )

    has_latest = (site_root / "latest" / "index.html").is_file()
    has_stable = (site_root / "stable" / "index.html").is_file()

    entries: list[dict[str, str]] = []
    if has_stable and newest_stable is not None:
        entries.append({"name": "stable", "label": f"stable ({newest_stable})"})
    if has_latest:
        entries.append({"name": "latest", "label": "latest (main)"})
    for tag in tag_dirs:
        entries.append({"name": tag, "label": tag})

    default_target = "stable" if has_stable else ("latest" if has_latest else version)
    manifest: dict[str, object] = {
        "default": default_target,
        "versions": entries,
    }
    (site_root / "versions.json").write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
    )
    (site_root / "index.html").write_text(
        _render_redirect_html(default_target),
        encoding="utf-8",
    )
    return manifest


def main() -> int:
    """CLI entry point for staging multi-version docs into ``gh-pages``."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--site-root",
        type=Path,
        required=True,
        help="Path to checked-out gh-pages directory.",
    )
    parser.add_argument(
        "--built-html",
        type=Path,
        required=True,
        help="Path to freshly built Sphinx HTML output directory.",
    )
    parser.add_argument(
        "--version",
        required=True,
        help="Target version subdirectory (e.g. 'latest' or 'v0.1.0').",
    )
    parser.add_argument(
        "--is-tag",
        action="store_true",
        help="Indicate that --version comes from a release git tag.",
    )
    args = parser.parse_args()
    manifest = stage_version(
        site_root=args.site_root,
        built_html=args.built_html,
        version=args.version,
        is_tag=args.is_tag,
    )
    print(f"Staged docs version '{args.version}': {json.dumps(manifest)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
