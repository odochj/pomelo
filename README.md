# pomelo

Formerly home-api.

The household pantry: what is in the pantry, fridge and freezer. FastAPI, server-rendered
pages with HTMX, installable as a PWA. Data is in Postgres schema `pantry`.

So far: products, locations, stock on hand, and adding and removing stock by hand.
Each lot of stock gets a use-by date: the one you enter, or an estimate from
`pantry.shelf_life` for its category and kind of place. The Review screen lists what
needs checking or is near its date (`POMELO_EXPIRY_DAYS`, default 3). That queue is computed
from the lots: the spec's `core.review_item` table has no DDL yet.

**Recipes are written by people, never by AI.** This repo has no LLM client, and its
migrations create no recipe tables (see below).

## Run

    ./tasks init
    cp .env.example .env
    ./tasks run-api      # http://localhost:8000

The app applies `pomelo/migrations/` at start-up. It has no login of its own yet, so
do not expose it beyond a trusted network.

Settings, from the environment or `.env`: `POMELO_POSTGRES_URL` (required) and
`POMELO_EXPIRY_DAYS`.

### Deploy

The image is `ghcr.io/odochj/pomelo`, listening on port 8000. homelab serves it at
`pomelo.home.<domain>`.

### Database

On the NAS, homelab's init SQL creates the roles and the schema. For a local database,
run this once as a superuser:

    createdb home
    psql -d home <<'SQL'
    CREATE ROLE pantry_owner NOLOGIN;
    CREATE ROLE pomelo LOGIN;
    CREATE ROLE pantry_recipe_writer LOGIN;
    CREATE ROLE ingestor LOGIN;
    CREATE SCHEMA pantry AUTHORIZATION pantry_owner;
    GRANT USAGE, CREATE ON SCHEMA pantry TO pomelo;
    GRANT USAGE ON SCHEMA pantry TO pantry_recipe_writer, ingestor;
    SQL

The recipe tables come from code-mgr's `pantry-recipes.sql` (on the NAS, homelab's
`config/postgres/post-migrate/pantry-recipes.sql`), run by hand as the superuser
**after** the first start.

## Test

    ./tasks test
    uv run pre-commit run --all-files

Needs a local Postgres 17 and a superuser (`POMELO_TEST_DATABASE_URL`, default
`postgresql://localhost:5432/postgres`). Each session creates a database and any missing
roles, and drops them afterwards. The test that applies the recipe DDL reads it from
`../managers/code/sql/` (or `POMELO_RECIPES_SQL`) and is skipped if it is not there.

The roles the tests make carry a comment saying so. Any marked role that no database
depends on is dropped by the next run, even one you have since given a password. Roles
without the comment are never dropped.

To install the hook: `uv run pre-commit install`.

## Expiry rules

One decision table, in `pomelo/rules.py`; the first matching row wins. A test
keeps this copy identical to it. `-` means either.

- **Thaw** is a move out of a freezer; **move** is any other move.
- **Perishable** means meat, fish, dairy or no category.
- **Figure** is the `shelf_life` row (or a learned span) for the place it goes to.
  For thawing, and bought frozen food put outside a freezer, it is the thawed
  figure: `thawed_days`, or the row's ordinary days.
- **Queued** says whether a lot is listed for a person to act on. Every dated lot is
  also listed within `POMELO_EXPIRY_DAYS` of its date, or past it ("by date only").
  "Never frozen" means not in a freezer and not thawed.
- Using or discarding stock changes quantities, never dates.

