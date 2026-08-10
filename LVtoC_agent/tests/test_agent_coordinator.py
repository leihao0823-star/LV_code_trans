import json
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from lv_trans.agents import AgentCoordinator
from lv_trans.agents.contracts import AgentStatus, AgentTaskContext, SubVIParseRequest
from lv_trans.agents.coordinator import _parse_subvi_worker
from lv_trans.concurrency import WorkerPoolConfig


PSEUDO = """\
left=1
right=2
result=left+right
"""


def _timed_parse_worker(output_root, request):
    started = time.monotonic()
    time.sleep(0.25)
    result = _parse_subvi_worker(output_root, request)
    finished = time.monotonic()
    timing_root = Path(output_root) / "timings"
    timing_root.mkdir(parents=True, exist_ok=True)
    (timing_root / "{}.json".format(request.context.task_id)).write_text(
        json.dumps({"started": started, "finished": finished}),
        encoding="utf-8",
    )
    return result


def _request(root: Path, name: str, task_id: str) -> SubVIParseRequest:
    vi_path = root / name
    vi_path.write_bytes(b"")
    return SubVIParseRequest(
        context=AgentTaskContext(
            run_id="run-1",
            task_id=task_id,
            output_root=str(root / "agent-output"),
        ),
        vi_path=str(vi_path),
        pseudo_code=PSEUDO,
        subvi_info="",
    )


def test_coordinator_returns_stable_compact_results_and_artifacts():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        coordinator = AgentCoordinator(root / "agent-output")
        results, aggregate = coordinator.parse_subvis(
            [
                _request(root, "B.vi", "b"),
                _request(root, "A.vi", "a"),
            ]
        )

        assert [Path(item.vi_path).name for item in results] == ["A.vi", "B.vi"]
        assert all(item.status == AgentStatus.SUCCEEDED for item in results)
        assert all(item.ir_artifact and Path(item.ir_artifact.path).is_file() for item in results)
        assert aggregate.total == 2
        assert aggregate.succeeded == 2
        text = aggregate.model_text(max_chars=2000)
        assert "left=1" not in text
        assert "A.vi" in text and "B.vi" in text


def test_parallel_parse_matches_sync_hashes_and_tasks_overlap():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        requests = [
            _request(root, "{}.vi".format(name), name.lower())
            for name in ("D", "B", "A", "C")
        ]
        config = WorkerPoolConfig(
            max_workers=2,
            sync_threshold=0,
            poll_interval_seconds=0.01,
        )
        sync_results, _sync_aggregate = AgentCoordinator(
            root / "sync-output",
            pool_config=config,
        ).parse_subvis(requests, execution_mode="sync")
        parallel_results, parallel_aggregate = AgentCoordinator(
            root / "parallel-output",
            pool_config=config,
            parse_worker=_timed_parse_worker,
        ).parse_subvis(requests, execution_mode="parallel")

        assert [item.vi_path for item in parallel_results] == [
            item.vi_path for item in sync_results
        ]
        assert [item.ir_hash for item in parallel_results] == [
            item.ir_hash for item in sync_results
        ]
        assert all(item.status == AgentStatus.SUCCEEDED for item in parallel_results)
        assert parallel_aggregate.usage["parallelism"] == {
            "mode": "parallel",
            "workers": 2,
            "tasks": 4,
        }

        timings = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in (root / "parallel-output" / "timings").glob("*.json")
        ]
        assert len(timings) == 4
        assert any(
            left["started"] < right["finished"]
            and right["started"] < left["finished"]
            for index, left in enumerate(timings)
            for right in timings[index + 1 :]
        )


def test_parallel_cancellation_never_reports_unfinished_tasks_as_success():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        requests = [
            _request(root, "{}.vi".format(name), name.lower())
            for name in ("A", "B", "C", "D")
        ]
        stop_event = threading.Event()
        timer = threading.Timer(0.1, stop_event.set)
        timer.start()
        try:
            results, aggregate = AgentCoordinator(
                root / "parallel-output",
                pool_config=WorkerPoolConfig(
                    max_workers=2,
                    sync_threshold=0,
                    poll_interval_seconds=0.01,
                ),
                parse_worker=_timed_parse_worker,
            ).parse_subvis(
                requests,
                execution_mode="parallel",
                stop_event=stop_event,
            )
        finally:
            timer.cancel()

        assert all(item.status == AgentStatus.CANCELED for item in results)
        assert aggregate.succeeded == 0
        assert aggregate.canceled == 4
