"""Portable resource descriptors shared by the Host and the Runner."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import unicodedata
from collections.abc import AsyncGenerator, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import yaml

from .errors import InvalidRequest, NotFound
from .file_transfer import FileChunks

MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_ICON_BYTES = 512 * 1024
_MAX_SKILL_MANIFEST = 128 * 1024
_MAX_SKILLS_BYTES = 128 * 1024 * 1024
_MAX_SKILLS = 64
_SKILL_ENTRIES = ("SKILL.md", "skill.md")
_DEVICE = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]", re.I)


def validate_path(path: str) -> None:
    """Require a relative POSIX path that also has a safe Windows spelling.

    Args:
        path: Untrusted path from a manifest or a read request.

    Raises:
        InvalidRequest: The path cannot be used as a portable relative name.
    """
    if (
        not isinstance(path, str)
        or not path.isprintable()
        or len(path.encode()) > 4096
        or re.search(r'[<>:"\\|?*]', path)
        or any(
            not part
            or part.endswith((".", " "))
            or len(part.encode()) > 255
            or _DEVICE.fullmatch(part.partition(".")[0].rstrip())
            for part in path.split("/")
        )
    ):
        raise InvalidRequest("Invalid resource path")


def validate_resource_paths(paths: Iterable[str]) -> None:
    """Reject duplicate files, directory aliases and file-directory conflicts.

    Args:
        paths: Relative paths in the same tree.

    Raises:
        InvalidRequest: The names cannot coexist on a portable filesystem.
    """
    # Store each directory once, so deeply nested paths take linear space.
    names: dict[tuple[int, str], tuple[str, int]] = {}
    for path in paths:
        validate_path(path)
        parent = 0
        parts = path.split("/")
        for index, part in enumerate(parts):
            key = (parent, unicodedata.normalize("NFC", part.casefold()))
            is_file = index == len(parts) - 1
            if key in names:
                spelling, parent = names[key]
                if is_file or not parent or spelling != part:
                    raise InvalidRequest("Conflicting resource paths")
            else:
                parent = 0 if is_file else len(names) + 1
                names[key] = part, parent


def resource_path(root: Path, path: str) -> Path:
    """Resolve an existing resource without following links below the root.

    Args:
        root: Trusted plugin root.
        path: Relative path, including its resource directory.

    Returns:
        Validated regular file.

    Raises:
        InvalidRequest: The path is unsafe.
        NotFound: The file does not exist.
    """
    validate_path(path)
    target = root
    for part in path.split("/"):
        target /= part
        if target.is_symlink() or target.is_junction():
            raise InvalidRequest("Resource links are not supported")
    if not target.is_file():
        raise NotFound(f"Resource not found: {path}")
    return target


async def resource_chunks(
    root: Path, path: str, size: int
) -> AsyncGenerator[bytes, None]:
    """Recheck a resource after the Host acknowledges the metadata frame.

    Args:
        root: Trusted plugin checkout.
        path: Plugin-relative path verified when sending metadata.
        size: Maximum number of bytes advertised to the Host.

    Yields:
        Chunks of the opened file.

    Raises:
        InvalidRequest: The path became unsafe or the file size changed.
    """
    with await asyncio.to_thread(
        lambda: resource_path(root, path).open("rb")
    ) as stream:
        remaining = size
        async for chunk in FileChunks(stream):
            remaining -= len(chunk)
            if remaining < 0:
                raise InvalidRequest("Resource grew during transfer")
            yield chunk
        if remaining:
            raise InvalidRequest("Resource shrank during transfer")


@dataclass(frozen=True, slots=True)
class ResourceFile:
    """Describe a single regular file relative to a resource directory."""

    path: str
    size: int
    digest: str

    def __post_init__(self) -> None:
        validate_path(self.path)
        if (
            type(self.size) is not int
            or not 0 <= self.size <= MAX_FILE_BYTES
            or not isinstance(self.digest, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", self.digest)
        ):
            raise InvalidRequest("Invalid resource size or digest")

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> ResourceFile:
        """Validate a descriptor received over the wire.

        Args:
            raw: File descriptor from a Skill or View manifest.

        Returns:
            Immutable file descriptor.

        Raises:
            InvalidRequest: A field is missing, unexpected or invalid.
        """
        if not isinstance(raw, dict) or raw.keys() != {"path", "size", "digest"}:
            raise InvalidRequest("Invalid resource descriptor")
        return cls(**raw)

    @classmethod
    def from_file(
        cls, root: Path, path: str, limit: int = MAX_FILE_BYTES
    ) -> ResourceFile:
        """Hash a bounded file in a worker thread.

        Args:
            root: Resource root.
            path: Relative file name.
            limit: Remaining byte budget for this file.

        Returns:
            File descriptor for the manifest.

        Raises:
            InvalidRequest: The file is unsafe or exceeds its budget.
        """
        file = resource_path(root, path)
        size = file.stat().st_size
        if size > limit:
            raise InvalidRequest("Resource exceeds size limit")
        digest = hashlib.sha256()
        with file.open("rb") as stream:
            remaining = size
            while data := stream.read(min(remaining + 1, 256 * 1024)):
                remaining -= len(data)
                if remaining < 0:
                    raise InvalidRequest("Resource changed while hashing")
                digest.update(data)
            if remaining:
                raise InvalidRequest("Resource changed while hashing")
        return cls(path, size, f"sha256:{digest.hexdigest()}")


def _json(value: Any) -> bytes:
    """Use the compact UTF-8 representation used by protocol frames."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def skill_digest(files: tuple[ResourceFile, ...]) -> str:
    """Compute the canonical digest of a Skill tree.

    Args:
        files: Validated files in any traversal order.

    Returns:
        SHA-256 of sorted path, byte count and digest triples.
    """
    tree = sorted((file.path, file.size, file.digest) for file in files)
    return f"sha256:{hashlib.sha256(_json(tree)).hexdigest()}"


