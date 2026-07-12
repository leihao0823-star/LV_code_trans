"""共享SDK锁与bundle输出测试：并发回灌不互相覆盖，存档目录可import。"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.pipeline.convert_merge import merge_sdk_into_shared, shared_sdk_lock
from lv_trans.sdk import SDKLibrary


IR = {"params": [{"name": "x", "type": "F64"}], "returns": [{"name": "y"}]}


def test_lock_created_and_released(tmp_path):
    shared = tmp_path / "shared"
    with shared_sdk_lock(shared):
        assert (shared / ".lock").exists()
    assert not (shared / ".lock").exists()


def test_lock_busy_times_out(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / ".lock").touch()  # 他人持锁
    with pytest.raises(TimeoutError):
        with shared_sdk_lock(shared, timeout=0.3):
            pass
    (shared / ".lock").unlink()


def test_stale_lock_is_broken(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    lock = shared / ".lock"
    lock.touch()
    old = time.time() - 3600
    os.utime(lock, (old, old))  # 伪造宿主进程已死1小时
    with shared_sdk_lock(shared, timeout=1.0, stale_after=300.0):
        assert lock.exists()
    assert not lock.exists()


def test_concurrent_merges_do_not_lose_data(tmp_path):
    shared = tmp_path / "shared"

    def worker(name: str):
        sdk = SDKLibrary()
        sdk.add_converted_vi(str(tmp_path / f"{name}.vi"), IR, f"# {name}\n")
        merge_sdk_into_shared(sdk, shared)

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("proj_a", "proj_b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    final = SDKLibrary.load(shared)
    # 无锁时后写者覆盖先写者只剩1个；持锁串行后两个都在
    assert len(final.converted_functions) == 2
    assert set(final.converted_python.values()) == {"# proj_a\n", "# proj_b\n"}


def test_merge_writes_importable_bundle(tmp_path):
    shared = tmp_path / "shared"
    sdk = SDKLibrary()
    sdk.enums["Mode"] = {"A": 0}
    sdk.clusters["Point"] = {"x": "F64"}
    merge_sdk_into_shared(sdk, shared)

    for fname in ("__init__.py", "enums.py", "dataclasses.py", "helpers.py"):
        assert (shared / fname).exists(), fname
    assert "class Mode:" in (shared / "enums.py").read_text(encoding="utf-8")
    assert "class Point:" in (shared / "dataclasses.py").read_text(encoding="utf-8")
    # bundle 文件不干扰存档再次加载
    reloaded = SDKLibrary.load(shared)
    assert reloaded.enums == {"Mode": {"A": 0}}
