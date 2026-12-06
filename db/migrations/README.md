Forward-only schema migrations, applied in lexical order by `tools/migrate.py`, one transaction per file.
Name files `NNN_description.sql`. Write them to be safe on a partially-migrated database
(`IF NOT EXISTS`, `NOT EXISTS` guards, `pg_constraint`-checked `DO` blocks for constraints).
`db/init.sql` is the baseline schema (commit bb6d47c) and is never edited for new changes.
