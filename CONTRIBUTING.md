# Contributing to Tomato Live

Tomato Live is a logistics and dispatch reference project. Useful contributions include clearer docs or examples, concurrency regression tests, local simulator improvements and API usability fixes.

## Develop locally

Fork and clone the repo, then create a branch. Use Docker Compose v2.24+:

```sh
cp .env.example .env
docker compose up -d --build
docker compose ps
curl http://localhost:8000/health
```

Read [ARCHITECTURE.md](ARCHITECTURE.md) before changing the dispatch, payments, tracking or state machine. The documented setup uses local test credentials only. Never include private environment files or tokens in commits.

## Run tests safely

Use an isolated database and Redis DB 1 as described in the [README](README.md#testing--verification). Run the test suite with `docker compose exec -T app pytest tests -q` once the test database is prepared. Run benchmarks only on explicitly authorized test instances, never on the public submission URL, a live database or Redis DB 0.

For changes to rider assignment or orders, test concurrent acceptance, capacity, idempotency and state transitions as applicable. Document the workload and environment with any performance claim.

## Pull requests

Keep the change focused; describe the problem, approach, tests run and known limits. Include a reproducible local example for a bug. Open a pull request against the default branch and wait for review. Do not deploy, mutate the public evaluation database or change AWS infrastructure as part of a contribution.
