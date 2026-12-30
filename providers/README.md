# countdown-providers

One long-running process per API (TfL, Entur, weather...) that fetches what the screens want and writes it to the
shared Redis store, which the render pool reads. Ten screens watching one bus stop cost one TfL call, not ten. The
energy, music, podcasts, developer and parcels panels' providers (`glow`, `music`, `nrk`, `developer`, `parcel`) moved
here from countdown-server, and ask its internal API for what only it has: see
[the broker's providers](#the-brokers-providers). The keys and their models are the store contract, listed in
[countdown-api](https://github.com/nvor-labs/countdown-api#readme).

## The model

- The **broker** writes, for each source, the set of ids some screen wants (`v1:sub:<source>`), replacing it atomically
  on every config save, then publishes on `v1:sub:changed` as a nudge.
- Each **provider** runs the same loop (`runner.ProviderRunner`): read its set, fetch its shard's ids in batches, write
  each result with a TTL, then sleep until the next tick of its interval (epoch-aligned), or until a nudge or shutdown.
- The **render pool** reads the keys. A stop with nothing due is still written (an empty list), so "no buses" isn't
  "no data". A missing key means the provider is down, and the panel says "Not available".

Failures stay small: a batch whose fetch raises is logged and skipped (its keys expire if it keeps failing), an id the
provider couldn't fetch is left out, and an unreachable Redis is retried on the next tick. A missed nudge only delays a
change until the next tick.

After every cycle a provider also says how it is: see [How each provider is](#how-each-provider-is).

Stored models are in `countdown_shared/store/models.py` and the key builders in `store/keys.py`, in countdown-shared so the
providers and the render pool share them.

## The providers

Each has a console script `countdown-provider-<name>` and a Deployment `provider-<name>`; `bikes` is a Go binary
of that name instead.

| Provider | Reads | Writes (TTL) | Every |
|---|---|---|---|
| `tfl` | `v1:sub:tfl` | `v1:departures:<stop>` (2 min), and `v1:timetable:<stop>` (2 h) | 30 s, 15 min |
| `entur` | `v1:sub:entur` | `v1:departures:<stop>` (2 min) | 30 s |
| `weather` | `v1:sub:weather` | `v1:weather:<key>` (30 min) | 10 min |
| `tfl-notices` | `v1:sub:tfl`, `v1:sub:postcode` | `v1:notices:tfl-lines:<stop>` (10 min), `tfl-stations:<stop>` and `tfl-roads:<place>` (30 min) | 2 min, 5 min |
| `entur-situations` | `v1:sub:entur` | `v1:notices:entur:<stop>` (15 min) | 5 min |
| `met-office` | `v1:sub:postcode`, `v1:location:*` | `v1:notices:met-office:<place>` (30 min) | 5 min |
| `floods` | `v1:sub:postcode`, `v1:location:*` | `v1:notices:floods:<place>` (30 min) | 5 min |
| `metalerts` | `v1:sub:postcode` | `v1:notices:metalerts` (30 min) | 5 min |
| `mta` | `v1:sub:mta` | `v1:departures:MTA:<station>` (2 min), and `v1:notices:mta-alerts` (10 min) | 30 s, 2 min |
| `lametro` | `v1:sub:lametro` | `v1:departures:LAMETRO:<rail\|bus>:<stop>` (2 min) | 30 s |
| `nws` | `v1:sub:postcode`, `v1:location:*` | `v1:notices:nws:<zip>` (30 min) | 5 min |
| `bins` | `v1:sub:address` | `v1:bins:<sha1 of the address>` (36 h) | 12 h |
| `bank-holidays` | nothing (`fixed_ids`) | `v1:notices:bank-holidays` (7 days) | 6 h |
| `locations` | `v1:sub:postcode`, `v1:sub:weather` | `v1:location:<place>` (7 days) | 5 min |
| `background` | `v1:sub:background`, `v1:background-place:<key>`, `v1:weather:<key>` | `v1:background:<key>` and `v1:background-image:<sha256>` (2 days) | 5 min |
| `bikes` | `v1:sub:bikes` | `v1:bikes:<position>` (3 min) | 1 min |
| `glow` | `v1:sub:glow` | `v1:energy:<device>` (1 day) | 15 min |
| `nrk` | `v1:sub:nrk` | `v1:podcasts:<device>` (6 h) | 15 min |
| `developer` | `v1:sub:developer` | `v1:developer:<device>` (15 min) | 2 min, 20 s while a release shows |
| `parcel` | `v1:sub:parcel` | `v1:parcels:<device>` (12 h), `v1:parcels-status:<device>` (1 day) | 20 min |
| `music` | `v1:sub:spotify` | `v1:spotify:<device>` (3 min), `v1:spotify-top:<device>` (2 h), `v1:art:<sha1>` (5 min) | 1 min, 20 s while playing |

`<place>` is `keys.place(postcode)`, e.g. `SE173LL`. What each stores, as it came from upstream, so the render pool
makes the notices when it draws, in the screen's language:

- **Departures.** TfL and Entur write the same `StopDepartures` into one namespace. Entur's also fill `modes`, each
  departure's `mode` and `platform`. Entur needs no key, only the `ET-Client-Name` header, and allows 1000 non-trip
  requests a minute to a named client, shared by `entur` and `entur-situations`; after a 429 the latter pauses for a
  minute.
- **Timetables.** TfL's Arrivals only predicts about half an hour ahead, so a shut Tube station has none. The `tfl`
  process runs a second provider beside the departures (`tfl_timetable`): each stop's lines' timetables, fetched once
  a day, give its next departures (bank holidays run Sunday's, Christmas Day none; a line with a planned closure in
  the next 12 hours none), stored as `v1:timetable:<stop>`. A line TfL predicts nothing for at the stop gets those,
  marked `scheduled`, in its departures until TfL predicts it. Entur's departures with no real-time data are marked
  `scheduled` too.
- **Weather.** The broker subscribes each screen's place as `<name>-<country>-<GeoNames id>` (the config's
  `weather.key`), so screens sharing a place share one Open-Meteo forecast, found by its id. A screen with no place
  picked has no key, so no weather.
- **TfL notices.** One process, three providers (`runner.serve_all`): line status (each stop's lines are looked up once
  a day, then every line is asked about in one request), station disruptions, and `/Road/all/Disruption` fetched once
  and cut to 3 km around each UK postcode. A line status's reason is TfL's prose, too long for a touchscreen's row:
  those worth a notice are stored with a short form beside them (`shorts`), made by OpenAI's text model
  (`OPENAI_API_KEY`, `OPENAI_TEXT_MODEL`) once per text and kept by the text's hash (`v1:notice-short:<sha256>`, a
  week, renewed while the text is still fetched; at most five new texts a cycle). Without a key there are none.
- **Met Office, floods, MetAlerts.** The Met Office feed is fetched once per region per cycle and written under each
  UK postcode in it. Floods fetches the Environment Agency's list once and gives each UK postcode the warnings for flood
  areas within 5 km. MetAlerts is one key for all of Norway, fetched only while a Norwegian (four-digit) postcode is
  subscribed, with `If-Modified-Since` and MET's required `User-Agent`.
- **New York.** The `mta` process runs two providers. Departures: NYC Transit's eight GTFS-realtime feeds, each fetched
  once a cycle and shared by its batches, give each `MTA:<GTFS parent station>` both its platforms' trains, labelled
  with the direction's name from the MTA's station list (data.ny.gov), each line its GTFS route id; the stations' and
  destinations' names come from the static GTFS, loaded at start and daily. A feed that fails leaves out only the
  stations its lines serve. Alerts: the subway's service alerts, one key for the whole subway, while any station is
  subscribed. `nws` gives each US ZIP code (five digits) in `v1:sub:postcode` the National Weather Service's alerts at
  its place, with a generic User-Agent. All keyless. An e-paper screen draws no MTA stops and no US notices: those are
  the touchscreens'.
- **Los Angeles.** `lametro` gives each LA Metro stop its departures from Swiftly's GTFS-realtime TripUpdates
  (`https://api.goswift.ly/real-time/<agency>/gtfs-rt-trip-updates`, agencies `lametro-rail` and `lametro`, the key
  `SWIFTLY_API_KEY` as the `Authorization` header). A stop id names its feed, as rail and bus stop ids overlap:
  `LAMETRO:rail:<GTFS parent station>` is the station's trains both ways from all its platforms, `LAMETRO:bus:<stop_id>`
  one side of the street. Each feed is fetched once a cycle, and only while one of its stops is subscribed; one that
  fails leaves out only its own stops. Lines are the rail letters (route 801 is A, 802 B, 803 C, 804 E, 805 D, 807 K) or
  the bus routes' short names, destinations the trips' last stops (a bus trip's sign, `destination_code`, as many end
  at a layover), from Metro's static GTFS (rail and bus zips on GitLab), loaded when first needed and daily, the last
  good copy kept if a download fails; the bus zip's 300 MB of stop times are streamed, keeping only each trip's last
  stop. Without a key it logs a warning and writes nothing. Metro's
  [terms](https://developer.metro.net/terms-conditions/) ask that Metro be credited as the source and the data not be
  altered: the times are stored as predicted, and the kiosk shows the credit.
- **Bins.** Each household's collection days, from Binable (`BINABLE_API_KEY`; its anonymous limit is a handful of
  requests), asked one address at a time twice a day, in the country its postcode says: four digits is Norway, five
  the US, anything else the UK. 400/404 is stored as not found; after a 429 the rest of the batch keeps what was
  stored. Addresses are hashed in their keys and never logged. Binable's New York calendars (its provider "NYC
  Department of Sanitation") are the weekly pattern whatever the day, so a New York address is stored without the
  days, among today and the next three there, that the city's 311 calendar (`portal.311.nyc.gov/home-cal/`, no key)
  says collections are suspended on, such as Christmas Day. 311 is asked about a day once a cycle, with the date
  alone, and only while there's a New York address to ask for. A delayed day stays, and so does every day when 311
  can't say: the calendar is the 311 website's own, not a documented API.
- **Bank holidays.** gov.uk's one file for every division, kept a week; an answer missing a division isn't written
  over a good one.
- **Backgrounds.** The weather panel's AI-made photos for the places the paired touchscreens show, one per part of the
  day (dawn, day, dusk, night), each made 45 minutes before it starts from the stored forecast: dawn new, the rest
  relit from the one before. The broker says which places (`v1:sub:background`) and what to call each
  (`v1:background-place:<key>`). OpenAI's image model makes them (`OPENAI_API_KEY`; `countdown_shared/openai`); without
  a key, or when it fails, the picture is a curated one from the package (`background/fallbacks`), tried again after
  half an hour. The pictures' bytes are written by the provider itself, the day's list by the runner after. A place
  with nothing showing gets a picture that shows at once (before dawn, the night before's), and the weather provider
  announces a place's first forecast on `v1:weather:changed`, which wakes it.
- **Locations.** The one process that looks postcodes up (postcodes.io for UK, Kartverket for Norway, Zippopotam for a
  US ZIP code), so every other
  reader places a postcode only from the store, via `locations/reader.py`'s `LocationReader`. Each postcode is looked up
  once a day and a new one at once; one neither service knows is written as not found. A place that is new or has moved
  is announced on `v1:location:changed`, which wakes the providers that read it (`wakes_on`) so their notices follow
  within seconds.
- **Bikes.** Go, in `providers/bikes` (its own module, built against the api submodule): bikes and docks near each
  subscribed position from public GBFS feeds, those of Citi Bike, Lime New York, LA Metro Bike Share and Oslo Bysykkel,
  and of Voi, Ryde and Bolt in Oslo through Entur's mobility API. London's Santander Cycles have no GBFS feed: their
  docks come from TfL's BikePoint (`tfl.go`), all of them in one request.
- **The broker's providers** (see below). Moved from countdown-server, each writing the same keys, values and TTLs as
  its copy there did, so a screen can't tell which wrote them. Each reads its subscribed devices
  from `v1:sub:<name>` (music's is `v1:sub:spotify`) and asks the broker's internal API once a cycle which of them to
  fetch, with what only the broker has: `glow` the households' Glowmarkt accounts, `nrk` a short-lived NRK token per
  owner (the broker renews it), `developer` the owners' GitHub tokens, `parcel` their Parcel API keys and screens'
  time zones, `music` each device's Spotify access token. The whole shard is one batch, so
  the broker is asked once a cycle; a cycle it can't answer is skipped and what's stored stays until its TTL.
  `developer`, `parcel` and `music` write their own keys (and queue the screen's render after), so `fetch` returns
  nothing for the runner. `developer` and `music` poll every 20 s while a release shows or Spotify plays, and set
  `v1:pace:developer:<device>` or `v1:pace:spotify:<device>`. Parcel allows 20 requests an hour per key, so `parcel`
  asks a device only while its screen is awake.
- **Pace.** A provider with bursty data defines `pace(item_id, fetched)` (`provider.py`); the runner writes
  `v1:pace:<name>:<id>` with a short TTL, which countdown-server reads to poll sooner.

Nothing logged says where a screen is: no postcode, place or coordinates, nor a URL with one in it. Failures are
logged by reason (`log_format.error_reason`: the error's type and an HTTP status), never its text, which can quote a URL
(TfL's has the app key). The runner names a failed batch only for stops (`runner.NAMED_SOURCES`). urllib3's retry
warnings are silenced by `configure_logging`.

## Running locally

```sh
docker run --rm -p 127.0.0.1:6379:6379 redis:8.10-alpine
redis-cli SADD v1:sub:tfl 490000123W           # a stop to fetch
uv run countdown-provider-tfl                   # from the repository root; set TFL_APP_KEY to avoid TfL's tighter limits
redis-cli GET v1:departures:490000123W
redis-cli PUBLISH v1:sub:changed ""             # after changing the set, to fetch at once rather than next tick
```

Logs are JSON lines on stderr; `LOG_LEVEL=debug` shows each cycle.

| Variable | Default | |
|---|---|---|
| `REDIS_URL` | `redis://127.0.0.1:6379/0` | |
| `REDIS_PASSWORD` | none | kept out of the URL |
| `SHARD_INDEX`, `SHARD_COUNT` | `0`, `1` | see below |
| `TFL_APP_KEY` | none | TfL providers and `bikes` only |
| `SWIFTLY_API_KEY` | none | `lametro` only; without it, nothing is written |
| `BROKER_INTERNAL_URL` | `http://127.0.0.1:5001` | the broker's internal API, for the providers that ask it (below) |
| `INTERNAL_API_TOKEN` | none | those providers only: the token they share with the broker. Without it and the two below, their calls to the broker fail |
| `OAUTH_TOKEN_URL`, `OAUTH_CLIENT_ID` | none | those providers only: Pocket ID's token endpoint and the provider's client there. With both, it calls the broker with a token from Pocket ID ([below](#the-token-a-call-carries)) |
| `OAUTH_AUDIENCE` | none | what that token is for: the broker's internal API |
| `OAUTH_SA_TOKEN_PATH` | `/var/run/secrets/tokens/pocket-id` | the pod's ServiceAccount token, which it shows Pocket ID |
| `MQTT_HOST` | none | the Mosquitto to tell [how each provider is](#how-each-provider-is), on port 1883. Without it nobody is told |
| `MQTT_PASSWORD` | none | the password of its user `providers`. Without it nobody is told either |
| `LOG_LEVEL` | `info` | |

## How each provider is

After every cycle each provider publishes a small JSON message to Mosquitto, for the app Devi: how long the cycle took,
how often it runs, how many subscriptions it has, its calls to its API counted by how they ended, and whether that API is
`ok`, `backing_off` or `failing`. It's the store contract's `ProviderState`, on `v1/providers/<id>/state` (QoS 1,
retained, kept for 7 days). It never says what was fetched: no subscribed id, place or URL.

- **It only watches.** A cycle never waits for Mosquitto. While Mosquitto is away, or refuses the sign-in, only each
  provider's newest state is kept, and sent once it's back. A process has one connection (`mqtt.py`).
- **What's counted** is each call through the session that a provider's `calls` watches (`api_calls.py`): a redirect and
  the session's own retries are part of a call. Calls to the broker's internal API, to a model and for album covers
  aren't counted.
- **Backing off** is an API that asked to be left alone: until the 429's Retry-After has passed, or until the next cycle
  if it had none. `bins`, `developer`, `entur-situations`, `music` and `parcel` slow down by themselves, and say until
  when. A call that works ends it. `bikes` reads eight systems, and backs off only while every one it would read now
  has asked for that, until the first may be asked again.
- **Asleep** is 0 subscriptions. A provider for one country counts only its own of `v1:sub:postcode` (`covers`). One with
  `fixed_ids` always runs, and has no number.
- A cycle that couldn't read its subscriptions from Redis says nothing.
- `bikes` does the same in Go (`bikes/state.go`).

A process that runs several providers says how each is, by its own ID: `tfl` and `tfl-timetable`; `tfl-lines`,
`tfl-stations`, `tfl-roads` and `tfl-network` (`tfl-notices`); `mta` and `mta-alerts`. With more than one shard the ID
ends in `-<index>`.

## The broker's internal API

A provider that needs what only the broker has (a device's Spotify token, a household's Glow accounts, the parcels to
track) asks countdown-server's internal API, `/internal/providers/*`, with `countdown_providers/broker.py`'s
`InternalClient`: the same client, methods and error as countdown-server's `broker/providers/internal_client.py`, so a
provider moved here keeps its calls. Make it with `Settings.from_env().broker()`, from `BROKER_INTERNAL_URL` (the
broker serves `/internal/*` alone on its port 5001, `http://countdown-server:5001` on the cluster) and the settings for
[the token a call carries](#the-token-a-call-carries).

- `get_json(path)` and `post_json(path, body)` return the answer's JSON object; `delete(path)` returns nothing. `path`
  is absolute (`/internal/providers/...`).
- It's synchronous (requests), like every provider's HTTP: call it from the provider's worker thread
  (`asyncio.to_thread`), and give each provider its own client, as a session isn't shared across threads.
- Timeouts are 3 s to connect and 10 s to read. A GET is tried three times in all on a 502, 503 or 504 or no
  connection (0.5 s, then 1 s between); a POST or DELETE once, as it may have happened. Redirects aren't followed.
- Every failure raises `InternalApiError`, with `status` (None without an answer) and `error`, the `error` code of the
  broker's JSON answer if it had one (`not_linked`, say), to tell failures apart. Its text has only the method and the
  status, and it isn't chained to the requests error (whose text has the URL), so it's safe to log, traceback and all.
  The client logs only a GET's retries, likewise. Never log a path (it can name a device), the token or an answer.
- With neither token set up (no `INTERNAL_API_TOKEN`, and not both `OAUTH_TOKEN_URL` and `OAUTH_CLIENT_ID`), every call
  raises `InternalApiError` before sending anything, and the provider's keys aren't written; `has_token` says so, for
  its `main()` to warn at start. It must still start (the image's smoke test runs every provider with an empty
  `INTERNAL_API_TOKEN` and no ServiceAccount token), so don't exit.

To check on the host that the broker answers (401 without a token, 503 if it has nothing set to check one against):

```sh
sudo k3s kubectl -n countdown exec deploy/provider-glow -- python -c \
  'import requests; print(requests.get("http://countdown-server:5001/internal/providers/glow/targets", timeout=5).status_code)'
```

### The token a call carries

Every call is sent with `Authorization: Bearer <token>`. There are two tokens it can be, and a provider can have both.

**The shared token**, `INTERNAL_API_TOKEN`. One secret that the broker and all five providers have: their Deployments
in [cluster](https://github.com/nvor-labs/cluster) read the Secret `internal` (from OpenBao's
`countdown/<environment>/internal#api_token`, the same as the broker's), and the others' don't. The broker can't tell
one provider from another by it.

**A token from Pocket ID.** With `OAUTH_TOKEN_URL` and `OAUTH_CLIENT_ID` set, a provider gets an OAuth access token
from its environment's Pocket ID and calls the broker with that (`countdown_providers/oauth.py`'s
`FederatedTokenProvider`). It has no secret for this:

1. In the cluster, the provider's pod has a ServiceAccount of its own, and a token for that account, made out to
   Pocket ID, in the file `/var/run/secrets/tokens/pocket-id` (a projected volume, mounted read-only). The kubelet
   writes a new one before the old one expires, so the provider reads the file each time it needs the token.
   `OAUTH_SA_TOKEN_PATH` names another file.
2. The provider posts it to `OAUTH_TOKEN_URL` as the proof that it is the client `OAUTH_CLIENT_ID` (the
   `client_credentials` grant, the ServiceAccount token as its `client_assertion`), and asks for a token for
   `OAUTH_AUDIENCE`, the broker's internal API. Pocket ID knows the client by its ServiceAccount, checks the token with
   the cluster's public key, and answers with an access token that lasts about an hour.
3. The provider keeps that one until a minute before it expires. The broker checks it, and that its client is the one
   set for the provider whose route is called: `glow`'s can't read what `music` gets.

**When the shared token is used anyway.** A provider with both calls with the token from Pocket ID, and makes a call
with `INTERNAL_API_TOKEN` in two cases only:

- Pocket ID gave it no token: it couldn't be reached (a connection that fails is tried once more, a timeout isn't),
  it refused, or the ServiceAccount token couldn't be read.
- The broker answered 401 to the token, and 401 again to a new one. A broker that doesn't take these tokens yet answers
  so, which is why the settings can reach the providers before the broker has its own.

Each time, a warning says why (the same one at most every five minutes). With no `INTERNAL_API_TOKEN` to fall back on,
the call fails.

It never falls back on a 403 or a 503. A 403 says the token checks out but its client isn't the one the broker has for
that provider: a mistake in the settings, which has to show. A 503 says the internal API is off (the broker has nothing
set to check a token against) or the broker is restarting, and the shared token would fare no better.

**Nothing changes until the settings are there.** Unless both `OAUTH_TOKEN_URL` and `OAUTH_CLIENT_ID` are set, every
call goes with `INTERNAL_API_TOKEN` as it always did, and Pocket ID is never asked. So a release with this code changes
nothing by itself. The tokens are switched on in cluster, one environment at a time, by giving the five providers the
settings, the ServiceAccount and its token together: `tests/test_cluster_manifests.py` checks that each has all of
that or none of it, and that no other provider or renderer has any.

## The broker's providers

`glow`, `nrk`, `developer`, `parcel` and `music` were countdown-server's, and are the ones that ask its internal API. A
cycle makes several requests per device, each allowed 10 s, and SIGTERM lets it finish, so their Deployments have a
grace period of 60 s. To run one locally, set `INTERNAL_API_TOKEN` (and `BROKER_INTERNAL_URL` if the broker's internal
API isn't on `127.0.0.1:5001`) and run `uv run countdown-provider-<name>`. Leave the `OAUTH_` settings unset there:
outside the cluster there is no ServiceAccount token to show Pocket ID.

## Sharding

To split one provider's ids between copies, run `SHARD_COUNT` copies with `SHARD_INDEX` from `0` to `SHARD_COUNT - 1`.
Each id goes to `sha256(id) % SHARD_COUNT` (`sharding.shard_of`), the same in every process, so exactly one copy
fetches it. Changing `SHARD_COUNT` moves most ids, which is harmless.

## Adding a provider

1. Add its stored model to `countdown_shared/store/models.py` (subclass `Stored`, which carries `fetched_at`) and, if it's
   new, its key builder to `keys.py`.
2. Add `countdown_providers/<name>/main.py` with a class matching the `Provider` protocol (`provider.py`): `id` (its
   own), `calls`, `name` (the `v1:sub:<name>` set it reads), `ttl_s`, `interval_s`, `output_key(id)` and
   `async fetch(ids)`, which returns a model per id it fetched and leaves out (and logs) the rest rather than raising.
   If its ids say where a screen is, log failures with `log_format.error_reason(e)`, not `e`. One that fetches the same
   thing for every screen sets `fixed_ids` instead of reading a set (`bank_holidays/main.py`). Inherit the class that
   fits, which has most of this:

   | Class | For a provider that |
   | --- | --- |
   | `BaseProvider` (`base.py`) | fits none of the others. It makes `calls`, which counts the calls through the session it's given, or that `calls.watch(session)` is called with later. |
   | `SessionProvider` | asks its API through one session. `_fetch_each` skips (and logs) an id that fails. |
   | `BatchProvider` | needs nothing but that session for a batch: it writes `_fetch_batch(ids)`, run in a worker thread. |
   | `SingleAnswerProvider` | gets one answer for every id. |
   | `PlaceNoticesProvider`, `UkPlaceNoticesProvider` (`locations/place_notices.py`) | writes notices about postcodes, whose places it reads with `LocationReader` rather than look them up. |
   | `GtfsProvider` (`gtfs.py`) | reads departures from GTFS-realtime feeds. |
   | `BrokerProvider`, `DeviceProvider`, `BurstProvider` (`devices.py`) | asks the broker which devices to fetch; also writes their keys itself; also runs faster while one is active. |

   `departures.py` has mixins for one that writes departures, and one that looks each stop up once.
3. Give it a `main()` that calls `asyncio.run(serve(provider, Settings.from_env()))`, and add it to
   `[project.scripts]` in `pyproject.toml` as `countdown-provider-<name>`.
4. Add the script to `UNDEPLOYED` in `dev/smoke_cluster.py`: the image's smoke test then runs it without a Deployment.
5. Test it with its API mocked; `tests/test_provider_runner.py` covers the loop.
6. Once a release with it runs on dev and in production, open a pull request in
   [cluster](https://github.com/nvor-labs/cluster), whose merge starts it on both. Not before: the image there wouldn't
   have the script, and cluster's CI fails on that. It needs:
   - a Deployment `provider-<name>` in `countdown/providers.yaml`, with the label `part: provider`, which gives it Redis,
     the lockdown and the memory limit;
   - a place in a rollout group in `prod/countdown/kustomization.yaml`, or a group of its own if each has three already.
     cluster's Lint check fails until it has one;
   - if it has a key, a Secret in `countdown/secrets.yaml`, which production gets too. Only one with a different value there
     also goes in `prod/countdown/secrets.yaml`. Both clusters need leave to read it from OpenBao first: see
     [Secrets](https://github.com/nvor-labs/cluster#secrets).
7. Take it out of `UNDEPLOYED`. CI here fails from the merge in cluster until you do.

To remove a provider, take its Deployment and its place in the group out of cluster first, then its script out of here.

`weather/main.py` is the smallest complete example.

## The image

The Python providers are in one image, `ghcr.io/nvor-labs/countdown-providers:<tag>`, built by each release from its own
wheels and pinned to the release by the deploy. Its default command is the TfL provider; a Deployment picks another with
`command`. `bikes` has its own, `ghcr.io/nvor-labs/countdown-provider-bikes:<tag>` (`providers/bikes/Dockerfile`), built
and pinned the same way. To build them locally, from the repository root:

```sh
./dev/build_dist.sh   # the wheels and each image's requirements, in dist/
docker build -f providers/Dockerfile -t countdown-providers:dev --build-arg UV_PYTHON="$(awk '$1 == "python" { print $2 }' .tool-versions)" .
docker build -f providers/bikes/Dockerfile -t countdown-provider-bikes:dev .   # needs the api submodule
```

## In production

The providers run on production's own k3s cluster, as they do on dev's: each is a Deployment `provider-<name>` in the
namespace `countdown`, from [cluster](https://github.com/nvor-labs/cluster)'s `countdown/providers.yaml`, at the version in
`prod/countdown/kustomization.yaml`. Argo CD starts and upgrades them when a pull request that moves the version is
merged there. They need Redis (`redis:6379` in the namespace), `REDIS_PASSWORD` and `TFL_APP_KEY` (the Secrets `redis`
and `tfl`, from OpenBao), and the broker writing subscriptions (including `v1:sub:postcode`). Those that ask the
broker's internal API need it on `countdown-server:5001` too, and [a token for it](#the-token-a-call-carries):
`INTERNAL_API_TOKEN` (the Secret `internal`), or one from Pocket ID once cluster has set them up for it. A
provider fetches as it starts, so its keys appear within seconds. To check, on the host:

```sh
sudo k3s kubectl -n countdown logs --tail 20 deploy/provider-floods
sudo k3s kubectl -n countdown exec deploy/redis -- sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli -h 127.0.0.1 --scan --pattern "v1:notices:floods*"'
sudo k3s kubectl -n countdown exec deploy/redis -- sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli -h 127.0.0.1 SMEMBERS v1:sub:postcode'
```

There should be one key per subscribed id (a UK postcode for floods). None means the provider isn't running (its log
says why) or the broker isn't writing the subscription set.
