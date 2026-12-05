# Running the backend with Docker

Docker runs four containers: **web** (Django + gunicorn), **worker** (Celery),
**beat** (Celery scheduler) and **redis**. PostgreSQL is **not** in Docker — it
runs on the server and the containers connect to it through `DB_HOST`.

## First time

```bash
cp .env.example .env        # fill in the values
docker compose up -d --build
docker compose run --rm web python manage.py createsuperuser
```

The web container runs `migrate` and `collectstatic` on every start, then
serves on `127.0.0.1:8000` (change with `WEB_PORT`). Put nginx in front of it.

## Connecting to Postgres on the same server

`DB_HOST=host.docker.internal` points at the server itself. Postgres must
accept connections from the Docker network:

- `postgresql.conf`: `listen_addresses = 'localhost,172.17.0.1'` (or `'*'` with a firewall)
- `pg_hba.conf`: `host  navprana  navprana  172.16.0.0/12  scram-sha-256`
- `sudo systemctl reload postgresql`

If Postgres is on another machine, set `DB_HOST` to its address instead.

## Everyday commands

```bash
docker compose ps                         # status
docker compose logs -f web worker beat    # logs
docker compose up -d --build              # deploy new code
docker compose restart worker beat        # after changing tasks
docker compose run --rm web python manage.py <command>
docker compose down                       # stop (Redis data is kept)
```

## Data that lives outside the containers

| Path on server     | What                                   |
|--------------------|----------------------------------------|
| `./media`          | product images, invoices (public)      |
| `./private_media`  | WhatsApp uploads (not served)          |
| `./logs`           | Django log files                       |
| volume `redis-data`| Redis queue (safe to lose)             |

Back up `media/` and `private_media/` along with the database.

## Scheduled jobs (beat)

Defined in `config/celery.py`:

- `users.tasks.clean_expired_tokens` — hourly
- `invoicing.tasks.issue_missing_invoices` — hourly at :15
