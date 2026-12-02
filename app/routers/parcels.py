import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from geoalchemy2 import WKBElement
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_session
from app.geometry_service import process_geometry
from app.models import Parcel
from app.schemas import (
    IngestReport,
    IngestResponse,
    ParcelCollection,
    ParcelFeature,
    ParcelIngest,
    ParcelProperties,
)

# Literal code: Starlette renamed the 422 constant between releases.
UNPROCESSABLE = 422

router = APIRouter(prefix="/api/v1/parcels", tags=["parcels"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]


def _feature(parcel: Parcel, geojson: dict | str) -> ParcelFeature:
    return ParcelFeature(
        id=parcel.id,
        geometry=json.loads(geojson) if isinstance(geojson, str) else geojson,
        properties=ParcelProperties(
            external_id=parcel.external_id,
            name=parcel.name,
            area_sq_m=parcel.area_sq_m,
            area_sq_ft=parcel.area_sq_ft,
            vertex_count=parcel.vertices_stored,
            created_at=parcel.created_at,
            attributes=parcel.attributes,
        ),
    )


# Columns loaded for reads. The raw geometry column is skipped; PostGIS
# serializes it straight to GeoJSON instead.
_READ_COLUMNS = (Parcel, func.ST_AsGeoJSON(Parcel.geom, 9).label("geojson"))


@router.post("/ingest", response_model=IngestResponse, status_code=status.HTTP_201_CREATED)
async def ingest_parcel(payload: ParcelIngest, session: SessionDep) -> IngestResponse:
    geometry = payload.geometry
    processed = await process_geometry(
        session, geometry.to_geojson(), payload.simplify_tolerance_m
    )

    parcel = Parcel(
        external_id=payload.external_id,
        name=payload.name,
        attributes=payload.attributes,
        geom=WKBElement(processed.hex_ewkb, srid=4326, extended=True),
        area_sq_m=processed.area_sq_m,
        area_sq_ft=processed.area_sq_ft,
        vertices_in=processed.vertices_in,
        vertices_stored=processed.vertices_out,
    )
    session.add(parcel)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"a parcel with external_id {payload.external_id!r} exists"
        ) from exc
    await session.refresh(parcel, attribute_names=["created_at"])

    return IngestResponse(
        parcel=_feature(parcel, processed.geojson),
        report=IngestReport(
            input_valid=processed.input_valid,
            invalid_reason=processed.invalid_reason,
            repaired=processed.repaired,
            simplified=processed.simplified,
            vertices_received=processed.vertices_in,
            vertices_stored=processed.vertices_out,
            normalizations=geometry.normalizations,
        ),
    )


@router.get("/search", response_model=ParcelCollection)
async def search_parcels(
    session: SessionDep,
    min_lon: Annotated[float, Query(ge=-180, le=180)],
    min_lat: Annotated[float, Query(ge=-90, le=90)],
    max_lon: Annotated[float, Query(ge=-180, le=180)],
    max_lat: Annotated[float, Query(ge=-90, le=90)],
    limit: Annotated[int, Query(ge=1)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ParcelCollection:
    if min_lon > max_lon or min_lat > max_lat:
        raise HTTPException(
            UNPROCESSABLE,
            "bbox min must be <= max (boxes crossing the antimeridian are not supported; "
            "split them into two queries)",
        )
    max_limit = get_settings().search_max_limit
    if limit > max_limit:
        raise HTTPException(UNPROCESSABLE, f"limit must be <= {max_limit}")

    # ST_Envelope of the two corners gives a POLYGON for a real box and a
    # POINT/LINESTRING when the box is degenerate; ST_MakeEnvelope would give a
    # zero-area polygon there that intersects nothing.
    envelope = func.ST_SetSRID(
        func.ST_Envelope(
            func.ST_Collect(func.ST_MakePoint(min_lon, min_lat), func.ST_MakePoint(max_lon, max_lat))
        ),
        4326,
    )
    # `&&` is answered by the GiST index (bounding-box overlap); ST_Intersects
    # then does the exact test on the few candidates that survive.
    predicate = Parcel.geom.op("&&")(envelope) & func.ST_Intersects(Parcel.geom, envelope)

    total = (await session.execute(select(func.count()).where(predicate))).scalar_one()
    rows = (
        await session.execute(
            select(*_READ_COLUMNS)
            .where(predicate)
            .order_by(Parcel.created_at, Parcel.id)
            .limit(limit)
            .offset(offset)
        )
    ).all()

    return ParcelCollection(
        bbox=(min_lon, min_lat, max_lon, max_lat),
        total=total,
        limit=limit,
        offset=offset,
        features=[_feature(row.Parcel, row.geojson) for row in rows],
    )


@router.get("/{parcel_id}", response_model=ParcelFeature)
async def get_parcel(parcel_id: UUID, session: SessionDep) -> ParcelFeature:
    row = (await session.execute(select(*_READ_COLUMNS).where(Parcel.id == parcel_id))).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "parcel not found")
    return _feature(row.Parcel, row.geojson)
