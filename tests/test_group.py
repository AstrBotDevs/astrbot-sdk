import asyncio
import json
import logging
import os
import sys
from pathlib import Path

import pytest

from astrbot_plugin.capabilities import CapabilityGrant, CapabilitySet
from astrbot_plugin.errors import HostUnavailable, RemotePluginError
from astrbot_plugin.protocol import CancelFrame
from astrbot_plugin.runtime import PluginClient, StdioRunner

from .test_stdio_transport import write_plugin

LOGGER = logging.getLogger(__name__)
PLUGIN = """
import os
from astrbot_plugin import Star, on

class TestPlugin(Star):
    @on.command("who")
    async def who(self):
        if "directory" in self.config:
            assert str(self.context.data_dir) == self.config["directory"]
            assert self.context.data_dir == self.context.storage.data_dir
        name = await self.context.storage.get(self.config["key"])
        yield f"{os.getpid()}:{name}"
        yield "done"
"""


@pytest.mark.parametrize("size", [1, 2])
async def test_stdio_plugin_logs_reach_host_with_source_and_level(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, size: int
) -> None:
    roots = [tmp_path / f"member{i}" for i in range(size)]
    for root in roots:
        write_plugin(
            root,
            """
from astrbot_plugin import Star, on

class TestPlugin(Star):
    @on.command("log")
    async def log(self):
        self.logger.debug("filtered")
        print("unrelated diagnostic", end="")
        self.context.logger.info("你好 %s\\nsecond line", self.config)
        self.logger.warning("warning")
        return "ok"
""",
        )
    logger = logging.Logger("host", logging.INFO)
    logger.addHandler(caplog.handler)
    worker = await StdioRunner.spawn(
        roots, python_executable=sys.executable, env={}, logger=logger
    )
    try:
        for root in roots:
            client = worker.client(
                root, capability_handler=None, logger=logger, start_timeout=10
            )
            try:
                await client.start(config=root.name)
                assert [r.message.text async for r in client.invoke("log")] == ["ok"]
            finally:
                await client.close()
    finally:
        await worker.close()

    assert caplog.record_tuples == [
        (f"astrbot.plugin.plugin_{root.name}", level, message)
        for root in roots
        for level, message in (
            (logging.INFO, f"你好 {root.name}\nsecond line"),
            (logging.WARNING, "warning"),
        )
    ]
    assert [Path(record.pathname) for record in caplog.records] == [
        root.resolve() / "main.py" for root in roots for _ in range(2)
    ]


@pytest.mark.parametrize("before_handshake", [False, True])
async def test_single_runner_uses_the_same_channel_contract(
    tmp_path: Path, before_handshake: bool
) -> None:
    root = tmp_path / "solo"
    write_plugin(root, PLUGIN)
    worker = await StdioRunner.spawn(
        [root], python_executable=sys.executable, env={}, logger=LOGGER
    )
    try:
        peer = worker.client(
            root, capability_handler=None, logger=LOGGER, start_timeout=10
        )
        assert isinstance(peer, PluginClient)
        if before_handshake:
            worker.kill_process()
            assert await asyncio.wait_for(worker.wait_exited(), timeout=5) != 0
            await peer.close()
            return
        await peer.start()
        assert await peer.ping()
        with pytest.raises(ValueError):
            worker.claim(root)
        await peer.close()
        assert await asyncio.wait_for(worker.wait_exited(), timeout=5) == 0
    finally:
        await worker.close()


async def test_group_binds_peers_and_unloads_one_member(tmp_path: Path) -> None:
    a, b, bad = (tmp_path / name for name in ("a", "b", "bad"))
    for root in (a, b):
        write_plugin(root, PLUGIN, required_capabilities=("storage.kv",))
    write_plugin(bad, 'raise ValueError("startup failed")')

    async def read(grant, op, payload):
        assert op == "get" and payload["key"] == grant.scope["owner"]
        return {"value": grant.scope["owner"]}

    paths = {str(p.resolve()): str(tmp_path / "files" / p.name) for p in (a, b, bad)}
    group = await StdioRunner.spawn(
        [a, b, bad],
        python_executable=sys.executable,
        env={"ASTRBOT_SDK_DATA_DIRS": json.dumps(paths)},
        logger=LOGGER,
    )

    def member(root):
        return group.client(
            root, capability_handler=read, logger=LOGGER, start_timeout=10
        )

    async def start(client, name):
        await client.start(
            config={"key": name, "directory": str(tmp_path / "files" / name)},
            granted_capabilities=CapabilitySet(
                [CapabilityGrant("storage.kv", {"owner": name})]
            ),
        )

    first, second = member(a), member(b)
    try:
        with pytest.raises(RemotePluginError):
            await member(bad).start()
        await asyncio.gather(start(first, "a"), start(second, "b"))
        left, right = first.invoke("who"), second.invoke("who")
        x, y = await asyncio.gather(anext(left), anext(right))
        pid, owner = x.message.text.split(":")
        assert int(pid) != os.getpid() and owner == "a"
        assert y.message.text == f"{pid}:b"
        await left.aclose()
        await first.close()
        assert not first.is_running and second.is_running
        with pytest.raises(ValueError):
            member(a)
        assert [r.message.text async for r in right] == ["done"]
        assert [r.message.text async for r in second.invoke("who")] == [
            f"{pid}:b",
            "done",
        ]
    finally:
        await asyncio.gather(first.close(), second.close())
        await group.close()
    assert await group.wait_exited() == 0


async def test_group_crash_fails_pending_calls_and_cancels_host_work(
    tmp_path: Path,
) -> None:
    roots = [tmp_path / "a", tmp_path / "b"]
    for root in roots:
        write_plugin(root, PLUGIN)
    waiting = asyncio.Queue()
    cancelled = []

    async def block(grant, op, payload):
        waiting.put_nowait(payload["key"])
        try:
            await asyncio.Future()
        finally:
            cancelled.append(payload["key"])

    group = await StdioRunner.spawn(
        roots, python_executable=sys.executable, env={}, logger=LOGGER
    )
    clients = [
        group.client(root, capability_handler=block, logger=LOGGER, start_timeout=10)
        for root in roots
    ]
    try:
        for client, root in zip(clients, roots, strict=True):
            await client.start(config={"key": root.name})
        async with asyncio.timeout(5):
            pending = [
                asyncio.create_task(anext(client.invoke("who"))) for client in clients
            ]
            assert {await waiting.get(), await waiting.get()} == {"a", "b"}
            group.kill_process()
            replies = await asyncio.gather(*pending, return_exceptions=True)
            assert all(isinstance(r, HostUnavailable) for r in replies)
            assert await group.wait_exited() != 0
            assert sorted(cancelled) == ["a", "b"]
    finally:
        await asyncio.gather(*(client.close() for client in clients))
        await group.close()


async def test_late_frames_after_shutdown_do_not_block_siblings(tmp_path: Path) -> None:
    roots = [tmp_path / "a", tmp_path / "b"]
    for root in roots:
        write_plugin(root, PLUGIN)
    group = await StdioRunner.spawn(
        roots, python_executable=sys.executable, env={}, logger=LOGGER
    )
    first, second = [
        group.client(root, capability_handler=None, logger=LOGGER, start_timeout=10)
        for root in roots
    ]
    try:
        await asyncio.gather(first.start(), second.start())
        # Race in-flight cancellations against shutdown, before the slot EOF.
        await first._request("shutdown", {})
        for i in range(16):
            await first._send(CancelFrame(id=f"late-{i}"))
        async with asyncio.timeout(2):
            await second.ping()
    finally:
        await group.close()
        await asyncio.gather(first.close(), second.close())
