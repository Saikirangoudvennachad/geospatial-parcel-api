# Geospatial Parcel API

A FastAPI + PostGIS service that validates, repairs, simplifies and stores property parcel footprints, then serves them back through indexed bounding-box search.

**Stack:** Python 3.11 · FastAPI · PostgreSQL 16 + PostGIS 3.4 · Pydantic v2 · SQLAlchemy 2 (async) / GeoAlchemy2 · Shapely 2 · Docker Compose · Pytest

## Why

GeoJSON polygons exported from computer-vision pipelines and CAD/GIS tools often have problems: rings that self-intersect, rings that aren't closed, duplicate consecutive vertices, or thousands of vertices where a few dozen would do. If you store them as they are, area and intersection queries fail or return wrong numbers later. This service fixes those problems once, at the point of ingestion, so that everything stored is valid, indexed and measured in real ground units.

## Quick start

```bash
docker compose up -d --build        # PostGIS + API, with health checks
curl localhost:8000/health          # {"status":"ok","postgis":"3.4.3"}
docker compose exec api pytest -v   # 42 tests against a real PostGIS
```

Interactive docs: <http://localhost:8000/docs>

Ingest a self-intersecting "bow-tie" polygon (the ring is also left unclosed):

```bash
curl -s localhost:8000/api/v1/parcels/ingest -H 'Content-Type: application/json' -d '{
  "name": "lot 12",
  "geometry": {"type": "Polygon",
               "coordinates": [[[0,0],[0.001,0.001],[0.001,0],[0,0.001]]]}
}' | jq .report
```

```json
{
  "input_valid": false,
  "invalid_reason": "Self-intersection[0.0005 0.0005]",
  "repaired": true,
  "simplified": false,
  "vertices_received": 5,
  "vertices_stored": 8,
  "normalizations": ["exterior ring: closed unclosed ring"]
}
```

The stored parcel is a `MultiPolygon` made of the bow-tie's two triangles. Its area is computed on the WGS84 ellipsoid.

## API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/v1/parcels/ingest` | Validate, repair, optionally simplify, and store a parcel. Returns a GeoJSON Feature and a repair report. |
| `GET` | `/api/v1/parcels/{id}` | Fetch one parcel as a GeoJSON Feature. |
| `GET` | `/api/v1/parcels/search?min_lon=&min_lat=&max_lon=&max_lat=&limit=&offset=` | Get the parcels that intersect a bounding box, as a paginated FeatureCollection. |
| `GET` | `/health` | Liveness check, including the PostGIS version. |

Ingest body:

```jsonc
{
  "geometry": { "type": "Polygon" | "MultiPolygon", "coordinates": [...] },  // EPSG:4326
  "external_id": "APN-0042",        // optional, unique (409 on conflict)
  "name": "lot 12",                 // optional
  "attributes": { "zoning": "R1" }, // optional, stored as JSONB
  "simplify_tolerance_m": 0.5       // optional; omit to store the geometry without simplification
}
```

Status codes: `201` created · `404` unknown id · `409` duplicate `external_id` · `422` malformed input or a geometry with no area left after repair · `503` database unavailable.

## How it works

```
request ─▶ Layer 1: Pydantic (in process) ─▶ Layer 2: PostGIS (one round trip) ─▶ INSERT
           finite coords, WGS84 bounds        ST_IsValid ? g : ST_MakeValid(g)
           drop Z, dedupe consecutive pts     keep polygonal parts only
           close open rings                   ST_SimplifyPreserveTopology (opt.)
           ≥4 positions, ≥3 distinct pts      ST_Area(g::geography)
           vertex / ring caps                 fall back if simplification breaks validity
```

### Layer 1: schema guardrails ([app/schemas.py](app/schemas.py))

Layer 1 runs before the request reaches the database. Each ring is checked against WGS84 bounds and for finite numbers. Z values are dropped and consecutive duplicate vertices removed. An unclosed ring is closed automatically, and the change is listed in the report. After normalization, a ring must have at least 4 positions and 3 distinct vertices. Total vertex and ring counts are capped (50k and 500 by default) so that a single oversized payload cannot tie up the database. Shapely's `explain_validity` produces the human-readable `invalid_reason`.

