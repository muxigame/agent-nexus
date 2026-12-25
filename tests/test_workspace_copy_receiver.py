import base64
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from agent_nexus import accounts
from agent_nexus.storage_policy import Storage, StorageError
from agent_nexus.workspace_storage import Authority


@pytest.mark.asyncio
async def test_receiver_checks_real_paths_parts_and_active_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "switching_supported", lambda: False)
    root = tmp_path.resolve()
    workspace, cache, outside = (root / n for n in ("workspace", "cache", "outside"))
    for folder in (workspace, cache, outside):
        folder.mkdir()
    Storage(root).save({"work_directory": str(workspace), "cache_directory": str(cache)})
    epoch, unlocked = ["fixture-epoch"], [True]
    manager = Authority(Storage(root), lambda: epoch[0], device_id="fixture-device")
    service = ("device", "fixture-plugin")

    async def prove(path, *, require_dir):
        assert Path(path).is_absolute()
        if require_dir:
            assert Path(path).is_dir()

    async def grant(scope):
        reply = await manager.open({"scope": scope, "workdir": str(workspace)}, epoch[0], prove, service=service)
        return {"scope": scope, "lease_id": reply["lease_id"]}

    one, two = await grant("fixture-scope-one"), await grant("fixture-scope-two")

    async def rpc(op, auth=one, **args):
        return await manager.copy_rpc({**args, **auth, "op": op}, epoch[0], prove,
                                      service=service, unlocked=lambda: unlocked[0])

    data = b"fixture bytes"
    encoded = base64.b64encode(data).decode()
    expected = hashlib.sha256(data).hexdigest()
    opts = {"base": str(workspace), "rel": ["file.txt"], "size": len(data), "on_exists": "error"}
    original = workspace / "file.txt"
    try:
        for overrides in ({"base": str(outside)}, {"rel": ["..", "escape"]},
                          {"rel": [".anx-owned-copy-fake"]}, {"resume": True}):
            with pytest.raises(StorageError):
                await rpc("begin", **{**opts, **overrides})
        upload = (await rpc("begin", **opts))["id"]
        with pytest.raises(StorageError):
            await rpc("write", two, id=upload, offset=0, data=encoded)
        await rpc("write", id=upload, offset=0, data=encoded)
        with pytest.raises(StorageError, match="校验"):
            await rpc("end", id=upload, sha256="0" * 64)
        assert not original.exists() and not list(workspace.glob(".anx-owned-copy-*"))

        original.write_bytes(b"previous")
        with pytest.raises(StorageError):
            await rpc("begin", **opts)
        upload = (await rpc("begin", **{**opts, "on_exists": "overwrite"}))["id"]
        await rpc("write", id=upload, offset=0, data=encoded)
        assert (await rpc("end", id=upload, sha256=expected))["checked"] and original.read_bytes() == data

        link = workspace / "redirect"
        if os.name == "nt":
            result = subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                                    capture_output=True)
            assert result.returncode == 0
        else:
            link.symlink_to(outside, target_is_directory=True)
        with pytest.raises(StorageError):
            await rpc("begin", **{**opts, "rel": ["redirect", "escaped"]})
        assert not (outside / "escaped").exists()

        pending = (await rpc("begin", **{**opts, "rel": ["parent", "nested.txt"]}))["id"]
        parent = workspace / "parent"
        if os.name == "nt":
            with pytest.raises(OSError):
                parent.rename(workspace / "moved-parent")
        else:
            parent.rename(workspace / "moved-parent")
            parent.mkdir()
            with pytest.raises(StorageError, match="父目录"):
                await rpc("write", id=pending, offset=0, data=encoded)
        assert not (parent / "nested.txt").exists()

        unlocked[0] = False
        with pytest.raises(StorageError, match="锁定"):
            await rpc("begin", **{**opts, "rel": ["locked.txt"]})
        assert not list(workspace.rglob(".anx-owned-copy-*"))
        unlocked[0] = True
        pending = (await rpc("begin", two, **{**opts, "rel": ["pending.txt"]}))["id"]
        await manager.close(two, epoch[0])
        with pytest.raises(StorageError, match="撤销"):
            await rpc("write", two, id=pending, offset=0, data=encoded)
        assert not list(workspace.rglob(".anx-owned-copy-*"))
        pending = (await rpc("begin", **{**opts, "rel": ["pending.txt"]}))["id"]
        epoch[0] = "next-epoch"
        with pytest.raises(StorageError):
            await rpc("write", id=pending, offset=0, data=encoded)
        assert not list(workspace.rglob(".anx-owned-copy-*"))
    finally:
        await manager.copy_reap(close=True)
