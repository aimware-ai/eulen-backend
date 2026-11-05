"""The schema's history: Alembic's revisions and the environment that applies them (§30.4).

This is a package only so that `grimp`, and with it every import contract, sees the migrations
(D8, `EULEN_MODULAR_MONOLITH.md` §2.5). Nothing imports it. Alembic loads each revision by
path, from `alembic.ini`'s `version_locations`.

`environment/` is deliberately not a package. Its `env.py` is Alembic's composition root and
imports every block's models, so it stays outside the graph (FD5(a)), and
`tests/eulen/test_package_layout.py` holds it instead.
"""
