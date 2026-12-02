"""Pydantic v2 request/response models.

Layer 1 of geometry validation happens here, before anything touches the
database. Rings are normalized deterministically:

* coordinates must be finite and inside WGS84 bounds (lon -180..180, lat -90..90)
* a Z value, if present, is dropped
* consecutive duplicate vertices are removed
* an unclosed ring is closed by repeating its first vertex
* each ring must then have >= 4 positions and >= 3 distinct vertices
* total vertex / ring counts are capped to protect the database

Topology problems (self-intersections, bow-ties, overlapping holes) are not
rejected here; they are repaired by PostGIS in ``geometry_service``.
"""

import math
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from app.config import get_settings

Ring = list[tuple[float, float]]


def _normalize_ring(raw: list[list[float]], label: str, notes: list[str]) -> Ring:
    ring: Ring = []
    duplicates = 0
    for i, pos in enumerate(raw):
        if len(pos) not in (2, 3):
            raise ValueError(f"{label} position {i} must have 2 or 3 values, got {len(pos)}")
        lon, lat = float(pos[0]), float(pos[1])
        if not (math.isfinite(lon) and math.isfinite(lat)):
            raise ValueError(f"{label} position {i} is not a finite number")
        if not -180.0 <= lon <= 180.0:
            raise ValueError(f"{label} position {i}: longitude {lon} outside [-180, 180]")
        if not -90.0 <= lat <= 90.0:
            raise ValueError(f"{label} position {i}: latitude {lat} outside [-90, 90]")
        if ring and ring[-1] == (lon, lat):
            duplicates += 1
            continue
        ring.append((lon, lat))

    if duplicates:
        notes.append(f"{label}: removed {duplicates} consecutive duplicate vertex(es)")
    if ring and ring[0] != ring[-1]:
        ring.append(ring[0])
        notes.append(f"{label}: closed unclosed ring")
    if len(ring) < 4:
        raise ValueError(
            f"{label} has {len(ring)} positions after normalization; a closed linear ring needs >= 4"
        )
    if len(set(ring)) < 3:
        raise ValueError(f"{label} has fewer than 3 distinct vertices")
    return ring


def _normalize_polygons(
    polygons: list[list[list[list[float]]]], multi: bool, notes: list[str]
) -> list[list[Ring]]:
    settings = get_settings()
    if not polygons:
        raise ValueError("geometry has no polygons")
    out: list[list[Ring]] = []
    total_rings = total_vertices = 0
    for p, rings in enumerate(polygons):
        if not rings:
            raise ValueError(f"polygon {p} has no rings")
        norm_rings = []
        for r, raw in enumerate(rings):
            kind = "exterior ring" if r == 0 else f"hole {r}"
            label = f"polygon {p} {kind}" if multi else kind
            ring = _normalize_ring(raw, label, notes)
            total_rings += 1
            total_vertices += len(ring)
            norm_rings.append(ring)
        out.append(norm_rings)
    if total_rings > settings.max_rings:
        raise ValueError(f"geometry has {total_rings} rings; limit is {settings.max_rings}")
    if total_vertices > settings.max_vertices:
        raise ValueError(f"geometry has {total_vertices} vertices; limit is {settings.max_vertices}")
    return out


class _GeometryBase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    _normalizations: list[str] = PrivateAttr(default_factory=list)

    @property
    def normalizations(self) -> list[str]:
        return list(self._normalizations)

    def to_geojson(self) -> dict[str, Any]:
        return {"type": self.type, "coordinates": self.coordinates}  # type: ignore[attr-defined]


class PolygonGeometry(_GeometryBase):
    type: Literal["Polygon"]
    coordinates: list[list[list[float]]]

    @model_validator(mode="after")
    def _normalize(self) -> "PolygonGeometry":
        notes: list[str] = []
        (rings,) = _normalize_polygons([self.coordinates], multi=False, notes=notes)
        self.coordinates = [[list(pt) for pt in ring] for ring in rings]
        self._normalizations = notes
        return self


class MultiPolygonGeometry(_GeometryBase):
    type: Literal["MultiPolygon"]
    coordinates: list[list[list[list[float]]]]

    @model_validator(mode="after")
    def _normalize(self) -> "MultiPolygonGeometry":
        notes: list[str] = []
        polys = _normalize_polygons(self.coordinates, multi=True, notes=notes)
        self.coordinates = [[[list(pt) for pt in ring] for ring in poly] for poly in polys]
        self._normalizations = notes
        return self


ParcelGeometry = Annotated[PolygonGeometry | MultiPolygonGeometry, Field(discriminator="type")]


class ParcelIngest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    geometry: ParcelGeometry
    external_id: str | None = Field(default=None, min_length=1, max_length=128)
    name: str | None = Field(default=None, max_length=255)
    attributes: dict[str, Any] = Field(default_factory=dict)
    simplify_tolerance_m: float | None = Field(
        default=None,
        gt=0,
        description="Run ST_SimplifyPreserveTopology with this tolerance (meters). Omit to store as-is.",
    )

    @model_validator(mode="after")
    def _check_tolerance(self) -> "ParcelIngest":
        limit = get_settings().max_simplify_tolerance_m
        if self.simplify_tolerance_m is not None and self.simplify_tolerance_m > limit:
            raise ValueError(f"simplify_tolerance_m must be <= {limit}")
        return self


class IngestReport(BaseModel):
    input_valid: bool
    invalid_reason: str | None
    repaired: bool
    simplified: bool
    vertices_received: int
    vertices_stored: int
    normalizations: list[str]


class ParcelProperties(BaseModel):
    external_id: str | None
    name: str | None
    area_sq_m: float
    area_sq_ft: float
    vertex_count: int
    created_at: datetime
    attributes: dict[str, Any]


class ParcelFeature(BaseModel):
    type: Literal["Feature"] = "Feature"
    id: UUID
    geometry: dict[str, Any]
    properties: ParcelProperties


class IngestResponse(BaseModel):
    parcel: ParcelFeature
    report: IngestReport


class ParcelCollection(BaseModel):
    type: Literal["FeatureCollection"] = "FeatureCollection"
    bbox: tuple[float, float, float, float]
    total: int
    limit: int
    offset: int
    features: list[ParcelFeature]
