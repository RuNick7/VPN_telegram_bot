-- Answers the support account has given, kept to show Codex how we answer.
-- admin_bot saves one whenever an admin sends a reply draft, or their own
-- text instead of it; the closest few go into the next draft's prompt. The
-- text is scrubbed of names, handles, ids, emails, phones and subscription
-- links before it is stored, and nothing ties a row to a customer.
CREATE TABLE IF NOT EXISTS support_assist_examples (
    id          BIGSERIAL PRIMARY KEY,
    -- The customer's messages since the support account last spoke.
    question    TEXT NOT NULL,
    -- What was sent.
    answer      TEXT NOT NULL,
    -- The admin sent their own text instead of the draft: a correction,
    -- worth more than a draft taken as it was.
    edited      BOOLEAN NOT NULL DEFAULT FALSE,
    -- «📌 В базу»: an answer an admin marked as the way to answer this.
    pinned      BOOLEAN NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    question_tsv TSVECTOR GENERATED ALWAYS AS (to_tsvector('russian', question)) STORED
);

CREATE INDEX IF NOT EXISTS support_assist_examples_question_tsv
    ON support_assist_examples USING GIN (question_tsv);
