# Running the render pool and providers with Docker

This is how production ran them. It is no longer how production is deployed, and it remains so production can be
rolled back to Docker. Production runs them on a k3s cluster of its own, from
[cluster](https://github.com/nvor-labs/cluster)'s `prod/`, as dev runs them on the home server's cluster from its
`countdown/`. A change to how a provider or renderer runs (its settings, secrets or limits) has to be made there: one
made only here reaches neither.

Two compose projects: `docker-compose.renderer.yml` (project
`renderer`) runs the render pool (`worker-1`, `worker-2`, `ticker`) and `docker-compose.providers.yml` (project
`providers`) one service per provider. Containers are named `<project>-<service>-1`, for example `renderer-ticker-1` and
`providers-tfl-1`. Both run on the same host as countdown-server and join the Docker network it makes,
`countdown_internal`, where its Redis is `redis:6379`, the broker's internal port `countdown-server:5001` and the Fluent
Bit for the workers' metrics `fluent-bit-otlp:4318` (without one they log a warning each minute). Every container has a
read-only filesystem, no privileges and a memory limit. How
rendering works: [How rendering works](../../docs/stateless-renderers.md).

## The images

Every release builds `ghcr.io/nvor-labs/countdown-renderer` (the pool) and `ghcr.io/nvor-labs/countdown-providers` from
that release's wheels, tagged `<tag>` and `latest`, and `ghcr.io/nvor-labs/countdown-provider-bikes` (Go,
`providers/bikes/Dockerfile`), tagged `<tag>`. The renderer image's entrypoint is `countdown-render-worker`; the
ticker overrides it with `countdown-render-ticker`. It keeps nothing: no identity, no volume. To build one locally,
from the repository root:

```sh
./dev/build_dist.sh   # the wheels and each image's requirements, in dist/
docker build -f renderer/Dockerfile -t countdown-renderer:dev .   # or providers/Dockerfile
```

## Adding a screen

Nothing to deploy. Pair the screen on the broker's config page: the broker lists it in `v1:render:screens`, and the pool
draws it from the next minute on (at once after a config save).

## Deploying

`.github/workflows/deploy.yml` runs `deploy.sh <tag>` on the runner against one environment's Docker daemon over
ssh (`DOCKER_HOST`), so the host needs only Docker. The script pins the images to the release, brings each project up in
turn with `--wait` (first taking down the old `countdown-renderers` project, which was both in one file), and removes
leftover `renderer-<slug>` containers (label `countdown.managed=1`) and their `-data` and `-key` volumes. It then removes
older tags of the images, keeping the running one and the newest other (to roll back to), and prunes dangling
layers, so the host's disk doesn't fill with every release's images. It checks out the tag it deploys, so the compose
files are that release's. No workflow calls it now that neither environment is deployed this way: to roll production
back to Docker, `promote.yml`'s `deploy` job has to call it again.

There are two environments, each its own host with its own countdown-server and Redis:

