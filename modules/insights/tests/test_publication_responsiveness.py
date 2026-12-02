"""Publication I/O must not starve health checks on the same ASGI loop."""

import asyncio
import threading
import unittest

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from test_story_runtime import StoryPublicationTest


class PublicationResponsivenessTest(unittest.TestCase):
    def exercise(self, app, endpoint, body, entered, release):
        @app.get('/health')
        async def health():
            return {'ok': True}

        async def call():
            async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
                pending = asyncio.create_task(client.post(
                    endpoint, params={'tenant_id': 'tenant-a', 'job_id': 'job-a'},
                    headers={'Authorization': 'Bearer ' + 't' * 43}, json=body))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    self.assertFalse(release.is_set(), 'publication blocked the event loop')
                    response = await asyncio.wait_for(client.get('/health'), 0.5)
                    self.assertEqual(response.status_code, 200)
                    self.assertFalse(pending.done())
                finally:
                    release.set()
                    await pending

        # Bound failures even when a regression blocks the event loop itself.
        timer = threading.Timer(4, release.set)
        timer.start()
        try:
            asyncio.run(call())
        finally:
            release.set()
            timer.cancel()

    def test_all_publishers_keep_health_responsive_during_authority_io(self):
        from story_runtime import story_router
        from pipeline_runtime import pipeline_router
        from deployment_runtime import deployment_router

        for name, factory in (
            ('stories', lambda opener: story_router('https://gateway.example', None, enabled=lambda: True, opener=opener)),
            ('pipelines', lambda opener: pipeline_router('https://gateway.example', None, 'bucket', opener=opener)),
            ('deployments', lambda opener: deployment_router('https://gateway.example', None, enabled=lambda: True, opener=opener)),
        ):
            with self.subTest(publisher=name):
                entered, release = threading.Event(), threading.Event()

                def gateway(request, timeout):
                    entered.set()
                    release.wait(5)
                    raise ValueError('authority unavailable')

                app = FastAPI()
                app.include_router(factory(gateway))
                self.exercise(app, f'/internal/v1/{name}/publish', {}, entered, release)

    def test_story_admission_keeps_health_responsive_during_storage_io(self):
        fixture = StoryPublicationTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        entered, release = threading.Event(), threading.Event()
        original = fixture.sink.upload_session

        def blocked(*args, **kwargs):
            entered.set()
            release.wait(5)
            return original(*args, **kwargs)

        fixture.sink.upload_session = blocked
        self.exercise(fixture.app, '/internal/v1/stories/publish', fixture.body(), entered, release)