Layer 1 does not try to fix topology (self-intersections, bow-ties, overlapping holes). PostGIS does that in Layer 2.

### Layer 2: PostGIS repair and measurement ([app/geometry_service.py](app/geometry_service.py))

A single CTE query does all the PostGIS work:

- **Repair:** `ST_MakeValid` runs only when `ST_IsValid` is false. `ST_CollectionExtract(..., 3)` then keeps only the polygonal output, because MakeValid can emit lines or points for degenerate input. If no area is left (for example, every vertex is collinear), the request is rejected with a 422.
- **Simplify:** `ST_SimplifyPreserveTopology` runs with a tolerance given in meters, which is converted to degrees. If the simplified result is invalid or empty, the service keeps the repaired geometry instead.
- **Area:** `ST_Area(geom::geography)` measures area on the ellipsoid, so the result is in square meters wherever the parcel is. In the test suite, the same 0.001° square measures 12,308 m² at the equator and 0.505× that at 60°N. Planar degree math would report the two as equal.

### Spatial index and search ([app/routers/parcels.py](app/routers/parcels.py))

Geometry is stored in a `geometry(MULTIPOLYGON, 4326)` column with a GiST index. A bounding-box search first applies `geom && envelope`, which the index answers, and then runs the exact `ST_Intersects` check on the remaining candidates. A test asserts that the query plan uses the index. Another test places a bbox in the empty corner of a triangle, where the bounding boxes overlap but the shapes don't, and checks that the exact check removes the triangle. Results are ordered by `(created_at, id)`, so pagination is stable.

## Measured results

The figures below come from a 2,000-vertex circular parcel (~100 m radius), ingested locally on Docker Desktop:

| Tolerance | Vertices | GeoJSON size | Area change |
|---|---|---|---|
| none | 2,001 | 61.6 KB | — |
| 0.1 m | 129 | 3.9 KB (−94%) | 0.04% |
| 0.5 m | 65 | 2.0 KB (−97%) | 0.16% |
| 1.0 m | 33 | 1.0 KB (−98%) | 0.64% |

Ingesting a small parcel takes about 6–7 ms (p50/p95) end to end, with PostGIS running under amd64 emulation on Apple Silicon.

## Design decisions and limits

- **`MULTIPOLYGON`, not `POLYGON`.** Repairing a bow-tie produces two polygons. A `POLYGON` column would force the service to either drop one of them or reject a parcel that can be repaired. Every stored geometry is passed through `ST_Multi` so the column has a single type.
- **The tolerance is in meters.** It is converted to degrees with a fixed 111,320 m/°. East–west distances shrink toward the poles, so at high latitudes the effective tolerance along that axis is somewhat larger than requested.
- **No antimeridian bboxes.** A box with `min_lon > max_lon` is rejected with a message that says to split it into two queries.
- **Zero-size bboxes work.** A box whose minimum equals its maximum is treated as a point or line query. It is not turned into a zero-area polygon, which would match nothing.
- **Schema setup.** On startup the service runs `CREATE EXTENSION IF NOT EXISTS postgis` and `create_all`. A production deployment would use Alembic migrations.

## Project layout

```
app/
  main.py              app, lifespan (DB init with retry), exception handlers
  config.py            pydantic-settings
  database.py          async engine, session dependency, schema init
  models.py            Parcel table + GiST index
  schemas.py           Layer 1 validation, request/response models
  geometry_service.py  Layer 2 repair / simplify / area
  routers/parcels.py   ingest, get, bbox search
tests/
  test_ingest.py         schema guardrails, bow-tie repair, geodesic area, simplification
  test_spatial_query.py  bbox semantics, edge cases, pagination, index usage
db/init/20-test-db.sql   creates the separate parcels_test database
```

## Running tests outside Docker

```bash
docker compose up -d db
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest -v      # uses localhost:5433/parcels_test by default; override with TEST_DATABASE_URL
```

GitHub Actions runs the same suite against a `postgis/postgis:16-3.4` service container.
