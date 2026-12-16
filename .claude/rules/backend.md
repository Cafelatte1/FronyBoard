---
paths:
  - "backend/**"
---
# Backend: store, validation, service, tools
- A document store in SQLite (`fronyboard.db` in the data root): each project's records sit as JSON in two tables, deliberately not normalised — at ~15 projects a relational schema would cost a rewrite of the service layer for no visible gain. Concurrency is the per-project lock (AIR-073)
- `validation.py` runs before every mutation, and an error rejects the write
- ids and timestamps are issued by the server, never invented by an agent — it keeps the record trustworthy
- Soft delete only: tasks are cancelled, projects archived, since the history is what `summarize_work` reports
- A task is a title, not a document: agents read titles and status and never a long body, so `content` is one line for the one fact the code cannot give, there are no months, weeks or prd, and `get_status` (description plus open tasks) is the whole resume; time is `meta.completed_at` (AIR-086)
- A period (YYYYQn) is only a label, created on first use and never opened or closed. Roadmap `years` and period `result` from before AIR-102 stay in the store unread, never written or migrated, so an old store still loads (AIR-102)
- Stored timestamps are naive UTC (`store.now()`); `summarize_work` reads its window as calendar dates in the server's zone (`FRONYBOARD_TZ`) and converts before comparing (AIR-102)
- No credential is judged here: `BearerAuthMiddleware` hands every key and OAuth token to FronyAuth's `/introspect` (`FRONY_AUTH_URL`, `FRONY_SERVICE_KEY`) and caches the verdict, so a revoked device key dies everywhere at once; without FronyAuth nothing authenticates except `serve --local` on loopback (AIR-056)
- `server.py` is the MCP tool surface and the CLI (stdio / `serve`), `web.py` only `GET /api/server`, the version probe deploy checks read; the integration tests drive the ASGI app with a fake FronyAuth
