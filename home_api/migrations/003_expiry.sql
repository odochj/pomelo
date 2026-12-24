-- Slice 3: expiry per lot of stock (code SPEC 5.5).

-- "not recommended" is a row without days; no row at all means no figure we trust
ALTER TABLE pantry.shelf_life
    ALTER COLUMN days DROP NOT NULL,
    ADD COLUMN recommended boolean NOT NULL DEFAULT true,
    ADD CONSTRAINT shelf_life_days_or_not_recommended
        CHECK (recommended = (days IS NOT NULL));

INSERT INTO pantry.shelf_life (food_category, location_kind, days, recommended, source)
SELECT v.food_category, 'freezer', NULL, false,
       'Clemson HGIC 3522: ' || v.food || ', freezer marked not recommended. '
       || 'https://hgic.clemson.edu/factsheet/food-storage-refrigerator-freezer/'
  FROM (VALUES ('milk', 'fresh milk'), ('yogurt', 'yogurt'),
               ('eggs', 'eggs in shell'), ('salad', 'lettuce and salad greens'))
       AS v (food_category, food);

-- After thawing. NULL means the ordinary row applies, counted from the thaw day.
-- FSA: use defrosted food within 24 hours, for meat, fish and dairy.
-- https://www.gov.uk/government/publications/how-to-chill-freeze-and-defrost-food-safely/how-to-chill-freeze-and-defrost-food-safely
ALTER TABLE pantry.shelf_life ADD COLUMN thawed_days integer CHECK (thawed_days > 0);
UPDATE pantry.shelf_life SET thawed_days = 1
 WHERE location_kind <> 'freezer'
   AND food_category IN ('poultry', 'minced_meat', 'meat_cuts', 'sausages',
                         'cooked_meat', 'fish', 'milk', 'yogurt', 'hard_cheese',
                         'butter');

-- bought already frozen, so a date on the pack is a freezer date
ALTER TABLE pantry.product ADD COLUMN sold_frozen boolean NOT NULL DEFAULT false;
UPDATE pantry.product SET sold_frozen = true
 WHERE lower(name) IN ('vanilla ice cream', 'frozen peas');

-- learned from a corrected date; used instead of the default next time
CREATE TABLE pantry.expiry_override (
    product_id    bigint NOT NULL REFERENCES pantry.product (product_id),
    location_kind text NOT NULL CHECK (location_kind IN ('pantry', 'fridge', 'freezer')),
    days          integer NOT NULL CHECK (days > 0),
    PRIMARY KEY (product_id, location_kind)
);

-- the stock that arrived in one place at one time, and so shares a date
CREATE TABLE pantry.stock_lot (
    stock_lot_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_id      bigint NOT NULL REFERENCES pantry.product (product_id),
    location_id     bigint NOT NULL REFERENCES pantry.location (location_id),
    stocked_on      date NOT NULL,
    best_before     date,
    -- printed: entered by a person; default: shelf_life or the thawed rule
    date_provenance text NOT NULL
                    CHECK (date_provenance IN ('printed', 'default', 'learned', 'none')),
    -- the shelf_life row used, if one was
    shelf_category  text,
    shelf_kind      text,
    thawed          boolean NOT NULL DEFAULT false,
    -- arrived frozen; from the product unless said otherwise on the way in
    bought_frozen   boolean NOT NULL DEFAULT false,
    -- possibly perishable and of unknown age when frozen: it stays undated
    frozen_undated  boolean NOT NULL DEFAULT false,
    -- made by this migration: stocked_on is the first ever movement, not an arrival
    backfilled      boolean NOT NULL DEFAULT false,
    confirmed_at    timestamptz,
    -- the date an undated lot once had: nothing automatic may go beyond it
    removed_date    date,
    FOREIGN KEY (shelf_category, shelf_kind)
        REFERENCES pantry.shelf_life (food_category, location_kind),
    UNIQUE (stock_lot_id, product_id, location_id),
    CONSTRAINT stock_lot_date_provenance
        CHECK ((date_provenance = 'none') = (best_before IS NULL)),
    CONSTRAINT stock_lot_removed_date
        CHECK (removed_date IS NULL OR best_before IS NULL)
);

ALTER TABLE pantry.stock_movement ADD COLUMN stock_lot_id bigint;

-- movements from before lots: one undated lot per product and place
INSERT INTO pantry.stock_lot
    (product_id, location_id, stocked_on, date_provenance, backfilled)
SELECT product_id, location_id,
       (min(moved_at) AT TIME ZONE 'Europe/London')::date, 'none', true
  FROM pantry.stock_movement
 GROUP BY product_id, location_id;
UPDATE pantry.stock_movement m
   SET stock_lot_id = l.stock_lot_id
  FROM pantry.stock_lot l
 WHERE (l.product_id, l.location_id) = (m.product_id, m.location_id);

ALTER TABLE pantry.stock_movement
    ALTER COLUMN stock_lot_id SET NOT NULL,
    ADD FOREIGN KEY (stock_lot_id, product_id, location_id)
        REFERENCES pantry.stock_lot (stock_lot_id, product_id, location_id),
    DROP CONSTRAINT stock_movement_kind_check,
    DROP CONSTRAINT stock_movement_sign,
    ADD CONSTRAINT stock_movement_kind_check
        CHECK (kind IN ('in', 'consume', 'discard', 'correct', 'move')),
    ADD CONSTRAINT stock_movement_sign CHECK (
        (kind = 'in' AND quantity > 0)
        OR (kind IN ('consume', 'discard') AND quantity < 0)
        OR (kind IN ('correct', 'move') AND quantity <> 0)
    );
CREATE INDEX stock_movement_lot_idx ON pantry.stock_movement (stock_lot_id);

CREATE VIEW pantry.lot_on_hand AS
SELECT l.*, sum(m.quantity) AS quantity
  FROM pantry.stock_lot l
  JOIN pantry.stock_movement m USING (stock_lot_id)
 GROUP BY l.stock_lot_id
HAVING sum(m.quantity) > 0;

GRANT SELECT ON pantry.expiry_override TO ingestor;
GRANT SELECT ON pantry.stock_lot TO ingestor;
GRANT SELECT ON pantry.lot_on_hand TO ingestor;
