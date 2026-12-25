"""Serve the Vite build with the API. From the repository root run
python -m uvicorn frontend.serve:app --host 127.0.0.1 --port 8000 --no-access-log
after installing apd and building frontend/dist.
"""

from pathlib import Path

from fastapi import Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from apd.runtime.api import create_api_app

dist = Path(__file__).resolve().parent / "dist"
app = create_api_app()


@app.middleware("http")
async def csrf_path(request: Request, call_next) -> Response:
    """Expose only the double-submit cookie to the SPA, including deletion."""
    response = await call_next(request)
    if request.url.path in {"/api/v1/auth/login", "/api/v1/auth/logout"}:
        for index, (name, value) in enumerate(response.raw_headers):
            if name == b"set-cookie" and value.startswith(b"apd_csrf_token="):
                response.raw_headers[index] = (
                    name,
                    value.replace(b"Path=/api/v1/auth;", b"Path=/;"),
                )
    return response


@app.get("/", include_in_schema=False)
@app.get("/workbench", include_in_schema=False)
@app.get("/intake", include_in_schema=False)
@app.get("/tasks", include_in_schema=False)
@app.get("/templates", include_in_schema=False)
@app.get("/quality", include_in_schema=False)
@app.get("/datasets", include_in_schema=False)
@app.get("/access", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(dist / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")
