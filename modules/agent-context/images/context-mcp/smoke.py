"""Check packaged imports, grammars and async SQL support without network access."""

import asyncio
import sys
from pathlib import Path


async def check_async_database():
    from sqlalchemy.ext.asyncio import create_async_engine

    # Imports alone miss SQLAlchemy's optional greenlet dependency. Disposing an
    # unused asyncpg engine exercises that bridge without opening a connection.
    engine = create_async_engine("postgresql+asyncpg://")
    await engine.dispose()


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
    asyncio.run(check_async_database())


if __name__ == "__main__":
    main()
