"""An export render runs off the worker's event loop.

Pure: it exercises `jobs._offload`, the thread hop every synchronous renderer in the export
job takes so the loop keeps servicing `worker.claimed`'s claim renewal (§24.3).
"""

from __future__ import annotations

import threading

from eulen.workspace import jobs as workspace_jobs


async def test_a_synchronous_renderer_runs_on_another_thread() -> None:
    loop_thread = threading.get_ident()

    worker_thread = await workspace_jobs._offload(threading.get_ident)

    assert worker_thread != loop_thread
