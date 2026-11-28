"""Local synthetic browser QA: no private audio or WebUI credentials."""
import asyncio
from pathlib import Path
import tempfile
from aiohttp import web
from test_server import fixture, viewer

async def main():
    with tempfile.TemporaryDirectory() as root:
        fixture(Path(root));viewer.ROOT=Path(root)
        auth=web.Application()
        async def status(request):return web.json_response({'auth_enabled':True,'logged_in':True})
        auth.router.add_get('/api/auth/status',status)
        runner=web.AppRunner(auth);await runner.setup();await web.TCPSite(runner,'127.0.0.1',18787).start()
        viewer.WEBUI='http://127.0.0.1:18787'
        app=web.AppRunner(viewer.create_app());await app.setup();await web.TCPSite(app,'127.0.0.1',18793).start()
        print('Synthetic preview: http://127.0.0.1:18793',flush=True)
        try:await asyncio.Event().wait()
        finally:await app.cleanup();await runner.cleanup()

asyncio.run(main())
