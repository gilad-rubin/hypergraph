"""Worker internals for the durable host: the name it holds, the bounded drain.

There used to be an exclusive OS lock on the whole Run Home here — one ``fcntl.flock`` on
``<db path>.lock``, taken at ``work_forever()`` startup, refusing a second
worker on the same Run Home by name. It is gone. The lock did not answer
"is this half-finished Run dead, or is another worker holding it?"; it made
the question unaskable, and paid for that with a rule nobody wanted: a
notebook or a maintenance script could configure durable work but never
execute any, even work only it could build.

The lease answers it instead. Each claim is a compare-and-set that stamps
``claimed_by`` and ``lease_until`` on the row (``RunHome._claim_eligible``),
the holder renews while it works (``_renew_leases``), and a claim whose
lease ran out is adopted by whoever is still polling
(``_reclaim_expired``). Expiry proves nothing about the old worker, so the
safety property is not the lease but ``claim_seq``: an adopted submission
carries a new claim, and the presumed-dead worker's release matches no row.
That is the standard shape — SQS's visibility timeout, Kafka's session
timeout, Oban's ``locked_by`` plus rescue sweep — and it is why several
workers may now share one Home.

All of that is keyed on the worker's NAME: which claims it renews, which it
surrenders, which it adopts on sight at startup. A name therefore has to mean
one live process, and ``hold_worker_name`` is what makes it so.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import uuid
from collections.abc import Iterator

from hypergraph.runners._shared.stop import WorkerStop

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows only
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger("hypergraph.host")


@contextlib.contextmanager
def hold_worker_name(lock_base: str, worker_id: str) -> Iterator[str]:
    """Yield the name this worker claims under: ``worker_id``, or a name of its own.

    The OS drops a dead process's lock, so only a restart takes the name, and its claims, back.
    """
    path = f"{lock_base}.{hashlib.sha256(worker_id.encode()).hexdigest()[:16]}.worker"
    lock = _try_lock(path)
    if lock is None:
        own_name = f"{worker_id}@{uuid.uuid4().hex[:8]}"
        logger.warning(
            "Worker name %r could not be held on this Run Home: another live worker has it, or its lock file %s cannot be locked. "
            "This worker runs as %r, and claims an earlier %r left behind wait for their lease. "
            "How to fix: give every live worker its own worker_id.",
            worker_id,
            path,
            own_name,
            worker_id,
        )
        yield own_name
        return
    try:
        yield worker_id
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)
        os.close(lock)


def _try_lock(path: str) -> int | None:
    """The locked descriptor of ``path``, or None when this process cannot hold it."""
    if fcntl is None:
        return None
    while True:
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
        except OSError:
            return None
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(descriptor)
            return None
        with contextlib.suppress(FileNotFoundError):
            if os.path.samestat(os.fstat(descriptor), os.stat(path)):
                return descriptor
        os.close(descriptor)


async def _drain(tasks: set[asyncio.Task], drain_timeout: float, stop: WorkerStop) -> None:
    """Bounded drain: await active runs, then cancel what outlives the bound.

    ``stop`` is marked first, so the runs it cancels know the cancellation is the worker's, not theirs.
    """
    pending = [task for task in tasks if not task.done()]
    if not pending:
        return
    _, still_pending = await asyncio.wait(pending, timeout=drain_timeout)
    if still_pending:
        stop.cancelling = True
    for task in still_pending:
        task.cancel()
    if still_pending:
        await asyncio.gather(*still_pending, return_exceptions=True)