| # | Event | Dated | Bought frozen | Frozen undated | Thawed | Also | Figure | Resulting date | Queued for review | Why |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A1 | add | yes | no | - | - | to pantry or fridge | - | the typed date (printed) | by date only | a typed date wins |
| A2 | add | - | no | - | - | to pantry or fridge | yes | the figure (default or learned) | until confirmed, if meat, fish or dairy | no date typed |
| A3 | add | - | no | - | - | to pantry or fridge | - | no date | until dated if perishable, else until confirmed | nothing to go on |
| A4 | add | - | yes | - | - | to pantry or fridge, past | - | the typed date (printed) | by date only | already past |
| A5 | add | - | yes | - | - | to pantry or fridge | yes | the figure, or the date it has if sooner | by date only | bought frozen, so thawing now |
| A6 | add | - | yes | - | - | to pantry or fridge, perishable | - | no date | until dated if perishable, else until confirmed | thawing, with no thawed figure |
| A7 | add | yes | yes | - | - | to pantry or fridge | - | the typed date (printed) | by date only | no thawed figure: keep it |
| A8 | add | - | yes | - | - | to pantry or fridge | - | no date | until dated if perishable, else until confirmed | nothing to go on |
| A9 | add | yes | yes | - | - | to freezer | - | the typed date (printed) | by date only | the pack date is a freezer date |
| A10 | add | - | - | - | - | to freezer, past | - | the typed date (printed) | by date only | freezing rescues nothing |
| A11 | add | - | - | - | - | to freezer | yes | the figure (default or learned) | by date only | the frozen time starts |
| A12 | add | yes | - | - | - | to freezer | - | the typed date (printed) | by date only | no figure: keep what was typed |
| A13 | add | - | - | - | - | to freezer | - | no date | until dated if perishable, else until confirmed | no figure; perishable food is marked frozen undated |
| T1 | thaw | - | - | - | - | past | - | the date it has | by date only | already past |
| T2 | thaw | no | - | - | - | perishable | - | the date it has | until dated if perishable, else until confirmed | age unknown: only a person dates it |
| T3 | thaw | no | - | yes | - | - | - | the date it has | until dated if perishable, else until confirmed | was of unknown age when frozen |
| T4 | thaw | - | - | - | - | - | yes | the figure, or the date it has if sooner | by date only | thawed time, never past the date it had |
| T5 | thaw | - | - | - | - | perishable | - | no date | until dated if perishable, else until confirmed | no thawed figure |
| T6 | thaw | - | - | - | - | - | - | the date it has | dated: by date only; undated: until dated if perishable, else until confirmed | no thawed figure: keep it |
| M1 | move | - | - | - | - | to same | - | the date it has | as before | same kind of place |
| M2 | move | - | - | - | - | past | - | the date it has | until confirmed, if an estimate for meat, fish or dairy never frozen | a move rescues nothing |
| M3 | move | no | - | - | - | perishable | - | the date it has | until dated if perishable, else until confirmed | age unknown |
| M4 | move | no | - | yes | - | - | - | the date it has | until dated if perishable, else until confirmed | age unknown |
| M5 | move | - | - | - | yes | to freezer | - | the date it has | dated: by date only; undated: until dated if perishable, else until confirmed | no refreezing for longer |
| M6 | move | - | - | - | - | to freezer | yes | the figure (default or learned) | by date only | freezing: the only move that extends |
| M7 | move | - | - | - | - | to freezer | - | the date it has | dated: by date only; undated: until dated if perishable, else until confirmed | no freezer figure |
| M8 | move | - | - | - | - | to pantry or fridge | yes | the figure, or the date it has if sooner | until confirmed, if an estimate for meat, fish or dairy never frozen | pantry and fridge: the sooner date |
| M9 | move | yes | - | - | - | to pantry or fridge | - | the date it has | as before | no figure there |
| M10 | move | - | - | - | - | to pantry or fridge | - | no date | until dated if perishable, else until confirmed | nothing to go on |
| R1 | recategorise | - | - | - | - | confirmed | - | the date it has | dated: by date only; undated: until dated if perishable, else until confirmed | a person has checked it |
| R2 | recategorise | yes | - | - | - | not estimate | - | the date it has | by date only | a person's date |
| R3 | recategorise | - | - | - | - | past | - | the date it has | until confirmed, if an estimate for meat, fish or dairy never frozen | past: keeps |
| R4 | recategorise | no | - | - | - | new category is meat, fish or dairy | - | the date it has | until dated if perishable, else until confirmed | a category does not tell how old it is |
| R5 | recategorise | no | - | yes | - | - | - | the date it has | until dated if perishable, else until confirmed | age unknown |
| R6 | recategorise | no | - | - | yes | - | - | the date it has | until dated if perishable, else until confirmed | age unknown |
| R7 | recategorise | no | - | - | - | - | yes | the figure (default or learned) | by date only | counted from when it arrived |
| R8 | recategorise | no | - | - | - | - | - | the date it has | until dated if perishable, else until confirmed | no figure |
| R9 | recategorise | - | - | - | - | - | yes | the figure, or the date it has if sooner | until confirmed, if an estimate for meat, fish or dairy never frozen | an estimate only gets shorter |
| R10 | recategorise | - | - | - | - | perishable | - | no date | until dated if perishable, else until confirmed | the estimate was not for it |
| R11 | recategorise | - | - | - | - | - | - | the date it has | by date only | no figure |
| C1 | correct | - | - | - | - | - | - | the typed date (printed) | by date only | the person knows best |
| F1 | confirm | no | - | - | - | perishable | - | refused | until dated if perishable, else until confirmed | needs a date or a category |
| F2 | confirm | - | - | - | - | - | - | the date it has | dated: by date only; undated: until dated if perishable, else until confirmed | checked |

Beyond the rows:

- A date taken away is remembered. A later automatic date never passes it, except
  by freezing food that was still within it. Only a typed date replaces it.
- Changing a category is taken as a correction: an undated lot is dated from the
  day it arrived, unless the new category is meat, fish or dairy.
- Bought frozen food added outside a freezer follows the thaw rules: the thawed
  figure, or with none, food that keeps retains its pack date and perishable food
  is left undated.
- Saving a product without changing its category changes no date.

