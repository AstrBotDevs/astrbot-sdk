"""Plugin views: static page assets served to the Host over the pipeline.

The dashboard discovers and reads view files (views/ or pages/ directory
inside the plugin). The manifest lists pages and files. Hosts with local
access can serve declared files directly. Remote reads stream one file at
a time with traversal protection.
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
from collections.abc import AsyncGenerator, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .errors import InvalidRequest, NotFound
from .resources import (
    MAX_FILE_BYTES,
    MAX_ICON_BYTES,
    ResourceFile,
    resource_chunks,
    resource_path,
    validate_path,
    validate_resource_paths,
)

_MAX_MANIFEST = 4 * 1024 * 1024
_MAX_FILES = 8192
_MAX_VIEW_BYTES = 256 * 1024 * 1024
_ICON_SUFFIXES = {".png", ".webp", ".svg"}

# Directory names holding plugin views, in preference order (mirrors the
# dashboard's PluginPageService).
VIEW_ROOT_DIR_NAMES = ("views", "pages")
ENTRY_FILE_NAME = "index.html"


@dataclass(frozen=True, slots=True)
class ViewFileEntry:
    """One file inside one view page directory."""

    path: str
    size: int


@dataclass(frozen=True, slots=True)
class ViewPageEntry:
    """One page discovered inside the views root."""

    name: str
    files: tuple[ViewFileEntry | ResourceFile, ...]


def _views_root(plugin_root: Path) -> Path | None:
    for dir_name in VIEW_ROOT_DIR_NAMES:
        candidate = plugin_root / dir_name
        if candidate.is_symlink() or candidate.is_junction():
            raise InvalidRequest("Invalid Views directory")
        if candidate.is_dir():
            return candidate
    return None


_I18N_DIR = Path(".astrbot-plugin") / "i18n"
_I18N_MAX_BYTES = 1024 * 1024


def load_i18n(plugin_root: Path) -> dict[str, str]:
    """Read .astrbot-plugin/i18n/*.json contents keyed by locale."""
    i18n_dir = plugin_root / _I18N_DIR
    translations: dict[str, str] = {}
    remaining = _MAX_MANIFEST
    if not i18n_dir.is_dir():
        return translations
    for file in sorted(i18n_dir.iterdir()):
        if file.suffix.lower() != ".json" or not file.is_file():
            continue
        locale = file.stem
        if not locale or len(locale) > 32 or file.stat().st_size > _I18N_MAX_BYTES:
            continue
        file = resource_path(plugin_root, file.relative_to(plugin_root).as_posix())
        remaining -= file.stat().st_size
        if remaining < 0:
            raise InvalidRequest("View manifest exceeds 4 MiB")
        translations[locale] = file.read_text(encoding="utf-8-sig")
    return translations


def scan_views(plugin_root: Path, *, digests: bool = False) -> list[ViewPageEntry]:
    """List pages with optional hashes for remote caching.

    Args:
        plugin_root: Resolved plugin checkout.
        digests: Include a digest for every declared page file.

    Returns:
        Pages sorted by name and their files sorted by relative path.
    """
    root = _views_root(plugin_root)
    if root is None:
        return []
    pages: list[ViewPageEntry] = []
    seen: set[str] = set()
    remaining = _MAX_VIEW_BYTES
    count = 0
    for page_dir in root.iterdir():
        if page_dir.is_symlink() or page_dir.is_junction():
            raise InvalidRequest("Invalid View directory")
        if not (page_dir / ENTRY_FILE_NAME).is_file():
            continue
        files: list[ViewFileEntry | ResourceFile] = []
        for file in page_dir.rglob("*"):
            if file.is_symlink() or file.is_junction():
                raise InvalidRequest("Resource links are not supported")
            if not file.is_file():
                continue
            count += 1
            if count > _MAX_FILES:
                raise InvalidRequest("Too many View files")
            path = file.relative_to(page_dir).as_posix()
            if digests:
                entry = ResourceFile.from_file(page_dir, path)
                if entry.digest not in seen:
                    seen.add(entry.digest)
                    remaining -= entry.size
                    if remaining < 0:
                        raise InvalidRequest("Views exceed 256 MiB")
                files.append(entry)
            else:
                files.append(ViewFileEntry(path, file.stat().st_size))
        validate_resource_paths(file.path for file in files)
        files.sort(key=lambda entry: entry.path)
        pages.append(ViewPageEntry(name=page_dir.name, files=tuple(files)))
    validate_resource_paths(page.name for page in pages)
    return sorted(pages, key=lambda page: page.name.lower())


def view_manifest(
    plugin_root: Path, views: tuple[Mapping[str, Any], ...], digests: bool
) -> dict[str, Any]:
    """Build the bounded View response off the event loop.

    Args:
        plugin_root: Resolved plugin checkout.
        views: View declarations from plugin metadata.
        digests: Include file digests and declared icons.

    Returns:
        JSON-compatible response metadata.
    """
    pages = scan_views(plugin_root, digests=digests)
    info: dict[str, Any] = {
        "pages": [asdict(page) for page in pages],
        "i18n": load_i18n(plugin_root),
        "content_type": "application/json",
    }
    if digests:
        sizes = {
            file.digest: file.size
            for page in pages
            for file in page.files
            if isinstance(file, ResourceFile)
        }
        count = sum(len(page.files) for page in pages)
        names = {page.name for page in pages}
        icons = {}
        for view in views:
            name = view.get("name")
            path = view.get("icon")
            if not isinstance(name, str) or name not in names or not path:
                continue
            if (
                not isinstance(path, str)
                or Path(path).suffix.lower() not in _ICON_SUFFIXES
            ):
                continue
            try:
                icon = ResourceFile.from_file(plugin_root, path, MAX_ICON_BYTES)
            except NotFound:
                continue
            count += 1
            if count > _MAX_FILES:
                raise InvalidRequest("Too many View files")
            sizes[icon.digest] = icon.size
            icons[name] = asdict(icon)
        if sum(sizes.values()) > _MAX_VIEW_BYTES:
            raise InvalidRequest("Views exceed 256 MiB")
        info["icons"] = icons
    if (
        len(json.dumps(info, ensure_ascii=False, separators=(",", ":")).encode())
        > _MAX_MANIFEST
    ):
        raise InvalidRequest("View manifest exceeds 4 MiB")
    return info


def read_icon(plugin_root: Path, icon: str) -> bytes:
    """Read one declared image with the same bounds as its manifest.

    Args:
        plugin_root: Resolved plugin checkout.
        icon: Exact metadata path from the request.

    Returns:
        Bounded icon bytes.
    """
    if Path(icon).suffix.lower() not in _ICON_SUFFIXES:
        raise InvalidRequest("Invalid View icon")
    with resource_path(plugin_root, icon).open("rb") as stream:
        data = stream.read(MAX_ICON_BYTES + 1)
    if len(data) > MAX_ICON_BYTES:
        raise InvalidRequest("View icon exceeds 512 KiB")
    return data


def _resolve_view_file(plugin_root: Path, page: str, path: str) -> Path:
    """Resolve one file inside a view page, rejecting traversal."""
    validate_path(page)
    if page.startswith(".") or "/" in page:
        raise InvalidRequest(f"invalid view page name: {page!r}")
    root = _views_root(plugin_root)
    if root is None:
        raise NotFound("plugin has no views root")
    resource_path(root, f"{page}/{ENTRY_FILE_NAME}")
    return resource_path(root, f"{page}/{path}")


async def read_view_file(
    plugin_root: Path,
    page: str,
    path: str,
) -> tuple[dict[str, Any], AsyncGenerator[bytes, None]]:
    """Read one view file as (info, chunk stream)."""
    target = await asyncio.to_thread(_resolve_view_file, plugin_root, page, path)
    info = {
        "content_type": mimetypes.guess_type(target.name)[0]
        or "application/octet-stream",
        "size": target.stat().st_size,
    }
    if info["size"] > MAX_FILE_BYTES:
        raise InvalidRequest("View file exceeds 32 MiB")
    return info, resource_chunks(
        plugin_root, target.relative_to(plugin_root).as_posix(), info["size"]
    )
