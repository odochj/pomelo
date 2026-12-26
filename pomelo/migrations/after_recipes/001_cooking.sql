-- Applied only once the recipe tables exist: they are made by code-mgr's
-- pantry-recipes.sql, never by this repo.
CREATE TABLE pantry.meal (
    meal_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    -- a deleted recipe leaves its meals: what was eaten stays eaten
    recipe_id   bigint REFERENCES pantry.recipe (recipe_id) ON DELETE SET NULL,
    title       text NOT NULL,  -- as cooked
    cooked_at   timestamptz NOT NULL DEFAULT now(),
    request_key text NOT NULL UNIQUE  -- one press of Save makes one meal
);
ALTER TABLE pantry.stock_movement
    ADD COLUMN meal_id bigint REFERENCES pantry.meal (meal_id);

-- Each recipe's need for each product against what is in stock. An amount is
-- compared only when the units convert; otherwise having some is enough.
CREATE VIEW pantry.cookable_ingredient AS
WITH unit (name, base, factor) AS (VALUES
    ('g', 'g', 1), ('kg', 'g', 1000), ('mg', 'g', 0.001),
    ('oz', 'g', 28.3495), ('lb', 'g', 453.592),
    ('ml', 'ml', 1), ('cl', 'ml', 10), ('l', 'ml', 1000),
    ('tsp', 'ml', 5), ('tbsp', 'ml', 15),
    ('each', 'each', 1)
), line AS (
    SELECT i.recipe_id, i.product_id, i.optional,
           CASE WHEN u.base = p.unit THEN i.quantity * u.factor END AS amount
      FROM pantry.recipe_ingredient i
      JOIN pantry.product p USING (product_id)
      LEFT JOIN unit u ON u.name = coalesce(i.unit, 'each')
), need AS (
    SELECT recipe_id, product_id,
           bool_and(optional) AS optional,
           round(sum(amount) FILTER (WHERE NOT optional), 3) AS needed,
           coalesce(bool_or(amount IS NULL) FILTER (WHERE NOT optional), false)
               AS unchecked
      FROM line
     GROUP BY recipe_id, product_id
), have AS (
    SELECT product_id, sum(quantity) AS quantity
      FROM pantry.stock_on_hand
     GROUP BY product_id
), dates AS (
    SELECT product_id,
           min(best_before) FILTER (
               WHERE best_before >= (now() AT TIME ZONE 'Europe/London')::date
           ) AS soonest,
           bool_or(best_before < (now() AT TIME ZONE 'Europe/London')::date) AS past
      FROM pantry.lot_on_hand
     GROUP BY product_id
)
SELECT n.recipe_id, n.product_id, p.name AS product, p.unit, n.optional,
       n.needed, n.unchecked,
       coalesce(h.quantity, 0) AS have,
       d.soonest,
       coalesce(d.past, false) AS past,
       NOT n.optional
           AND (coalesce(h.quantity, 0) <= 0 OR coalesce(n.needed, 0) > h.quantity)
           AS missing
  FROM need n
  JOIN pantry.product p USING (product_id)
  LEFT JOIN have h USING (product_id)
  LEFT JOIN dates d USING (product_id);

CREATE VIEW pantry.cookable AS
SELECT r.recipe_id, r.title,
       (SELECT count(*) FROM pantry.cookable_ingredient c
         WHERE c.recipe_id = r.recipe_id AND c.missing) AS missing,
       (SELECT count(*) FROM pantry.recipe_ingredient i
         WHERE i.recipe_id = r.recipe_id AND i.product_id IS NULL
           AND NOT i.optional) AS unmapped
  FROM pantry.recipe r
 WHERE EXISTS (SELECT 1 FROM pantry.recipe_ingredient i
                WHERE i.recipe_id = r.recipe_id);

GRANT SELECT ON pantry.meal TO ingestor;
GRANT SELECT ON pantry.cookable_ingredient TO ingestor;
GRANT SELECT ON pantry.cookable TO ingestor;
