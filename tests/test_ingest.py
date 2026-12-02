import math
import uuid

import pytest
from pydantic import ValidationError

from app.schemas import ParcelIngest
from tests.conftest import square

INGEST = "/api/v1/parcels/ingest"

# Self-intersecting "bow-tie": the edges (0,0)->(1,1) and (1,0)->(0,1) cross.
BOWTIE = {
    "type": "Polygon",
    "coordinates": [[[0, 0], [0.001, 0.001], [0.001, 0], [0, 0.001], [0, 0]]],
}


def circle(lon: float, lat: float, radius_deg: float, n: int) -> dict:
    ring = [
        [lon + radius_deg * math.cos(2 * math.pi * i / n), lat + radius_deg * math.sin(2 * math.pi * i / n)]
        for i in range(n)
    ]
    ring.append(ring[0])
    return {"type": "Polygon", "coordinates": [ring]}


# ---------------------------------------------------------------- Layer 1: schema


class TestSchemaGuardrails:
    def test_unclosed_ring_is_closed(self):
        geom = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1]]]}
        p = ParcelIngest(geometry=geom)
        ring = p.geometry.coordinates[0]
        assert ring[0] == ring[-1]
        assert len(ring) == 5
        assert "exterior ring: closed unclosed ring" in p.geometry.normalizations

    def test_consecutive_duplicates_removed(self):
        geom = {"type": "Polygon", "coordinates": [[[0, 0], [0, 0], [1, 0], [1, 0], [1, 1], [0, 0]]]}
        p = ParcelIngest(geometry=geom)
        assert p.geometry.coordinates[0] == [[0, 0], [1, 0], [1, 1], [0, 0]]
        assert any("2 consecutive duplicate" in n for n in p.geometry.normalizations)

    def test_z_values_dropped(self):
        geom = {"type": "Polygon", "coordinates": [[[0, 0, 5], [1, 0, 5], [1, 1, 5], [0, 0, 5]]]}
        p = ParcelIngest(geometry=geom)
        assert all(len(pt) == 2 for pt in p.geometry.coordinates[0])

    @pytest.mark.parametrize(
        "ring, message",
        [
            ([[0, 0], [1, 0], [0, 0]], ">= 4"),
            ([[0, 0], [1, 1], [0, 0], [1, 1], [0, 0]], "fewer than 3 distinct"),
            ([[0, 0], [0, 0], [0, 0], [0, 0]], ">= 4"),
            ([[0, 0], [181, 0], [1, 1], [0, 0]], "longitude 181"),
            ([[0, 0], [1, -91], [1, 1], [0, 0]], "latitude -91"),
            ([[0, 0], [1], [1, 1], [0, 0]], "2 or 3 values"),
        ],
    )
    def test_rejected_rings(self, ring, message):
        with pytest.raises(ValidationError, match=message):
            ParcelIngest(geometry={"type": "Polygon", "coordinates": [ring]})

    def test_non_finite_coordinate_rejected(self):
        with pytest.raises(ValidationError, match="not a finite number"):
            ParcelIngest(
                geometry={"type": "Polygon", "coordinates": [[[0, 0], [float("nan"), 0], [1, 1], [0, 0]]]}
            )

    def test_unsupported_geometry_type_rejected(self):
        with pytest.raises(ValidationError):
            ParcelIngest(geometry={"type": "LineString", "coordinates": [[0, 0], [1, 1]]})

    def test_vertex_cap(self):
        with pytest.raises(ValidationError, match="limit is"):
            ParcelIngest(geometry=circle(0, 0, 0.01, 60_000))

    def test_tolerance_cap(self):
        with pytest.raises(ValidationError, match="simplify_tolerance_m"):
            ParcelIngest(geometry=square(0, 0), simplify_tolerance_m=10_000)

    def test_unknown_fields_rejected(self):
        with pytest.raises(ValidationError):
            ParcelIngest(geometry=square(0, 0), surprise=True)


# ---------------------------------------------------------------- Layer 2: API + PostGIS


