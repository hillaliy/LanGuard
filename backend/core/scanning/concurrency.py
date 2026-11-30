from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from django.conf import settings


@contextmanager
def concurrent_probes(probes):
    """Run network-only probes in parallel and provide their results in order.

    Probes run on worker threads, so they must not touch the database.
    """
    executor = ThreadPoolExecutor(
        max_workers=max(1, settings.SCAN_PROBE_CONCURRENCY),
        thread_name_prefix="scan-probe",
    )
    try:
        futures = deque(executor.submit(probe) for probe in probes)
        yield (futures.popleft().result() for _ in range(len(futures)))
    finally:
        # A failed scan does not wait for probes that have not started.
        executor.shutdown(wait=True, cancel_futures=True)
