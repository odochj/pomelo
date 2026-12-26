-- Signed-in browsers. The cookie holds a random id; only its hash is stored.
-- Nothing is granted on this table: it is not household data, and ingestor
-- must not copy it.
CREATE TABLE pantry.web_session (
    id_hash    text PRIMARY KEY,
    sub        text NOT NULL,
    email      text,  -- only if the provider says it is verified
    groups     text[] NOT NULL DEFAULT '{}',
    csrf_token text NOT NULL,
    id_token   text NOT NULL,  -- sent back to the provider on logout
    expires_at timestamptz NOT NULL
);
