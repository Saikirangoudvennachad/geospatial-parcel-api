from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "Geospatial Parcel API"
    database_url: str = "postgresql+asyncpg://parcels:parcels@localhost:5433/parcels"

    db_pool_size: int = Field(default=10, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    # NullPool is used by the test suite so connections never outlive an event loop.
    db_null_pool: bool = False

    # Guardrails applied before anything reaches the database.
    max_vertices: int = Field(default=50_000, ge=4)
    max_rings: int = Field(default=500, ge=1)

    # Upper bound on the simplification tolerance a client may request, in meters.
    max_simplify_tolerance_m: float = Field(default=100.0, gt=0)

    search_max_limit: int = Field(default=1000, ge=1)


@lru_cache
def get_settings() -> Settings:
    return Settings()
