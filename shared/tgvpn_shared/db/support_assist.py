"""
Answers the support account has given, kept to show Codex how we answer.

The model behind admin_bot's reply drafts cannot be trained on a ChatGPT plan,
and does not need to be: a draft improves most when the prompt carries how a
question like this one was answered before. admin_bot saves an example each
time an admin sends a draft or their own text instead (`edited`), an admin can
mark one as the way to answer (`pinned`, «📌 В базу»), and `similar` finds the
closest ones to the next question by Postgres full-text search in Russian --
nothing leaves the database to rank them.

What is stored is scrubbed by the caller (admin_bot/app/services/
support_assist.py) and carries nothing that ties it to a customer.
"""

from __future__ import annotations

from .pool import get_pool

# Unpinned examples beyond this many (newest kept) are dropped as new ones
# arrive. Pinned ones stay: an admin chose them.
KEEP_UNPINNED = 2000


class SupportAssistRepository:
    async def add_example(self, question: str, answer: str, edited: bool) -> int:
        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                example_id = await conn.fetchval(
                    """
                    INSERT INTO support_assist_examples (question, answer, edited)
                    VALUES ($1, $2, $3)
                    RETURNING id
                    """,
                    question, answer, edited,
                )
                await conn.execute(
                    """
                    DELETE FROM support_assist_examples
                    WHERE NOT pinned
                      AND id < (
                          SELECT id FROM support_assist_examples
                          WHERE NOT pinned
                          ORDER BY id DESC
                          OFFSET $1 LIMIT 1
                      )
                    """,
                    KEEP_UNPINNED - 1,
                )
        return int(example_id)

    async def pin(self, example_id: int) -> bool:
        """True if the example exists (pinned now, or already)."""
        pool = await get_pool()
        row = await pool.fetchrow(
            "UPDATE support_assist_examples SET pinned = TRUE WHERE id = $1 RETURNING id",
            example_id,
        )
        return row is not None

    async def similar(self, question: str, limit: int = 4) -> list[dict]:
        """
        The examples whose question shares the most words with this one,
        pinned ones lifted. Any shared word counts (OR, not AND): a customer
        rarely repeats a question word for word.
        """
        if not question.strip() or limit <= 0:
            return []
        pool = await get_pool()
        rows = await pool.fetch(
            """
            WITH q AS (
                SELECT to_tsquery(
                    'russian',
                    NULLIF(replace(plainto_tsquery('russian', $1)::text, ' & ', ' | '), '')
                ) AS query
            )
            SELECT e.id, e.question, e.answer, e.edited, e.pinned
            FROM support_assist_examples e, q
            WHERE q.query IS NOT NULL AND e.question_tsv @@ q.query
            ORDER BY ts_rank_cd(e.question_tsv, q.query)
                     + CASE WHEN e.pinned THEN 0.5 ELSE 0 END
                     + CASE WHEN e.edited THEN 0.1 ELSE 0 END DESC,
                     e.id DESC
            LIMIT $2
            """,
            question, limit,
        )
        return [dict(row) for row in rows]
