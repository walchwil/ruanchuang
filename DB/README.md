# Database setup

The project has two persistence roles:

- **Learning_DB** stores users, source documents, briefs, review logs, and
  knowledge-tree question trajectories. Compose uses MySQL; local development
  can use SQLite.
- **ChromaDB** stores embeddings for the RAG knowledge tree. It remains a
  separate persistent directory and is configured with
  `KNOWLEDGE_TREE_CHROMA_PATH`.

Initialize a local relational database without Docker:

```text
python DB/migrate.py
python DB/check_schema.py
```

For Compose, set `DATABASE_URL` only in the `learning_api` service. The main
API talks to it through `LEARNING_DB_API_BASE_URL`; it must not open MySQL
directly. Set `JWT_SECRET_KEY`, `MYSQL_ROOT_PASSWORD`, and `MYSQL_PASSWORD`
in the host `.env` before starting Compose; the compose file intentionally
does not contain reusable database credentials.

The SQLite file is a development fallback, not a production replacement for
MySQL. Use the same ORM schema in both environments and run `DB/check_schema.py`
before starting the main API.

`DB/Learning_sys` is a legacy snapshot and is not referenced by `compose.yaml`;
the active relational service is `Learning_DB-master`.
