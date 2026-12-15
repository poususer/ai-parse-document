from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles


def attach(app: FastAPI) -> FastAPI:
    path = "/api/v1/auth/portside"
    public = Path(__file__).resolve().parent / "public"

    @app.get("/", include_in_schema=False)
    def home() -> RedirectResponse:
        return RedirectResponse(f"{path}/")

    app.mount(path, StaticFiles(directory=public, html=True), name="portside")
    return app


def create_app() -> FastAPI:
    from apd.runtime.api import create_api_app

    return attach(create_api_app())
