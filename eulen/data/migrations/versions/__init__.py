"""Alembic's revisions, one module per schema change, applied in their numbered order (§30.4).

This is a package so the import contracts see each revision (D8). The `layers` contract holds
that a migration, like the rest of `eulen/data`, imports from no functional area, so it still
means what it did on the day it ran. Alembic skips this file when it reads the revisions.
"""
