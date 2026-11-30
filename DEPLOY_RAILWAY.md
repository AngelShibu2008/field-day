# Deploying Sunpocket on Railway

The app runs as three Railway services in one project:

| Service | What | Built from |
|---|---|---|
| **Postgres** | the database | Railway's PostgreSQL template |
| **api** | FastAPI backend | `backend/Dockerfile` (build context = repo root) |
| **web** | React app served by Caddy | `Dockerfile.frontend` (build context = repo root) |

Both images are self-contained. Each one listens on Railway's `$PORT`, and the API runs its
database migrations on every start. No `railway.json` is needed: Railway's config-as-code is
deprecated, so the few dashboard settings are listed below instead.

## 1. Create the project

1. **New Project → Deploy from GitHub repo** and pick this repository (branch `test` or `main`).
   This creates the first service. Rename it to **api**.
2. **+ New → Database → PostgreSQL**. Keep the service name **Postgres**.
3. **+ New → GitHub Repo**, pick the same repository again, and rename the service to **web**.
4. For both **api** and **web**, under **Settings → Source**, leave **Root Directory empty**.
   The Dockerfiles need the whole repository.

## 2. Generate public URLs

For **api** and **web**, open **Settings → Networking → Generate Domain**. You get addresses like
`api-production-xxxx.up.railway.app`. The variables below reference them, so nothing is hard-coded.

## 3. Variables

### api

| Variable | Value |
|---|---|
| `RAILWAY_DOCKERFILE_PATH` | `backend/Dockerfile` |
| `DATABASE_URL` | `${{Postgres.DATABASE_URL}}` |
| `AUTH_MODE` | `token` |
| `SECRET_KEY` | a random string of 32+ characters (see below) |
| `TOKEN_ENCRYPTION_KEY` | a Fernet key (see below) |
| `FRONTEND_URL` | `https://${{web.RAILWAY_PUBLIC_DOMAIN}}` |
| `WEATHERAPI_KEY` | your WeatherAPI key |
| `WEATHER_FORECAST_DAYS` | optional, default `7` (Open-Meteo, no key needed) |
| `GEMINI_API_KEY` | optional |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | optional (Google Calendar) |
| `GOOGLE_REDIRECT_URI` | `https://${{api.RAILWAY_PUBLIC_DOMAIN}}/auth/google/callback` |
| `NWS_USER_AGENT` | optional, e.g. `Sunpocket (your-contact)` |
| `ADMIN_TOKEN` | optional; enables `/api/metrics` |
| `BACKGROUND_JOBS_ENABLED` | optional, `true` to re-check plans and re-sync calendars periodically |

Generate the two keys locally:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"                                  # SECRET_KEY
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"     # TOKEN_ENCRYPTION_KEY
```

**Keep `TOKEN_ENCRYPTION_KEY` stable.** If it changes, stored Google tokens can't be decrypted and
users must reconnect their calendar. To rotate it, set `newkey,oldkey`.

Optional settings from `backend/.env.example`, such as `PLANNING_HORIZON_DAYS`, `RISK_AVERSION`
and the radar options, work the same way.

### web

| Variable | Value |
|---|---|
| `RAILWAY_DOCKERFILE_PATH` | `Dockerfile.frontend` |
| `VITE_API_URL` | `https://${{api.RAILWAY_PUBLIC_DOMAIN}}` |

`VITE_API_URL` is baked into the JavaScript **at build time**. If the API domain changes,
redeploy **web**.

## 4. Service settings

- **api → Settings → Deploy → Healthcheck Path:** `/api/health`
- **api → Settings → Deploy → Replicas:** keep **1**. Locks, caches and the background worker
  live in the process.
- Optional: **api → + Volume** mounted at `/app/backend/data`. It keeps the radar and ensemble
  caches across deploys. Without it the caches simply refill. The container runs as a non-root
  user; if Railway's volume isn't writable for it, add `RAILWAY_RUN_UID=0` to **api**.

## 5. Google Calendar and Sign in with Google (if used)

Both use the same OAuth client (`GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`) with separate callbacks.
In Google Cloud Console → **APIs & Services → Credentials →** your OAuth client:
- **Authorized redirect URIs:** add both
  - `https://<api domain>/auth/google/callback` (Calendar; must match `GOOGLE_REDIRECT_URI` exactly)
  - `https://<api domain>/auth/google/login/callback` (Sign in with Google; derived from
    `GOOGLE_REDIRECT_URI`, or set `GOOGLE_LOGIN_REDIRECT_URI` to override)
- **Authorized JavaScript origins:** add `https://<web domain>`.
- **OAuth consent screen → Data access:** sign-in needs only `openid`, `.../auth/userinfo.email`
  and `.../auth/userinfo.profile`; the Calendar scopes stay as before.

While the OAuth consent screen is in **Testing**, only listed test users can connect.

If the app says **"Google Calendar isn't set up on this server"**, the api service is missing
`GOOGLE_CLIENT_ID` or `GOOGLE_CLIENT_SECRET`. Your local `backend/.env` is never copied into the
image, so add them under **api → Variables**. Railway redeploys automatically. The deploy log also
prints a warning at startup for each missing optional setting.

## 6. Deploy and check

Deploy all three services (Railway redeploys automatically on every push to the chosen branch).
Then:

1. Open `https://<api domain>/api/health`. It should show `"ok": true` and `"auth_mode": "token"`.
2. Open `https://<web domain>`, create an account (email + password), and pick a location.

### Accounts and user data

Sign-up stores the account in Postgres: the email, the name, and a scrypt password hash (never the
password). Sign-in returns a signed session token that the browser keeps and sends with every
request. The token lasts `SESSION_TTL_HOURS` (default 720 = 30 days). After that, or after
**Sign out on all devices**, the app returns to the sign-in screen. Every location, goal, plan,
preference and calendar connection belongs to one account, and the API returns 404 for another
user's data. Changing `SECRET_KEY` signs everyone out but keeps their data.

The API **refuses to start** on Railway if `AUTH_MODE` isn't `token`, or if `SECRET_KEY` or
`TOKEN_ENCRYPTION_KEY` is missing. The deploy log says which. This prevents a public server
where anyone could act as any user through the development header. For a private demo only,
`ALLOW_INSECURE_DEV_AUTH=true` overrides the check.

## Notes and limits

- **Database:** the first start creates all tables in Postgres (Alembic baseline). Later
  starts apply any new migrations automatically. The full test suite passes on PostgreSQL as
  well as SQLite.
- **Optional extras:** pySTEPS and LightGBM aren't in the image. The ensemble radar nowcast and
  the learned LambdaMART ranker report "unavailable". To add them, install
  `backend/requirements-research.txt` in the Dockerfile; Linux wheels include OpenMP, so no
  extra setup is needed there.
- **Memory:** decoding a radar file briefly needs about 300 MB. Use a plan with at least 1 GB.
- **Time limit:** times are stored as 32-bit epochs in some tables, which is fine until 2038.
- **Existing local data:** your local SQLite database (`backend/sunpocket.db` or `backend/fieldday.db`) is not uploaded. A Railway
  deployment starts with an empty database.
