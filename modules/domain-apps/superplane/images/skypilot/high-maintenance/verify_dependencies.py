"""Offline HTTP/WebSocket, binary serialization and ASN.1 compatibility checks."""

import asyncio
import json
import subprocess
import sys
from importlib import metadata
from pathlib import Path


async def http_checks():
    import aiohttp
    from aiohttp import web
    from packaging.requirements import Requirement
    from yarl import URL

    assert aiohttp.__version__ == "3.14.5"
    assert metadata.version("yarl") == "1.25.1"
    # pip check does not see the runtime-env agent's private sys.path.
    for name in ("aiohttp", "yarl"):
        for text in metadata.requires(name):
            requirement = Requirement(text)
            if requirement.marker is None or requirement.marker.evaluate():
                assert metadata.version(requirement.name) in requirement.specifier, text

    async def echo(request):
        return web.json_response(await request.json())

    async def websocket(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            if message.type == aiohttp.WSMsgType.TEXT:
                await socket.send_str(message.data)
        return socket

    app = web.Application()
    app.router.add_post("/echo", echo)
    app.router.add_get("/ws", websocket)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = URL.build(scheme="http", host="127.0.0.1", port=runner.addresses[0][1])
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=5)
        ) as client:
            async with client.post(
                url / "echo", json={"task": "fixture", "args": [1, 2]}
            ) as response:
                assert response.status == 200
                assert await response.json() == {"task": "fixture", "args": [1, 2]}
            async with client.ws_connect(url / "ws") as socket:
                await socket.send_str("runtime-env fixture")
                assert (await socket.receive()).data == "runtime-env fixture"
    finally:
        await runner.cleanup()


def main():
    if not __debug__:
        raise RuntimeError("Acceptance requires assertions")
    if "--ray" in sys.argv:
        target = "/usr/local/lib/python3.10/site-packages/ray/_private/runtime_env/agent/thirdparty_files"
        sys.path.insert(0, target)
        import aiohttp

        assert Path(aiohttp.__file__).is_relative_to(target)
        asyncio.run(http_checks())
        return
    import msgpack
    from pip._vendor import msgpack as pip_msgpack
    from pyasn1.codec.der import decoder, encoder
    from pyasn1.type import univ

    assert metadata.version("msgpack") == "1.2.3"
    assert pip_msgpack.__version__ == "1.2.4"
    assert metadata.version("pyasn1") == "0.6.5"
    payload = {"task": "fixture", "args": [1, True, b"binary", None]}
    assert msgpack.unpackb(msgpack.packb(payload), raw=False) == payload
    assert pip_msgpack.unpackb(pip_msgpack.packb(payload), raw=False) == payload
    sequence = univ.Sequence()
    sequence.setComponentByPosition(0, univ.Integer(42))
    sequence.setComponentByPosition(1, univ.OctetString(b"fixture"))
    encoded = encoder.encode(sequence)
    decoded, rest = decoder.decode(encoded)
    assert not rest and encoder.encode(decoded) == encoded
    asyncio.run(http_checks())
    subprocess.run([sys.executable, __file__, "--ray"], check=True, timeout=30)
    print(
        json.dumps(
            {
                "global_and_ray_http_websocket": "passed",
                "msgpack_roundtrip": "passed",
                "asn1_roundtrip": "passed",
            }
        )
    )


if __name__ == "__main__":
    main()
