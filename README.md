# home-api

The household pantry: what is in the pantry, fridge and freezer. FastAPI, server-rendered
pages with HTMX, installable as a PWA. Data is in Postgres schema `pantry`.

So far: products, locations, stock on hand, and adding and removing stock by hand.
`pantry.shelf_life` holds sourced default shelf lives for the seeded foods; nothing
uses it yet.

**Recipes are written by people, never by AI.** This repo has no LLM client, and its
migrations create no recipe tables (see below).

## Run

    ./tasks init
    cp .env.example .env
    ./tasks run-api      # http://localhost:8000

The app applies `home_api/migrations/` at start-up. It has no login of its own yet, so
do not expose it beyond a trusted network.

### Database

On the NAS, nas-infra's init SQL creates the roles and the schema. For a local database,
run this once as a superuser:

    createdb home
    psql -d home <<'SQL'
    CREATE ROLE pantry_owner NOLOGIN;
    CREATE ROLE home_api LOGIN;
    CREATE ROLE pantry_recipe_writer LOGIN;
    CREATE ROLE ingestor LOGIN;
    CREATE SCHEMA pantry AUTHORIZATION pantry_owner;
    GRANT USAGE, CREATE ON SCHEMA pantry TO home_api;
    GRANT USAGE ON SCHEMA pantry TO pantry_recipe_writer, ingestor;
    SQL

The recipe tables come from code-mgr's `pantry-recipes.sql`, run by hand as the superuser
**after** the first start.

## Test

    ./tasks test
    uv run pre-commit run --all-files

Needs a local Postgres 17 and a superuser (`TEST_DATABASE_URL`, default
`postgresql://localhost:5432/postgres`). Each session creates a database and any missing
roles, and drops them afterwards. The test that applies the recipe DDL reads it from
`../managers/code/sql/` (or `PANTRY_RECIPES_SQL`) and is skipped if it is not there.

To install the hook: `uv run pre-commit install`.
