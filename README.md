<p align="center">
  <img src="https://img.shields.io/badge/Framework-Django-092e20" alt="Django" />
  <img src="https://img.shields.io/badge/Python-3.11%20recommended-3776ab" alt="Python 3.11 recommended" />
  <img src="https://img.shields.io/badge/Database-SQLite-003b57" alt="SQLite" />
  <img src="https://img.shields.io/badge/License-See%20LICENSE-lightgrey" alt="See LICENSE" />
</p>

<p align="center">
<img src ="./static/images/Logo_Orange.png">
</p>
<p align="center">
Facility Logistics Utilization Xpert
</p>

<p align="center">
  Research inventory management and an integrated administrator portal for laboratory operations.
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#application-routes">Application routes</a> ·
  <a href="ADMIN_PORTAL_README.md">Administrator portal guide</a>
</p>

---

## Overview

**Flux** is a Django application for research inventory and facility administration. It combines the existing research-user application with a dedicated administrator workspace, while preserving the existing projects, inventory, and login.

The application is designed for genomics and bioinformatics laboratories to organize research projects and track reagents, consumables, equipment, and samples. The administrator portal adds user, role, department, notification, audit, settings, and reporting workflows.

## Key features

### Research inventory

- Manage reagents, consumables, equipment, and samples by project.
- Track project teams and access.
- Review inventory dashboards and low-stock alerts.
- Explore sample origins and vendor delivery countries on an interactive Africa
  map, focused on Ghana and West Africa, with supporting charts below. See the
  [dashboard map guide](docs/dashboard-map.md) for recognized metadata and vendor fields.
- Export selected inventory data and manage applicable trash/recovery workflows.
- Upload and manage reagent safety data sheet files.
- Add project-specific metadata to samples as named fields and values. View it
  from the sample inventory, edit it with manager or editor access, and include
  it as separate columns in sample exports.
- Share unused, unopened consumable and reagent packs between project managers through **Borrow & Loan**.

#### Borrow & Loan

Open **Borrow & Loan** from any project workspace you belong to. Researchers,
project manager collaborators, and the project manager can request eligible
unexpired, unopened consumables and reagents from the current project or from
other active projects. A project does not need to publish an offer first: direct
inventory requests are recorded automatically and still require approval before
stock moves. The lending project manager approves or declines each request.

Researchers first need their own project manager to approve the request. This
creates the two-party agreement required for a transfer.

Approval transfers packs into a separate inventory entry in the borrowing project,
preserving item metadata and reagent safety documents. The borrower arranges a
full return or replacement and the lender confirms receipt to close the loan.
Different-expiry replacement stock stays as a separate batch. Requests, decisions,
due dates, and activity history remain stored even when an offer is withdrawn.
Borrowing and lending histories can be exported as CSV. Researchers and project
manager collaborators can request stock for a project; only project managers can
publish stock, approve project requests, or approve lending. Inventory linked to
exchange history is protected from deletion. Project managers can invite researcher or project manager collaborators
by email; invitations expire after seven days and are recorded when accepted.

Each request, approval, decline, return, and confirmation sends an email update to
the relevant project managers and requester. Approval and return confirmation
emails include a PDF receipt, which is also available from the loan activity record.

### Administrator portal

- View an operational overview of users, applications, projects, and inventory.
- Search, filter, create, and manage user accounts.
- Configure roles, permissions, departments, and department heads.
- Review database-backed notifications and administrator audit records.
- Export permission-checked CSV reports.
- Configure institutional details and account security workflows.

> **Scope:** Procurement, purchase orders, receiving, accounts/payments, and finance approvals are not implemented. Refer to the [Administrator Portal Guide](ADMIN_PORTAL_README.md) for details on implemented capabilities and limitations.

## Technology

| Component | Technology |
| --- | --- |
| Web framework | Django 4.1.7 |
| Recommended Python version | Python 3.11 |
| Database | SQLite by default |
| Front end | Django templates, HTML, CSS, and JavaScript |
| Static files | WhiteNoise |
| Configuration | Environment variables and optional `.env` file |

## Project structure

```text
Flux/
├── control/                     # Administrator portal
│   ├── migrations/
│   ├── templates/
│   └── tests.py
├── inventory/                   # Research inventory application
│   ├── management/commands/     # Django management commands
│   ├── migrations/
│   ├── templates/
│   └── tests.py
├── inventory_system/            # Django project settings and URL configuration
├── templates/                   # Shared templates and admin customization
├── user_applications/           # User-submitted application uploads
├── .env.example                 # Placeholder environment configuration
├── manage.py
├── requirements-runtime.txt     # Curated application dependencies
└── ADMIN_PORTAL_README.md       # Detailed portal and deployment guide
```

