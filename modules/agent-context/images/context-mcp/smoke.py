"""Check packaged application imports and grammars without entering its lifespan."""

import sys
from pathlib import Path


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from door.server import app
    from door.product_diff_impact import _tree

    assert app is not None
    for path, source in (
        ("smoke.py", b"def ready(): pass"),
        ("smoke.ts", b"function ready(): void {}"),
        ("smoke.tsx", b"const ready = <div />;"),
    ):
        assert _tree(path, source) is not None, path


if __name__ == "__main__":
    main()
