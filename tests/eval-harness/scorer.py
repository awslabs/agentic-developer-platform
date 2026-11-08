"""Score a candidate solution the way the Exercism/Aider protocol does (#9710).

Apply the model's code, run pytest against the task's hidden tests, and report
pytest's own output as the failure detail -- never a hand-written summary. The
only retry allowed carries this exact text back to the Arm, mirroring what a
developer actually sees.

The candidate is model-generated text: untrusted code, exactly like anything
downloaded rather than written by the operator. A security review of this
module (#9710) demonstrated that running it directly, even in a fresh temp
directory, lets it read any file the operator's own OS identity can read
(mode 0600 does not protect against the same identity) and echo that content
back into the next prompt via `retry_hint`. `PytestScorer` fails closed: by
default it refuses to run anything. Supply either

- `sandbox_command`: a prefix argv (e.g. a bubblewrap or firejail invocation
  ending in the separator that tool needs, such as `--`) that execs the
  trailing command inside an actual sandbox. `{workdir}` in any argument is
  replaced with the real scoring directory for that call, so the sandbox can
  bind exactly that path read-write and nothing else.
- `allow_unsandboxed=True`: an explicit acknowledgement that isolation is
  handled at a different layer -- the whole harness already runs inside a
  disposable container or throwaway VM with no secrets mounted, so another
  sandbox per candidate would be redundant.

Either way, the subprocess's environment is always stripped to a minimal,
explicit set: no ambient credential this process happens to hold (an AWS
profile, an ADP token) is ever visible to candidate code via `os.environ`.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from harness import Answer, ScoreResult, Task

TIMEOUT_SECONDS = 30
MAX_DETAIL_CHARS = 4000
_FENCE = re.compile(r"```(?:python)?\s*\n(.*?)```", re.DOTALL)
# Only what the interpreter needs to run; never the real process's own
# environment, so nothing exported there (a cloud profile, a token path) is
# ever visible to candidate code through os.environ. HOME is included
# deliberately, not omitted as an oversight: many real installs (this repo's
# own dev box among them) put pytest under a per-user site-packages directory
# (`pip install --user`), which Python can only resolve with HOME set. HOME
# is not a secret; it does not defeat the sandbox-or-opt-in gate above, which
# is what actually isolates execution.
MINIMAL_ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME": os.environ.get("HOME", "/tmp"),
}


class PytestScorer:
    """Writes the candidate code and the task's hidden test into an isolated temp dir and runs pytest there.

    Candidate code is untrusted: see the module docstring. Construction fails
    closed unless a real sandbox is supplied or the caller explicitly accepts
    running without one.
    """

    def __init__(
        self,
        *,
        sandbox_command: list[str] | None = None,
        allow_unsandboxed: bool = False,
    ):
        # `not sandbox_command` catches both the unset case (None, the normal
        # "no sandbox was configured" default) and an explicitly empty list
        # (e.g. a caller-side config bug that silently produced []) -- either
        # way there is no real sandbox, so this must fail closed exactly like
        # the None case unless allow_unsandboxed says otherwise. A reviewer
        # found that checking only `is None` let `sandbox_command=[]` sail
        # through as if it were a sandbox.
        if not sandbox_command and not allow_unsandboxed:
            raise RuntimeError(
                "Refusing to execute model-generated code without a sandbox. Pass sandbox_command "
                "(e.g. a bubblewrap/firejail invocation that denies network and binds only the "
                "scoring directory) or allow_unsandboxed=True to explicitly accept that isolation "
                "is handled elsewhere (the whole harness already runs in a disposable container)."
            )
        self.sandbox_command = list(sandbox_command) if sandbox_command else []

    def score(self, task: Task, answer: Answer) -> ScoreResult:
        code = extract_code(answer.code)
        if not code.strip():
            detail = answer.raw_detail or "no code was returned"
            return ScoreResult(passed=False, detail=detail[:MAX_DETAIL_CHARS])
        with tempfile.TemporaryDirectory(prefix="eval-harness-") as workdir:
            work = Path(workdir)
            (work / f"{task.entry_module}.py").write_text(code)
            (work / f"{task.entry_module}_test.py").write_text(task.test_source)
            sandbox = [part.format(workdir=str(work)) for part in self.sandbox_command]
            command = [
                *sandbox,
                sys.executable,
                "-m",
                "pytest",
                "-q",
                f"{task.entry_module}_test.py",
            ]
            try:
                result = subprocess.run(
                    command,
                    cwd=work,
                    capture_output=True,
                    text=True,
                    timeout=TIMEOUT_SECONDS,
                    env=dict(MINIMAL_ENV),
                )
            except subprocess.TimeoutExpired:
                return ScoreResult(
                    passed=False, detail=f"scoring timed out after {TIMEOUT_SECONDS}s"
                )
        passed = result.returncode == 0
        detail = (result.stdout + result.stderr).strip()
        return ScoreResult(passed=passed, detail=detail[:MAX_DETAIL_CHARS])


def extract_code(text: str) -> str:
    """Models answer in prose with a fenced code block; a bare, fence-free answer is used as-is."""
    match = _FENCE.search(text)
    return match.group(1) if match else text
