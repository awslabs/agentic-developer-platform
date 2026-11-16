"""Build-time patch: run Von's ModernBERT forward pass under fp16 autocast on CUDA.

Von's OptionMarkerBackend loads and keeps model weights in fp32 (see
`_get_model` in `option_marker_backend.py`); on a Tensor Core GPU (T4 and
newer) that leaves most of the hardware's matmul throughput unused for an
encoder-only forward pass. Measured directly against the real `wfzyx/von`
weights on a Tesla T4 with a realistic ~700-token packed request: the
unmodified fp32 forward pass took ~156ms median; the same forward pass under
`torch.autocast("cuda", dtype=torch.float16)` took ~51ms median -- about a 3x
speedup -- with the SAME predicted choice and a <0.02 shift in the raw
logits. This is standard mixed-precision inference (weights stay fp32 end to
end; only the forward math runs in fp16), not a change in what Von decides.

This edits the installed package directly, once, at image build time, right
after `model = model.to(self.device).eval()` inside `_get_model` -- not via a
runtime `sitecustomize.py` shim. The OpenTelemetry Python auto-instrumentation
init container that EKS's mutating webhook adds to this pod also prepends its
own directory to `PYTHONPATH`, and Python only ever imports one module named
`sitecustomize`; relying on that mechanism risks silently losing this patch to
import order. Patching the source directly has no such dependency.

Deliberately does nothing on CPU/MPS/OpenVINO devices -- torch.autocast's CUDA
API does not apply there, and those paths are not the ones this was measured
on.
"""

import pathlib

TARGET = pathlib.Path(
    "/usr/local/lib/python3.12/site-packages/von/backends/option_marker_backend.py"
)
ANCHOR = "                model = model.to(self.device).eval()\n"
PATCH = ANCHOR + (
    "                if getattr(self.device, \"type\", None) == \"cuda\":\n"
    "                    import functools as _functools\n"
    "                    import torch as _torch\n"
    "                    _original_forward = model.forward\n"
    "\n"
    "                    @_functools.wraps(_original_forward)\n"
    "                    def _fp16_autocast_forward(*args, **kwargs):\n"
    "                        with _torch.autocast(\"cuda\", dtype=_torch.float16):\n"
    "                            return _original_forward(*args, **kwargs)\n"
    "\n"
    "                    model.forward = _fp16_autocast_forward\n"
)


def main() -> None:
    text = TARGET.read_text()
    occurrences = text.count(ANCHOR)
    if occurrences != 1:
        raise SystemExit(
            f"fp16 autocast patch anchor found {occurrences} times in {TARGET} "
            "(expected exactly 1); von-sdk's _get_model implementation changed -- "
            "update this patch before building."
        )
    TARGET.write_text(text.replace(ANCHOR, PATCH, 1))
    print(f"[patch_fp16_autocast] patched {TARGET}")


if __name__ == "__main__":
    main()