async def test_valid_polygon_round_trip(client):
    r = await client.post(INGEST, json={"geometry": square(-122.4, 37.7), "name": "lot 7", "external_id": "A-1"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["report"]["input_valid"] is True
    assert body["report"]["repaired"] is False
    assert body["report"]["simplified"] is False
    assert body["parcel"]["geometry"]["type"] == "MultiPolygon"

    got = await client.get(f"/api/v1/parcels/{body['parcel']['id']}")
    assert got.status_code == 200
    assert got.json()["properties"]["external_id"] == "A-1"
    assert got.json()["geometry"] == body["parcel"]["geometry"]


async def test_bowtie_is_repaired(client):
    r = await client.post(INGEST, json={"geometry": BOWTIE})
    assert r.status_code == 201, r.text
    body = r.json()
    report = body["report"]
    assert report["input_valid"] is False
    assert "Self-intersection" in report["invalid_reason"]
    assert report["repaired"] is True

    geom = body["parcel"]["geometry"]
    assert geom["type"] == "MultiPolygon"
    assert len(geom["coordinates"]) == 2  # the two triangles of the bow-tie

    # Two triangles, each a quarter of the 0.001 deg square, so half its area.
    square_area = (await client.post(INGEST, json={"geometry": square(0, 0)})).json()
    full = square_area["parcel"]["properties"]["area_sq_m"]
    assert body["parcel"]["properties"]["area_sq_m"] == pytest.approx(full / 2, rel=1e-3)


async def test_unclosed_ring_with_duplicates_is_normalized_and_stored(client):
    geom = {
        "type": "Polygon",
        "coordinates": [[[10, 10], [10.001, 10], [10.001, 10], [10.001, 10.001], [10, 10.001]]],
    }
    r = await client.post(INGEST, json={"geometry": geom})
    assert r.status_code == 201, r.text
    notes = r.json()["report"]["normalizations"]
    assert any("duplicate" in n for n in notes)
    assert any("closed" in n for n in notes)


async def test_zero_area_polygon_rejected(client):
    collinear = {"type": "Polygon", "coordinates": [[[0, 0], [0.001, 0], [0.002, 0], [0, 0]]]}
    r = await client.post(INGEST, json={"geometry": collinear})
    assert r.status_code == 422
    assert "no polygonal area" in r.json()["detail"]


async def test_area_is_geodesic_not_planar(client):
    """The same 0.001 deg square covers about half the ground at 60N as at the
    equator (planar math would call them equal). It is slightly more than
    cos(60) = 0.5 because a degree of latitude is longer near the poles."""
    eq = (await client.post(INGEST, json={"geometry": square(0, 0)})).json()["parcel"]["properties"]
    north = (await client.post(INGEST, json={"geometry": square(0, 60)})).json()["parcel"]["properties"]

    assert eq["area_sq_m"] == pytest.approx(12_308, rel=0.01)
    assert north["area_sq_m"] / eq["area_sq_m"] == pytest.approx(0.505, abs=0.002)
    assert eq["area_sq_ft"] == pytest.approx(eq["area_sq_m"] * 10.7639, rel=1e-4)


async def test_simplification_cuts_vertices_and_keeps_area(client):
    dense = circle(-73.98, 40.75, 0.001, 2000)  # ~100 m radius, 2000 vertices
    raw = (await client.post(INGEST, json={"geometry": dense})).json()
    simp = (await client.post(INGEST, json={"geometry": dense, "simplify_tolerance_m": 0.5})).json()

    assert simp["report"]["simplified"] is True
    assert raw["report"]["vertices_stored"] == 2001
    reduction = 1 - simp["report"]["vertices_stored"] / raw["report"]["vertices_stored"]
    assert reduction >= 0.8
    assert simp["parcel"]["properties"]["area_sq_m"] == pytest.approx(
        raw["parcel"]["properties"]["area_sq_m"], rel=0.01
    )


async def test_polygon_with_hole(client):
    outer = [[0, 0], [0.003, 0], [0.003, 0.003], [0, 0.003], [0, 0]]
    hole = [[0.001, 0.001], [0.001, 0.002], [0.002, 0.002], [0.002, 0.001], [0.001, 0.001]]
    r = await client.post(INGEST, json={"geometry": {"type": "Polygon", "coordinates": [outer, hole]}})
    assert r.status_code == 201
    solid = (await client.post(INGEST, json={"geometry": {"type": "Polygon", "coordinates": [outer]}})).json()
    assert r.json()["parcel"]["properties"]["area_sq_m"] == pytest.approx(
        solid["parcel"]["properties"]["area_sq_m"] * 8 / 9, rel=1e-3
    )


async def test_multipolygon_accepted(client):
    a, b = square(0, 0)["coordinates"], square(0.01, 0.01)["coordinates"]
    r = await client.post(INGEST, json={"geometry": {"type": "MultiPolygon", "coordinates": [a, b]}})
    assert r.status_code == 201
    assert len(r.json()["parcel"]["geometry"]["coordinates"]) == 2


async def test_duplicate_external_id_conflicts(client):
    payload = {"geometry": square(0, 0), "external_id": "dup"}
    assert (await client.post(INGEST, json=payload)).status_code == 201
    r = await client.post(INGEST, json=payload)
    assert r.status_code == 409


async def test_invalid_payload_returns_422(client):
    r = await client.post(INGEST, json={"geometry": {"type": "Polygon", "coordinates": [[[0, 0], [1, 0]]]}})
    assert r.status_code == 422


async def test_unknown_parcel_404(client):
    assert (await client.get(f"/api/v1/parcels/{uuid.uuid4()}")).status_code == 404
    assert (await client.get("/api/v1/parcels/not-a-uuid")).status_code == 422
