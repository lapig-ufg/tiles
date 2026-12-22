from pathlib import Path

from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles


def mount_mapgrid(app, directory=Path('/opt/mapgrid')):
    index = directory / 'index.html'
    if not index.is_file():
        return

    @app.get('/tiles/landsat', include_in_schema=False)
    @app.get('/tiles/sentinel', include_in_schema=False)
    @app.get('/tiles/', include_in_schema=False)
    def grid():
        return FileResponse(index, headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})

    app.mount('/tiles', StaticFiles(directory=directory), name='mapgrid')
