"""One bounded, workload-identity-backed wake for the optional Insights controller."""

import os

from server import continuous_router


def run(cell_id):
    if os.environ.get("INSIGHTS_SOURCE_REFRESH_ENABLED") != "true":
        return []
    cursor = None
    visited = set()
    results = []
    for _ in range(20):
        page = continuous_router.run_service_tick(cell_id, cursor)
        results.extend(page["feeds"])
        cursor = page.get("next_cursor")
        if not cursor:
            return results
        if cursor in visited:
            raise ValueError("repeated Product selection cursor")
        visited.add(cursor)
    raise ValueError("Product selection page limit exceeded")


if __name__ == "__main__":
    run(os.environ["INSIGHTS_CELL_ID"])
