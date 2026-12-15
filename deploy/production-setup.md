# Production setup: monitoring and sign-in options

This runbook covers the configuration steps for https://prism.uiocloud.no that
are not in the code: they need settings in the server's `docker/.env`. Each
task can be done on its own, in any order.

This repository is public. This file holds steps, setting names and public URLs
only. Values (passwords, client secrets) live only in the server's
`docker/.env` and are never written here, in an issue, a commit or a chat.

## Ground rules (for people and for Claude)

- **Secrets are typed by the person, not by Claude.** Claude says which setting
  names to add; the person opens `docker/.env` in an editor (`nano docker/.env`)
  and types the values.
- **Never print `docker/.env` or a secret.** No `cat`, `less`, `grep` that shows
  the line, `docker compose config`, `env` or `docker inspect` output that would
  echo values. To check that a setting is present, print only a count:
  `grep -c '^GRAFANA_ADMIN_PASSWORD=.' docker/.env` (1 = set, 0 = missing).
- **Ask before** running `deploy/rebuild`, restarting or recreating containers,
  or deleting volumes. A rebuild restarts the site for a minute or two.
- **Don't paste logs into public places.** Logs can contain settings or user
  data.

## Where things are

- Commands run from the repository root on the server. Settings go in
  `docker/.env`.
- `deploy/rebuild` pulls the current branch, rebuilds and restarts the app,
  and restarts nginx. With `PRISM_MONITORING=true` it also starts the
  monitoring containers. See the comments at the top of the script.
- The production URLs come from `docker/docker-compose.prism-cloud.yaml`
  (`https://prism.uiocloud.no`). Staging uses `PRISM_DEPLOY_ENV=staging` and
  `docker/docker-compose.staging.yaml` instead.

## 1. Server monitoring (Grafana)

What it is: Prometheus, Loki and Grafana, defined in
`docker/docker-compose.monitoring.yaml`. Grafana is served at
https://prism.uiocloud.no/grafana/ and opens on the "Prism server health"
dashboard. Until it is turned on, that URL returns 502.

1. In `docker/.env`, add:
   ```
   PRISM_MONITORING=true
   GRAFANA_ADMIN_PASSWORD=<a strong password, typed by the person>
   ```
   On staging, also add `GRAFANA_ROOT_URL=https://<staging host>/grafana/`.
2. Check both are present (prints counts only):
   ```
   grep -c '^PRISM_MONITORING=true' docker/.env
   grep -c '^GRAFANA_ADMIN_PASSWORD=.' docker/.env
   ```
3. Run `deploy/rebuild` (ask first).
4. Check:
   - `curl -s -o /dev/null -w '%{http_code}\n' https://prism.uiocloud.no/grafana/api/health`
     prints `200`.
   - `docker compose ps` (from `docker/`) lists prometheus, loki, alloy,
     grafana and the exporters as running.
   - Sign in at https://prism.uiocloud.no/grafana/ as user `admin`.
   - After about 5 minutes every Services tile is green, including
     "Background jobs" (it counts jobs over the last 5 minutes).
     A red tile is a real problem with that service.
   - "Jobs waiting" should be small. A large, growing number means the
     worker can't keep up (seen locally: one queue with ~95K tasks).

Notes:
- Grafana stores the admin password in its own database on first start.
  Changing `GRAFANA_ADMIN_PASSWORD` later does nothing; reset it with
  `docker compose exec grafana grafana cli admin reset-admin-password`
  (from `docker/`; the person types the new password).
- Monitoring sends no emails. Alerts show in Grafana's "Alerts firing" tile.

## 2. Sign in with GitHub

1. On GitHub: Settings → Developer settings → OAuth Apps → New OAuth App.
   - Homepage URL: `https://prism.uiocloud.no`
   - Authorization callback URL:
     `https://prism.uiocloud.no/console/api/oauth/authorize/github`
   Generate a client secret.
2. In `docker/.env`, add:
   ```
   ENABLE_SOCIAL_OAUTH_LOGIN=true
   GITHUB_CLIENT_ID=<client ID>
   GITHUB_CLIENT_SECRET=<client secret, typed by the person>
   ```
3. Run `deploy/rebuild` (ask first). Steps 2, 3 and 4 can share one rebuild.
4. Check:
   - `curl -s -o /dev/null -w '%{http_code}\n' https://prism.uiocloud.no/console/api/oauth/login/github`
     prints a redirect (`302`/`307`), not `403`.
   - The login page shows "Sign in with GitHub", and signing in works.

## 3. Sign in with Google

1. In Google Cloud Console: APIs & Services.
   - OAuth consent screen: set it up (app name Prism, support email,
     External, scopes `openid`, `email`, `profile`). While it is in
     "Testing", only listed test users can sign in; publish it for everyone.
   - Credentials → Create credentials → OAuth client ID → Web application.
     Authorized redirect URI:
     `https://prism.uiocloud.no/console/api/oauth/authorize/google`
2. In `docker/.env`, add (and `ENABLE_SOCIAL_OAUTH_LOGIN=true` if not there yet):
   ```
   GOOGLE_CLIENT_ID=<client ID>
   GOOGLE_CLIENT_SECRET=<client secret, typed by the person>
   ```
3. Run `deploy/rebuild` (ask first).
4. Check: `.../console/api/oauth/login/google` redirects instead of `403`;
   the login page shows "Sign in with Google", and signing in works.
   Only Google accounts with a verified email are accepted.

## 4. Sign in with Feide (waiting for UiO approval)

Do this only once UiO has approved the Feide client.

1. In the Feide customer portal, the client's redirect URI must be
   `https://prism.uiocloud.no/console/api/oauth/authorize/oidc`, with the
   `openid`, `email` and `profile` scopes.
2. In `docker/.env`, add (and `ENABLE_SOCIAL_OAUTH_LOGIN=true` if not there yet):
   ```
   OIDC_ISSUER=https://auth.dataporten.no
   OIDC_CLIENT_ID=<client ID>
   OIDC_CLIENT_SECRET=<client secret, typed by the person>
   ```
   `OIDC_LABEL` sets the button's name; it defaults to Feide.
3. Run `deploy/rebuild` (ask first).
4. Check: `.../console/api/oauth/login/oidc` redirects instead of `403`;
   the login page shows "Sign in with Feide", and signing in works.

## If a sign-in fails

- `redirect_uri mismatch` (or similar) at the provider: the callback URL
  registered with the provider doesn't match the one above exactly
  (https, no trailing slash).
- The button doesn't appear: the setting isn't in `docker/.env` (check with a
  count, as above), or the rebuild hasn't run since it was added.
- Signing in works but no account is created: check how new accounts are
  allowed (`ALLOW_REGISTER`, invitations) before changing anything.
