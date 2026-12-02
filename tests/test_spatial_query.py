import pytest
from sqlalchemy import text

from app.database import engine
from tests.conftest import square

INGEST = "/api/v1/parcels/ingest"
SEARCH = "/api/v1/parcels/search"


def bbox(min_lon, min_lat, max_lon, max_lat, **extra):
    return {"min_lon": min_lon, "min_lat": min_lat, "max_lon": max_lon, "max_lat": max_lat, **extra}


async def ingest(client, geometry, name):
    r = await client.post(INGEST, json={"geometry": geometry, "name": name})
    assert r.status_code == 201, r.text
    return r.json()["parcel"]["id"]


async def names(client, **params):
    r = await client.get(SEARCH, params=params)
    assert r.status_code == 200, r.text
    return {f["properties"]["name"] for f in r.json()["features"]}


async def test_bbox_returns_only_intersecting_parcels(client):
    await ingest(client, square(0, 0), "a")
    await ingest(client, square(0.01, 0.01), "b")
    await ingest(client, square(5, 5), "far")

    assert await names(client, **bbox(-0.001, -0.001, 0.02, 0.02)) == {"a", "b"}
    assert await names(client, **bbox(0.0005, 0.0005, 0.0006, 0.0006)) == {"a"}  # bbox inside parcel
    assert await names(client, **bbox(10, 10, 11, 11)) == set()


async def test_touching_edge_counts_as_intersecting(client):
    await ingest(client, square(0, 0, size=1), "a")
    assert await names(client, **bbox(1, 0, 2, 1)) == {"a"}


async def test_bbox_overlap_alone_is_not_enough(client):
    """A bbox in the empty corner of a triangle overlaps its bounding box (&&)
    but not the triangle itself; the exact ST_Intersects check must drop it."""
    triangle = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [0, 1], [0, 0]]]}
    await ingest(client, triangle, "tri")
    assert await names(client, **bbox(0.8, 0.8, 0.9, 0.9)) == set()
    assert await names(client, **bbox(0.1, 0.1, 0.2, 0.2)) == {"tri"}


async def test_degenerate_point_bbox(client):
    await ingest(client, square(0, 0, size=1), "a")
    assert await names(client, **bbox(0.5, 0.5, 0.5, 0.5)) == {"a"}
    assert await names(client, **bbox(2, 2, 2, 2)) == set()


async def test_repaired_bowtie_is_searchable_by_each_lobe(client):
    bowtie = {"type": "Polygon", "coordinates": [[[0, 0], [1, 1], [1, 0], [0, 1], [0, 0]]]}
    await ingest(client, bowtie, "bow")
    assert await names(client, **bbox(0.05, 0.4, 0.1, 0.6)) == {"bow"}  # left lobe
    assert await names(client, **bbox(0.4, 0.05, 0.6, 0.1)) == set()  # empty bottom wedge


async def test_pagination_is_deterministic(client):
    for i in range(5):
        await ingest(client, square(i * 0.01, 0), f"p{i}")
    params = bbox(-1, -1, 1, 1, limit=2)
    page1 = (await client.get(SEARCH, params=params)).json()
    page2 = (await client.get(SEARCH, params={**params, "offset": 2})).json()
    page3 = (await client.get(SEARCH, params={**params, "offset": 4})).json()

    assert page1["total"] == 5
    got = [f["properties"]["name"] for p in (page1, page2, page3) for f in p["features"]]
    assert got == ["p0", "p1", "p2", "p3", "p4"]


async def test_feature_collection_shape(client):
    await ingest(client, square(0, 0), "a")
    body = (await client.get(SEARCH, params=bbox(-1, -1, 1, 1))).json()
    assert body["type"] == "FeatureCollection"
    assert body["bbox"] == [-1, -1, 1, 1]
    feature = body["features"][0]
    assert feature["type"] == "Feature"
    assert feature["geometry"]["type"] == "MultiPolygon"
    assert feature["properties"]["area_sq_m"] > 0


@pytest.mark.parametrize(
    "params",
    [
        bbox(1, 0, 0, 1),  # min_lon > max_lon (also how an antimeridian box arrives)
        bbox(0, 1, 1, 0),  # min_lat > max_lat
        bbox(-181, 0, 0, 1),
        bbox(0, 0, 1, 91),
        bbox(0, 0, 1, 1, limit=0),
        bbox(0, 0, 1, 1, limit=100_000),
        bbox(0, 0, 1, 1, offset=-1),
        {"min_lon": 0, "min_lat": 0, "max_lon": 1},  # missing max_lat
        bbox("west", 0, 1, 1),
    ],
)
async def test_invalid_bbox_rejected(client, params):
    r = await client.get(SEARCH, params=params)
    assert r.status_code == 422


async def test_search_uses_gist_index(client):
    for i in range(20):
        await ingest(client, square(i, i), f"p{i}")
    async with engine.connect() as conn:
        await conn.execute(text("ANALYZE parcels"))
        await conn.execute(text("SET enable_seqscan = off"))
        plan = (
            await conn.execute(
                text(
                    "EXPLAIN SELECT id FROM parcels "
                    "WHERE geom && ST_MakeEnvelope(0, 0, 1, 1, 4326) "
                    "AND ST_Intersects(geom, ST_MakeEnvelope(0, 0, 1, 1, 4326))"
                )
            )
        ).scalars().all()
    assert "ix_parcels_geom_gist" in "\n".join(plan)
