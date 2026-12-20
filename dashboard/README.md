# Chalk dashboard

Vite + React + TypeScript frontend for Chalk. It is a client-side SPA with two
routes, `/` (landing page) and `/dashboard` (the board), and it reads everything
from the FastAPI service over `/v1/*`.

## Local development

```bash
npm ci          # install from the lockfile
npm run dev     # http://localhost:5173, proxies /v1 to http://localhost:8000
npm run lint
npm run build   # tsc -b && vite build, output in dist/
npm run preview # serve dist/ locally
```

Node `^20.19.0 || >=22.12.0` (Vite 7). CI uses Node 20.

## Environment variables

| Name | Where | Value |
|---|---|---|
| `VITE_API_URL` | Build time, frontend | Origin of the API. Production: `https://web-production-4c591.up.railway.app` |

- Vite inlines `VITE_*` values into the bundle at build time. They are public,
  and changing one needs a new build, not a restart.
- The value is prefixed to paths like `/v1/health`, so it must be a bare origin:
  `https`, no path, no trailing slash.
- Leave it unset for local development. Requests then go to the same origin and
  the dev server proxies `/v1` to `localhost:8000`.

The dashboard has no secrets. Never put API keys or tokens in a `VITE_*` variable.

## Hosting

The dashboard is being moved from the Railway `thepaint` service to Vercel. The
API, the cron jobs and Redis stay on Railway.

**Nothing is deployed to Vercel yet.** `vercel.json` has no effect until a Vercel
project is created for this repository, and `railway.toml` still describes the
Railway service.

### What `vercel.json` does

- Pins the build: `npm ci`, then `npm run build`, output in `dist`, framework
  preset `vite`. These override the matching settings in the Vercel dashboard.
- Runs `scripts/check-api-url.mjs` before the build. The Vercel build fails if
  `VITE_API_URL` is missing or is not a bare `https` origin. Without it the app
  would call `/v1/*` on the Vercel domain and get `index.html` back. The check
  runs only on Vercel, so `npm run build` locally and in CI is unchanged.
- Rewrites every path except `/assets/*` to `/index.html`, so `/dashboard` works
  on a direct load or refresh. Vercel serves existing files before it applies
  rewrites. `/assets/*` is excluded so a request for a missing hashed chunk gets
  a 404 instead of HTML.

### Deploying to Vercel (later)

Do this once the API is running again. Until then the dashboard loads but shows
its error state, because every API call fails.

1. Merge the PR that adds `vercel.json` into `railway`.
2. In Vercel, switch to the team `tomiwaalukos-projects`, choose
   **Add New > Project** and import `tomiwaaluko/thepaint`.
3. Set **Root Directory** to `dashboard`. Leave the framework preset on Vite and
   leave the build, output and install overrides off.
4. Add the environment variable `VITE_API_URL` =
   `https://web-production-4c591.up.railway.app` for **Production** and
   **Preview**, then deploy.
5. Vercel picks `main` as the production branch for a new project, so this first
   deployment is built from `main`. Until `railway` is promoted to `main`,
   `main` has no `vercel.json`, so that deployment has no build check and
   `/dashboard` returns 404 on a direct load. That is expected. Do not share
   that URL.
6. Open **Settings > Environments > Production > Branch Tracking**, change the
   branch to `railway` and save.
7. Open **Deployments > Create Deployment** and deploy the `railway` branch. From
   now on a push to `railway` creates a production deployment, and a push to any
   other branch creates a preview deployment.
8. Add the Vercel production origin to `ALLOWED_ORIGINS` on the Railway API (see
   below).
9. Check the production URL: `/` and `/dashboard` both load on a direct visit,
   `/assets/does-not-exist.js` returns 404, and the browser's network tab shows
   `/v1/*` requests going to the Railway API without CORS errors.

The same variable can be added from the CLI inside a linked checkout:

```bash
vercel env add VITE_API_URL --environment production,preview
```

Things to know:

- The team is on the Hobby plan: 100 deployments a day, one build at a time,
  non-commercial use only.
- Every push to any branch builds a preview, including backend-only changes.
  Vercel's automatic skipping needs npm workspaces, which this repository does
  not use. To skip those builds, set **Ignored Build Step** in the project
  settings to `git diff --quiet HEAD^ HEAD -- .`. It compares only the last
  commit, and it also applies to a manual redeploy unless you untick it there.
- Preview deployments use the team's default deployment protection, so they may
  ask for a Vercel login.
- After changing `VITE_API_URL`, redeploy. Existing deployments keep the old
  value.

### `ALLOWED_ORIGINS` on the Railway API

The API only answers browsers whose origin is listed in the `ALLOWED_ORIGINS`
variable of the Railway `web` service. It is a comma-separated list of exact
origins, read in `chalk/api/main.py`. The default in `chalk/config.py` applies
only when the variable is unset.

Append the Vercel production origin to the existing value. Use the scheme and
host only, with no path and no trailing slash:

```
ALLOWED_ORIGINS=https://thepaint-production.up.railway.app,https://<vercel-production-domain>
```

Keep the `thepaint` origin until that service is removed. The change takes
effect once `web` is redeployed with it. If you add a custom domain to the
Vercel project later, add that origin too.

Without this change the dashboard loads from Vercel and every API call is
blocked by the browser. To check it:

```bash
curl -s -o /dev/null -D - -H "Origin: https://<vercel-production-domain>" \
  https://web-production-4c591.up.railway.app/v1/health | grep -i access-control-allow-origin
```

Preview deployments each get their own origin, such as
`https://<project>-git-<branch>-tomiwaalukos-projects.vercel.app`. An exact list
cannot cover them, so previews render but their API calls are blocked. Allowing
them needs a code change in the API (`allow_origin_regex`), which is not part of
the Vercel setup.

### Removing the Railway `thepaint` service (not done)

`thepaint` stays in Railway next to Vercel until it is removed on purpose. Removing
it involves:

1. Confirm the Vercel production deployment is live from `railway` and the
   `ALLOWED_ORIGINS` change above is in place.
2. Update anything that links to `https://thepaint-production.up.railway.app`.
   That domain disappears with the service and cannot redirect.
3. If `thepaint` has a custom domain, move it to the Vercel project and update
   DNS first.
4. In Railway, delete the `thepaint` service in every environment that has one.
   This is permanent: its variables, deploy history and domain are lost. `web`,
   `ingest`, `prediction` and `Redis` do not depend on it.
5. Remove the `thepaint` origin from `ALLOWED_ORIGINS` on `web` and from the
   default in `chalk/config.py`.
6. Clean up the repository in a follow-up PR: delete `dashboard/railway.toml`,
   remove the Railway hosts from `allowedHosts` in `vite.config.ts`, and update
   the service tables in `CLAUDE.md`, `.claude/templates/deployment-spec.md`,
   `.claude/skills/chalk-ship/SKILL.md` and
   `.agents/skills/railway-deployment/SKILL.md`.
