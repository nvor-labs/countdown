# countdown

[![codecov](https://codecov.io/gh/nvor-labs/countdown/graph/badge.svg)](https://codecov.io/gh/nvor-labs/countdown)

The Python code that draws the 7.5" e-paper dashboard: TfL and Entur departures, weather, a notice board, Glowmarkt
energy use, Spotify and a developer panel, all configured through [countdown-server](https://github.com/nvor-labs/countdown-server).
ESP32 screens fetch the frames from the broker; nothing here talks to a screen or to the broker.

This repository and countdown-server share only Redis. For the whole system (who calls whom, which secret exists when) see
countdown-server's [How the pieces fit together](https://github.com/nvor-labs/countdown-server/blob/main/docs/architecture.md).

## Packages

A uv workspace, with `api/` as a Git submodule that `uv sync` needs; `uv sync` installs everything editable:

```sh
git clone --recurse-submodules https://github.com/nvor-labs/countdown.git   # or, in a clone: git submodule update --init
cd countdown
uv sync
uv run pytest -n auto -m "not snapshot"
```

The snapshot tests compare images exactly, so they run in a container (see [Visual regression tests](#visual-regression-tests)).

- `shared/` (`countdown-shared`): what the providers and the render pool share: the store and its models, the API clients, logging and i18n.
- `renderer/` (`countdown-renderer`): the render pool, `countdown-render-worker` and `countdown-render-ticker`; see
  [How rendering works](docs/stateless-renderers.md).
- `providers/` (`countdown-providers`): one process per API, fetching what screens subscribe to into the store; see
  [its README](providers/README.md). `providers/bikes/` is the one in Go, a module of its own outside the workspace.
- `api/`: the [countdown-api](https://github.com/nvor-labs/countdown-api#readme) submodule, the store contract.

They run on k3s, from [cluster](https://github.com/nvor-labs/cluster): see [Releasing and promoting](#releasing-and-promoting).
[`renderer/deploy/`](renderer/deploy/) is the Docker Compose setup production ran on before.

## How it works

Every frame is one call of `render(device_id, now)` (`renderer/src/countdown_renderer/render.py`). It reads the screen's config
from Redis, builds the API clients fresh, has each read its key, draws the frame, and writes it to `v1:frame:<device id>`
if it changed. Rendering is described in [How rendering works](docs/stateless-renderers.md).

**The config.** The broker writes each screen's config to `v1:config:<device id>` (`store/config.py`) as the contract's
`ConfigResponse`, without secrets or a pairing code. While a pairing code is live the broker writes
`v1:pairing:<device id>` instead (`store/pairing.py`) and the render draws the pairing screen. A config that doesn't
validate fails the render and the screen keeps its frame; a field the broker adds is ignored.

**API clients** (`*_client.py`, `api_registry.py`). Each API has an `AbstractClient` subclass: departures (TfL and
Entur), Open-Meteo weather, Glowmarkt energy, Spotify, the developer panel and the notice board. They
read only the store, which the [providers](providers/README.md) and countdown-server's providers fill: the render calls no
upstream API and holds no API token. A client whose key has expired returns a "Not available" panel; one that fails
for another reason shows "Could not connect", and an API that isn't set up shows "Not configured". Redis not answering
fails the render. One broken API never takes the others down.

**Notice board** (`notice_board_client.py`, `notices/`). Reads TfL line and station status, Met Office warnings,
Environment Agency flood warnings, TfL road incidents, bank holidays and clock changes from the store, plus Entur
disruptions and, for a Norwegian postcode, MET Norway's warnings. A Norwegian or British board with its household's
address set (`notice_board.address`) also shows its next bin collection and what's emptied then (`notices/bins.py`,
from `v1:bins:<SHA1 of the address>`): in the week before it in Norway, and from the day before in the UK, where
collections are weekly, "today" being its country's. With `parcels.enabled` it also shows every parcel in
`v1:parcels:<device id>` (`notices/parcels.py`), which the parcel provider in countdown-server has already filtered by the
screen's settings: out for delivery, needing attention, late, expected on a day, undated or delivered, one notice for each
of those (and each day) with the parcel's name or, for several, how many. "Today" is the screen's. There is no parcels
panel. Where a postcode is comes from `v1:location:<place>`
(`provider-locations`). Notices are ranked by severity, and planned works only fill leftover rows. An expired source
adds nothing, and if every source has nothing the board says "Not available" rather than "All clear".

**Layout** (`rendering/`). `LAYOUTS` holds layouts by canvas (800x480 landscape or 480x800 portrait, as the screen is
hung, or a 1872x1404 HD screen either way), each with a variant per combination of enabled APIs. The HD portrait
layout is the portrait one with each panel drawn bigger at the screen's own resolution (`utils/scaled_draw.py`:
the stops two and a half times as big, the rest twice), so text is crisp and as big as on the 7.5" screens. The HD weather spans the whole width in one of four designs (`weather/hd_weather_panel.py`: columns, timeline, overview or poster), the config's `weather.design`, drawn at the stops' scale so its text is their size. Spotify's now page is wide there (each style's `wide` page: what's playing and what's up next side by side, 150 tall) and the notice board a table (`HdNoticeBoardPanel`: taller rows, the text column aligned). The developer panel has no area of its own
(`place_developer_panel`): while Spotify shows a song it's a strip above it (open PRs and builds in one row, or a
release's jobs in a row of boxes), and otherwise it takes Spotify's whole area.

The HD landscape layout (`layouts/hd_landscape.py`, `sidebar`) has a black sidebar down the left edge: the time and date
over the weather now and a row for each later page, white on black (`weather/hd_sidebar_panel.py`). Beside it are the
two stops filling the column (two and a quarter times as big), the coming hours in a strip, the energy chart and Spotify
side by side, and the notices.

**The frame.** Frames are drawn upright; a portrait frame is turned a quarter into the panel's native landscape picture
(`rendering.to_native`), then encoded in the screen's `format` (`rendering.encoding`): `mono-1bpp-packed` is its raw 1-bit buffer, `png` a PNG image. If every API only has a
message to show, a "Nothing to show yet" screen replaces the dashboard. Partial refresh is the firmware's business: the
server always sends the whole frame.

**Language, time zone and clock.** The config's `language` (`en` or `nb`), `timezone` and `clock_format` (`24h` or
`12h`) apply per screen. Every drawn text is English in the code, marked `_()` (or `N_()`), and translated from
`shared/src/countdown_shared/locale/<language>.po`; an untranslated text stays English. After adding or changing a text,
run `sh dev/update_translations.sh` from the repository root. Dates go through Babel (`i18n.format_date`). The
exception is what a touchscreen's app says too (the notice board's bus tags, Met Office warnings and bank holidays):
those strings are [countdown-api's messages](https://github.com/nvor-labs/countdown-api#readme), ICU MessageFormat by
id in each language, which the renderer formats with ICU (`notices/messages.py`, `say()`); change one there, not in
the `.po`. A Norwegian postcode (`notice_board.country` is `NO`) gets Norway's notices: public holidays are worked out
here and the rest comes from the store.

## The store contract

The keys, models, fixtures and the enqueue script both repositories use are
[countdown-api](https://github.com/nvor-labs/countdown-api#readme): its README lists every key. `store/keys.py`
re-exports them beside the keys only this repository uses, and `tests/test_store_contract.py` round-trips this side's
readers and writers through the shared fixtures. The broker may add fields (ignored), but a value outside what the
contract lists is invalid and fails the render.

`api/` is a git submodule and a uv workspace member. To move to a newer contract:

```sh
git submodule update --remote api
git add api && git commit
```

A fresh checkout gets the recorded commit, and so do CI, the release and the deploy (`git submodule update --init`):
what a PR's tests ran against is what ships, and a new contract arrives as a PR that moves `api` (bump-countdown-api.yml's, on every push to countdown-api's main),
whose tests say whether this side keeps up with it. A release stamps its version on every workspace package, countdown-api included, and the
images install only these wheels, never an index.

## Running a worker in development

Everything a worker draws is in Redis, so point it at a Redis that the broker and providers fill (a local countdown-server,
and the providers). Put the compose services' environment in `dev/.env`:

```bash
REDIS_URL=redis://127.0.0.1:6379/0
REDIS_PASSWORD=<the local Redis's password>
WORKER_NAME=render-worker-dev
LOG_LEVEL=DEBUG
```

Run `uv run --env-file dev/.env countdown-render-worker` from the repository root, with `countdown-render-ticker` beside it or
a screen queued by hand (`LPUSH v1:render:jobs <device id>`). Only screens in `v1:render:screens` are drawn. Never point
a development worker at production's Redis: it would write its frames to the screens. Without a Fluent Bit on
`127.0.0.1:4318` the worker logs a metrics warning each minute.

## Visual regression tests

Every test that takes the `snapshot` fixture (`pytest -m snapshot`) renders a screen or panel and compares it, exactly,
with a golden PNG in `tests/images/`. Text is drawn differently on macOS, on a Linux host and on another Pillow or font
build, so the goldens are drawn and compared only in one pinned Linux image (`dev/snapshots.Dockerfile`: base image
digest, uv, the locked packages, Material Symbols at a pinned commit). It renders byte-identically on amd64 and arm64.
CI runs the same image in its `snapshots` job; the other tests run bare.

```bash
dev/snapshots.sh test      # compare (needs Docker)
dev/snapshots.sh update    # redraw the goldens
```

A mismatch writes `tests/images/_failures/<name>.actual.png` and `<name>.diff.png`. Review the changed PNGs (GitHub's
"Files changed" shows image diffs) and commit them with the code. On a PR whose `snapshots` job failed, look at
the images in its `snapshot-failures` artifact and add the `accept-screenshots` label: it commits the redrawn goldens
without another CI run. Pull the branch afterwards. To add a scenario, add a function that builds its panels and calls
`snapshot.assert_matches("some_name", image)`, then run `update` once. Renovate keeps the base image's digest current;
if a bump changes the pixels, its PR fails the `snapshots` job, so run `update` on that branch. The font is bumped by
hand: its commit and hash are `ARG`s in the Dockerfile, and the goldens are redrawn with it.

## Logs and metrics

The pool and the providers log one JSON object per line on stderr (`countdown_shared/core/log_format.py`): `level`, `_msg`,
`logger`, `source` and `exception`. The pool adds `worker`; the providers add `device` (`DEVICE_NAME`, else the
hostname, sanitised to `[a-z0-9_-]`). There is no timestamp: the container's log driver stamps each line. `LOG_LEVEL`
sets the level (default INFO). Nothing logged says where a screen is: no postcode, place or coordinates, nor a URL with
one in it.

The host's Fluent Bit ships the containers' logs to VictoriaLogs, naming each stream after the container's logging tag
(`render-worker-1`, `provider-tfl`...). Workers send OTLP metrics to `METRICS_URL` (countdown-server's `fluent-bit-otlp`; by default `http://127.0.0.1:4318/v1/metrics`), listed in
[How rendering works](docs/stateless-renderers.md#metrics-and-logs); the dashboards are in countdown-server.

## Releasing and promoting

Two environments, each one host (dev is the home server, `nikolai-server`, reachable over Tailscale only; production is
a public host) running [countdown-server](https://github.com/nvor-labs/countdown-server)'s stack (with
the Redis this repository's render pool and providers use) and this repository's containers: **dev** and
**prod**. A tag is built once and the same tag is promoted.

Each host runs them on a k3s cluster of its own, which Argo CD keeps as
[cluster](https://github.com/nvor-labs/cluster)'s `main` says: dev's from `countdown/` there, production's from `prod/`.
So a change to how a provider or renderer runs (its settings, secrets or limits) has to be made in cluster. The compose
files in [`renderer/deploy/`](renderer/deploy/) remain so production can be rolled back to Docker, but they are no
longer how production is deployed.

- **Release** (dev, no approval): push a `v*` tag on a commit that's on `main`.
  `.github/workflows/release.yml` builds the wheels and images, creates the GitHub release and moves dev to it: a pull request in
  [cluster](https://github.com/nvor-labs/cluster), which deploys it once you merge it. Only promote a release once it's merged there. A release never
  touches production. The tag is the version: it's stamped into the wheels at build time, so the `version` in
  `pyproject.toml` is a placeholder.
- **Promote** (production): once a release has been tried on dev, run Actions > Promote > Run workflow with its tag
  (`vX.Y.Z`). `.github/workflows/promote.yml` checks that the tag's commit is on `main` and that the tag has a successful
  dev deployment, waits for a reviewer of the `approve-prod` environment, and opens a pull request in cluster that moves
  production's versions (`prod/countdown/kustomization.yaml`) to the same tag's images. Merging it is the deploy: Argo CD
  on production's cluster rolls it out. One promotion runs at a time.
- **Roll back** by promoting an older tag the same way (a tag that was in production before passes the check too).
  It moves the versions back and nothing else: how they run is what cluster's `main` says.

### One-time GitHub setup

A release and a promotion use the environments below (`dev` and `prod` record the deployment, `approve-prod` asks its
reviewers) and the secret `COUNTDOWN_API_BUMP_TOKEN`, which has to reach cluster too (Contents and Pull requests, read
and write). The environments' secrets and variables, and what is said below about the deploy, are the Compose deploy's
(`.github/workflows/deploy.yml`). No workflow calls it now, and they stay for a rollback to Docker. On the clusters
the settings are in cluster's manifests, and External Secrets reads the same paths in OpenBao.

Settings > Environments:

| Environment | Reviewers | Deployment branches and tags | Secrets | Variables |
| --- | --- | --- | --- | --- |
| `dev` | none | any (releases run from `v*` tags) | `DEPLOY_HOST`, `DEPLOY_USER`, `ORACLE_SSH_TOKEN`, `DEPLOY_SSH_KNOWN_HOSTS` | `COUNTDOWN_APP_HOST`, `COUNTDOWN_SITE_NAME` |
| `prod` | none (the approval is `approve-prod`'s) | `main` and `v*` tags only | the same four, for the production host | the same three, for production |
| `approve-prod` | required reviewers (you) | `main` | none | none |

- dev also has the variables `TAILSCALE_CLIENT_ID` and `TAILSCALE_AUDIENCE` (a Tailscale federated identity for GitHub
  Actions OIDC, subject `repo:nvor-labs/countdown:environment:dev`, allowed to tag nodes `tag:ci`; no secret), and `DEPLOY_HOST` is its tailnet name (`nikolai-server.tail7c722e.ts.net`, user `ansible`). The deploy
  joins the tailnet first when the client id variable is non-empty; production has neither, so it connects directly. The tailnet's
  ACL must let `tag:ci` reach the host on port 22. `ORACLE_SSH_TOKEN` keeps its name from when dev ran on Oracle.
- `DEPLOY_*` and `ORACLE_SSH_TOKEN` are the host's, as for countdown-server; `DEPLOY_SSH_KNOWN_HOSTS` holds its host key.
- `REDIS_PASSWORD`, `TFL_APP_KEY`, `OPENAI_API_KEY` (the background provider's), `BINABLE_API_KEY` (the bins
  provider's), `SWIFTLY_API_KEY` (the LA Metro provider's) and `INTERNAL_API_TOKEN` (the broker's internal API's, `countdown/<environment>/internal`, shared with
  countdown-server) are not GitHub secrets: they are in [OpenBao](https://openbao.vorkinn.org), and
  `renderer/deploy/secrets-map.json` says which `<path>#<key>` under `secret/` fills each. The deploy reads them with
  the shared action `nvorkinn/.github/actions/openbao-secrets` (the same one countdown-server uses), which logs in with
  the job's GitHub OIDC token as the role `countdown-dev` or `countdown-prod`. Each role is bound to this repository and
  its GitHub environment and reads only its own paths (cloud-stack's `openbao/mapping.tsv` and `openbao/roles.json`), so
  no GitHub secret is involved: the job only needs `id-token: write`. `REDIS_PASSWORD` is the same value as
  countdown-server's (`countdown/<environment>/redis`, which both projects' roles read). A missing path or key fails the
  deploy rather than start anything unauthenticated.
- `COUNTDOWN_APP_HOST` and `COUNTDOWN_SITE_NAME` are what the pairing screen shows and its QR code opens: the
  environment's settings site host (for example `app.dev.example.org`) and website name. Leave them unset for
  `app.countdown.run` and `countdown.run`.
- Deploy countdown-server to an environment **before** this repository's first deploy there: Redis lives with it, and
  the render pool and providers need it.
- The old `deploy-renderers` environment is no longer used and can be deleted.

## PR status check

Branch protection requires one check, **Global PR Status**: `create_global_pr_status.yml` opens it on a PR's head
commit, and `all-checks.yml` completes it, and approves the PR, once every other workflow and check on that commit has
passed. Both call the reusable workflows in [`nvorkinn/.github`](https://github.com/nvorkinn/.github), pinned to a release
tag's commit. When you add a workflow that runs on pull requests, add its `name` to `workflows:` in `all-checks.yml`.
