# Hive

Hive is the web interface and MCP connector for Hive Intelligence. Assistants file confirmed card
drafts through `/mcp`, reviewers decide through the same connector, and signed-in project members
inspect the review queue and history on read-only Notes, Overview and Contributors pages. The app
supports daily email digests, encrypted Postgres backups and restores, and publication of approved
cards to a configured GitHub repository or outbox, without mounting a corpus or calling a model.

Part of [Hive Intelligence](https://github.com/voyagerforge-dev/hive-intelligence), built as
something different from traditional RAG - simple to understand, operate and create, usable with AI
subscriptions without having to pay for API costs, and based on the
[OKF card format](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/concepts/cards.md).
Hive Intelligence turns a body of documentation into reviewed, git-versioned concept cards and exact
records and serves them to any MCP or REST client - no vector index, no embeddings, and no model call
at serving time by default.

See the [Hive app reference](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/reference/hive-app.md)
to configure Postgres and OpenID Connect (OIDC), run `hiveapp` (`init-db`, `serve`, `send-digests`,
`backup`, `restore`), and learn where published cards land in the corpus.
