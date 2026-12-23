-- Slice 1: products, locations and manual stock movements (code SPEC 5.7).
-- The roles named below must already exist (nas-infra's init SQL).
-- Every new table or view needs its own SELECT grant to ingestor.

-- a table, not an enum, so there can be more than one freezer
CREATE TABLE pantry.location (
    location_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name        text NOT NULL UNIQUE CHECK (btrim(name) <> ''),
    kind        text NOT NULL CHECK (kind IN ('pantry', 'fridge', 'freezer'))
);
INSERT INTO pantry.location (name, kind)
VALUES ('Pantry', 'pantry'), ('Fridge', 'fridge'), ('Freezer', 'freezer');

CREATE TABLE pantry.product (
    product_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name                text NOT NULL
                        CHECK (btrim(name) <> '' AND char_length(name) <= 200),
    -- every quantity of this product is in this unit, so movements can be summed
    unit                text NOT NULL CHECK (unit IN ('g', 'ml', 'each')),
    default_location_id bigint NOT NULL REFERENCES pantry.location (location_id),
    food_category       text
);
CREATE UNIQUE INDEX product_name_key ON pantry.product (lower(name));

CREATE TABLE pantry.stock_movement (
    stock_movement_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_id        bigint NOT NULL REFERENCES pantry.product (product_id),
    location_id       bigint NOT NULL REFERENCES pantry.location (location_id),
    kind              text NOT NULL CHECK (kind IN ('in', 'consume', 'discard', 'correct')),
    -- signed: positive adds stock, negative removes it
    quantity          numeric(10,3) NOT NULL,
    party             text,
    moved_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT stock_movement_sign CHECK (
        (kind = 'in' AND quantity > 0)
        OR (kind IN ('consume', 'discard') AND quantity < 0)
        OR (kind = 'correct' AND quantity <> 0)
    )
);
CREATE INDEX stock_movement_product_idx
    ON pantry.stock_movement (product_id, location_id);

CREATE VIEW pantry.stock_on_hand AS
SELECT product_id, location_id, sum(quantity) AS quantity
  FROM pantry.stock_movement
 GROUP BY product_id, location_id
HAVING sum(quantity) <> 0;

-- the recipe importer reads products to map ingredients to them
GRANT SELECT, REFERENCES ON pantry.product TO pantry_recipe_writer;

GRANT SELECT ON pantry.schema_migration TO ingestor;
GRANT SELECT ON pantry.location TO ingestor;
GRANT SELECT ON pantry.product TO ingestor;
GRANT SELECT ON pantry.stock_movement TO ingestor;
GRANT SELECT ON pantry.stock_on_hand TO ingestor;
