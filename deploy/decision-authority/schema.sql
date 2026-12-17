BEGIN;
CREATE SCHEMA IF NOT EXISTS decision_authority;
REVOKE ALL ON SCHEMA decision_authority FROM PUBLIC;
CREATE TABLE IF NOT EXISTS decision_authority.grant_record (
    logical_id text PRIMARY KEY,
    source_id text NOT NULL UNIQUE,
    revision bigint NOT NULL CHECK (revision > 0),
    evidence_sha256 text NOT NULL CHECK (evidence_sha256 ~ '^[0-9a-f]{64}$'),
    state text NOT NULL CHECK (state IN ('active','paused','revoked')),
    payload jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS decision_authority.original (
    logical_id text NOT NULL REFERENCES decision_authority.grant_record(logical_id),
    revision bigint NOT NULL,
    envelope jsonb NOT NULL,
    evidence_sha256 text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (logical_id, revision)
);
-- All revisions retain the first grant confirmation, including after revocation.
CREATE UNIQUE INDEX IF NOT EXISTS one_grant_per_reply ON decision_authority.original
    ((envelope#>>'{confirmation,channel}'),(envelope#>>'{confirmation,reply_id}'))
    WHERE revision=1;
-- Guard's UPDATE(logical_id) is for SELECT FOR UPDATE only.
CREATE OR REPLACE FUNCTION decision_authority.protect_key() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    RAISE EXCEPTION 'immutable logical id';
END $$;
DROP TRIGGER IF EXISTS immutable_key ON decision_authority.grant_record;
CREATE TRIGGER immutable_key BEFORE UPDATE OF logical_id ON decision_authority.grant_record
FOR EACH ROW EXECUTE FUNCTION decision_authority.protect_key();

-- Private DBA-only sink for already verified signatures. Never grant to Guard.
CREATE OR REPLACE FUNCTION decision_authority.accept_verified(doc jsonb, digest text)
RETURNS text LANGUAGE plpgsql SET search_path = pg_catalog, decision_authority AS $$
DECLARE
    k text := doc->>'logical_id';
    s text := doc->>'source_id';
    n bigint := (doc->>'revision')::bigint;
    status text := doc->>'state';
    g grant_record%ROWTYPE;
BEGIN
    IF doc#>>'{confirmation,channel}' IS NULL OR doc#>>'{confirmation,reply_id}' IS NULL
       OR doc#>>'{confirmation,meaning}' IS DISTINCT FROM 'explicit_grant'
       OR doc#>>'{confirmation,respondent}' IS DISTINCT FROM doc#>>'{payload,approver}'
    THEN RAISE EXCEPTION 'missing signed confirmation'; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(k, 78211));
    SELECT * INTO g FROM grant_record WHERE logical_id=k FOR UPDATE;
    IF NOT FOUND THEN
        IF n <> 1 OR status <> 'active' THEN RAISE EXCEPTION 'invalid initial revision'; END IF;
        INSERT INTO grant_record VALUES(k,s,n,digest,status,doc->'payload');
    ELSE
        IF NOT EXISTS (SELECT 1 FROM original WHERE logical_id=k AND revision=1
                       AND envelope->'confirmation'=doc->'confirmation')
        THEN RAISE EXCEPTION 'confirmation changed'; END IF;
        IF g.revision=n AND g.evidence_sha256=digest AND EXISTS (
            SELECT 1 FROM original WHERE logical_id=k AND revision=n AND envelope=doc
        ) THEN RETURN 'unchanged'; END IF;
        IF g.source_id IS DISTINCT FROM s OR g.payload IS DISTINCT FROM doc->'payload'
           OR g.state='revoked' OR n <> g.revision+1 OR status=g.state
        THEN RAISE EXCEPTION 'conflict or terminal state'; END IF;
        UPDATE grant_record SET revision=n,state=status,evidence_sha256=digest WHERE logical_id=k;
    END IF;
    INSERT INTO original(logical_id,revision,envelope,evidence_sha256) VALUES(k,n,doc,digest);
    RETURN 'stored';
END $$;
REVOKE ALL ON ALL TABLES IN SCHEMA decision_authority FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA decision_authority FROM PUBLIC;
COMMIT;
