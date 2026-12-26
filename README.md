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

The app applies `pomelo/migrations/` at start-up. It will not start until login is
set up, or switched off for local development (below).

Settings, from the environment or `.env`:

| Variable | Default | Meaning |
| --- | --- | --- |
| `POMELO_POSTGRES_URL` | required | the database, as role `pomelo` |
| `POMELO_RECIPE_WRITER_POSTGRES_URL` | empty | the same database, as role `pantry_recipe_writer`; needed to add recipes |
| `POMELO_OIDC_ISSUER` | required | Pocket ID's address, exactly as its discovery document names it |
| `POMELO_OIDC_CLIENT_ID` | required | |
| `POMELO_OIDC_CLIENT_SECRET` | required | |
| `POMELO_OIDC_REDIRECT_URL` | required | this app's address followed by `/auth/callback` |
| `POMELO_SESSION_SECRET` | required | signs the cookies; 32 characters or more (`openssl rand -hex 32`) |
| `POMELO_SESSION_HOURS` | 168 | how long a sign-in lasts, 1 to 720 |
| `POMELO_OIDC_SCOPES` | `openid profile email` | `groups` is added when groups are restricted |
| `POMELO_OIDC_ALLOWED_SUBJECTS` | empty | comma-separated `sub` values |
| `POMELO_OIDC_ALLOWED_EMAILS` | empty | comma-separated; only verified emails match |
| `POMELO_OIDC_ALLOWED_GROUPS` | empty | comma-separated group names |
| `POMELO_AUTH_DISABLED` | `false` | `true` removes the login: local development only |
| `POMELO_EXPIRY_DAYS` | 3 | how far ahead the Review screen looks |

## Login

Every page needs a sign-in through [Pocket ID](https://pocket-id.org); only `/health`,
`/login` and `/auth/callback` are open. In Pocket ID, add an OIDC client:

- **Client type:** confidential (leave "public client" off). Turn PKCE on.
- **Callback URL:** `https://pomelo.home.<domain>/auth/callback`
- **Logout callback URL:** `https://pomelo.home.<domain>/login`
- **Scopes** the app asks for: `openid profile email`, plus `groups` if you restrict by
  group.

Set the client ID and secret, and the issuer (`https://id.home.<domain>`). The app must
be able to reach the issuer at that address too, not only the browser.

With all three `ALLOWED` lists unset, anyone Pocket ID signs in gets in, and the app
warns so at start-up. Otherwise an account needs to match one of them. A list that is set
but names nobody stops the app starting. Email and groups are read from the ID token.

Sessions are kept in `pantry.web_session`; the cookie holds only a signed random id.
Signing out ends the session here, and at the provider if it offers that. Changing
`POMELO_SESSION_SECRET` signs everyone out.

### Local development

Either set `POMELO_AUTH_DISABLED=true` with no `POMELO_OIDC_*` setting (the app warns
loudly at start-up; never do this on a shared network), or point the settings at a Pocket ID client whose callback is
`http://localhost:8000/auth/callback`. The cookies are `Secure`: Chrome and Firefox
accept them on `http://localhost`, Safari does not.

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

## Recipes

Recipes are written by people: typed in, or imported from an address you paste. Nothing
here generates one.

### Setting up

The recipe tables are not made by this app. After its first start, run code-mgr's
`pantry-recipes.sql` once as the superuser (on the NAS,
`config/postgres/post-migrate/pantry-recipes.sql`), and set
`POMELO_RECIPE_WRITER_POSTGRES_URL` to the same database as role
`pantry_recipe_writer`. The app picks the tables up without a restart and adds its own
`meal` table and `cookable` views. Only the writer role can write recipes; without the
setting they can be read and cooked but not added.

### Adding

- **Type one in:** title, servings, method and ingredients.
- **Import:** paste a web address. The page's schema.org Recipe data (JSON-LD or
  microdata) is shown for you to check; nothing is saved until you press Save, and what
  the page does not say stays empty. Only public http and https addresses are fetched,
  checked again on every redirect, without cookies, up to 2 MB. One 15-second limit
  covers the name lookup, the fetch and the reading, which runs in a separate process.
  Ports 80 and 443 are assumed; an address that names another port is fetched there,
  under the same rule. One import runs at a time; a second is asked to try again.
- An ingredient is matched to a product by a remembered name, or a product of exactly
  that name. The rest wait on the Review screen for you to pick the product.

### Changing and deleting

A saved recipe can be edited or deleted (with a confirmation). The origin and source
address of an imported recipe never change. Deleting a recipe keeps the meals logged
from it, under the title they were cooked as.

### What can I cook?

Stock on hand is compared with each recipe. Recipes you can make are listed first by how
many products they use that expire within `POMELO_EXPIRY_DAYS`; then those missing one
item, which one tap adds to the shopping list.

- Weights (g, kg, mg, oz, lb) and volumes (ml, cl, l, tsp 5 ml, tbsp 15 ml) are
  converted to the product's unit. Where they cannot be (a count against grams, "a
  pinch"), having any is enough and the recipe says amounts were not checked.
- Stock past its date still counts, and is flagged.
- An ingredient that is not matched keeps a recipe out of both lists.

### Cooking

The amounts are filled in from the recipe for you to change before saving. The oldest
stock is used first, the freezer last. If you enter more than is recorded, nothing is
saved until you confirm; confirming uses up what is there. Stock never goes below zero.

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

