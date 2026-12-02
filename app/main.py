import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError

from app.config import get_settings
from app.database import engine, init_db
from app.geometry_service import GeometryRejected
from app.routers import parcels

logger = logging.getLogger("parcel_api")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    for attempt in range(1, 11):
        try:
            await init_db()
            break
        except (OSError, OperationalError):
            if attempt == 10:
                raise
            logger.warning("database not ready (attempt %d/10), retrying", attempt)
            await asyncio.sleep(2)
    yield
    await engine.dispose()


app = FastAPI(title=get_settings().app_name, version="1.0.0", lifespan=lifespan)
app.include_router(parcels.router)


@app.exception_handler(GeometryRejected)
async def geometry_rejected_handler(_: Request, exc: GeometryRejected) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": str(exc)})


@app.exception_handler(OperationalError)
async def db_unavailable_handler(_: Request, exc: OperationalError) -> JSONResponse:
    logger.exception("database unavailable", exc_info=exc)
    return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content={"detail": "database unavailable"})


@app.exception_handler(DBAPIError)
async def db_error_handler(_: Request, exc: DBAPIError) -> JSONResponse:
    # Anything PostGIS rejects that Layer 1 let through (should be rare).
    logger.warning("database rejected request: %s", exc.orig)
    return JSONResponse(status_code=422, content={"detail": "geometry rejected by database"})


@app.get("/health", tags=["ops"])
async def health() -> dict[str, str]:
    async with engine.connect() as conn:
        version = (await conn.execute(text("SELECT postgis_lib_version()"))).scalar_one()
    return {"status": "ok", "postgis": version}
