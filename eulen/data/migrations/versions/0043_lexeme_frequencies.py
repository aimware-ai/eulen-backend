"""Count each configuration's lexemes, so a match's strength can be absolute

Revision ID: 0043
Revises: 0042
Created: 2026-10-18

**One column and two tables, all three derived from rows that already exist** — the
trailhead evaluation's F1, adopted 2026-10-18 (§10.5's ranking, §10.11's relevance floor).

`ranking.match_strengths` weighs a candidate's matched query lexemes by corpus rarity:
`idf(l) = ln(1 + N / (1 + df(l)))`, over the current chunks of the configuration that
lexed them. That needs `df` and `N` per configuration — statistics this migration
computes from the corpus already on disk and the application keeps current from here on
(`corpus.add_chunk` counts a chunk in; `knowledge/lifecycle.py` counts it out at
supersession and at purge). `corpus_chunks.search_config` is the key both directions
need: a chunk's lexemes belong to the configuration that stemmed them, and retiring a
chunk must decrement exactly the rows its write incremented.

**The backfill reads the configured configuration names** — `retrieval_text_search_config_en`
and `retrieval_text_search_config_ar` (`config/base.py`, `get_settings()`), the same
values `corpus.add_chunk` lexes under — because a migration that guessed `english`/
`arabic` would silently mis-account a deployment that adopted its own dictionary
(`eulen/knowledge/text.py`'s stated configuration surface).

**`search_config` is backfilled from evidence wherever evidence exists.** A chunk's
stored `search_vector` is reproduced by lexing its own stored `text` under exactly one
configuration, and the first branch that reproduces it names it — no assumption, just
the write replayed. Only rows matching neither — a chunk lexed under a configuration
this deployment has since renamed — fall back to the language the document declares
(`ar*` selects the Arabic configuration, as `text.is_arabic` reads a declared subtag).
For those rows the label is the best remaining claim rather than a fact: what it must
be — and is — is *consistent*, because the same label is what retirement decrements, so
the accounting balances whatever the label's provenance. A chunk whose `search_vector`
was never written has no configuration to name and is left null.

**Counts run over `superseded_at IS NULL` only**: a superseded chunk is not retrievable
(`ranking.eligible`), so it must not weigh down the lexemes that replaced it. Document
soft-deletion deliberately does not enter into it — these are corpus statistics, and
§16.1's gate stays where the access decision lives.

**And over documents that belong to no one** (`owner_user_id IS NULL`): a student's upload
or imported reference is labelled like every chunk but never counted, so that one student's
files can neither be probed through the weights every query reads nor lower them for
everybody (`corpus._count_in`, founders 2026-10-18). Retirement skips them by the same test.

**A chunk the *previous* application version writes during the upgrade window is
unaccounted**, because that code writes `search_vector` without knowing these columns:
its lexemes join the statistics at the document's next re-ingestion, and until then `df`
is understated for exactly those lexemes. Nothing about it is wrong-shaped — the row
carries no `search_config`, so retirement correctly decrements nothing for it — and the
same is true of any chunk written outside `corpus.add_chunk` at any other time, which is
the invariant `search_vector` itself already rests on.

**`downgrade` drops the statistics and keeps the corpus.** The two tables are derived —
every row is recomputable from `corpus_chunks` by the backfill above — so losing them to
a rollback costs the next upgrade's one pass, never data. The chunks themselves are
untouched, which is the only rollback a released answer's citations would accept.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from config import get_settings

revision: str = "0043"
down_revision: str | None = "0042"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    settings = get_settings()
    english = settings.retrieval_text_search_config_en
    arabic = settings.retrieval_text_search_config_ar

    op.add_column("corpus_chunks", sa.Column("search_config", sa.Text(), nullable=True))
    # `created_at` on both tables is §4.2's first convention (`eulen.data.base.Base`), and
    # it is spelled out here for the same reason `0017` spells it: a migration states its
    # columns rather than inheriting them from the model map.
    op.create_table(
        "corpus_lexeme_frequencies",
        sa.Column("config_name", sa.Text(), nullable=False),
        sa.Column("lexeme", sa.Text(), nullable=False),
        sa.Column("chunk_count", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("config_name", "lexeme", name="pk_corpus_lexeme_frequencies"),
        sa.CheckConstraint("chunk_count > 0", name="lexeme_frequency_is_positive"),
    )
    op.create_table(
        "corpus_lexeme_totals",
        sa.Column("config_name", sa.Text(), nullable=False),
        sa.Column("chunk_count", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("config_name", name="pk_corpus_lexeme_totals"),
        sa.CheckConstraint("chunk_count >= 0", name="lexeme_total_is_not_negative"),
    )

    # Which configuration lexed each chunk: replay the write (`to_tsvector` over the text
    # that was lexed) and name whichever configuration reproduces the stored vector,
    # falling back to the document's declared language only where neither does. Each name
    # travels twice — as the `regconfig` the replay casts to, and as the text value written
    # — because one parameter in both roles is typed by the cast and fails beside the text
    # (`operator does not exist: text = regconfig`, measured).
    op.execute(
        sa.text(
            """
            UPDATE corpus_chunks AS c
            SET search_config = CASE
                WHEN c.search_vector IS NULL THEN NULL
                WHEN c.search_vector = to_tsvector(CAST(:en AS regconfig), c.text) THEN :en_name
                WHEN c.search_vector = to_tsvector(CAST(:ar AS regconfig), c.text) THEN :ar_name
                ELSE CASE WHEN lower(split_part(d.language, '-', 1)) = 'ar'
                          THEN :ar_name ELSE :en_name END
            END
            FROM corpus_documents AS d
            WHERE d.id = c.document_id
            """
        ).bindparams(en=english, ar=arabic, en_name=english, ar_name=arabic)
    )
    op.execute(
        sa.text(
            """
            INSERT INTO corpus_lexeme_totals (config_name, chunk_count)
            SELECT c.search_config, count(*)
            FROM corpus_chunks AS c
            JOIN corpus_documents AS d ON d.id = c.document_id AND d.owner_user_id IS NULL
            WHERE c.superseded_at IS NULL AND c.search_config IS NOT NULL
            GROUP BY c.search_config
            """
        )
    )
    op.execute(
        sa.text(
            """
            INSERT INTO corpus_lexeme_frequencies (config_name, lexeme, chunk_count)
            SELECT c.search_config, t.word, count(*)
            FROM corpus_chunks AS c
            JOIN corpus_documents AS d ON d.id = c.document_id AND d.owner_user_id IS NULL
            JOIN unnest(c.search_vector) AS t(word, positions, weights) ON TRUE
            WHERE c.superseded_at IS NULL AND c.search_config IS NOT NULL
            GROUP BY c.search_config, t.word
            """
        )
    )


def downgrade() -> None:
    op.drop_table("corpus_lexeme_totals")
    op.drop_table("corpus_lexeme_frequencies")
    op.drop_column("corpus_chunks", "search_config")
