# Ollomi on TrueNAS SCALE

Run Ollomi as a custom app (**Apps → Discover Apps → Custom App → Install via YAML**) from
`deploy/examples/external-api/compose.yaml`. Read `OLLomi_SELF_HOSTING.es.md` first: this page only lists
what differs on TrueNAS.

## Before installing

- Create a dataset for Ollomi and put `.env` there with mode `600`.
- Replace relative paths. TrueNAS does not run Compose from your dataset, so `env_file: .env` is not found;
  use an absolute path such as `/mnt/<pool>/ollomi/.env`.
- Write a literal `$` in `.env` as `$$`, or avoid it. Compose expands `$` in those values.
- Prefer named volumes or datasets for PostgreSQL and `/data`, and snapshot them before every update.

## Updating

1. Back up with `scripts/selfhost_backup.sh` and take a ZFS snapshot. The API applies database migrations
   when it starts, and an older image may not run on a migrated database.
2. Change the image tag of the API, worker and scheduler together.
3. Check `/health/ready`, then `/admin`.

When changing the app through the API, always start from the full current configuration
(`app.config`) and send it back complete: `app.update` replaces the Compose configuration. The `midclt` command can be
killed on a large Compose document; the Python `truenas_api_client` handles it.

## Publishing it

Behind a reverse proxy, enable WebSocket support (live capture uses it), allow uploads up to
`OLLOMI_MAX_UPLOAD_MB`, and set `OLLOMI_PUBLIC_URL` to the public address. Do not put a login portal in front
of the mobile API: the app cannot pass it, and Ollomi already authenticates every request.
