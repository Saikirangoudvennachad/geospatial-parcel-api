import asyncio
import os

# Point the app at the test database before any app module is imported.
os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://parcels:parcels@localhost:5433/parcels_test"
)
os.environ["DB_NULL_POOL"] = "true"

import httpx  # noqa: E402
import pytest  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.database import engine, init_db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _schema() -> None:
    asyncio.run(init_db())


@pytest.fixture
async def client() -> httpx.AsyncClient:
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE parcels"))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def square(lon: float, lat: float, size: float = 0.001) -> dict:
    """Closed, valid, counter-clockwise square with its SW corner at (lon, lat)."""
    return {
        "type": "Polygon",
        "coordinates": [
            [
                [lon, lat],
                [lon + size, lat],
                [lon + size, lat + size],
                [lon, lat + size],
                [lon, lat],
            ]
        ],
    }
