-- What a written name means: recipe ingredients now, receipt lines later.
CREATE TABLE pantry.product_alias (
    seller        text NOT NULL CHECK (btrim(seller) <> ''),
    raw_text_norm text NOT NULL CHECK (btrim(raw_text_norm) <> ''),
    product_id    bigint NOT NULL REFERENCES pantry.product (product_id),
    PRIMARY KEY (seller, raw_text_norm)
);

CREATE TABLE pantry.shopping_list_item (
    shopping_list_item_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_id bigint NOT NULL REFERENCES pantry.product (product_id),
    quantity   numeric(10,3) CHECK (quantity > 0),  -- in the product's unit
    added_at   timestamptz NOT NULL DEFAULT now(),
    done_at    timestamptz
);
CREATE UNIQUE INDEX shopping_list_open_key
    ON pantry.shopping_list_item (product_id) WHERE done_at IS NULL;

GRANT SELECT ON pantry.product_alias TO pantry_recipe_writer;  -- the importer maps
GRANT SELECT ON pantry.product_alias TO ingestor;
GRANT SELECT ON pantry.shopping_list_item TO ingestor;
