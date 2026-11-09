# Deploy Flux on Cloudflare

Flux is configured for **Cloudflare Containers + hosted PostgreSQL + private R2**.
The public Worker URL is:

**https://flux.justiceoheneamofa.workers.dev/**

Enter that full HTTPS URL in Cloudflare's preview URL field, without `*`.
It becomes available after deployment completes. The Worker name is `flux` so it
matches your existing Cloudflare service.

## Why this setup

The Worker routes requests to the Django Linux container. PostgreSQL stores the
database, R2 stores uploaded files, and WhiteNoise serves collected static assets
from the image. Container restarts do not remove database records or R2 objects.

Flux uses transactions and row locks for stock transfers, sample changes, and
account changes. Cloudflare's `django-cf` D1 backend currently does not support
transactions or rollback, so this deployment deliberately uses PostgreSQL.
Containers also run the app's existing native Python libraries and threads.
See [Cloudflare's Django backend limitations](https://developers.cloudflare.com/workers/languages/python/packages/django/#database-backends).
Neither a Pages static build nor a standard `wsgi.py` as a Python Worker entrypoint
deploys this application unchanged. `django-cf` and Hyperdrive are not needed for
this container setup; Django connects to PostgreSQL over its normal driver.

## 1. Create a hosted PostgreSQL database

You do not need to install PostgreSQL on your computer. One straightforward option
is [Neon](https://neon.com/):

1. Sign in and create a project named `flux`.
2. Open **Connect** and select the database and role for this application.
3. Copy the PostgreSQL connection string, keeping `sslmode=require` and any other
   supplied connection parameters. For this initial single-container deployment,
   use the direct connection URL (pooling disabled).
4. Save it as `DATABASE_URL` in `.dev.vars` below. Treat it as a password.

The provider manages the database server. See [Neon's connection guide](https://neon.com/docs/get-started/connect-neon).
Another hosted PostgreSQL provider works with the same setting.

## 2. Create private R2 upload storage

1. In Cloudflare, open **R2 object storage** and create a bucket named `flux-media`.
2. Leave public bucket access disabled. Application image URLs are signed and
   expire; safety document downloads continue through Django's existing views.
3. Create R2 S3 credentials with **Object Read & Write** access scoped to this
   bucket. Copy the **Access Key ID**, **Secret Access Key**, and **Account ID**.
   These are R2 S3 credentials, not the general Cloudflare API token.

See [Cloudflare's R2 credentials guide](https://developers.cloudflare.com/r2/get-started/s3/).
The configuration uses the S3 API, so an R2 Worker binding is unnecessary.

## 3. Configure your secrets

Use Python 3.11 and Node.js 22 or newer. From the repository root:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-runtime.txt
npm ci
cp .dev.vars.example .dev.vars
python -c 'import secrets; print(secrets.token_urlsafe(64))'
```

Put the generated random value in `.dev.vars` as `FLUX_SECRET_KEY`, then replace
the database and R2 placeholders. The file must contain these five filled values:

```dotenv
FLUX_SECRET_KEY="your-generated-random-secret"
DATABASE_URL="your-hosted-postgresql-connection-string"
R2_ACCOUNT_ID="your-cloudflare-account-id"
R2_ACCESS_KEY_ID="your-r2-access-key-id"
R2_SECRET_ACCESS_KEY="your-r2-secret-access-key"
```

`.dev.vars` and `.env` are ignored by Git and excluded from the Docker build.
`wrangler.toml` already sets debug off, the exact allowed hostname, HTTPS CSRF
origin, proxy trust, site URL, and bucket name. Django host wildcards use a leading
dot (for example `.example.com`), not `*.example.com`; prefer exact hostnames.
The Cloudflare settings reject SQLite, local media, and missing secrets.

If application emails are required, add `FLUX_EMAIL_USER`, `FLUX_EMAIL_PASSWORD`,
and `FLUX_FROM_EMAIL` to `.dev.vars`. The default SMTP configuration is Gmail over
SSL on port 465; other servers can be set with `FLUX_EMAIL_HOST`,
`FLUX_EMAIL_PORT`, `FLUX_EMAIL_SSL`, and `FLUX_EMAIL_TLS`.
The Worker forwards these values to Django.

## 4. Initialize the database

These commands use the production PostgreSQL database from `.dev.vars` and the
non-secret defaults in `wrangler.toml`. They do not use local `db.sqlite3`.

```bash
python scripts/cloudflare_manage.py check --deploy
python scripts/cloudflare_manage.py migrate
python scripts/cloudflare_manage.py createsuperuser
```

Migrations are explicit: they do not run while building an image or on every
container restart. Run `migrate` before deploying releases with schema changes.
The deployment check may report optional security settings such as HSTS preload;
review those in the context of your domain.

### If you need your existing local records and uploads

A fresh PostgreSQL database starts empty. The tracked SQLite database and existing
uploads are deliberately excluded from the container. Back up the source first,
then transfer data before opening the new deployment to users.

For a new, empty destination database, export local records and import them after
`migrate`, instead of creating a second administrator:

```bash
DATABASE_URL= FLUX_MEDIA_STORAGE=filesystem DJANGO_SETTINGS_MODULE=inventory_system.settings python manage.py dumpdata --natural-foreign --natural-primary --exclude contenttypes --exclude auth.permission --output /tmp/flux-data.json
python scripts/cloudflare_manage.py loaddata /tmp/flux-data.json
```

The export contains sensitive account and application data; keep it outside the
repository and delete it once the transfer and backup are verified. This is a
one-time import into an empty database, not a merge into an active deployment.

Upload the contents of `media/` to R2, preserving relative names such as
`msds_files/...`, `profile_pictures/...`, and `user_applications/...`.
Using the installed Python dependencies, the following copies missing objects
without changing database filenames or replacing existing R2 objects:

```bash
python - <<'PY'
import os
from pathlib import Path
import boto3
from botocore.exceptions import ClientError
from dotenv import load_dotenv

load_dotenv('.dev.vars')
client = boto3.client(
    's3', endpoint_url=f'https://{os.environ["R2_ACCOUNT_ID"]}.r2.cloudflarestorage.com',
    aws_access_key_id=os.environ['R2_ACCESS_KEY_ID'],
    aws_secret_access_key=os.environ['R2_SECRET_ACCESS_KEY'], region_name='auto',
)
bucket = 'flux-media'
source = Path('media')
for path in source.rglob('*'):
    if not path.is_file() or path.is_symlink():
        continue
    key = path.relative_to(source).as_posix()
    try:
        client.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if exc.response['Error']['Code'] not in {'404', 'NoSuchKey', 'NotFound'}:
            raise
        client.upload_file(str(path), bucket, key)
        print(f'Uploaded {key}')
PY
```

Verify record counts, login, and a representative uploaded file after migration.

## 5. Deploy

Enable **Cloudflare Containers** on an account with a Workers Paid plan. For a
local deploy, start Docker Desktop and verify `docker info` works. Then run:

```bash
npx wrangler login
npx wrangler secret bulk .dev.vars
npm run check
npm run deploy
```

`npm run check` validates the Worker bundle/configuration without building or
publishing the image. `npm run deploy` builds the Linux/amd64 image, publishes it,
and deploys the Worker. Cloudflare may need several minutes to provision the first
container. Visit **https://flux.justiceoheneamofa.workers.dev/** afterward.
The image build collects static assets with a build-only key; production secrets
are supplied at runtime through the Worker, not baked into the image.

The Durable Object's SQLite declaration in `wrangler.toml` is for Cloudflare's
container lifecycle; the Django database is PostgreSQL. The initial configuration
routes to one stable container with two Gunicorn workers. Review database
connection limits and routing before scaling container instances.

For deployments triggered by Git pushes, connect the repository under your
Worker's **Settings → Builds**, use the repository root, set the build command to
`npm ci`, and set the deploy command to `npm run deploy`. Store the five secrets
on the Worker before deployment, and initialize/migrate PostgreSQL separately.
Do not use the non-production default `wrangler versions upload` command for a
full container release. See [Cloudflare's deployment guide](https://developers.cloudflare.com/containers/guides/deploy/).

## Operations

- Add custom domains to `FLUX_ALLOWED_HOSTS`, `FLUX_CSRF_TRUSTED_ORIGINS`, and
  `FLUX_SITE_URL` in `wrangler.toml` before redeploying. Keep HTTPS enabled.
- Run scheduled low-stock mail using an external scheduler with
  `python scripts/cloudflare_manage.py send_scheduled_low_stock_alerts`. A sleeping
  container does not run background schedules or a Celery worker automatically.
- ClamAV scanning is disabled by default because no daemon is packaged. PDF and
  file-size validation still run. Enabling scanning requires a separately
  configured daemon; a ClamAV-enabled custom image can set `FLUX_CLAMAV_ENABLED`
  and `FLUX_CLAMAV_SOCKET`. R2 files are read as streams by the scan task.
- Configure PostgreSQL backups and R2 retention for your institution. Do not rely
  on the container filesystem for durable data or logs.
- The existing Django 4.1 runtime is retained for compatibility. A framework
  security upgrade remains a separate release task; see the README deployment notes.