def _description(value: str) -> str:
    """Collapse whitespace and remove control and formatting characters."""
    text = "".join(c if c.isprintable() else " " for c in value if c != "`")
    return " ".join(text.split())[:1024].rstrip()


def read_skill_description(path: Path) -> str:
    """Read a plain description from at most 64 KiB of Skill front matter.

    Args:
        path: Path to the Skill entry file.

    Returns:
        Single-line description or an empty string for missing or invalid YAML.
    """
    with path.open("rb") as stream:
        header = stream.read(64 * 1024).decode("utf-8-sig", errors="replace")
    match = re.match(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*\r?$", header, re.M | re.S)
    if not match:
        return ""
    # Inspect nodes without expanding YAML merges or constructing nested objects.
    try:
        node = yaml.compose(match[1], Loader=yaml.SafeLoader)
    except (yaml.YAMLError, RecursionError, ValueError):
        return ""
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            if (
                key.value == "description"
                and isinstance(value, yaml.ScalarNode)
                and value.tag == "tag:yaml.org,2002:str"
            ):
                return _description(value.value)
    return ""


def validate_skill_name(name: str) -> None:
    """Validate a Skill's single portable directory name.

    Args:
        name: Candidate Skill name.

    Raises:
        InvalidRequest: The name is invalid or longer than 64 characters.
    """
    validate_path(name)
    if name.startswith(".") or not re.fullmatch(r"[\w.-]{1,64}", name):
        raise InvalidRequest("Invalid Skill name")


@dataclass(frozen=True, slots=True)
class SkillSpec:
    """Describe a complete Skill tree without its contents or absolute paths."""

    name: str
    description: str
    size: int
    digest: str
    files: tuple[ResourceFile, ...]

    def __post_init__(self) -> None:
        validate_skill_name(self.name)
        if (
            not isinstance(self.description, str)
            or len(self.description) > 1024
            or self.description != _description(self.description)
            or type(self.size) is not int
            or not 0 <= self.size <= MAX_FILE_BYTES
            or not isinstance(self.files, tuple)
            or not all(isinstance(file, ResourceFile) for file in self.files)
            or not any(file.path in _SKILL_ENTRIES for file in self.files)
            or self.size != sum(file.size for file in self.files)
            or self.digest != skill_digest(self.files)
        ):
            raise InvalidRequest("Invalid Skill descriptor")
        validate_resource_paths(file.path for file in self.files)


def parse_skills(raw: Any) -> tuple[SkillSpec, ...]:
    """Parse the complete handshake list, including its aggregate limits.

    Args:
        raw: Runner-provided JSON value.

    Returns:
        Validated Skill descriptors.

    Raises:
        InvalidRequest: A descriptor or the complete list is invalid.
    """
    if not isinstance(raw, list) or len(raw) > _MAX_SKILLS:
        raise InvalidRequest("Invalid Skill list")
    try:
        if len(_json(raw)) > _MAX_SKILL_MANIFEST:
            raise InvalidRequest("Skill manifest exceeds 128 KiB")
    except (TypeError, ValueError) as exc:
        raise InvalidRequest("Invalid Skill manifest") from exc
    skills = []
    for item in raw:
        if (
            not isinstance(item, dict)
            or item.keys() != {"name", "description", "size", "digest", "files"}
            or not isinstance(item["files"], list)
        ):
            raise InvalidRequest("Invalid Skill descriptor")
        fields = dict(item)
        fields["files"] = tuple(ResourceFile.parse(file) for file in item["files"])
        skills.append(SkillSpec(**fields))
    validate_resource_paths(skill.name for skill in skills)
    if sum(s.size for s in skills) > _MAX_SKILLS_BYTES:
        raise InvalidRequest("Skills exceed 128 MiB")
    return tuple(skills)


def scan_skills(
    plugin_root: Path,
    default_name: str,
    *,
    sources: dict[tuple[str, str], str] | None = None,
) -> tuple[SkillSpec, ...]:
    """Discover and hash granted remote Skills in a worker thread.

    Args:
        plugin_root: Resolved plugin checkout.
        default_name: Plugin name for a single Skill at skills/SKILL.md.
        sources: Optional Runner lookup of declared paths relative to the plugin.

    Returns:
        Validated descriptors ready for the handshake.

    Raises:
        InvalidRequest: A Skill or its manifest exceeds the resource limits.
    """
    root = plugin_root / "skills"
    if root.is_symlink() or root.is_junction():
        raise InvalidRequest("Invalid Skills root")
    if not root.is_dir():
        return ()
    direct = any((root / entry).is_file() for entry in _SKILL_ENTRIES)
    result: list[SkillSpec] = []
    remaining = _MAX_SKILLS_BYTES
    budget = _MAX_SKILL_MANIFEST - 2
    for directory in (root,) if direct else root.iterdir():
        if directory.is_symlink() or directory.is_junction():
            raise InvalidRequest("Invalid Skill directory")
        if not directory.is_dir():
            continue
        if not any((directory / entry).is_file() for entry in _SKILL_ENTRIES):
            continue
        if len(result) >= _MAX_SKILLS:
            raise InvalidRequest("Too many Skills")
        name = default_name if direct else directory.name
        size = 0
        files = []
        for file in directory.rglob("*"):
            if file.is_symlink() or file.is_junction():
                raise InvalidRequest("Resource links are not supported")
            if file.is_dir():
                continue
            path = file.relative_to(directory).as_posix()
            descriptor = ResourceFile.from_file(
                directory, path, min(MAX_FILE_BYTES - size, remaining)
            )
            size += descriptor.size
            remaining -= descriptor.size
            budget -= len(_json(asdict(descriptor)))
            if budget < 0:
                raise InvalidRequest("Skill manifest exceeds 128 KiB")
            files.append(descriptor)
            if sources is not None:
                sources[name, path] = file.relative_to(plugin_root).as_posix()

        entry = next((f for f in files if f.path in _SKILL_ENTRIES), None)
        if entry is None:
            raise InvalidRequest("Missing Skill entry")
        description = read_skill_description(resource_path(directory, entry.path))
        tree = tuple(sorted(files, key=lambda f: f.path))
        result.append(SkillSpec(name, description, size, skill_digest(tree), tree))
    validate_resource_paths(skill.name for skill in result)
    if len(_json([asdict(skill) for skill in result])) > _MAX_SKILL_MANIFEST:
        raise InvalidRequest("Skill manifest exceeds 128 KiB")
    return tuple(sorted(result, key=lambda skill: skill.name))
