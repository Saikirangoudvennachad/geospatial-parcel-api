"""Layer 2 geometry processing: diagnosis (Shapely), repair, simplification and
geodesic area (PostGIS).

All PostGIS work runs in one round trip so ingest latency stays flat.
"""

import json
from dataclasses import dataclass
from typing import Any

from shapely.geometry import shape
from shapely.validation import explain_validity
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SQ_FT_PER_SQ_M = 10.763910416709722
# Length of one degree of latitude in meters (WGS84 mean). Used to convert a
# meter tolerance to the degree units of an EPSG:4326 geometry.
METERS_PER_DEGREE = 111_320.0


class GeometryRejected(ValueError):
    """The geometry could not be turned into a valid, non-empty polygonal area."""


@dataclass(frozen=True)
class ProcessedGeometry:
    hex_ewkb: str
    geojson: dict[str, Any]
    area_sq_m: float
    input_valid: bool
    invalid_reason: str | None
    repaired: bool
    simplified: bool
    vertices_in: int
    vertices_out: int

    @property
    def area_sq_ft(self) -> float:
        return self.area_sq_m * SQ_FT_PER_SQ_M


def diagnose(geojson: dict[str, Any]) -> tuple[bool, str | None]:
    """Cheap in-process validity check with a human-readable reason."""
    geom = shape(geojson)
    if geom.is_valid:
        return True, None
    return False, explain_validity(geom)


def meters_to_degrees(meters: float) -> float:
    return meters / METERS_PER_DEGREE


# Pipeline:
#   src        - parse GeoJSON, stamp SRID 4326
#   repaired   - ST_MakeValid only when needed; keep polygonal parts only
#                (MakeValid can emit lines/points for degenerate input)
#   simplified - optional ST_SimplifyPreserveTopology
#   final      - fall back to the repaired geometry if simplification ever
#                produced something invalid or empty
_PROCESS_SQL = text(
    """
    WITH src AS (
        SELECT ST_SetSRID(ST_GeomFromGeoJSON(:geojson), 4326) AS g
    ),
    repaired AS (
        SELECT g AS original,
               CASE WHEN ST_IsValid(g) THEN g
                    ELSE ST_CollectionExtract(ST_MakeValid(g), 3)
               END AS g
        FROM src
    ),
    simplified AS (
        SELECT original, g AS repaired_g,
               CASE WHEN CAST(:tolerance AS double precision) > 0
                    THEN ST_SimplifyPreserveTopology(g, CAST(:tolerance AS double precision))
                    ELSE g
               END AS g
        FROM repaired
    ),
    final AS (
        SELECT original,
               CAST(:tolerance AS double precision) > 0
                   AND ST_IsValid(g) AND NOT ST_IsEmpty(g) AS simplified,
               ST_Multi(
                   CASE WHEN ST_IsValid(g) AND NOT ST_IsEmpty(g) THEN g ELSE repaired_g END
               ) AS g
        FROM simplified
    )
    SELECT ST_IsValid(original)            AS input_valid,
           ST_NPoints(original)            AS vertices_in,
           NOT ST_IsValid(original)        AS repaired,
           simplified,
           ST_IsEmpty(g)                   AS is_empty,
           ST_IsValid(g)                   AS output_valid,
           ST_NPoints(g)                   AS vertices_out,
           ST_Area(g::geography)           AS area_sq_m,
           ST_AsGeoJSON(g, 9)              AS geojson,
           ST_AsHEXEWKB(g)                 AS hex_ewkb
    FROM final
    """
)


async def process_geometry(
    session: AsyncSession,
    geojson: dict[str, Any],
    simplify_tolerance_m: float | None = None,
) -> ProcessedGeometry:
    input_valid, reason = diagnose(geojson)
    tolerance_deg = meters_to_degrees(simplify_tolerance_m) if simplify_tolerance_m else 0.0

    row = (
        await session.execute(
            _PROCESS_SQL, {"geojson": json.dumps(geojson), "tolerance": tolerance_deg}
        )
    ).one()

    if row.is_empty or not row.area_sq_m or row.area_sq_m <= 0:
        raise GeometryRejected(
            "geometry has no polygonal area after repair"
            + (f" (input problem: {reason})" if reason else "")
        )
    if not row.output_valid:  # defensive: MakeValid should always produce valid output
        raise GeometryRejected("geometry could not be repaired into a valid polygon")

    return ProcessedGeometry(
        hex_ewkb=row.hex_ewkb,
        geojson=json.loads(row.geojson),
        area_sq_m=float(row.area_sq_m),
        # Shapely and PostGIS both use GEOS; trust PostGIS for the flag, Shapely for the message.
        input_valid=bool(row.input_valid),
        invalid_reason=None if row.input_valid else reason,
        repaired=bool(row.repaired),
        simplified=bool(row.simplified),
        vertices_in=int(row.vertices_in),
        vertices_out=int(row.vertices_out),
    )