- **dev**: not deployed here. `release.yml` opens a pull request in [cluster](https://github.com/nvor-labs/cluster) once it
  has published a release, and Argo CD rolls it out when that's merged.
- **prod**: not deployed here either. Only `promote.yml` (Actions > Promote > Run workflow, input `tag`) puts a release
  there. It needs a tag that is on `main` and deployed to dev, waits for a reviewer of the `approve-prod` environment,
  and opens a pull request in cluster that moves the versions in `prod/countdown/kustomization.yaml`. Merging it is the
  deploy: Argo CD on production's cluster rolls it out.

Services only dev runs go in the compose profile `dev` (none at the moment):
`deploy.yml` passes the environment's name as `COUNTDOWN_ENVIRONMENT`, and `deploy.sh` turns the profile on only when
that is `dev`. Nothing to set up: production's deploy, and one run by hand without it, never starts them.

To roll back, promote an older tag the same way: it opens a pull request that moves the versions back. On dev, revert
the pull request in cluster that moved the versions.

Set up once in the repo's settings (see also the [README](../../../README.md#one-time-github-setup)):

- The secret `COUNTDOWN_API_BUMP_TOKEN` also has to reach [cluster](https://github.com/nvor-labs/cluster) (Contents and Pull
  requests, read and write), for dev's releases and production's promotions.
- Environments `dev` and `prod` (restricted to `main` and `v*` tags), no reviewers on either, and
  `approve-prod` with the required reviewers.
- In each of `dev` and `prod`, secrets `DEPLOY_USER`, `DEPLOY_HOST`, `ORACLE_SSH_TOKEN` (the private key) and
  `DEPLOY_SSH_KNOWN_HOSTS`, the same as countdown-server's for that host. The user must be in the `docker` group.
- In OpenBao (KV v2 at `secret/`), the values `secrets-map.json` lists as `<path>#<key>`: `REDIS_PASSWORD` at
  `countdown/<env>/redis` (`dev` or `prod`), `INTERNAL_API_TOKEN` at `countdown/<env>/internal#api_token`, and
  `TFL_APP_KEY`, `OPENAI_API_KEY`, `BINABLE_API_KEY` and `SWIFTLY_API_KEY`, which both environments share. `REDIS_PASSWORD` and
  `INTERNAL_API_TOKEN` are the ones countdown-server uses for that environment, or the pool and providers can't log in
  to Redis or the broker. A missing path or key fails the deploy. The shared action
  `nvorkinn/.github/actions/openbao-secrets` logs in with the job's GitHub OIDC token as the role `countdown-<env>`
  (bound to this repository and the environment) and writes them into `redis.env`, `tfl.env`, `openai.env`,
  `binable.env`, `swiftly.env` and `internal.env`, which the compose files list as `env_file`. It writes every file in the map,
  whether or not a service lists it, and compose reads only those listed, so a file no service uses yet is harmless. To add one, add it to cloud-stack's `openbao/mapping.tsv` with this repository's roles as readers, run its
  `configure.sh`, write the value, and add it to `secrets-map.json`.
- Optionally in each, variables `COUNTDOWN_APP_HOST` and `COUNTDOWN_SITE_NAME`: the pairing screen's website and the
  host its QR code opens (`https://<COUNTDOWN_APP_HOST>/pair?code=...`). Unset, they are `app.countdown.run` and
  `countdown.run`. Only the render workers read them.
- Deploy countdown-server to an environment first: it makes the network `countdown_internal` and runs Redis on it.
  Without the network, a deploy here stops before it changes a container.

## Providers

One service per provider: `tfl`, `tfl-notices`, `entur`, `entur-situations`, `weather`, `met-office`,
`bank-holidays`, `floods`, `metalerts`, `mta`, `lametro`, `nws`, `bins`, `locations`, `background` and `bikes`, and
`glow`, `nrk`, `developer`, `parcel` and `music`, which ask the broker (see below). The pool reads what they write, so
a panel has nothing to draw until its provider has written.
Providers fetch as they start, so that takes seconds. See [the providers](../../providers/README.md) for what each
writes and how to check.

## The broker's internal API

Some providers ask the broker (countdown-server) for what only it has: a device's Spotify token, a household's Glow
accounts, the parcels to track. The broker serves its internal API (`/internal/*` only, nothing else) on its port 5001,
and the providers reach it by name on `countdown_internal` (`BROKER_INTERNAL_URL`, `http://countdown-server:5001`). It
lets in only a request with the token both share,
`INTERNAL_API_TOKEN`, in `internal.env`: a provider that calls the broker lists that file as an `env_file`, and the
others don't. Without the token, a provider's calls fail and its keys aren't written; nothing else breaks. The client
is `countdown_providers/broker.py` (see [the providers](../../providers/README.md#the-brokers-internal-api)). To check
on the host that the broker answers (401 without the token, 503 if its own token isn't set):

```sh
docker run --rm --network countdown_internal curlimages/curl -s -o /dev/null -w '%{http_code}\n' \
  http://countdown-server:5001/internal/providers/glow/targets
```

## The broker's providers

`glow`, `nrk`, `developer`, `parcel` and `music` are the providers moved from countdown-server. They ask the broker's
internal API (above), so each lists `internal.env` beside `redis.env`, and no other service does. They write the same
keys, values and TTLs as countdown-server's own copies (`glow-provider`, `nrk-provider`, `developer-provider`,
`parcel-provider` and `spotify-provider`), which countdown-server removed in the same release window as these were
turned on. Like the other providers they're in no compose profile, so every deploy pulls, starts and waits on them;
`tests/test_provider_compose.py` checks that, and the image's smoke test (`tests.yml`) runs their console scripts in
every PR.

They need a countdown-server on the same host that makes `countdown_internal`.

Each gets `stop_grace_period: 60s`: SIGTERM lets the batch in progress finish, and each runs its whole shard as one
batch, making several requests per device that may each take up to 10 s.

While both countdown-server's copies and these run, each device is fetched twice, which the APIs' limits allow (two
copies asking Parcel about three times an hour each stay under its 20 per key); while neither does, the keys lapse
(Spotify's within 3 minutes). So when changing which side runs them, deploy the side that starts them first. To check
on the host that they're fetching:

```sh
docker logs --tail 20 providers-music-1   # and -glow-1, -nrk-1, -developer-1, -parcel-1
docker exec redis sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli -h 127.0.0.1 --scan --pattern "v1:spotify:*"'
```

## Checking on the host

```sh
docker compose -p renderer ps
docker compose -p providers ps
docker logs -f renderer-worker-1-1  # warnings and errors only: no line per frame
docker exec redis sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli HGETALL v1:render:screens'
docker exec redis sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli HMGET v1:frame:<device id> etag rendered_at'
docker exec redis sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli LLEN v1:render:jobs'   # 0, between minutes
```
