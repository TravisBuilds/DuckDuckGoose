"""Replay exported workflow histories against this checkout's workflows, before a worker deploy.

Export the history of every run that is still open on the live Temporal server, then replay them
with the code to be deployed:

    temporal workflow list --query 'ExecutionStatus="Running"'
    temporal workflow show --workflow-id <id> --output json > histories/<id>.json
    python scripts/replay_histories.py histories/*.json

A file is either the CLI's export (``{"events": [...]}``, the workflow id is its file name) or a
replay fixture (``{"workflow_id": ..., "history": {"events": [...]}}``, tests/fixtures/replay/).
Prints one line per history; exits 1 when any history does not replay, 2 when no file is given.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def load_history(path: Path) -> WorkflowHistory:
    doc = json.loads(path.read_text())
    if "history" in doc:
        return WorkflowHistory.from_json(doc.get("workflow_id") or path.stem, doc["history"])
    return WorkflowHistory.from_json(path.stem, doc)


async def replay(paths: list[Path]) -> list[tuple[Path, BaseException | None]]:
    from hfvg.temporal_converter import temporal_data_converter
    from hfvg.worker import PRODUCTION_WORKFLOWS

    replayer = Replayer(workflows=PRODUCTION_WORKFLOWS, data_converter=temporal_data_converter)
    results = []
    for path in paths:
        result = await replayer.replay_workflow(load_history(path), raise_on_replay_failure=False)
        results.append((path, result.replay_failure))
    return results


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    results = asyncio.run(replay([Path(arg) for arg in argv]))
    for path, failure in results:
        print(f"OK   {path}" if failure is None else f"FAIL {path}: {failure!r}")
    failed = sum(failure is not None for _, failure in results)
    print(f"{len(results) - failed} replayed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
