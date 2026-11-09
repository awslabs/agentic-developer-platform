"""Read complete original EKS audit history in finite concurrent time windows."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock

from .provider_authority import require

DAY_MS = 86_400_000
MAX_EVENTS = 10_000
WORKERS = 4


def read(client, *, group, namespace, pattern, start, end):
    require(type(start) is int and type(end) is int and 0 <= start <= end)
    require(end - start <= 31 * DAY_MS)
    # FilterLogEvents includes both endpoint milliseconds. Each next window
    # starts at the following millisecond: no omitted or duplicated boundary.
    # https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_FilterLogEvents.html
    windows = [
        (left, min(left + DAY_MS - 1, end)) for left in range(start, end + 1, DAY_MS)
    ]
    stopped, lock = Event(), Lock()
    count = 0
    first_failure = None

    def window(bounds):
        nonlocal count, first_failure
        result = []
        try:
            require(not stopped.is_set())
            for page in client.get_paginator("filter_log_events").paginate(
                logGroupName=group,
                logStreamNamePrefix="kube-apiserver-audit-",
                startTime=bounds[0],
                endTime=bounds[1],
                filterPattern=pattern,
            ):
                require(not stopped.is_set())
                for event in page.get("events", []):
                    if not event["logStreamName"].startswith("kube-apiserver-audit-"):
                        continue
                    value = json.loads(event["message"])
                    if value.get("objectRef", {}).get("namespace") != namespace:
                        continue
                    with lock:
                        count += 1
                        require(count <= MAX_EVENTS)
                    result.append((event, value))
            return result
        except Exception as error:
            with lock:
                if first_failure is None:
                    first_failure = error
                stopped.set()
            raise

    # Preserve pagination order within each disjoint window. Every started
    # request joins before returning, including when another window refuses.
    with ThreadPoolExecutor(max_workers=min(WORKERS, len(windows))) as pool:
        futures = [pool.submit(window, bounds) for bounds in windows]
        results = []
        for future in futures:
            try:
                results.extend(future.result())
            except Exception:
                # The first actual failure is retained before cancellation is
                # signaled, so an earlier window cannot mask an AWS denial.
                pass
    if first_failure is not None:
        raise first_failure
    return results