## Requirements

- Python 3.11 recommended
- `pip`
- Git

The project uses Django 4.1.7, a legacy release. Review the [security and deployment notes](#security-and-deployment) before exposing an installation to users.

## Quick start

### 1. Get the project

```bash
git clone https://github.com/iamamofa/flux.git
cd flux
```

### 2. Create and activate a virtual environment

macOS/Linux:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
```

Windows PowerShell:

```powershell
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
```

### 3. Install dependencies

```bash
python -m pip install --upgrade pip
pip install -r requirements-runtime.txt
```

Use `requirements-runtime.txt` for the application. `requirements.txt` is a legacy environment export and is not the recommended installation file.

### 4. Configure and initialize

For a local development setup, Django defaults to debug mode when `FLUX_DEBUG` is not set. You can run locally without creating a `.env` file, or copy `.env.example` to `.env` and set development values there. Do not use the example placeholder values in a production deployment.

```bash
python manage.py check
python manage.py migrate
```

Create an administrator account if this is a new installation without existing accounts:

```bash
python manage.py createsuperuser
```

### 5. Start the development server

```bash
python manage.py runserver
```

The application is available at:

- Research application: [http://127.0.0.1:8000/](http://127.0.0.1:8000/)
- Django administration: [http://127.0.0.1:8000/admin/](http://127.0.0.1:8000/admin/)
- Administrator portal: [http://127.0.0.1:8000/control/](http://127.0.0.1:8000/control/)

Sign in with an authorized super-administrator account to access the administrator portal. Standard research accounts do not automatically receive portal access.

## Application routes

| Area | Route | Description |
| --- | --- | --- |
| Research application | `/` | Existing research-user application |
| Sign in | `/login/` | Research application login |
| Password reset | `/forgot-password/` | Email-based password reset and secure confirmation |
| Registration | `/registration/` | User registration |
| Project workspace | Project-specific routes | Project team, settings, logs, and inventory |
| Borrow & Loan | `/borrow-loan/<project_name>/` | Project borrowing, approvals, receipts, and history |
| Django administration | `/admin/` | Django administrative interface |
| Portal overview | `/control/` | Administrator workspace |
| Users and roles | `/control/users/`, `/control/roles/` | User and role management |
| Departments | `/control/departments/` | Department administration |
| Reports and audit | `/control/reports/`, `/control/audit/` | Portal reports and audit records |
| Portal settings | `/control/settings/` | Institutional and portal settings |

Inventory and project routes are defined in the application and may require an authenticated user with access to the relevant project.

## Useful commands

Run Django configuration checks:

```bash
python manage.py check
```

Apply database migrations:

```bash
python manage.py migrate
```

Run portal tests:

```bash
python manage.py test control
```

Collect static files for deployment:

```bash
python manage.py collectstatic --noinput
```

Send scheduled low-stock email summaries:

```bash
python manage.py send_scheduled_low_stock_alerts
```

The low-stock command must be scheduled externally, typically once per minute, and requires the application email environment variables. See the [Administrator Portal Guide](ADMIN_PORTAL_README.md) for scheduling and delivery behavior.

## Weekly AI bug-fix proposals

The `Weekly AI bug fixes` GitHub Actions workflow runs every Monday and can also
be started manually from the Actions tab. It uses OpenAI Codex to run the Django
checks and tests, investigate concrete bugs, and open or update a pull request
with focused fixes. Changes are not merged automatically.

To enable it, add an `OPENAI_API_KEY` Actions secret in the repository settings
and allow GitHub Actions to create pull requests under **Settings → Actions →
General → Workflow permissions**. The workflow requires the project
dependencies listed in `requirements-runtime.txt` and runs on Python 3.11.

## Weekly AI dashboard upgrades

The separate **Weekly AI dashboard upgrades** workflow runs each Monday at
**10:43 UTC / Accra time**, or manually through the repository's Actions tab. It
uses the [Codex GitHub Action](https://learn.chatgpt.com/docs/github-action) to
implement one dashboard feature from the
[feature roadmap](docs/dashboard-roadmap.md) and record the work in the
[upgrade log](docs/dashboard-upgrade-log.md).

The first priorities are accessible chart data, chart controls, attention
summaries, summary exports and saved display preferences. The agent checks what
already exists before selecting the next feature. It preserves the original
five-photo home screen and its updated copy.

Each proposal is tested on a fresh runner before a pull request is created on
`codex/weekly-dashboard-upgrades`. Validation includes the full Django suite,
migration drift, JavaScript syntax and a production static-file build. The AI job
has read-only repository permissions; a separate publishing job receives the
permissions to open the pull request. A scope checker rejects changes to the home
screen, dependencies, stored application data, migrations and automation files.
The next run waits while a dashboard proposal is still open. Review and merge
the pull request to release the feature; upgrades are never merged or deployed
automatically.

To enable the workflow, configure the repository's `OPENAI_API_KEY` Actions
secret and allow GitHub Actions to create pull requests under **Settings →
Actions → General → Workflow permissions**, as for the existing bug-fix agent.
Runs use the configured OpenAI API account. Missing credentials produce a clear
setup error without generating a proposal. After setup, choose **Actions →
Weekly AI dashboard upgrades → Run workflow** to start the first upgrade.

## Configuration

### Sign-in email receipts

Every successful Django sign-in queues one account security email, including
researcher login, administrator login, and automatic sign-in after registration.
Each receipt includes the account, sign-in time in the profile’s time zone,
browser/system and device estimates, connection IP, workspace, and a link to
secure the account. A newly observed browser/connection combination gets a
distinct notice. Refreshes and unsuccessful attempts do not send receipts.

The `LoginEmailNotification` table stores the receipt and delivery state. A
built-in background worker starts after a committed sign-in, sends outside the
request thread, and checks for due retries every 30 seconds. SMTP operations use
a 15-second socket timeout. Delivery is attempted up to five times with backoff;
failures leave a record and do not prevent authentication. Receipts are read-only
in Django administration under **Login email notifications**.

For deployments with idle or restarting processes, run the following command
regularly using the deployment’s job runner so pending receipts also drain when
no web worker is active:

```bash
python manage.py send_login_notifications --limit 100
```

After fixing a persistent mail configuration failure, explicitly requeue receipts
that exhausted retries:

```bash
python manage.py send_login_notifications --retry-failed
```

The queue uses delivery leases to prevent simultaneous workers from sending the
same pending receipt. SMTP delivery can be ambiguous after a connection failure
or process crash, so a repeated receipt is possible during recovery. Apply
migrations before deploying the updated application. The current Gmail/SMTP
configuration is used for these emails.

Browser information is self-reported. Connection IPs may identify a proxy, VPN,
or shared network. `CF-Connecting-IP` is accepted only when `FLUX_TRUST_PROXY=true`
behind the trusted Cloudflare proxy; otherwise the direct connection IP is used.
The system does not infer a geographic location from these details.

### Organization email registration

Public registration accepts organization domains (companies, universities,
research institutes, government bodies, and other organizations), rather than
only Noguchi addresses. Known consumer email providers such as Gmail, Yahoo,
Outlook, and Proton, and known disposable email domains, are blocked, including
their subdomains. Custom organization domains hosted by Google Workspace or
Microsoft 365 are accepted.

Registration now checks email syntax and receiving MX records, then sends a
single-use confirmation link valid for 30 minutes. The applicant must open the
link and press **Verify email & continue** before submitting account details or
an institutional ID application. The verified email is bound to that browser
session and registration role; changing it requires another verification. An
expired proof or token cannot complete registration. No password or ID upload is
collected until inbox verification. Coordinator applications still require
administrator review.

DNS checks establish that the domain can receive email; only confirmation of the
link establishes access to the specific inbox. Neither proves employment or the
legal identity of the organization. Existing accounts continue to work.

The domain list snapshots and their original licenses live in
[`inventory/data/email_domains`](inventory/data/email_domains/README.md).
Review and refresh them at least weekly: disposable services continually add
new domains, and an unknown disposable provider may be absent from the lists.
DNS failures stop registration with a retry message; there is no silent bypass.
Mail delivery failures also stop verification. Resends are limited to once per
minute for an address/role, with a maximum of five recent address/role combinations
per IP over 15 minutes. Deployments must run migrations and install `requirements-runtime.txt`
(which includes `dnspython`) before starting the application.

### Application settings

Flux reads configuration from environment variables and loads a local `.env` file when present. See [.env.example](.env.example) for the available variable names and placeholder values.

Important settings include:

| Variable | Purpose |
| --- | --- |
| `FLUX_DEBUG` | Enables or disables Django debug mode |
| `FLUX_SECRET_KEY` | Django signing key; required when debug mode is disabled |
| `FLUX_ALLOWED_HOSTS` | Comma-separated allowed host names |
| `FLUX_CSRF_TRUSTED_ORIGINS` | Comma-separated trusted origins |
| `FLUX_SITE_URL` | Base site URL used by application links |
| `FLUX_EMAIL_BACKEND` | Optional Django email backend override |
| `FLUX_EMAIL_HOST`, `FLUX_EMAIL_PORT` | SMTP server connection |
| `FLUX_EMAIL_USER`, `FLUX_EMAIL_PASSWORD` | SMTP credentials |
| `FLUX_FROM_EMAIL` | Sender address for application email |

Never commit real credentials or secrets. The `.env` file is excluded from Git; `.env.example` is intended for placeholders only.

### Password reset email

During local development (`FLUX_DEBUG=true`), leaving both SMTP credentials empty
prints emails to the server terminal. Submit the forgot-password form with an
existing active account's email, then open the reset link printed by `runserver`.
No message is delivered to an inbox in this mode.

To deliver email through Gmail, copy `.env.example` to `.env` and set:

```dotenv
FLUX_EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
FLUX_EMAIL_HOST=smtp.gmail.com
FLUX_EMAIL_PORT=465
FLUX_EMAIL_SSL=true
FLUX_EMAIL_TLS=false
FLUX_EMAIL_USER=your-account@gmail.com
FLUX_EMAIL_PASSWORD=your-google-app-password
FLUX_FROM_EMAIL=your-account@gmail.com
```

Use a [Google App Password](https://support.google.com/accounts/answer/185833)
with 2-Step Verification enabled. If your organization disables App Passwords,
ask its administrator for the approved SMTP configuration. Restart Django after
changing `.env`. Leaving `FLUX_FROM_EMAIL` blank uses `FLUX_EMAIL_USER`.
Production defaults to SMTP and requires working mail-server configuration;
it never automatically falls back to printing password-reset emails.

Gmail's `530 Authentication Required` means the SMTP connection is not
authenticated. The password-reset confirmation page deliberately does not reveal
whether an account exists, so its redirect alone does not confirm email delivery.

## Security and deployment

For Cloudflare, use the configured **Containers + PostgreSQL + private R2** setup.
Follow the [Cloudflare deployment guide](docs/cloudflare-deployment.md) for hosted
PostgreSQL setup, secrets, migrations, and deployment to
`https://flux.justiceoheneamofa.workers.dev/`.

**Do not deploy this project publicly using development defaults.** Before a live deployment:

- Set `FLUX_DEBUG=false` and configure a new, randomly generated `FLUX_SECRET_KEY`.
- Set correct allowed hosts, trusted origins, and HTTPS settings for the deployment.
- Upgrade legacy Django and dependencies to supported security releases after compatibility testing.
- Use a supported production database for multi-user institutional deployments; the default configuration uses SQLite.
- Configure an HTTPS reverse proxy, durable upload storage, protected backups, and production logging.
- Review existing research-application endpoints and file handling separately; the administrator portal does not remediate all legacy application behavior.
- Protect the included database and any uploaded user data. Do not publish databases containing account or institutional information.

For full deployment prerequisites, security boundaries, database notes, and known limitations, read [ADMIN_PORTAL_README.md](ADMIN_PORTAL_README.md).

## Troubleshooting

### Django reports that `FLUX_SECRET_KEY` is required

When `FLUX_DEBUG=false`, set `FLUX_SECRET_KEY` to a new, secure value before starting the application.

### Administrator portal access is denied

The portal requires an authorized staff administrator. Sign in at `/admin/login/` with an authorized super-administrator, then open `/control/`. A research account alone does not grant portal access.

### Scheduled low-stock emails are not sent

Confirm that SMTP configuration is present, then configure an external scheduler to run `python manage.py send_scheduled_low_stock_alerts` once per minute. The command reports configuration or delivery failures.

## License

See [LICENSE](LICENSE) for the project's usage terms. Review those terms before copying, modifying, or distributing Flux.

## Documentation

- [Administrator Portal Guide](ADMIN_PORTAL_README.md): implementation details, quick start, security, deployment, and limitations.
- [.env.example](.env.example): placeholder environment configuration.
