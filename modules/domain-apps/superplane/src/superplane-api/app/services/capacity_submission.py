"""Keep one already-started capacity submission joined to its HTTP request.

The response deadline may cancel preflight, but must not abandon the finite
intent/provider/receipt sequence. The same request retains its advisory lock,
clients and database session until this sequence returns or fails. Provider
transport timeouts, the original lease/operation deadline and native authority
checks remain in force; this does not retry a provider call or protect against process termination.
"""

import asyncio
from datetime import UTC, datetime
import logging

logger = logging.getLogger(__name__)


def _log_cancelled_failure(error):
    # Read code metadata only: exception messages, source lines and frame locals
    # can contain provider credentials. Do not pass exc_info to the logger.
    frames, trace = [], error.__traceback__
    for _ in range(32):
        if trace is None:
            break
        code = trace.tb_frame.f_code
        frames.append(
            f"{code.co_filename.rsplit('/', 1)[-1][-80:]}:"
            f"{code.co_name[:80]}:{trace.tb_lineno}"
        )
        trace = trace.tb_next
    logger.error(
        "Cancelled request submission failed exception_type=%s frames=%s",
        type(error).__name__[:80],
        ",".join(frames[-8:]),
    )


async def complete_submission(submit, *, deadline):
    # Use the original authority's absolute expiry, never a second arbitrary
    # response timeout. Expiry or a real transport/store failure still leaves an
    # uncertain native intent held for reconciliation.
    remaining = (deadline - datetime.now(UTC)).total_seconds()
    if remaining <= 0:
        raise TimeoutError("original submission deadline expired")
    timeout_at = asyncio.get_running_loop().time() + remaining

    async def run():
        async with asyncio.timeout_at(timeout_at):
            return await submit()

    task = asyncio.create_task(run())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Repeated HTTP/shutdown cancellation must not detach the submission or
        # close its clients while a provider reply/receipt is still in flight.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                _log_cancelled_failure(error)
        raise
