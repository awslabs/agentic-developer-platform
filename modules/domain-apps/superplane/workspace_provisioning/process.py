"""Private worker processes and synchronous bootstrap's owning-loop SQL bridge."""

import asyncio
from contextlib import contextmanager
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time

from .runtime_config import LifecycleRefused
from superplane_bootstrap.progress import timed


class AsyncBridgeStore:
    """Run only on the bootstrap thread; connections stay on their owning loop."""

    def __init__(self, connect, loop):
        self.connect, self.loop = connect, loop
        self.connection = None
        self.owner = None
        self.depth = 0

    def wait(self, future):
        call = asyncio.run_coroutine_threadsafe(future, self.loop)
        try:
            return call.result(timeout=30)
        except BaseException:
            call.cancel()
            raise

    @contextmanager
    def transaction(self):
        async def start():
            if self.connection is None:
                self.owner = self.connect()
                self.connection = await self.owner.__aenter__()
            transaction = self.connection.transaction()
            await transaction.start()
            return transaction

        transaction = self.wait(start())
        self.depth += 1
        try:
            yield
        except BaseException:
            self.wait(transaction.rollback())
            raise
        else:
            self.wait(transaction.commit())
        finally:
            self.depth -= 1
            if not self.depth:

                async def close():
                    try:
                        await self.owner.__aexit__(None, None, None)
                    finally:
                        self.connection = self.owner = None

                self.wait(close())

    @timed("sql")
    def execute(self, statement, parameters):
        names = []

        def bind(match):
            name = match[1]
            if name not in parameters:
                raise LifecycleRefused("bootstrap SQL parameter is missing")
            if name not in names:
                names.append(name)
            return "$" + str(names.index(name) + 1)

        sql = re.sub(r"(?<!:):([a-zA-Z_][a-zA-Z_0-9]*)", bind, statement)

        async def execute():
            if self.connection is not None:
                return await self.connection.fetch(
                    sql, *(parameters[name] for name in names)
                )
            async with self.connect() as connection:
                return await connection.fetch(
                    sql, *(parameters[name] for name in names)
                )

        return [dict(row) for row in self.wait(execute())]


class WorkerProcesses:
    """A reviewed executable and explicit role credentials; no ambient CLI state."""

    def __init__(self, *, binaries, directory, session, region, verify):
        self.binaries, self.directory = binaries, Path(directory)
        self.session, self.region, self.verify = session, region, verify

    @timed("command")
    def run(self, argv, *, data=None, timeout=120, cwd=None):
        command = list(argv)
        supplied = data.encode() if isinstance(data, str) else data
        if supplied is not None and (
            not isinstance(supplied, bytes) or len(supplied) > 1 << 20
        ):
            raise LifecycleRefused("worker command input exceeded its bound")
        selected = next(
            (
                name
                for name, path in self.binaries.items()
                if command[0] in {name, path}
            ),
            None,
        )
        if selected is None:
            raise LifecycleRefused("worker executable is outside the reviewed set")
        command[0] = self.binaries[selected]
        self.verify()
        # This process-local environment never modifies the agent host's HOME,
        # AWS profile, Terraform workspace or kubeconfig. It is built from scratch.
        # Go AWS SDK credential_process uses the image's POSIX shell. Include
        # its fixed directory, never the host PATH; direct commands still require
        # the exact reviewed executable selection above.
        environment = {
            "PATH": os.pathsep.join(
                dict.fromkeys(
                    [
                        *(str(Path(path).parent) for path in self.binaries.values()),
                        "/bin",
                    ]
                )
            ),
            "HOME": str(self.directory),
            "LANG": "C.UTF-8",
            "AWS_CONFIG_FILE": os.devnull,
            "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_PAGER": "",
            "AWS_MAX_ATTEMPTS": "1",
            "AWS_RETRY_MODE": "standard",
            "AWS_REGION": self.region,
            "AWS_DEFAULT_REGION": self.region,
            "TF_IN_AUTOMATION": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        started = time.monotonic()
        checked_at = started
        from .credential_bridge import credential_environment

        with (
            tempfile.TemporaryDirectory(
                prefix=".provider-tmp-", dir=self.directory
            ) as scratch,
            tempfile.TemporaryDirectory(prefix="sp-", dir="/tmp") as alias,
            credential_environment(
                self.session, self.verify, directory=self.directory
            ) as credential_env,
            tempfile.TemporaryFile(dir=self.directory) as stdout,
            tempfile.TemporaryFile(dir=self.directory) as stderr,
            tempfile.TemporaryFile(dir=self.directory) as stdin,
        ):
            if supplied is not None:
                stdin.write(supplied)
                stdin.seek(0)
            environment.update(credential_env)
            # Provider archives exceed the worker's small memory-backed /tmp.
            # Keep command scratch private on its existing state volume and
            # remove it after the owned process group stops.
            # Go providers bind Unix sockets inside TMPDIR. The immutable
            # operation directory plus scratch name exceeds Linux's socket
            # path limit. A short private alias keeps downloads on disk while
            # preserving a usable socket address; /tmp holds only the symlink.
            short_scratch = Path(alias) / "p"
            short_scratch.symlink_to(scratch, target_is_directory=True)
            environment["TMPDIR"] = str(short_scratch)
            process = subprocess.Popen(
                command,
                cwd=cwd or self.directory,
                env=environment,
                stdin=stdin if supplied is not None else subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
            )
            try:
                while process.poll() is None:
                    if time.monotonic() - checked_at >= 2:
                        self.verify()
                        checked_at = time.monotonic()
                    if time.monotonic() - started >= timeout:
                        raise LifecycleRefused("worker provider command timed out")
                    if (
                        max(
                            os.fstat(stdout.fileno()).st_size,
                            os.fstat(stderr.fileno()).st_size,
                        )
                        > 16 << 20
                    ):
                        raise LifecycleRefused(
                            "worker provider response exceeded its bound"
                        )
                    time.sleep(0.25)
                self.verify()
                stdout.seek(0)
                stderr.seek(0)
                result = subprocess.CompletedProcess(
                    tuple(argv),
                    process.returncode,
                    stdout.read(16 << 20).decode(),
                    stderr.read(16 << 20).decode(),
                )
                if result.returncode:
                    self._retain_failure(result)
                return result
            except BaseException:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                if process.poll() is None:
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=5)
                # A parent can exit before its Terraform child; terminate the
                # entire owned process group even in that case.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise

    def _retain_failure(self, result):
        # Bootstrap adapters use run(), while Terraform uses checked(). Preserve
        # nonzero command output at their common boundary, once, for the owner.
        # Provider output can contain private values: never log it publicly.
        diagnostic = Path(
            tempfile.mkdtemp(prefix="command-failure-", dir=self.directory)
        )
        for name, output in (("stdout", result.stdout), ("stderr", result.stderr)):
            descriptor = os.open(
                diagnostic / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
            )
            with os.fdopen(descriptor, "w") as stream:
                stream.write(output)

    def checked(self, argv, *, cwd=None, timeout=120):
        result = self.run(argv, cwd=cwd, timeout=timeout)
        if result.returncode:
            raise LifecycleRefused("reviewed lifecycle command refused or failed")
        return result.stdout
