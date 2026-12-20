CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS chunks(id bigserial PRIMARY KEY, owner text NOT NULL, source text NOT NULL, sha text NOT NULL, page int NOT NULL, part int NOT NULL, body text NOT NULL, embedding vector(1536) NOT NULL, UNIQUE(owner,sha,page,part));
CREATE INDEX IF NOT EXISTS chunks_owner ON chunks(owner);
CREATE TABLE IF NOT EXISTS queries(id uuid PRIMARY KEY, owner text NOT NULL, question text NOT NULL, answer text, evidence jsonb, status text NOT NULL, created_at timestamptz DEFAULT now());
CREATE INDEX IF NOT EXISTS queries_owner ON queries(owner,created_at DESC);
