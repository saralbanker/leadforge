"""Local deployment entry point for the Control Room."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from leadforge.config import BASE_DIR
from leadforge.control_room_api import create_control_room_router

app = FastAPI(title="LeadForge Control Room")
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
app.include_router(create_control_room_router())

MANUAL_PAGE = Path(__file__).resolve().parent / "manual_generate_page.html"


@app.get("/generate", include_in_schema=False)
async def manual_generate_page():
    return FileResponse(MANUAL_PAGE, media_type="text/html")


dist = BASE_DIR / "frontend" / "dist"
if dist.is_dir():
    app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(dist / "index.html")

    @app.get("/favicon.svg", include_in_schema=False)
    async def favicon():
        return FileResponse(dist / "favicon.svg")
