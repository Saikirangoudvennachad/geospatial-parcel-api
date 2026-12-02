-- Separate database for the pytest suite so test runs never touch dev data.
CREATE DATABASE parcels_test;
\connect parcels_test
CREATE EXTENSION IF NOT EXISTS postgis;
