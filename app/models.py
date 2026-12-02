import uuid
from datetime import datetime

from geoalchemy2 import Geometry
from sqlalchemy import DateTime, Float, Index, Integer, String, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Parcel(Base):
    __tablename__ = "parcels"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    external_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    name: Mapped[str | None] = mapped_column(String(255))
    attributes: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)

    # MULTIPOLYGON rather than POLYGON: repairing a self-intersecting ring
    # (e.g. a bow-tie) legitimately yields several polygons, and forcing those
    # into a single POLYGON would silently drop area.
    geom: Mapped[object] = mapped_column(
        Geometry(geometry_type="MULTIPOLYGON", srid=4326, spatial_index=False),
        nullable=False,
    )

    area_sq_m: Mapped[float] = mapped_column(Float, nullable=False)
    area_sq_ft: Mapped[float] = mapped_column(Float, nullable=False)
    vertices_in: Mapped[int] = mapped_column(Integer, nullable=False)
    vertices_stored: Mapped[int] = mapped_column(Integer, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (Index("ix_parcels_geom_gist", "geom", postgresql_using="gist"),)
