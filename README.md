# STAY backend

The API starts at `app.main:app`. [The service launcher](scripts/start_service.py) is the deployment entry point.

| Area | Start here |
| --- | --- |
| HTTP composition | [app/main.py](app/main.py) mounts routes and middleware; [app/lifecycle.py](app/lifecycle.py) owns API process clients and maintenance tasks. |
| API contracts and authorization | [Routes](app/routes), [schemas](app/schemas), and [security](app/security). Keep domain rules in [services](app/services). |
| Database | [Migrations](migrations) are deployment history. Use the [migration runner](scripts/run_database_migrations.py) to provision or upgrade an isolated database. |
| Voice | The [streaming contract](docs/VOICE-STREAMING.md) covers the API and [GPU runtime](voice_runtime). A provider name in a shipped route does not determine the synthesis backend. |
| Video jobs | [Workers](app/workers) and the [Tavus worker launcher](scripts/run_avatar_tavus_worker.zsh) are separate from API composition. |
| Podcast invitations | [Podcast routes](app/routes/podcast.py) and [senior-web](senior-web) implement the API and invitee web entry. |

Install dependencies from `requirements.txt` with the deployment constraints in `requirements-python312.lock.txt` where applicable. Use [the environment example](.env.example) for configuration. Run `python -m pytest` for local checks.

For the full suite, create a disposable PostgreSQL database named `stay_ap1` with pgvector available and a Unix socket in a directory under `/private/tmp/STAY-AP1-PG-*`. Apply migrations with `DATABASE_URL` pointing to that database. Set both `STAY_TEST_DATABASE_URL` and `STAY_RECOVERY_TEST_DATABASE_URL` to the same local DSN before running pytest. Never use a shared or production DSN.

Preserve applied migrations, older client contracts, and [deletion and retention rules](DELETION-RETENTION-CONTRACT.md) while changing implementations behind them.
