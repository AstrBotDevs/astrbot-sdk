"""Skill discovery, protocol limits and remote resource streaming."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import asdict, replace
from pathlib import Path

import pytest
import yaml

from astrbot_plugin import __version__
from astrbot_plugin.capabilities import CapabilitySet
from astrbot_plugin.errors import InvalidRequest, RemotePluginError
from astrbot_plugin.resources import (
    MAX_FILE_BYTES,
    ResourceFile,
    SkillSpec,
    parse_skills,
    read_skill_description,
    scan_skills,
    skill_digest,
    validate_resource_paths,
)
from astrbot_plugin.runtime import StdioPluginClient
from astrbot_plugin.views import view_manifest
from tests.test_stdio_transport import write_plugin
from tests.test_views import PLUGIN, add_views
from tests.test_ws_transport import ListenerHarness, spawn_ws_runner

GRANTS = CapabilitySet.from_ids("skill.provide")
DIGEST = "sha256:" + "a" * 64


@pytest.mark.parametrize(
    "path",
    [
        "",
        ".",
        "..",
        "a/../b",
        "a/./b",
        "/a",
        "a//b",
        "a/",
        "a\\b",
        "C:secret",
        "a/file:stream",
        "a/COM1.txt",
        "aux",
        "NUL .png",
        "a/LPT¹",
        "a.",
        "a ",
        "a\x00",
        "a\n",
        "a\u202e",
        "a?",
        "a" * 256,
    ],
)
def test_reject_nonportable_paths(path: str) -> None:
    with pytest.raises(InvalidRequest):
        ResourceFile.parse({"path": path, "size": 1, "digest": DIGEST})


@pytest.mark.parametrize(
    "paths",
    [
        ("d/a", "d/a"),
        ("A", "a"),
        ("A/b", "a/b"),
        ("d/a", "D/b"),
        ("a", "a/b"),
        ("a/b", "a"),
        ("é", "e\u0301"),
    ],
)
def test_reject_aliases_and_file_directory_conflicts(paths: tuple[str, str]) -> None:
    with pytest.raises(InvalidRequest):
        validate_resource_paths(paths)


def test_skill_layout_digest_and_description(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    (root / "assets").mkdir(parents=True)
    entry = root / "skill.md"
    entry.write_text(
        "---\r\nname: ignored\r\ndescription: |\r\n  first\r\n  `second`\r\n"
        "---\r\nBody text",
        encoding="utf-8-sig",
    )
    asset = root / "assets" / "示例.md"
    asset.write_bytes(b"123")
    (spec,) = scan_skills(tmp_path, "direct")
    assert spec.name == "direct" and spec.description == "first second"
    assert {file.path for file in spec.files} == {"skill.md", "assets/示例.md"}
    assert spec.digest == skill_digest(tuple(reversed(spec.files)))
    asset.write_bytes(b"456")
    assert scan_skills(tmp_path, "direct")[0].digest != spec.digest
    asset.rename(root / "other")
    assert scan_skills(tmp_path, "direct")[0].digest != spec.digest
    entry.write_text("---\ndescription: " + "音" * 1100 + "\n---", encoding="utf-8")
    assert read_skill_description(entry) == "音" * 1024
    entry.write_bytes(b"---\ndescription: " + b"x" * 65536 + b"\n---")
    assert read_skill_description(entry) == ""
    entry.write_bytes(b"---\ndescription: [a, b]\n---")
    assert read_skill_description(entry) == ""


def test_invalid_skill_descriptors_and_limits() -> None:
    file = ResourceFile("SKILL.md", MAX_FILE_BYTES, DIGEST)
    spec = SkillSpec("demo", "Demo", file.size, skill_digest((file,)), (file,))
    raw = json.loads(json.dumps(asdict(spec)))
    assert parse_skills([raw]) == (spec,)
    for value in [
        dict(raw, name="x" * 65),
        dict(raw, name="a/b"),
        dict(raw, size=True),
        dict(raw, description="demo\nmalformed"),
        dict(raw, description="x" * 1025),
        dict(raw, size=0),
        dict(raw, files=[]),
        dict(raw, digest=DIGEST),
        dict(raw, files=[dict(raw["files"][0], size=True)]),
        dict(raw, files=[dict(raw["files"][0], digest="bad")]),
        dict(raw, files=[dict(raw["files"][0], size=MAX_FILE_BYTES + 1)]),
    ]:
        with pytest.raises(InvalidRequest):
            parse_skills([value])
    with pytest.raises(InvalidRequest, match="Conflicting"):
        parse_skills([raw, dict(raw, name="DEMO")])
    with pytest.raises(InvalidRequest, match="128 MiB"):
        parse_skills([dict(raw, name=f"skill{i}") for i in range(5)])
    with pytest.raises(InvalidRequest, match="128 KiB"):
        parse_skills([dict(raw, files=raw["files"] * 2000)])
    with pytest.raises(InvalidRequest, match="Skill list"):
        parse_skills([raw] * 65)


def test_unauthorized_skill_handshake() -> None:
    client = StdioPluginClient(None)
    with pytest.raises(InvalidRequest, match="unauthorized"):
        client._parse_handshake(
            {
                "protocol_version": 1,
                "sdk_version": __version__,
                "plugin": {
                    "id": "a/b",
                    "name": "b",
                    "version": "1",
                    "schema_version": 2,
                },
                "handlers": [],
                "capabilities": ["skill.provide"],
                "skills": [{}],
            }
        )


def test_reject_oversize_files_and_links(tmp_path: Path) -> None:
    root = tmp_path / "skills" / "demo"
    root.mkdir(parents=True)
    (root / "SKILL.md").write_bytes(b"x")
    large = root / "asset"
    with large.open("wb") as stream:
        stream.truncate(MAX_FILE_BYTES)
    with pytest.raises(InvalidRequest, match="limit"):
        scan_skills(tmp_path, "unused")
    large.unlink()
    large.symlink_to(root / "SKILL.md")
    with pytest.raises(InvalidRequest, match="links"):
        scan_skills(tmp_path, "unused")
    add_views(tmp_path)
    link = tmp_path / "views" / "demo" / "link"
    link.symlink_to(root / "SKILL.md")
    with pytest.raises(InvalidRequest, match="links"):
        view_manifest(tmp_path, (), True)


def test_remote_view_manifest_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_views(tmp_path)
    declarations = ({"name": "demo", "icon": "missing.png"},)
    assert view_manifest(tmp_path, declarations, True)["icons"] == {}
    icon = tmp_path / "missing.png"
    icon.write_bytes(b"png")
    monkeypatch.setattr("astrbot_plugin.views._MAX_FILES", 2)
    with pytest.raises(InvalidRequest, match="Too many"):
        view_manifest(tmp_path, declarations, True)
    icon.write_bytes(b"x" * (512 * 1024 + 1))
    with pytest.raises(InvalidRequest, match="limit"):
        view_manifest(tmp_path, declarations, True)
    with (tmp_path / "views" / "demo" / "app.js").open("wb") as stream:
        stream.truncate(MAX_FILE_BYTES + 1)
    with pytest.raises(InvalidRequest, match="limit"):
        view_manifest(tmp_path, (), True)


async def test_local_startup_skips_resource_scans(tmp_path: Path) -> None:
    root = tmp_path / "local"
    write_plugin(root, PLUGIN, required_capabilities=("skill.provide",))
    # Scanning either tree would fail because its root is a link.
    (root / "skills").symlink_to(root, target_is_directory=True)
    (root / "views").symlink_to(root, target_is_directory=True)
    client = StdioPluginClient(root)
    try:
        handshake = await client.start(granted_capabilities=GRANTS)
        assert handshake.skills == ()
        with pytest.raises(RemotePluginError):
            await anext(client.invoke_skill("local", "SKILL.md"))
    finally:
        await client.close()


@pytest.mark.parametrize(
    "declared,granted", [(False, True), (True, False), (True, True)]
)
async def test_remote_skill_and_view_streams(
    tmp_path: Path, declared: bool, granted: bool
) -> None:
    root = tmp_path / "remote"
    write_plugin(root, PLUGIN)
    add_views(root)
    icon = root / "icon.png"
    icon.write_bytes(b"icon")
    metadata = root / "metadata.yaml"
    data = yaml.safe_load(metadata.read_text("utf-8"))
    data["views"] = [{"name": "demo", "icon": "icon.png"}]
    if declared:
        data["capabilities"]["optional"] = [{"id": "skill.provide"}]
    metadata.write_text(yaml.safe_dump(data), "utf-8")
    skill = root / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_bytes(b"---\ndescription: Example\n---\nread me")
    payload = b"binary" * 100_000
    asset = skill / "asset"
    asset.write_bytes(payload)
    async with ListenerHarness("token") as harness:
        process = await spawn_ws_runner(root, harness.url, "token")
        client = await harness.next_client()
        try:
            handshake = await client.start(
                granted_capabilities=GRANTS if granted else None
            )
            if not (declared and granted):
                assert handshake.skills == ()
                with pytest.raises(RemotePluginError):
                    await anext(client.invoke_skill("demo", "SKILL.md"))
                return

            (spec,) = handshake.skills
            assert spec.name == "demo" and spec.description == "Example"
            assert handshake == replace(handshake, skills=())
            items = [item async for item in client.invoke_skill("demo", "asset")]
            assert items[0]["info"]["size"] == len(payload)
            assert b"".join(item["chunk"] for item in items[1:]) == payload
            (skill / "new").write_bytes(b"new")
            for path in ["new", "../SKILL.md", "SKILL.md/..", "../../metadata.yaml"]:
                with pytest.raises(RemotePluginError):
                    await anext(client.invoke_skill("demo", path))
            pending = client.invoke_skill("demo", "asset")
            assert "info" in await anext(pending)
            asset.unlink()
            asset.symlink_to(metadata)
            with pytest.raises(RemotePluginError):
                await anext(pending)
            with pytest.raises(RemotePluginError):
                await anext(client.invoke_skill("demo", "asset"))

            plain = [item async for item in client.invoke_views("manifest")]
            assert "icons" not in plain[0]["info"]
            assert "digest" not in plain[0]["info"]["pages"][0]["files"][0]
            manifest = [
                item async for item in client.invoke_views("manifest", digests=True)
            ]
            info = manifest[0]["info"]
            assert ResourceFile.parse(info["icons"]["demo"]) == ResourceFile(
                "icon.png", 4, "sha256:" + hashlib.sha256(b"icon").hexdigest()
            )
            for raw in info["pages"][0]["files"]:
                assert ResourceFile.parse(raw) == ResourceFile.from_file(
                    root / "views" / "demo", raw["path"]
                )
            result = [
                item async for item in client.invoke_views("icon", "demo", "icon.png")
            ]
            assert result == [{"chunk": b"icon"}]
        finally:
            await client.close()
            await asyncio.wait_for(process.wait(), timeout=10)
